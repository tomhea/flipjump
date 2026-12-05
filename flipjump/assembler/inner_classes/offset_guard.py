"""
The offset guard: keeps every operand pointing at the same place once a table pool moves tables (see OffsetGuard).

Words used here (the pool's own words are in table_pool.py):
- plain: of the same program assembled without the pool. Every op has a pooled address and a plain address.
- anchor: an address where the inline code is cut: the place a moved table left, a `pad` that now pads another number
  of ops, or the start of a segment.
- piece: the inline code between two anchors. A moved table is a piece too.
- shift: how far a piece is from its plain place: plain address minus pooled address, the same for the whole piece.
- stranded: a stranded label was declared at an anchor before its table moved out. It belongs to the piece before it.
- emitted: an address is emitted once the expansion wrote the code that lies there.
"""

from __future__ import annotations

import bisect
from itertools import islice
from operator import itemgetter
from typing import Callable, Dict, Iterable, List, NamedTuple, NoReturn, Optional, Set, Tuple, Union

from flipjump.utils.exceptions import FlipJumpAssemblerException, FlipJumpExprException, FlipJumpPreprocessorException
from flipjump.utils.functions import readable_int
from flipjump.assembler.inner_classes.expr import Expr
from flipjump.assembler.inner_classes.op_stream import linear_parts
from flipjump.assembler.inner_classes.table_pool import PoolReason

LabelsDict = Dict[str, int]


class MovedTable(NamedTuple):
    """A moved table, once it is placed."""

    start: int
    end: int
    label: str  # its start label
    plain_start: int  # its address without the pool

    @property
    def shift(self) -> int:
        return self.plain_start - self.start


CUT_TABLE, CUT_PAD, CUT_SEGMENT = 'table', 'pad', 'segment'  # the kinds of a Cut


class Cut(NamedTuple):
    """What happens at an anchor."""

    kind: str  # a table moved out (CUT_TABLE), a `pad` pads other ops (CUT_PAD), or a segment starts (CUT_SEGMENT)
    subject: Union[str, int]  # a moved table's start label, a pad's alignment in ops; '' for a segment
    anchor: int
    shift: int  # the shift of the piece that starts there
    pad_end: int  # where its padding ops end, if it is a `pad`; else the anchor itself

    def describe(self) -> str:
        """Return how a refusal names it. (Built only for a refusal: a big program has ~10^5 cuts.)"""
        if self.kind == CUT_TABLE:
            return f'the place of the table {self.subject}, which moved out of {hex(self.anchor)}'
        if self.kind == CUT_PAD:
            pad = f'`pad {readable_int(int(self.subject), separators=False)}`'
            return f'the {pad} at {hex(self.anchor)}, which pads to another op once a table before it moved out'
        return f'the start of the segment at {hex(self.anchor)}, which stays where it is'


class Stranded(NamedTuple):
    """Where a stranded label belongs."""

    anchor: int
    cuts_before: int  # how many cuts that anchor already had when the label's table moved


class Pending(NamedTuple):
    """An operand that lands on code not emitted yet."""

    target: int  # the address it lands on
    shift: int  # the shift that place must end up with
    operand: str
    where: str  # where its op is


_start = itemgetter(0)


def reached_the_pool_exception(address: int, pool_start: int) -> FlipJumpPreprocessorException:
    return FlipJumpPreprocessorException(
        f'table-placement: the program reached {hex(address)}, which is inside the table pool at {hex(pool_start)}. '
        f'Raise pool_base, or relocate fewer tables.'
    )


def _nowhere() -> str:
    return ''


class OffsetGuard:
    """A guard that keeps every operand pointing at the same place once the tables move.

    A moved table leaves the inline code at its anchor, and the code after it moves up. The guard knows the shift of
    every piece, so it knows where the op at any pooled address is in the plain program.

    An operand is right when it lands on the op it lands on in the plain program. Each +/- sum in an operand
    (linear_parts) is checked on its own (`L + 15*dw` in `(L + 15*dw) | 0`):
    - `label + constant` (validate_offset): the place it lands on must have the label's shift;
    - a distance (`b - a`: labels whose coefficients sum to 0) must be the same as in the plain program;
    - a label plus distances (the coefficients sum to 1) is an address: the place it lands on must be as far from its
      plain place as the sum is from its plain value.
    An operand that names one label and moves as far as it does (`(L | 0) + 15*dw`) is also checked whole.
    A number the expansion evaluates from labels - a rep count, a pad, a reserve, a segment's address - shapes the
    program, so it must be the same number as in the plain program (validate_number).
    `$` counts as a label at the next op, and an op that falls through (`a;`) reaches the next op.

    By design, these are not checked (the README lists them too). A program that depends on one of them may run
    differently with the pool:
    - an address used as a number: what an operand computes from an address beyond its sums (`2 * L`, `(L >> 6) & 15`,
      `a ^ b`). The stl stores pointers and retargets jumps this way, and those stay right: every use of the address
      is of the pooled one.
    - a number used as an address (`;0x280` names no label);
    - what the padding ops of a `pad` hold;
    - an index past a table's last op: without the pool it lands on the code after the table, with it in an empty
      place of the table's slot.

    The preprocessor checks the operands whose labels it knows; labels-resolve checks the rest. An operand that lands
    on code not emitted yet is pending. Until that code is emitted, a table about to move out of a place below it
    stays inline (why_stay_inline), and a `pad` there that pads another number of ops refuses the program. Any other
    violation refuses the program too (`refuse`), and `where()` says where the op is.
    """

    def __init__(
        self,
        inline_end: int,
        labels: LabelsDict,
        *,
        where: Callable[[], str] = _nowhere,
        emitting: Optional[Callable[[], int]] = None,
    ):
        """
        @param where: returns where the op being checked is, for a refusal's message
        @param emitting: returns the next inline address the preprocessor emits at. None once every table has moved.
        """
        self.inline_end = inline_end  # the pool's start: the inline code lies below it, the moved tables above
        self.labels = labels  # the preprocessor's labels (a moved table's labels join them once it is placed)
        self.anchors: List[int] = []  # ascending
        self.cuts: List[Cut] = []  # what happens at each anchor
        self.stranded: Dict[str, Stranded] = {}  # by label
        self.watched: Set[str] = set()  # labels checked even with no offset: the stranded ones, and the `$` labels
        self.falls_to = -1  # the address the last op that falls through (`a;`) falls to
        self._pending: List[Pending] = []
        self._closed: List[Tuple[int, int]] = []  # the inline segments emitted in full: (start, end), by start
        self._segment_start = 0  # where the inline segment being emitted starts
        self._segment_limit = inline_end  # the start of the next emitted segment above it (the pool, if none)
        self._segment_labels = len(labels)  # how many labels were declared before the segment being emitted
        # (start label, plain start) of the moved and copied tables (table_copied), as they moved or were copied
        self.moved_tables: List[Tuple[str, int]] = []
        self.tables: List[MovedTable] = []  # the placed tables, by start
        # the inline (start, end, start label) of the copied tables, by start (not of those the pool had no room for)
        self.copies: List[Tuple[int, int, str]] = []
        self.where = where
        self.emitting = emitting
        # inline address -> log2 of the alignment (in bits) a `pad` gave it
        self.pads: Dict[int, int] = {}
        self.reach = 0  # the highest address an operand checked so far lands at

    # ---- what the expansion tells it ----

    def resolving(self, where: Callable[[], str]) -> None:
        """Start the labels-resolve phase. Every table has moved by now, so nothing is pending any more."""
        self.where = where
        self.emitting = None

    def resolved(self) -> None:
        """End the labels-resolve phase: forget where its ops are (the function that says so refers to the binary
        being built, and back to this guard)."""
        self.where = _nowhere

    def watch(self, label: str) -> None:
        """Check `label` even where it is used with no offset (a `$` label)."""
        self.watched.add(label)

    def fell_through(self, address: int) -> None:
        """Record that the op just emitted falls through (`a;`) to `address`."""
        self.falls_to = address

    def pad_aligned(self, address: int, bits: int) -> None:
        """Record that a `pad` aligned the inline `address` to 2^bits bits."""
        if address:
            self.pads[address] = max(self.pads.get(address, 0), bits)

    def why_stay_inline(self, anchor: int) -> Optional[PoolReason]:
        """Return why the table about to move out of `anchor` must stay inline, or None if it may move."""
        if self.falls_to == anchor:
            return PoolReason.FALLEN_INTO
        if any(pending.target >= anchor and not self._emitted(pending.target) for pending in self._pending):
            return PoolReason.REACHED_OVER
        if anchor == self._segment_start and self._an_earlier_segment_ends_at_a_label(anchor):
            return PoolReason.EARLIER_SEGMENTS_LABEL
        return None

    def _an_earlier_segment_ends_at_a_label(self, address: int) -> bool:
        """Does an earlier segment end at `address`, with a label there? That label belongs to the earlier segment,
        and an operand may already name it as a number. (Slow: only for a table at the start of a segment.)"""
        return any(end == address for _, end in self._closed) and address in self.labels.values()

    def table_moved(self, anchor: int, table: str, shift: int, plain_start: int) -> None:
        """Record that a table moved out of `anchor`. `table` is its start label, `plain_start` its plain address;
        the code after it is now `shift` bits below its plain place."""
        self._cut(anchor, Cut(CUT_TABLE, table, anchor, shift, anchor))
        self.moved_tables.append((table, plain_start))

    def table_copied(self, table: str, plain_start: int, start: int, end: int) -> None:
        """Record that a table stays at its place, `plain_start` (its address without the pool too), and that the
        pool may place a copy of it: its labels then name the copy. `table` is its start label. Its inline ops are at
        [start, end): no operand of another label may land there (_shift_at), also not a label declared at `start`."""
        self.moved_tables.append((table, plain_start))
        bisect.insort(self.copies, (start, end, table))
        cuts_at_start = bisect.bisect_right(self.anchors, start) - bisect.bisect_left(self.anchors, start)
        self._strand_labels_at(start, cuts_at_start)

    def tables_placed(self, extents: Iterable[Optional[Tuple[int, int]]], inline_end: int) -> None:
        """Record where the moved and copied tables went: `extents` are their (start, end), in the order they moved
        or were copied; None for a copy the pool had no room for. `inline_end` is where the pool starts, now that it
        is placed. The expansion is done: every segment is known, so the operands still pending are checked now."""
        self.inline_end = inline_end
        tables = list(zip(extents, self.moved_tables))
        self.tables = sorted(MovedTable(*extent, label, plain) for extent, (label, plain) in tables if extent)
        unplaced = {label for extent, (label, _) in tables if extent is None}
        self.copies = [copy for copy in self.copies if copy[2] not in unplaced]  # (such a table is its inline ops)
        self._close_the_expansion()

    def _close_the_expansion(self) -> None:
        """Close the last inline segment, and check the operands still pending, now that every segment is known."""
        if self.emitting is None:
            return
        self._strand_end_labels(self.emitting())
        bisect.insort(self._closed, (self._segment_start, self.emitting()))
        self.emitting = None
        for pending in self._pending:
            if self._shift_at(pending.target) != pending.shift:
                self.refuse(pending.operand, self._why_pending_misses(pending), pending.where)
        self._pending = []

    def _why_pending_misses(self, pending: Pending) -> str:
        target, shift = pending.target, pending.shift
        if self._shift_at(target) is None:
            return self._lands_past_its_segment(target, shift)
        return f'lands at {hex(target)}, where other code lies than without the pool'

    def pad_realigned(self, address: int, ops_alignment: int, shift: int, pad_end: int) -> None:
        """Record that the `pad` at `address` pads another number of ops than without the pool: its padding ends at
        `pad_end`, and the code after it is `shift` bits below its plain place. A pending operand above it is
        refused."""
        cut = Cut(CUT_PAD, ops_alignment, address, shift, pad_end)
        if self.falls_to == address:
            self.refuse('$', f'falls through to {cut.describe()}')
        for pending in self._pending:
            if pending.target >= address and not self._emitted(pending.target):
                self.refuse(pending.operand, f'reaches across {cut.describe()}', pending.where)
        self._cut(address, cut)

    def segment_started(self, address: int, previous_end: int) -> None:
        """Record that the inline segment that was being emitted ended at `previous_end`, and the next starts at
        `address`: the same place as without the pool. A pending operand that needs moved code there is refused."""
        self._strand_end_labels(previous_end)
        self._segment_labels = len(self.labels)
        bisect.insort(self._closed, (self._segment_start, previous_end))
        above = bisect.bisect_right(self._closed, address, key=_start)
        self._segment_start = address
        self._segment_limit = self._closed[above][0] if above < len(self._closed) else self.inline_end
        cut = Cut(CUT_SEGMENT, '', address, 0, address)
        for pending in self._pending:
            if pending.shift and pending.target >= address and not self._emitted(pending.target):
                self.refuse(pending.operand, f'reaches across {cut.describe()}', pending.where)
        self._cut(address, cut)

    def _cut(self, anchor: int, cut: Cut) -> None:
        """Cut the inline code at `anchor`: the labels declared right at it stay with the piece before it, and the
        operands whose code is emitted by now are pending no more."""
        index = bisect.bisect_right(self.anchors, anchor)
        self._strand_labels_at(anchor, index - bisect.bisect_left(self.anchors, anchor))
        self.anchors.insert(index, anchor)
        self.cuts.insert(index, cut)
        self._pending = [pending for pending in self._pending if not self._emitted(pending.target)]

    def _strand_end_labels(self, end: int) -> None:
        """Strand the labels that the segment ending at `end` declared there, if an emitted segment starts at `end`:
        they belong to the segment that ends, not to the code (or the moved table's place) that starts there."""
        if end != self._segment_limit:
            return
        for name in islice(reversed(self.labels), len(self.labels) - self._segment_labels):
            if self.labels[name] != end:
                break
            self.stranded[name] = Stranded(end, 0)
            self.watched.add(name)

    def _strand_labels_at(self, anchor: int, cuts_before: int) -> None:
        """Strand the labels at `anchor` that are not stranded yet: they were declared before the cut being made
        there (which is the anchor's cut number `cuts_before`)."""
        labels = self.labels
        for name in reversed(labels):  # from the newest: the labels at the anchor are the last ones declared
            address = labels[name]
            if address == anchor:
                if name in self.stranded:
                    break  # this label and the older ones were stranded by an earlier cut at the same address
                self.stranded[name] = Stranded(anchor, cuts_before)
                self.watched.add(name)
            elif address < self.inline_end:
                break

    # ---- where things are ----

    def _emitted(self, address: int) -> bool:
        """Did the expansion already write the inline code at `address`?"""
        if self.emitting is None or self._segment_start <= address < self.emitting():
            return True
        index = bisect.bisect_right(self._closed, address, key=_start) - 1
        return index >= 0 and address < self._closed[index][1]

    def table_at(self, address: int) -> Optional[MovedTable]:
        """the placed table that holds `address`, or None"""
        index = bisect.bisect_right(self.tables, address, key=_start) - 1
        return self.tables[index] if index >= 0 and address < self.tables[index].end else None

    def copy_at(self, address: int) -> Optional[str]:
        """the start label of the copied table whose inline ops hold `address`, or None"""
        index = bisect.bisect_right(self.copies, address, key=_start) - 1
        return self.copies[index][2] if index >= 0 and address < self.copies[index][1] else None

    def alignment(self, address: int) -> int:
        """Return log2 of the alignment (in bits) of the table at `address`: a moved table's size, an inline table's
        `pad`."""
        table = self.table_at(address)
        return (table.end - table.start - 1).bit_length() if table else self.pads.get(address, 0)

    def _piece(self, label: str, address: int) -> int:
        """Return the number of the inline piece that `label`, at `address`, belongs to."""
        stranded = self.stranded.get(label)
        if stranded is not None:
            return bisect.bisect_left(self.anchors, stranded.anchor) + stranded.cuts_before
        return bisect.bisect_right(self.anchors, address)

    def _shift_at(self, address: int) -> Optional[int]:
        """Return the shift of the op at `address`. None if no op of the plain program is there: a place in the pool
        outside its tables, the padding of a `pad` that pads another number of ops, a place past the end of a
        segment whose plain place is in the next segment (once every segment is known), or the inline ops of a copied
        table (the table is its copy in the pool)."""
        if address >= self.inline_end:
            table = self.table_at(address)
            return None if table is None else table.shift
        if self.copies and self.copy_at(address) is not None:
            return None
        piece = bisect.bisect_right(self.anchors, address)
        if piece == 0:
            return 0
        cut = self.cuts[piece - 1]
        if address < cut.pad_end or self._past_its_segment(address, cut.shift):
            return None
        return cut.shift

    def _past_its_segment(self, address: int, shift: int) -> bool:
        """Is `address` past the end of the segment below it, where its plain place, `address + shift`, reaches the
        next segment? Known only once the expansion is done."""
        if self.emitting is not None:
            return False
        index = bisect.bisect_right(self._closed, address, key=_start) - 1
        if index < 0 or address < self._closed[index][1]:
            return False
        next_start = self._closed[index + 1][0] if index + 1 < len(self._closed) else self.inline_end
        return address + shift >= next_start

    def _lands_past_its_segment(self, target: int, shift: int) -> str:
        return (
            f'lands at {hex(target)}, past the end of its segment, where the program without the pool lands at '
            f'{hex(target + shift)}'
        )

    def _label_shift(self, label: str, address: int) -> int:
        """Return the shift of `label`, which is at `address`."""
        if address >= self.inline_end:
            table = self.table_at(address)
            if table is None:
                raise reached_the_pool_exception(address, self.inline_end)
            return table.shift
        piece = self._piece(label, address)
        return self.cuts[piece - 1].shift if piece else 0

    def label_below(self, address: int) -> str:
        """Return the nearest label at or below `address`. Slow: only error messages use it."""
        _, label = max(((value, name) for name, value in self.labels.items() if value <= address), default=(0, ''))
        return label

    # ---- checking operands ----

    def validate_label(self, label: str, offset: int) -> None:
        """Check `label + offset` now if `label` is declared. Otherwise labels-resolve checks it."""
        address = self.labels.get(label)
        if address is not None:
            self.validate_offset(label, address, offset)

    def validate_offset(self, label: str, address: int, offset: int, operand: Optional[str] = None) -> None:
        """Check the operand `label + offset`, where `label` is at `address`: it must land on a place with the label's
        shift. `operand`, if given, is the longer expression it came from, for a refusal's message."""
        target = address + offset
        if target > self.reach:
            self.reach = target
        shift = self._label_shift(label, address)
        if self._shift_at(target) != shift:
            self.refuse(operand or _operand(label, offset), self._why_misses(label, address, offset))
        if self.emitting is not None and (
            # (a label is declared at an emitted address, so in the segment being emitted a reach back is emitted too)
            offset > 0
            or target < self._segment_start
            or address >= self._segment_limit
            or label in self.watched
        ):
            self._keep(target, shift, operand or _operand(label, offset))

    def _keep(self, address: int, shift: int, operand: str) -> None:
        """Remember that `operand` needs the place at `address` to end up with `shift`, if its code is not emitted
        yet (a pending operand)."""
        if self.emitting is not None and not self._emitted(address):
            self._pending.append(Pending(address, shift, operand, self.where()))

    def _why_misses(self, label: str, address: int, offset: int) -> str:
        """Return why `label + offset` does not land on the op it lands on without the pool."""
        target = address + offset
        if address >= self.inline_end:
            table = self.table_at(address)
            assert table is not None
            return (
                f"leaves the moved table {table.label} at {hex(table.start)}: an offset from a moved table's label "
                f"must stay inside it"
            )
        if target >= self.inline_end:
            return self._lands_in_the_pool(target)
        copy = self.copy_at(target)
        if copy is not None:
            return f'lands at {hex(target)}, inside the table {copy}, whose labels name its copy in the pool'
        shift = self._label_shift(label, address)
        if self._past_its_segment(target, shift):
            return self._lands_past_its_segment(target, shift)
        piece, aim = self._piece(label, address), bisect.bisect_right(self.anchors, target)
        if aim and target < self.cuts[aim - 1].pad_end:
            return f'lands in the padding of {self.cuts[aim - 1].describe()}'
        cut = self.cuts[piece if aim > piece else piece - 1].describe()
        return f'reaches across {cut}' if offset else f'names {label}, declared before {cut}'

    def _lands_in_the_pool(self, target: int) -> str:
        table = self.table_at(target)
        where = f'inside the moved table {table.label} at {hex(table.start)}' if table else 'in the table pool'
        return f'lands at {hex(target)}, {where}, and is not one of its labels plus a constant'

    def validate_expr(self, expr: Expr, value: int, is_address: bool = True) -> None:
        """Check the operand `expr`, whose value is `value`: each of its +/- sums, and the whole of it if it moves as
        far as the one label it names. `is_address` is False for a wflip's value; an address may not land in the
        pool."""
        operand = str(expr)
        parts = linear_parts(expr)
        names_a_table = False
        for coefficients, constant in parts:
            names_a_table = self._validate_sum(coefficients, constant, operand) or names_a_table
        named = expr.all_unknown_labels()
        if len(named) == 1:
            label = next(iter(named))
            address = self.labels[label]
            if _moves_with(expr, label, address, value):  # `(L | 0) + 15*dw`: checked as L plus what it adds
                self.validate_offset(label, address, value - address, operand)
        if is_address and parts and not names_a_table:
            if value >= self.inline_end:
                self.refuse(operand, self._lands_in_the_pool(value))
            self.reach = max(self.reach, value)

    def validate_number(self, expr: Expr, value: int) -> None:
        """Check a number the expansion evaluates from labels, whose value is `value`: a rep count, a pad, a reserve, a
        segment's address. It shapes the program, so it must be the same number as without the pool."""
        self.validate_expr(expr, value, False)
        plain_labels = {}
        for label in expr.all_unknown_labels():
            address = self.labels[label]
            plain_labels[label] = address + self._label_shift(label, address)
        try:
            plain: Optional[int] = expr.exact_eval(plain_labels)
        except FlipJumpExprException:
            plain = None
        if plain != value:
            was = 'has no value' if plain is None else f'is {readable_int(plain, separators=False)}'
            now = readable_int(value, separators=False)
            self.refuse(str(expr), f'{was} without the pool and is {now} with it: it is computed from code that moved')

    def validate_emitted(self, expr: Expr, is_address: bool = False) -> None:
        """Check an operand kept for labels-resolve now, if all its labels are declared."""
        if all(label in self.labels for label in expr.all_unknown_labels()):
            self.validate_expr(expr, expr.exact_eval(self.labels), is_address)

    def _validate_sum(self, coefficients: Dict[str, int], constant: int, operand: str) -> bool:
        """Check one +/- sum of `operand`: `constant` plus each label times its coefficient. Return True if it names a
        moved table's label."""
        addresses = {label: self.labels[label] for label in coefficients}
        names_a_table = any(address >= self.inline_end for address in addresses.values())
        if len(coefficients) == 1:
            self._validate_one_label_sum(coefficients, addresses, constant, operand, names_a_table)
        else:
            self._validate_many_labels_sum(coefficients, addresses, constant, operand, names_a_table)
        return names_a_table

    def _validate_one_label_sum(
        self, coefficients: Dict[str, int], addresses: Dict[str, int], constant: int, operand: str, names_a_table: bool
    ) -> None:
        """Check a sum of one label: `label + constant` lands where the label's piece is, and a moved table's label
        takes no other coefficient (an inline label times a number, `2 * L`, is an address used as a number)."""
        label, coefficient = next(iter(coefficients.items()))
        if coefficient == 1:
            self.validate_offset(label, addresses[label], constant, operand)
        elif names_a_table:
            self.refuse(operand, self._mixes_a_table(addresses))

    def _validate_many_labels_sum(
        self, coefficients: Dict[str, int], addresses: Dict[str, int], constant: int, operand: str, names_a_table: bool
    ) -> None:
        """Check a sum of several labels by what their coefficients add up to: 0 is a distance (it must not change),
        1 is an address (it must land on a place that moved as far as the sum did), and anything else is an address
        used as a number (right while its labels moved alike)."""
        shifts = {label: self._label_shift(label, addresses[label]) for label in coefficients}
        for label in coefficients:
            if label in self.watched:
                self._keep(addresses[label], shifts[label], operand)
        shift = sum(coefficient * shifts[label] for label, coefficient in coefficients.items())  # of the whole sum
        value = constant + sum(coefficient * addresses[label] for label, coefficient in coefficients.items())
        total = sum(coefficients.values())
        if total == 0:
            right = shift == 0
        elif total == 1:
            right = self._shift_at(value) == shift
        else:
            right = len(set(shifts.values())) == 1 and not names_a_table
        if not right:
            self.refuse(operand, self._mixes_a_table(addresses) if names_a_table else self._why_distance(addresses))
        if total == 1:
            self._keep(value, shift, operand)

    def _mixes_a_table(self, addresses: Dict[str, int]) -> str:
        moved = next(label for label, address in addresses.items() if address >= self.inline_end)
        if len(addresses) == 1:
            return f"uses {moved}, a moved table's label, as a number: only a constant may be added to it"
        return f"computes from {moved}, a moved table's label, and labels outside that table"

    def _why_distance(self, addresses: Dict[str, int]) -> str:
        """Return why a sum of the labels at `addresses` is not what it is without the pool."""
        pieces = sorted({self._piece(label, address) for label, address in addresses.items()})
        if len(pieces) == 1:
            return 'does not land where the place it names moved to'
        return f'takes the distance across {self.cuts[pieces[0]].describe()}'

    def refuse(self, operand: str, why: str, where: Optional[str] = None) -> NoReturn:
        """Refuse the program: moving the tables would change what `operand` means. `where` says where its op is: it
        is given for a pending operand (whose op is behind by now), else `where()` says it."""
        emitting = None if self.emitting is None else self.emitting()
        if emitting is not None and emitting > self.inline_end:
            # the program's own code ran into the pool: report that as the cause
            raise reached_the_pool_exception(emitting, self.inline_end)
        raise FlipJumpAssemblerException(
            f'table-placement: the operand `{operand}`{self.where() if where is None else where} {why}. '
            f'Address a moved table by its own labels, '
            f'or assemble without a table pool.'
        )


def _moves_with(expr: Expr, label: str, address: int, value: int) -> bool:
    """does `expr` (naming only `label`, at `address`) move as far as its label does?"""
    far = 1 << (max(address, value).bit_length() + 1)
    try:
        return expr.exact_eval({label: address + far}) == value + far
    except FlipJumpExprException:
        return False


def _operand(label: str, offset: int) -> str:
    if not offset:
        return label
    return f"{label} {'+' if offset > 0 else '-'} {readable_int(abs(offset), separators=False)}"
