"""
The pins of a table pool: which jump words rest at their block's base (see "pin" in table_pool.py).

The pool proposes the words (TablePool.pinned_words). `pins_that_hold` resolves them to addresses and keeps only the
pins that can hold: a pinned word holds `value ^ base`, so every use of the word must be one that a pin leaves right
(see unpin).
"""

import bisect
from functools import partial
from operator import itemgetter
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

from flipjump.utils.exceptions import FlipJumpAssemblerException, FlipJumpExprException
from flipjump.utils.progress import safe_print
from flipjump.assembler.inner_classes.expr import Expr
from flipjump.assembler.inner_classes.offset_guard import OffsetGuard
from flipjump.assembler.inner_classes.op_stream import OpHandlers, OpStream, VALUE_ADDRESS, VALUE_COMPUTED, VALUE_NUMBER
from flipjump.assembler.inner_classes.ops import NewSegment, ReserveBits
from flipjump.assembler.inner_classes.table_pool import TablePool, PoolReason, reserved_below


def pins_that_hold(ops: OpStream, labels: Dict[str, int], pool: TablePool, warning_as_errors: bool) -> Dict[int, int]:
    """Return the words to pin, {jump-word address: block base}: the pool's candidates resolved by `labels`, minus
    the words of pin_all_but's cells, words two groups pin with different bases, and pins that can't hold (see
    unpin)."""
    unpinned_cells, missing = pool.unpinned_cells(labels)
    if missing:
        pin_all_but_warning(missing, warning_as_errors)
    report = pool.report
    pinned, conflicts = resolve_pinned(pool.pinned_words(), labels, pool.options.memory_width, unpinned_cells)
    report.unpins.update(pool.unpinned_groups())
    if conflicts:
        report.count_unpinned(PoolReason.TWO_BASES, conflicts)
    if pinned:
        try:
            unpin(ops, labels, pinned, pool)
        except FlipJumpExprException:
            # an operand has no value. Labels-resolve runs next, and says which op it is and where.
            pinned = {}
    report.pinned = pinned
    return pinned


def pin_all_but_warning(missing: List[str], warning_as_errors: bool) -> None:
    """Warn (or fail, with warnings as errors) when pin_all_but names labels the program doesn't define. A typo there
    would leave a raw cell pinned."""
    shown = ', '.join(missing[:5]) + (f' and {len(missing) - 5} more' if len(missing) > 5 else '')
    message = f'pin_all_but names labels the program does not define: {shown}'
    if warning_as_errors:
        raise FlipJumpAssemblerException(message)
    safe_print(f'Warning: {message}')


def resolve_pinned(
    pinned_exprs: Dict[Expr, int],
    labels: Dict[str, int],
    memory_width: int,
    unpinned_cells: Sequence[Tuple[int, int]] = (),
) -> Tuple[Dict[int, int], int]:
    """Resolve the pinned words' expressions to addresses. Skip a word that two groups pin with different bases
    (like `(x + 32)` and `(x + w)`), and a word in one of `unpinned_cells` (the program reads them raw; they are
    (start, end) address ranges, as TablePool.unpinned_cells returns them).
    Returns: ({jump-word address: block base}, how many addresses were skipped for having two bases)."""
    runtime_end = reserved_below(memory_width)
    pinned: Dict[int, int] = {}
    conflicts = set()
    for expr, base in pinned_exprs.items():
        try:
            address = expr.exact_eval(labels)
        except FlipJumpExprException:
            continue  # an unresolvable word simply is not pinned
        if address < runtime_end:
            continue  # the runtime's word (stl.IO), not the program's
        if _in_a_cell(address, unpinned_cells):
            continue  # the program reads this word raw
        if address in pinned and pinned[address] != base:
            conflicts.add(address)
        pinned[address] = base
    for address in conflicts:
        del pinned[address]
    return pinned, len(conflicts)


def _in_a_cell(address: int, cells: Sequence[Tuple[int, int]]) -> bool:
    """Is `address` inside one of `cells`: sorted (start, end) ranges that do not overlap?"""
    index = bisect.bisect_right(cells, address, key=itemgetter(0)) - 1
    return index >= 0 and address < cells[index][1]


def unpin(stream: OpStream, labels: Dict[str, int], pinned: Dict[int, int], pool: TablePool) -> None:
    """Unpin each word of `pinned` whose pin can't hold, counting why in the pool's report. Unpinning is always safe,
    only slower. `stream` is the op stream of the pool's expansion: its guard knows where the tables are.
    A pinned word holds its value xor its base, and is right again only while it is armed: a table's address is
    flipped into it xor the base, so the bases cancel. So a pin holds when:
    - the word has its own op (the pin changes what it rests at);
    - every address flipped into it is a table's (a label plus a constant; the label's a moved table's, or an inline
      one's that a `pad` aligned), and so is an arm or a disarm;
    - every other flip of it - a number, a value computed from labels (`T1 ^ T2`), an `a;b` flip - stays inside its
      window: such a flip changes a value or moves within the armed table;
    - no wflip flips across it and the next word;
    - the only ops that jump through it are its arms (`wflip word, table, word's op`): any other jump may find it
      unarmed, holding its base too. Such a jump is a `;x` op, or one through a jump word that a wflip flipped the
      address of the word's op into (or a value computed from it). With pin_all_but, those may jump through it as
      well: pin_all_but names the cells that are jumped through at rest, so such a jump comes after an arm (as
      `stl.fret` after `stl.fcall`).

    By design, these are not checked (the README lists them too). A program that depends on one of them may run
    differently with the pool:
    - which wflips arm a word and which disarm it: `wflip word, table, word's op` is taken as an arm, as the stl's
      dispatches are. A program that arms a word without jumping, and then jumps with the wflip that disarms it,
      must name the word's cell in pin_all_but.
    - with pin_all_but, a number that arms a word which an `a;b` op then jumps through (`wflip x+w, 0x200` and
      `;x`): a number flipped into a word inside its window is taken as a change of its value, and is flipped as
      it is. Name such a word's cell in pin_all_but.
    - a flip of an armed word at or above its table's `pad` alignment: it leaves the table only where the table's
      address has that bit set, which the pool changes (it aligns a moved table to its whole size)."""
    guard = stream.guard
    assert guard is not None  # the pool's preprocessor gave the stream its guard
    uses = WordUses(pinned, pool.options.memory_width, jumps_follow_an_arm=pool.options.pin_all_but is not None)
    uses.scan(stream, labels, guard)
    for word, base in list(pinned.items()):
        why = uses.why_unpin(word, base)
        if why is not None:
            del pinned[word]
            pool.report.count_unpinned(why)


class WordUses:
    """What a program does with the words a pool wants to pin, gathered in one pass over its op stream."""

    def __init__(self, words: Iterable[int], memory_width: int, jumps_follow_an_arm: bool = False):
        """`jumps_follow_an_arm`: an `a;b` op that jumps through a word finds it armed (see unpin)"""
        self.memory_width = memory_width
        self.jumps_follow_an_arm = jumps_follow_an_arm
        # word -> log2 of the alignment (in bits) of each table it is armed with. Its keys are the words.
        self.arms: Dict[int, List[int]] = {word: [] for word in words}
        self.own_op: Set[int] = set()  # words that are the jump word of an op of their own
        self.flipped_bits: Dict[int, int] = {}  # word -> the bits that `a;b` ops flip in it
        self.numbers: Dict[int, int] = {}  # word -> the bits that wflips of plain numbers flip in it
        self.computed: Dict[int, int] = {}  # word -> the bits that wflips of computed values (`T1 ^ T2`) flip in it
        self.jumped: Set[int] = set()  # words that an `a;b` op jumps through
        self.misarmed: Set[int] = set()  # words that a wflip returns through without arming them with an address
        self.split: Set[int] = set()  # words that a wflip across two words flips
        self.not_tables: Set[int] = set()  # words that an address which is no table's is flipped into
        self.address = 0  # the address of the op that scan is at

    def scan(self, stream: OpStream, labels: Dict[str, int], guard: OffsetGuard) -> None:
        """Walk the op stream, noting every use of the words."""
        self.address = 0
        word_flip = partial(self._word_flip, stream, labels, guard)
        stream.walk(OpHandlers(self._flip_jump, word_flip, self._padding, self._segment), labels)

    def _flip_jump(self, flip: int, jump: int) -> None:
        """Note the `flip;jump` op at self.address. Most ops are these, so it is written for speed: few field reads,
        no calls."""
        w, arms = self.memory_width, self.arms
        jump_word = self.address + w
        if jump_word in arms:
            self.own_op.add(jump_word)
        if jump + w in arms:
            self.jumped.add(jump + w)
        word = flip - flip % w
        if word in arms:
            self.flipped_bits[word] = self.flipped_bits.get(word, 0) | 1 << (flip - word)
        self.address = jump_word + w

    def _word_flip(
        self,
        stream: OpStream,
        labels: Dict[str, int],
        guard: OffsetGuard,
        word: int,
        value: int,
        value_ref: Optional[int],
        return_address: int,
    ) -> None:
        """Note the `wflip word, value, return_address` op at self.address (value_ref: see OpHandlers.word_flip)."""
        value_kind = VALUE_NUMBER
        if value_ref is not None:
            value_kind = self._deferred_value_kind(stream, labels, guard, word, value_ref)
        self._wflip(word, value, value_kind, return_address)
        self.address += 2 * self.memory_width

    def _deferred_value_kind(
        self, stream: OpStream, labels: Dict[str, int], guard: OffsetGuard, word: int, value_ref: int
    ) -> int:
        """Return the kind of a wflip's deferred value (a VALUE_*), noting what it tells: the table an address arms
        `word` with, or the ops a computed value may jump to."""
        value_kind = stream.value_kind(value_ref)
        if value_kind == VALUE_ADDRESS and word in self.arms:
            table_bits = guard.alignment(stream.label_address(value_ref, labels))
            if table_bits:
                self.arms[word].append(table_bits)
            else:
                self.not_tables.add(word)
        elif value_kind == VALUE_COMPUTED:
            self._note_computed_jump_targets(stream.computed_value(value_ref), labels)
        return value_kind

    def _padding(self, ops_count: int) -> None:
        """Pass a padding of `ops_count` ops: they flip and jump through no word."""
        self.address += ops_count * 2 * self.memory_width

    def _segment(self, op: Union[NewSegment, ReserveBits]) -> None:
        """Go to where the ops after a NewSegment or a ReserveBits are."""
        self.address = op.start_address if isinstance(op, NewSegment) else op.first_address_after_reserved

    def _wflip(self, word: int, value: int, value_kind: int, return_address: int) -> None:
        """Note `wflip word, value, return_address`."""
        w, arms = self.memory_width, self.arms
        if return_address + w in arms and (value_kind != VALUE_ADDRESS or word != return_address + w):
            self.misarmed.add(return_address + w)
        if value + w in arms:
            self.jumped.add(value + w)  # `value` may be jumped to once it is flipped into a jump word
        if word % w:
            first = word - word % w
            self.split.update(touched for touched in (first, first + w) if touched in arms)
        elif word in arms and value_kind != VALUE_ADDRESS:
            into = self.numbers if value_kind == VALUE_NUMBER else self.computed
            into[word] = into.get(word, 0) | value

    def _note_computed_jump_targets(self, value: Expr, labels: Dict[str, int]) -> None:
        """Note a wflip of a value computed from labels (`a ^ b` retargets a jump from a to b): any of its labels'
        ops may be jumped to."""
        w, arms = self.memory_width, self.arms
        for label in value.all_unknown_labels():
            address = labels.get(label)
            if address is not None and address + w in arms:
                self.jumped.add(address + w)

    def why_unpin(self, word: int, base: int) -> Optional[PoolReason]:
        """Return why `word`, pinned at `base`, can't stay pinned, or None if its pin holds (see unpin)."""
        if word in self.split:
            return PoolReason.WFLIP_ACROSS_TWO_WORDS
        if word not in self.own_op:
            return PoolReason.NO_OWN_OP
        if word in self.not_tables:
            return PoolReason.ARMED_WITH_NO_TABLE
        # The word's window: its low bits, below its base's alignment and below its widest armed table.
        top = (base & -base).bit_length() - 1 if base else self.memory_width
        if self.arms[word]:
            top = min(top, max(self.arms[word]))
        above = ~((1 << top) - 1)
        if self.flipped_bits.get(word, 0) & above:
            return PoolReason.FLIP_ABOVE_ITS_WINDOW
        if self.numbers.get(word, 0) & above:
            return PoolReason.ARMED_WITH_A_NUMBER
        if self.computed.get(word, 0) & above:
            return PoolReason.ARMED_WITH_A_COMPUTED_VALUE
        if word in self.misarmed or (word in self.jumped and not self.jumps_follow_an_arm):
            return PoolReason.JUMPED_THROUGH_UNARMED
        return None
