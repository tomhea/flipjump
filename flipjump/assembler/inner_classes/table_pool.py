"""
The table pool: moves the stl's lookup tables (see preprocessor.relocatable_call) to addresses where arming them
is cheap.

It never changes what the program does. A table whose move would change an operand stays inline (OffsetGuard, in
offset_guard.py), a pin that cannot hold is dropped (pins.unpin), and a program whose code runs into the pool
is refused.

Words used here:
- table: a lookup table the stl declares relocatable (an expansion of a `__relocatable__` macro): ops a dispatch
  jumps into. A table of one op stays inline.
- jump word: the word a dispatch writes a table's address into (with `wflip`) and then jumps through.
- arm: write a table's address into its jump word (so the next jump through the word lands in that table).
- group: all the tables dispatched through the same jump word.
- block: a power-of-two-sized, aligned area of the pool that one group's tables share.
- slot: one table's place in a block. Slots are power-of-two sized; a table's index is its slot number.
- pin: make a jump word rest at its block's base, so arming it flips only the table's index bits, not its whole
  address.
- rest: the value a word holds before any flip (its initial value).
- broken group: a group with a table that got no slot; its word is normally left unpinned.
- hot: named in the heat list (a profile). Hot tables get their group's cheapest indices.
- raw word: a word the program reads or writes directly (through a pointer); pinning it would break the program.
- inline: left in the program's own code, not moved to the pool.
- overflow region: the area right after the blocks, for the tables of groups that got no block, and then, in the
  room left, for the tables too wide for a slot.

Every address here is a python int, so the pool works at any memory width. Only the column that holds the
addresses of a big program's tables is a typed array, where an address fits one (w <= 64).
"""

from __future__ import annotations

import bisect
import functools
import re
import sys
from array import array
from dataclasses import KW_ONLY, dataclass, field, fields
from enum import StrEnum
from typing import (
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    MutableSequence,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from flipjump.utils.constants import MACRO_SEPARATOR_STRING
from flipjump.utils.exceptions import FlipJumpExprException, FlipJumpPreprocessorException
from flipjump.assembler.inner_classes.expr import Expr
from flipjump.assembler.inner_classes.ops import NewSegment

LabelsDict = Dict[str, int]
# A cell the program reads or writes raw: its label (the cell runs to the next label), or (label, length in ops).
UnpinnedCell = Union[str, Tuple[str, int]]


def reserved_below(memory_width: int) -> int:
    """Return the bit address the runtime's words lie below: the first op and the IO op (stl.IO). They are never
    pinned."""
    return 4 * memory_width


# A TablePool pool_base that means: start the pool at the first power of two above the program.
AFTER_PROGRAM = 'after_program'
DEFAULT_MAX_SLOT_OPS = 32  # the widest table a block slot holds, in ops
DEFAULT_SPREAD_MIN_TABLES = 256  # the fewest tables a group spreads with
# A raw program's tables go to a region with 2**_CHEAP_SPREAD_BITS times the slots they need (_place_cheapest).
_CHEAP_SPREAD_BITS = 8

# A macro that names one of these reads or writes words raw, through a pointer. If one expands and pin_all_but is
# not given, no word is pinned.
POINTER_RUNTIME_LABELS = frozenset(
    {'bit.pointers.to_jump', 'bit.pointers.to_flip', 'hex.pointers.to_jump', 'hex.pointers.to_flip'}
)

# a call site's coordinates in a macro-expansion path: `f3:l120:` or `s1:l40:`
_SITE_COORDINATES = re.compile(r'(?<![\w.])[fs]\d+:l\d+:')


def heat_key(path: str) -> str:
    """Return a macro-expansion path (or a group expression) without its call-site coordinates. A heat list matches
    groups and sites by this key (see TablePool's `heat`)."""
    return _SITE_COORDINATES.sub('', path)


class PoolHotSite(NamedTuple):
    """A hot table in a TablePool's heat list. It is named by the macro path that emitted it (`site`), how many tables
    of its group that site emitted before it (`occurrence`), and its width (`slot_ops`). TableSite has the same
    three."""

    site: str
    occurrence: int
    slot_ops: int


@dataclass(frozen=True, slots=True)
class TableSite:
    """A table the pool met (PoolReport.table_sites). A profile of the run at these addresses gives a heat list's
    PoolHotSites."""

    group: str  # its group: the word it is dispatched through
    site: str  # the macro path that emitted it (heat_key)
    occurrence: int  # how many tables of its group came from the same site before it
    slot_ops: int  # the slot width it takes
    address: int  # where it went; 0 means it stayed inline


class PoolReason(StrEnum):
    """Why a pool left a table inline (PoolReport.kept_inline) or a word unpinned (PoolReport.unpins). A member is
    its own text, so a count keyed by it compares equal to one keyed by that text."""

    # why a table stays inline
    ONE_OP = 'it has one op'
    NO_JUMP_WORD = 'it is dispatched through no word the pool can name'
    RUNTIME_WORD = "it is dispatched through one of the runtime's words"
    TOO_WIDE = 'it is wider than any slot, and the pool has no room left for it'
    FALLEN_INTO = 'the op before it falls through to it'
    REACHED_OVER = 'an operand reaches over its place'
    EARLIER_SEGMENTS_LABEL = 'a label of an earlier segment is at its place'
    # why a word stays unpinned
    POINTER_RUNTIME = 'the pointer runtime'
    PIN_WORDS_OFF = 'the pool was told to pin no word'
    NO_BLOCK = 'its group got no block'
    GROUP_HAS_A_TOO_WIDE_TABLE = 'a table of its group is wider than any slot'
    TWO_BASES = 'two groups pin it at different bases'
    WFLIP_ACROSS_TWO_WORDS = 'a wflip across two words'
    NO_OWN_OP = 'no op of its own'
    ARMED_WITH_NO_TABLE = 'armed with an address that is no table'
    FLIP_ABOVE_ITS_WINDOW = 'a bit flip above its window'
    ARMED_WITH_A_NUMBER = 'armed with a number'
    ARMED_WITH_A_COMPUTED_VALUE = 'armed with a value computed from labels'
    JUMPED_THROUGH_UNARMED = 'an op jumps through it without arming it'


KEPT_NO_JUMP_WORD = PoolReason.NO_JUMP_WORD  # the name callers outside flipjump import
MIN_TABLE_OPS = 2  # the fewest ops of a table the pool moves


class DeferredTables:
    """The tables the pool queued, in expansion order, kept as compact parallel columns (a big program has ~10^5).
    A moved table's labels wait here, as offsets from its start, until it is placed.
    No column holds an address: they count ops and labels, so they do not depend on the memory width."""

    def __init__(self) -> None:
        self.groups: List[str] = []
        self.aligns: List[int] = []  # in ops. A list: a `pad` may be any size (the usual small ones cost no object)
        self.sizes = array('I')  # in ops
        self.segments: List[NewSegment] = []
        self.sites: List[str] = []  # each one's heat key
        self.label_names: List[str] = []
        self.label_offsets = array('I')  # in ops, from the table's start
        self.label_ends = array('I')  # table i's labels are label_names[label_ends[i-1]:label_ends[i]]

    def add(self, group: str, ops_alignment: int, table_ops: int, site: str, segment: NewSegment) -> None:
        self.groups.append(sys.intern(group))
        self.aligns.append(ops_alignment)
        self.sizes.append(table_ops)
        self.segments.append(segment)
        self.sites.append(site)
        self.label_ends.append(len(self.label_names))

    def add_label(self, label: str, offset_ops: int) -> None:
        """Add a label to the last table added, `offset_ops` ops from its start."""
        self.label_names.append(label)
        self.label_offsets.append(offset_ops)
        self.label_ends[-1] = len(self.label_names)

    def labels_of(self, index: int) -> Iterator[Tuple[str, int]]:
        """Yield table `index`'s labels, each with its offset in ops from the table's start."""
        for at in range(self.label_ends[index - 1] if index else 0, self.label_ends[index]):
            yield self.label_names[at], self.label_offsets[at]

    def width(self, index: int) -> int:
        """Return how many ops table `index` needs in a slot: its ops, or its alignment if that is more."""
        return max(self.sizes[index], self.aligns[index])


def _written_in_source(label: str) -> bool:
    """Is `label` one the program's source declares? Not one the expansion adds, whose own name has a `:` (a macro's
    `:start:` label for the debugging file, a `$:` label)."""
    return ':' not in label.rpartition(MACRO_SEPARATOR_STRING)[2]


def _pow2_ceil(value: int) -> int:
    """the smallest power of two that is at least `value` (1 for 0)"""
    return 1 << (max(value, 1) - 1).bit_length()


def _align_up(value: int, alignment: int) -> int:
    return -(-value // alignment) * alignment


def _joined_ranges(ranges: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Return the (start, end) ranges sorted, with the ones that overlap or touch joined into one."""
    joined: List[Tuple[int, int]] = []
    for start, end in sorted(ranges):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], end))
        else:
            joined.append((start, end))
    return joined


_ADDRESS_ARRAY_TYPECODE = 'Q'  # a u64 holds an address of a memory up to 64 bits wide
_ADDRESS_ARRAY_ITEM_BYTES = 8


def _zero_addresses(memory_width: int, length: int) -> MutableSequence[int]:
    """Return `length` zero addresses: an array of u64 where an address fits one, else a list of ints."""
    if memory_width > 8 * _ADDRESS_ARRAY_ITEM_BYTES:
        return [0] * length
    return array(_ADDRESS_ARRAY_TYPECODE, bytes(_ADDRESS_ARRAY_ITEM_BYTES * length))


def _cheapest(bits: int) -> Iterator[int]:
    """the values below 2**bits, fewest set bits first, then ascending (lazily)"""
    yield 0
    for ones in range(1, bits + 1):
        value = (1 << ones) - 1
        while value < 1 << bits:
            yield value
            lowest = value & -value  # the next larger value with as many set bits (Gosper's hack)
            ripple = value + lowest
            value = ripple | (((value ^ ripple) >> 2) // lowest)


@functools.lru_cache(maxsize=8)  # the last few blocks' slot counts
def _cheapest_order(slots: int) -> List[int]:
    """Return range(slots) in _cheapest's order. The list is cached and shared: don't change it."""
    return [value for value in _cheapest((slots - 1).bit_length()) if value < slots]


class GroupCensus(NamedTuple):
    """The tables of one group that the expansion met."""

    word: Expr  # the group's jump word
    widths: Dict[int, int]  # a table's width in ops (DeferredTables.width) -> how many tables have it


class HotGroup:
    """A group the heat list names. Each width's k-th listed site takes that width's k-th cheapest index; the group's
    other tables take the indices after the listed ones."""

    def __init__(self, sites: Sequence[PoolHotSite], group_key: str):
        # (site, occurrence) -> (its slot width, its rank among the listed sites of that width)
        self.ranks: Dict[Tuple[str, int], Tuple[int, int]] = {}
        self.listed: Dict[int, int] = {}  # slot width -> how many listed sites have it
        self.seen: Dict[str, int] = {}  # site -> how many of its tables came so far
        self.unlisted: Dict[int, int] = {}  # slot width -> how many unlisted tables took an index
        for listed_site, occurrence, slot_ops in sites:
            site = heat_key(listed_site)
            if (site, occurrence) in self.ranks:
                raise FlipJumpPreprocessorException(
                    f'pin protection: the heat list names {site!r} #{occurrence} of {group_key} twice'
                )
            rank = self.listed.get(slot_ops, 0)
            self.ranks[(site, occurrence)] = (slot_ops, rank)
            self.listed[slot_ops] = rank + 1

    def next_occurrence(self, site: str) -> Tuple[str, int]:
        """Count one more table from `site`, and return (its site key, how many came from that site before it)."""
        site = heat_key(site)
        occurrence = self.seen.get(site, 0)
        self.seen[site] = occurrence + 1
        return site, occurrence

    def rank(self, site_occurrence: Tuple[str, int], slot_ops: int) -> int:
        """Return the rank, among its width's tables, of the table `site_occurrence` names. A listed site keeps its
        listed rank, unless its table changed width since the profile; any other takes the next rank after the
        listed ones."""
        listed = self.ranks.get(site_occurrence)
        if listed is not None and listed[0] == slot_ops:
            return listed[1]
        unlisted = self.unlisted.get(slot_ops, 0)
        self.unlisted[slot_ops] = unlisted + 1
        return self.listed.get(slot_ops, 0) + unlisted


@dataclass(slots=True)
class Block:
    """A group's block: one sub-block per slot width, each aligned to its own size (so `base + offset` is
    `base ^ offset`)."""

    sub_blocks: Dict[int, Tuple[int, int]]  # slot width in ops -> (the sub-block's bit offset in the block, its slots)
    bits: int  # the block's size in bits: a power of two, or 0 if no table of the group fits a slot
    cheapest_first: bool  # hand each width's slots out fewest-set-bits first, not in order (a spread group)
    hot: Optional[HotGroup]  # the heat list's ranks, for a hot group
    base: Optional[int] = None  # its address. None: the pool has no room for it (its tables go to the overflow region)
    taken: Dict[int, int] = field(default_factory=dict)  # slot width -> slots handed out
    broken: bool = False  # a table of the group got no slot (it is too wide for one)

    def take_slot(self, slot_ops: int, op_bits: int, hot_site: Optional[Tuple[str, int]]) -> int:
        """Hand out the next slot of `slot_ops` ops and return its address. `hot_site` is the table's (site,
        occurrence), in a hot group."""
        assert self.base is not None
        offset, slots = self.sub_blocks[slot_ops]
        taken = self.taken.get(slot_ops, 0)
        self.taken[slot_ops] = taken + 1
        if self.hot is not None and hot_site is not None:
            index = _cheapest_order(slots)[self.hot.rank(hot_site, slot_ops)]
        elif self.cheapest_first:
            index = _cheapest_order(slots)[taken]
        else:
            index = taken
        return self.base + offset + index * slot_ops * op_bits


@dataclass(frozen=True, slots=True)
class PoolOptions:
    """How a TablePool lays out the tables of an assembly: what its caller chose. TablePool's constructor describes
    each option."""

    memory_width: int
    pool_base: Union[int, str] = AFTER_PROGRAM
    _: KW_ONLY
    pool_end: Optional[int] = None
    max_slot_ops: int = DEFAULT_MAX_SLOT_OPS
    spread_factor: int = 1
    spread_min_tables: int = DEFAULT_SPREAD_MIN_TABLES
    pin_incomplete_groups: bool = False
    heat: Optional[Mapping[str, Sequence[PoolHotSite]]] = None
    pin_all_but: Optional[Sequence[UnpinnedCell]] = None
    pin_words: bool = True

    def __post_init__(self) -> None:
        self._validate()
        if self.pin_all_but is not None:
            object.__setattr__(self, 'pin_all_but', tuple(self.pin_all_but))  # (how a frozen dataclass sets a field)

    def _validate(self) -> None:
        if isinstance(self.pool_base, str) and self.pool_base != AFTER_PROGRAM:
            raise FlipJumpPreprocessorException(f'pool_base is an address or {AFTER_PROGRAM!r}, not {self.pool_base!r}')
        if self.max_slot_ops < 1:
            raise FlipJumpPreprocessorException(
                f'max_slot_ops is the widest table a block slot holds, not {self.max_slot_ops}'
            )
        if self.spread_factor < 1:
            raise FlipJumpPreprocessorException(
                f'spread_factor multiplies a group\'s slots, so not {self.spread_factor}'
            )
        if isinstance(self.pool_base, int) and not 0 <= self.pool_base < 1 << self.memory_width:
            raise FlipJumpPreprocessorException(f'pool_base must be an address of the memory, not {self.pool_base}')
        if self.pool_end is not None and self.pool_end <= (0 if isinstance(self.pool_base, str) else self.pool_base):
            raise FlipJumpPreprocessorException(f'pool_end must be above pool_base, not {self.pool_end}')
        asks_for_pins = [
            name
            for name in ('pin_all_but', 'heat', 'pin_incomplete_groups')
            if getattr(self, name) not in (None, False)
        ]
        if not self.pin_words and asks_for_pins:
            raise FlipJumpPreprocessorException(
                f'pin_words=False pins no word, so it can\'t come with {asks_for_pins[0]}'
            )

    @property
    def after_program(self) -> bool:
        """Is the pool's base chosen once the program's end is known (AFTER_PROGRAM)?"""
        return self.pool_base == AFTER_PROGRAM

    @property
    def op_bits(self) -> int:
        return 2 * self.memory_width

    def first_base(self) -> int:
        """Return the pool's base before any table is placed: pool_base, or the top of memory for AFTER_PROGRAM."""
        return 1 << self.memory_width if isinstance(self.pool_base, str) else self.pool_base

    def pool_limit(self) -> int:
        """Return the address the pool ends below: pool_end, or the top of memory."""
        top = 1 << self.memory_width
        return top if self.pool_end is None else min(top, self.pool_end)


@dataclass(slots=True, eq=False)
class Census(Mapping[str, GroupCensus]):
    """What an expansion told a pool: the tables it met, by group (a group is its jump word's text), and whether it
    reads words raw. It reads as the mapping {group: GroupCensus}."""

    groups: Dict[str, GroupCensus] = field(default_factory=dict)
    reads_words_raw: bool = False  # set when a macro naming POINTER_RUNTIME_LABELS expands
    expanded: bool = False  # an expansion has counted its tables here

    def __getitem__(self, group: str) -> GroupCensus:
        return self.groups[group]

    def __iter__(self) -> Iterator[str]:
        return iter(self.groups)

    def __len__(self) -> int:
        return len(self.groups)


@dataclass(slots=True, eq=False)
class Layout:
    """Where a pool puts the tables."""

    base: int  # the pool's first address. An AFTER_PROGRAM pool's is chosen once the program's end is known.
    alias: Dict[str, str] = field(default_factory=dict)  # group -> the group whose block it shares (one jump word)
    blocks: Dict[str, Block] = field(default_factory=dict)  # each group's block, in layout order (lay_out_blocks)
    end: int = 0  # the end of the last table placed


@dataclass(slots=True, eq=False)
class PoolReport:
    """What a pool did in its assembly, and what it left as it was, counted by why (PoolReason). The cli prints it."""

    table_sites: List[TableSite] = field(default_factory=list)  # every table met and queued, in expansion order
    pinned: Dict[int, int] = field(default_factory=dict)  # the words the assembly pinned: {address: block base}
    kept_inline: Dict[PoolReason, int] = field(default_factory=dict)  # the tables kept inline
    unpins: Dict[PoolReason, int] = field(default_factory=dict)  # the words a block would pin, left unpinned
    # the heat list's groups this program has none of, or several of. For the caller that gave `heat` to read: the
    # assembler does not use it
    heat_unmatched: List[str] = field(default_factory=list)

    @property
    def moved(self) -> int:
        """how many tables the pool moved"""
        return sum(1 for site in self.table_sites if site.address)

    def count_kept_inline(self, why: PoolReason) -> None:
        self.kept_inline[why] = self.kept_inline.get(why, 0) + 1

    def count_unpinned(self, why: PoolReason, words: int = 1) -> None:
        self.unpins[why] = self.unpins.get(why, 0) + words


@dataclass(slots=True, eq=False, init=False)
class TablePool:
    """A pool that gives each group a block, so that arming a jump word flips only the table's index.

    `wflip src+w, switch` arms a hex variable's jump word. If the word is pinned at a block base B and its tables live
    in that block, every wflip of an address into the word flips `address ^ B` instead
    (assembler.BinaryData.pinned_value); for an arm, that is just the table's index. A pinned word holds `B ^ value`,
    so a raw word (POINTER_RUNTIME_LABELS) must not be pinned: `pin_all_but` names the cells to leave out.

    One pass: the preprocessor takes each table out of the op stream (TableMover; `count_table` counts it), and once
    the expansion is done the pool places them all (`place_deferred`), sizing the blocks from its census. A block has
    one sub-block per table width (Block). Groups whose jump words resolve to one address share a block. If the blocks
    do not all fit, the last groups go to the overflow region. A table too wide for a slot goes there too, if room is
    left, else stays inline. A `heat` list (pin protection) lays the hot groups out first, always pins them, and gives
    each width's k-th listed site the k-th cheapest index (HotGroup).

    A pool is its options (PoolOptions), what the expansion told it (`census`), where it put the tables (`layout`) and
    what it did (`report`). A pool lays out one assembly: construct a fresh one for every assemble().
    """

    options: PoolOptions
    census: Census
    layout: Layout
    report: PoolReport

    def __init__(
        self,
        memory_width: int,
        pool_base: Union[int, str] = AFTER_PROGRAM,
        *,
        pool_end: Optional[int] = None,
        max_slot_ops: int = DEFAULT_MAX_SLOT_OPS,
        spread_factor: int = 1,
        spread_min_tables: int = DEFAULT_SPREAD_MIN_TABLES,
        pin_incomplete_groups: bool = False,
        heat: Optional[Mapping[str, Sequence[PoolHotSite]]] = None,
        pin_all_but: Optional[Iterable[UnpinnedCell]] = None,
        pin_words: bool = True,
    ):
        """
        @param pool_base: the address of the pool's first block, or AFTER_PROGRAM: the first power of two above the
            program. With AFTER_PROGRAM the wflip areas go after the pool.
        @param pool_end: the pool ends below this address. None means the top of memory. (After an AFTER_PROGRAM
            pool's last table come the wflip areas: a lower pool_end leaves them more room.)
        @param max_slot_ops: the widest table a block slot holds (the default fits the stl's widest, `hex.cmp`'s 31
            ops). A wider table goes to the overflow region, if room is left after the blocks; else it stays inline.
        @param spread_factor: a group of at least `spread_min_tables` tables gets this many times the slots it needs,
            and uses the cheapest indices
        @param pin_incomplete_groups: pin a broken group's word too (see pinned_words)
        @param heat: the heat list, `{group: [PoolHotSite, ...]}`, each group's hottest site first. It comes from a
            profile of `table_sites`; groups and sites are matched by heat_key. The listed tables get their group's
            cheapest indices.
        @param pin_all_but: pin every word except the words of these cells. List every cell the program reads or
            writes raw (through a pointer, or by jumping through its word while no table is armed in it), as a
            label (the cell runs to the next label) or as (label, length in ops). Leaving such a cell out makes the
            program run WRONG, not slower. [] pins every word. None (the default) means the cells are not known: a
            program that uses the pointer runtime then pins no word (its tables still go to cheap addresses). A
            label the program does not define is skipped (unpinned_cells returns it, and the assembler warns).
        @param pin_words: a switch, not a count. True (the default): the pool pins the words the parameters above
            let it pin. False: it pins no word at all, in any program; the tables still go to cheap addresses, as in
            a program that uses the pointer runtime. False is for a program that reads words raw with pointer code
            of its own (the pool does not see it), when naming every such cell in pin_all_but is not worth it.
        """
        self.options = PoolOptions(
            memory_width,
            pool_base,
            pool_end=pool_end,
            max_slot_ops=max_slot_ops,
            spread_factor=spread_factor,
            spread_min_tables=spread_min_tables,
            pin_incomplete_groups=pin_incomplete_groups,
            heat=heat,
            pin_all_but=None if pin_all_but is None else tuple(pin_all_but),
            pin_words=pin_words,
        )
        self.census = Census()
        self.layout = Layout(self.options.first_base())
        self.report = PoolReport()

    @classmethod
    def from_options(cls, options: PoolOptions) -> TablePool:
        """Return a fresh pool with these options."""
        return cls(**{option.name: getattr(options, option.name) for option in fields(options)})

    # ---- the parts its callers read, by their names on the pool ----

    @property
    def pool_base(self) -> int:
        """the pool's first address (an AFTER_PROGRAM pool's is the top of memory until it places its tables)"""
        return self.layout.base

    @property
    def pool_end(self) -> Optional[int]:
        return self.options.pool_end

    @property
    def max_slot_ops(self) -> int:
        return self.options.max_slot_ops

    @property
    def op_bits(self) -> int:
        return self.options.op_bits

    @property
    def reads_words_raw(self) -> bool:
        return self.census.reads_words_raw

    @property
    def alias(self) -> Dict[str, str]:
        return self.layout.alias

    @property
    def blocks(self) -> Dict[str, Block]:
        return self.layout.blocks

    @property
    def table_sites(self) -> List[TableSite]:
        return self.report.table_sites

    @property
    def pinned(self) -> Dict[int, int]:
        return self.report.pinned

    @property
    def kept_inline(self) -> Dict[PoolReason, int]:
        return self.report.kept_inline

    @property
    def unpins(self) -> Dict[PoolReason, int]:
        return self.report.unpins

    @property
    def heat_unmatched(self) -> List[str]:
        return self.report.heat_unmatched

    @property
    def moved(self) -> int:
        return self.report.moved

    def pins_no_word(self) -> bool:
        """Return whether no word is pinned: the program reads words raw and no pin_all_but says which, or pin_words
        is off. Its tables then go to cheap addresses, in no block (_place_cheapest)."""
        return not self.options.pin_words or (self.census.reads_words_raw and self.options.pin_all_but is None)

    # ---- while the expansion runs ----

    def begin_expansion(self, memory_width: int) -> None:
        """Start counting the tables of an expansion at `memory_width`. Refuse a pool of another width, or one that
        already laid out an assembly."""
        if self.census.expanded:
            raise FlipJumpPreprocessorException(
                'table-placement: this pool already laid out an assembly; construct a fresh one for every assemble()'
            )
        if self.options.memory_width != memory_width:
            raise FlipJumpPreprocessorException(
                f'table-placement: the pool is for w={self.options.memory_width}, and the program is assembled at '
                f'w={memory_width}'
            )
        self.census.expanded = True

    def count_table(
        self, group: Optional[str], word: Optional[Expr], ops_alignment: int, table_ops: int
    ) -> Optional[PoolReason]:
        """Count a table the expansion reached (at its pad) in the census. Return None if the pool can move it, else
        why it stays inline: PoolReason.ONE_OP (it is not counted), NO_JUMP_WORD, or TOO_WIDE - too wide for a slot, so
        it stays inline unless the pool has room left for a copy (TablePool._place_in_the_room_left). `word` is its
        group's jump word and `group` its text, which the caller has already (a big program has ~10^5 tables); both
        are None for a table with no group. (A hot path: it reads the census's dict directly.)"""
        if table_ops < MIN_TABLE_OPS:
            return PoolReason.ONE_OP
        width = max(table_ops, ops_alignment)
        no_pins = self.pins_no_word()
        if group is not None and word is not None:
            groups = self.census.groups
            census = groups.get(group)
            if census is None:
                census = groups[group] = GroupCensus(word, {})
            census.widths[width] = census.widths.get(width, 0) + 1
        elif not no_pins:  # (with no word to pin, a table needs no group: see _place_cheapest)
            return PoolReason.NO_JUMP_WORD
        if width > self.options.max_slot_ops and not no_pins:
            return PoolReason.TOO_WIDE
        return None

    # ---- once the expansion is done ----

    def place_deferred(self, tables: DeferredTables, labels: LabelsDict, end: int) -> Sequence[int]:
        """Place every queued table and return their addresses; 0 means the table stayed inline. `end` is where the
        program ends."""
        if not len(tables.sizes):
            return ()
        self._choose_base(end)
        self.layout.alias = self._groups_sharing_a_word(labels)
        groups = self.merged_census()
        if self.pins_no_word():
            addresses = self._place_cheapest(tables)
            if groups:  # the words a block would have pinned
                why = PoolReason.POINTER_RUNTIME if self.options.pin_words else PoolReason.PIN_WORDS_OFF
                self.report.count_unpinned(why, len(groups))
        else:
            blocks_end = self.lay_out_blocks(groups)
            addresses = self._place_in_blocks(tables, blocks_end)
        self._record_sites(tables, addresses)
        return addresses

    def _choose_base(self, end: int) -> None:
        """Start an AFTER_PROGRAM pool at the first power of two above the program, or right after the program if
        that power is past the top of memory."""
        if self.options.after_program:
            self.layout.base = _pow2_ceil(end)
            if self.layout.base >= 1 << self.options.memory_width:
                self.layout.base = end

    def _groups_sharing_a_word(self, labels: LabelsDict) -> Dict[str, str]:
        """Return {group: the group whose block it shares}, for the groups whose jump words resolve to one address
        (the first by name keeps the block). A word that names a queued table's label has no address yet, and shares
        nothing."""
        alias: Dict[str, str] = {}
        by_address: Dict[int, str] = {}
        for group in sorted(self.census):
            try:
                address = self.census[group].word.exact_eval(labels)
            except FlipJumpExprException:
                continue
            first = by_address.setdefault(address, group)
            if first != group:
                alias[group] = first
        return alias

    def merged_census(self) -> Dict[str, Dict[int, int]]:
        """Return the census, {group: {table width in ops: how many}}, with the groups that share a block counted
        as one."""
        merged: Dict[str, Dict[int, int]] = {}
        for group, census in self.census.groups.items():
            widths = merged.setdefault(self.layout.alias.get(group, group), {})
            for width, count in census.widths.items():
                widths[width] = widths.get(width, 0) + count
        return merged

    def _record_sites(self, tables: DeferredTables, addresses: Sequence[int]) -> None:
        """Record where every table went (table_sites), and where the last one ends."""
        occurrences: Dict[Tuple[str, str], int] = {}
        op_bits, alias = self.op_bits, self.layout.alias
        for index, address in enumerate(addresses):
            if address:
                self.layout.end = max(self.layout.end, address + tables.sizes[index] * op_bits)
            group, site = alias.get(tables.groups[index], tables.groups[index]), tables.sites[index]
            occurrence = occurrences.get((group, site), 0)
            occurrences[(group, site)] = occurrence + 1
            self.report.table_sites.append(
                TableSite(group, site, occurrence, self.slot_ops(tables.width(index)), address)
            )

    # ---- placing in blocks ----

    def lay_out_blocks(self, groups: Dict[str, Dict[int, int]]) -> int:
        """Give each group of a census (as merged_census returns it) a block, aligned to its size: the hot groups
        first, then biggest first. Where they do not all fit, the last groups get none (their tables go to the
        overflow region). Return where the blocks end.
        A tool can call this on a fresh pool, to get the blocks (`layout.blocks`) an assembly gave a saved census: a
        pool with the assembly's options, and its pool_base as an address (an AFTER_PROGRAM pool has no base before
        it places tables)."""
        hot = self._hot_groups(groups)
        blocks = {group: self._block(widths, hot.get(group)) for group, widths in groups.items()}
        order = list(hot) + sorted((group for group in groups if group not in hot), key=lambda g: (-blocks[g].bits, g))
        self.layout.blocks = {group: blocks[group] for group in order}
        ends = self._block_ends(order)
        fitting = self._how_many_fit(order, ends, groups, len(hot))
        for group, end in zip(order[:fitting], ends[1:]):
            blocks[group].base = end - blocks[group].bits
        return ends[fitting]

    def _hot_groups(self, groups: Iterable[str]) -> Dict[str, HotGroup]:
        """Match the heat list's groups to this program's, by heat_key. Return {group: its HotGroup}, in the list's
        order. A listed group that matches none of the program's groups, or several, goes to heat_unmatched."""
        by_key: Dict[str, List[str]] = {}
        for group in groups:
            by_key.setdefault(heat_key(group), []).append(group)
        hot: Dict[str, HotGroup] = {}
        for listed_key, sites in (self.options.heat or {}).items():
            key = heat_key(listed_key)
            matches = by_key.get(key, [])
            if len(matches) == 1:
                hot[matches[0]] = HotGroup(sites, key)
            else:
                self.report.heat_unmatched.append(key)
        return hot

    def _movable(self, widths: Dict[int, int]) -> Dict[int, int]:
        """Return the part of a group's {table width: how many} that fits a slot. A wider table stays inline: it
        takes no slot and needs no room."""
        return {width: count for width, count in widths.items() if width <= self.options.max_slot_ops}

    def _block(self, widths: Dict[int, int], hot: Optional[HotGroup]) -> Block:
        """Size a group's block from the widths of its movable tables: one sub-block per slot width, the biggest
        sub-block first."""
        movable = self._movable(widths)
        spread = self.options.spread_factor if sum(movable.values()) >= self.options.spread_min_tables else 1
        slots = self._slots_by_width(movable, spread, hot)
        sub_blocks, bits = self._sub_blocks(slots)
        return Block(sub_blocks, bits, spread > 1, hot)

    def _slots_by_width(self, widths: Dict[int, int], spread: int, hot: Optional[HotGroup]) -> Dict[int, int]:
        """Return {slot width: how many slots a block keeps of it}, for a group's movable {table width: how many}: a
        power of two that holds the tables of that slot width, times `spread`."""
        tables: Dict[int, int] = {}  # slot width -> tables
        for width, count in widths.items():
            slot_ops = self.slot_ops(width)
            tables[slot_ops] = tables.get(slot_ops, 0) + count
        slots: Dict[int, int] = {}
        for slot_ops, count in tables.items():
            slots[slot_ops] = _pow2_ceil(count) * spread
            # a hot width also needs room for the ranks its listed sites reserve
            while hot is not None and slots[slot_ops] < count + hot.listed.get(slot_ops, 0):
                slots[slot_ops] *= 2
        return slots

    def _sub_blocks(self, slots: Dict[int, int]) -> Tuple[Dict[int, Tuple[int, int]], int]:
        """Lay out a block's sub-blocks, the biggest first, each aligned to its own size. Return
        ({slot width: (the sub-block's bit offset, its slots)}, the block's size in bits: 0 with no slot)."""
        bits = {slot_ops: count * slot_ops * self.op_bits for slot_ops, count in slots.items()}
        sub_blocks: Dict[int, Tuple[int, int]] = {}
        offset = 0
        for slot_ops in sorted(slots, key=lambda k: (-bits[k], -k)):
            offset = _align_up(offset, bits[slot_ops])
            sub_blocks[slot_ops] = (offset, slots[slot_ops])
            offset += bits[slot_ops]
        return sub_blocks, _pow2_ceil(offset) if offset else 0

    def _block_ends(self, order: Sequence[str]) -> List[int]:
        """Return where the first k blocks of `order` end, for every k: each block is aligned to its own size (an
        empty block takes no place)."""
        ends = [self.layout.base]
        for group in order:
            bits = self.layout.blocks[group].bits
            ends.append(_align_up(ends[-1], bits) + bits if bits else ends[-1])
        return ends

    def _how_many_fit(
        self, order: Sequence[str], ends: Sequence[int], groups: Dict[str, Dict[int, int]], hot_groups: int
    ) -> int:
        """Return how many of the first groups of `order` get a block: as many as leave room in the pool, after
        their blocks, for the tables of all the others (widest slot first). A hot group always gets one."""
        # of the groups from k on: the widest slot their movable tables need, and the bits all those slots take
        widest, room = [1] * (len(order) + 1), [0] * (len(order) + 1)
        for k in range(len(order) - 1, -1, -1):
            movable = self._movable(groups[order[k]])
            widest[k] = max([widest[k + 1]] + [self._slot_bits(width) for width in movable])
            room[k] = room[k + 1] + sum(self._slot_bits(width) * count for width, count in movable.items())
        limit = self.options.pool_limit()
        for k in range(len(order), hot_groups - 1, -1):
            if _align_up(ends[k], widest[k]) + room[k] <= limit:
                return k
        raise self._no_room_exception()

    def _place_in_blocks(self, tables: DeferredTables, blocks_end: int) -> Sequence[int]:
        """Return every table's address: a slot of its group's block, or a place in the overflow region (from
        `blocks_end` on) if its group has no block or it is too wide for a slot. 0 for a table that stays inline."""
        addresses = _zero_addresses(self.options.memory_width, len(tables.sizes))
        overflow: List[int] = []  # the tables whose group has no block
        too_wide: List[int] = []  # the tables wider than any slot
        alias, max_slot_ops = self.layout.alias, self.options.max_slot_ops
        for index, group in enumerate(tables.groups):
            address = self._slot_in_block(alias.get(group, group), tables.width(index), tables.sites[index])
            if address is not None:
                addresses[index] = address
            elif tables.width(index) > max_slot_ops:
                too_wide.append(index)
            else:
                overflow.append(index)
        overflow_end = self._place_in_the_overflow_region(tables, overflow, blocks_end, addresses)
        self._place_in_the_room_left(tables, too_wide, overflow_end, addresses)
        return addresses

    def _place_in_the_overflow_region(
        self, tables: DeferredTables, overflow: Sequence[int], start: int, addresses: MutableSequence[int]
    ) -> int:
        """Give the tables `overflow` their addresses, from `start` on: the widest slot first, each aligned to its
        slot. Return where the last one's slot ends. (lay_out_blocks left room for them all.)"""
        cursor = start
        for index, slot_bits in self._widest_first(tables, overflow):
            addresses[index] = cursor = _align_up(cursor, slot_bits)
            cursor += slot_bits
        return cursor

    def _widest_first(self, tables: DeferredTables, indices: Sequence[int]) -> List[Tuple[int, int]]:
        """Return each of the tables `indices` with the bits of its slot, the widest slot first."""
        slots = [(index, self._slot_bits(tables.width(index))) for index in indices]
        return sorted(slots, key=lambda slot: -slot[1])

    def _place_in_the_room_left(
        self, tables: DeferredTables, too_wide: Sequence[int], start: int, addresses: MutableSequence[int]
    ) -> None:
        """Give the tables `too_wide` addresses in the room the pool has left from `start` on: cheap ones, as a raw
        program's tables get (_cheap_places), if they fit; else the widest first, one after the other, as long as
        room is left. A table that gets none stays inline (TableMover keeps its copy there), and is counted so."""
        placed = self._cheapest_fit(self._by_slot(tables, too_wide), start)
        if placed is None:
            self._place_while_room_is_left(tables, too_wide, start, addresses)
            return
        for index, address in placed:
            addresses[index] = address

    def _place_while_room_is_left(
        self, tables: DeferredTables, too_wide: Sequence[int], start: int, addresses: MutableSequence[int]
    ) -> None:
        """Give the tables `too_wide` places from `start` on, the widest first, each aligned to its slot, while room
        is left. Count the others as kept inline."""
        cursor, limit = start, self.options.pool_limit()
        for index, slot_bits in self._widest_first(tables, too_wide):
            address = _align_up(cursor, slot_bits)
            if address + slot_bits > limit:
                self.report.count_kept_inline(PoolReason.TOO_WIDE)
                continue
            addresses[index] = address
            cursor = address + slot_bits

    def _slot_in_block(self, group: str, width: int, site: str) -> Optional[int]:
        """Return the address of a slot in the group's block, for a table `width` ops wide. None if the group has no
        block, or if the table is too wide for a slot (the group is then broken)."""
        block = self.layout.blocks[group]
        # a hot group counts every table of a site, placed or not
        hot_site = None if block.hot is None else block.hot.next_occurrence(site)
        if block.base is None:
            return None
        if width > self.options.max_slot_ops:
            block.broken = True
            return None
        return block.take_slot(self.slot_ops(width), self.op_bits, hot_site)

    # ---- placing a raw program's tables ----

    def _place_cheapest(self, tables: DeferredTables) -> Sequence[int]:
        """Place the tables of a program with no word to pin (pins_no_word) at cheap addresses. Each width's tables
        take the offsets with the fewest set bits in a region with 2**_CHEAP_SPREAD_BITS times the slots they need,
        or just the slots they need if the pool cannot hold that."""
        placed = self._cheapest_fit(self._by_slot(tables, range(len(tables.sizes))), self.layout.base)
        if placed is None:
            raise self._no_room_exception()
        addresses = _zero_addresses(self.options.memory_width, len(tables.sizes))
        for index, address in placed:
            addresses[index] = address
        return addresses

    def _by_slot(self, tables: DeferredTables, indices: Iterable[int]) -> Dict[int, List[int]]:
        """Return {slot bits: the tables of `indices` that take such a slot}."""
        by_slot: Dict[int, List[int]] = {}
        for index in indices:
            by_slot.setdefault(self._slot_bits(tables.width(index)), []).append(index)
        return by_slot

    def _cheapest_fit(self, by_slot: Dict[int, List[int]], start: int) -> Optional[List[Tuple[int, int]]]:
        """Return the cheap places (_cheap_places) of the tables from `start` on that fit below the pool's limit:
        spread over 2**_CHEAP_SPREAD_BITS times the slots they need, or over just those slots if that does not fit.
        None if neither fits."""
        for spread_bits in (_CHEAP_SPREAD_BITS, 0):
            placed, end = self._cheap_places(by_slot, spread_bits, start)
            if end <= self.options.pool_limit():
                return placed
        return None

    @staticmethod
    def _cheap_places(by_slot: Dict[int, List[int]], spread_bits: int, start: int) -> Tuple[List[Tuple[int, int]], int]:
        """Lay out a region per slot width from `start` on (the widest first), each with 2**spread_bits times the
        slots its tables need, and give them its offsets with the fewest set bits. Return ([(table, its address)],
        where the last region ends)."""
        cursor = start
        placed: List[Tuple[int, int]] = []
        for slot_bits in sorted(by_slot, reverse=True):
            tables = by_slot[slot_bits]
            index_bits = (len(tables) - 1).bit_length() + spread_bits
            base = _align_up(cursor, slot_bits << index_bits)
            placed += [(table, base + offset * slot_bits) for table, offset in zip(tables, _cheapest(index_bits))]
            cursor = base + (slot_bits << index_bits)
        return placed, cursor

    def _no_room_exception(self) -> FlipJumpPreprocessorException:
        if self.options.pool_end is not None and self.options.pool_end < 1 << self.options.memory_width:
            advice = 'Raise pool_end'
        elif self.options.after_program:
            advice = 'The program leaves them no room below the top of memory: move fewer tables (max_slot_ops)'
        else:
            advice = 'Lower pool_base'
        return FlipJumpPreprocessorException(
            f'table-placement: the pool [{hex(self.layout.base)}, {hex(self.options.pool_limit())}) has no room for '
            f'its tables. {advice}, or assemble without the pool.'
        )

    @staticmethod
    def slot_ops(table_ops: int) -> int:
        """Return the width, in ops, of the slot that a table `table_ops` wide takes: the next power of two. (A
        block has no slot for a table wider than max_slot_ops.)"""
        return _pow2_ceil(table_ops)

    def _slot_bits(self, width: int) -> int:
        return self.slot_ops(width) * self.op_bits

    # ---- what the assembler asks ----

    def pool_start(self) -> int:
        """Return the pool's first address. Before an AFTER_PROGRAM pool places a table it has none, so return the top
        of memory."""
        return (
            1 << self.options.memory_width if self.options.after_program and not self.layout.end else self.layout.base
        )

    def wflips_at(self) -> Optional[int]:
        """Return where the wflip areas go: after the pool, if it sits right after the program and holds tables.
        Otherwise None (their usual place)."""
        return self.layout.end if self.options.after_program and self.layout.end else None

    def pinned_words(self) -> Dict[Expr, int]:
        """Return the jump words to pin, `{word: block base}`: the words of the groups that have a table in their
        block. Skip groups whose tables didn't all fit in their block, unless `pin_incomplete_groups` is set or the
        group is hot (an inline table at `A` is then armed with `A ^ base`: slower, still right)."""
        pinned: Dict[Expr, int] = {}
        for group, block in self.layout.blocks.items():
            if block.base is not None and block.taken and self._may_pin(block):
                pinned[self.census[group].word] = block.base
        return pinned

    def _may_pin(self, block: Block) -> bool:
        """May the word of `block`'s group be pinned? Not if a table of it got no slot, unless the options say so."""
        return self.options.pin_incomplete_groups or block.hot is not None or not block.broken

    def unpinned_groups(self) -> Dict[PoolReason, int]:
        """Count the groups whose word pinned_words leaves out, by why: the group got no block (its tables went to the
        overflow region), or a table of it stayed in place for being too wide."""
        unpinned: Dict[PoolReason, int] = {}
        for block in self.layout.blocks.values():
            why = None
            if block.base is None:
                why = PoolReason.NO_BLOCK
            elif block.taken and not self._may_pin(block):
                why = PoolReason.GROUP_HAS_A_TOO_WIDE_TABLE
            if why is not None:
                unpinned[why] = unpinned.get(why, 0) + 1
        return unpinned

    def unpinned_cells(self, labels: LabelsDict) -> Tuple[List[Tuple[int, int]], List[str]]:
        """Return pin_all_but's cells as address ranges [(start, end)] - sorted, and joined where they overlap (the
        assembler must not pin a word in one) - and the labels pin_all_but names that the program does not define. A
        cell named by its label alone runs to the next label the source declares in the program's own code (not in a
        moved table); the last label's cell runs to the pool."""
        cells: List[Tuple[int, int]] = []
        missing: List[str] = []
        if not self.options.pin_all_but:
            return cells, missing
        pool_start = self.pool_start()
        addresses = sorted({a for label, a in labels.items() if a < pool_start and _written_in_source(label)})
        for cell in self.options.pin_all_but:
            label, ops = (cell, None) if isinstance(cell, str) else cell
            if label not in labels:
                missing.append(label)
                continue
            start = labels[label]
            if ops is None:
                after = bisect.bisect_right(addresses, start)
                end = addresses[after] if after < len(addresses) else max(pool_start, start + self.op_bits)
            else:
                end = start + ops * self.op_bits
            cells.append((start, end))
        return _joined_ranges(cells), missing
