"""
The table mover: the preprocessor's side of a table pool (table_pool.py).

As the expansion reaches a declared table, the mover takes it out of the op stream (begin, end). When the expansion
ends, it has the pool place every table it took, and appends them, placed, to the stream (place_tables). A table too
wide for a block slot stays in the stream as well, and the pool places it only if it has room left. Along the way the
mover tells the OffsetGuard what the pool moves, so no operand changes meaning.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Tuple

from flipjump.utils.constants import MACRO_SEPARATOR_STRING
from flipjump.utils.exceptions import FlipJumpExprException, FlipJumpPreprocessorException
from flipjump.assembler.inner_classes.expr import Expr
from flipjump.assembler.inner_classes.offset_guard import OffsetGuard, reached_the_pool_exception
from flipjump.assembler.inner_classes.op_stream import OpStream
from flipjump.assembler.inner_classes.ops import CodePosition, FlipJump, Macro, NewSegment, WordFlip, get_used_labels
from flipjump.assembler.inner_classes.table_pool import (
    TablePool,
    DeferredTables,
    POINTER_RUNTIME_LABELS,
    PoolReason,
    heat_key,
    reserved_below,
)

if TYPE_CHECKING:  # only for type hints: preprocessor.py imports this module, so a real import would be circular
    from flipjump.assembler.preprocessor import PreprocessorData


def _dollar_ops(macro: Macro) -> Dict[int, bool]:
    """Return the macro's ops that name `$`, as {op index: True if `$` is in a sum, False if the op just falls
    through}."""
    found: Dict[int, bool] = {}
    for index, op in enumerate(macro.ops):
        if isinstance(op, FlipJump):
            operands: Tuple[Expr, ...] = (op.flip, op.jump)
        elif isinstance(op, WordFlip):
            operands = (op.word_address, op.flip_value, op.return_address)
        else:
            continue
        in_sum = any(operand.value != '$' and '$' in operand.all_unknown_labels() for operand in operands)
        if in_sum or any(operand.value == '$' for operand in operands):
            found[index] = in_sum
    return found


class TableMover:
    """The part of a preprocessor that moves the declared tables to a pool (see the module docstring)."""

    def __init__(self, data: PreprocessorData, pool: TablePool):
        pool.begin_expansion(data.memory_width)
        self.data = data  # the preprocessor it is part of
        self.pool = pool
        # checks that moving a table changes no operand. It goes with the result's op stream to labels-resolve.
        self.guard = OffsetGuard(pool.pool_start(), data.labels, where=self._where, emitting=self._emitting)
        self.tables = DeferredTables()  # the tables met, queued for the pool
        # the moved tables' ops: each table is a NewSegment and its ops. place_tables appends them to the result.
        self.table_ops = OpStream(data.op_refs, data.labels, self.guard)
        self.table_starts: List[Tuple[int, int]] = []  # where each queued table starts in table_ops: (op, slot) index
        # the queued tables that stay inline too, being wider than any slot: {table index: its inline address}
        self.copies: Dict[int, int] = {}
        # Where each label of a moved table was declared. Its labels reach the labels dict only when it is placed.
        self.label_positions: Dict[str, CodePosition] = {}
        # while a moved table is emitted: the inline address and stream to return to
        self.resume: Optional[Tuple[int, OpStream]] = None
        self.shift = 0  # how many ops ahead the same program without the pool is, in this segment
        self.code_end = 0  # the highest end of the code of the segments closed so far
        # id(macro) -> (its ops that name `$` (_dollar_ops), does it name POINTER_RUNTIME_LABELS)
        self._macro_facts: Dict[int, Tuple[Dict[int, bool], bool]] = {}
        self._evaluating = ''  # while a number the expansion evaluates is checked: what it is, and where

    # ---- what a refusal needs to know ----

    def _where(self) -> str:
        """Return where the op being expanded is, for the guard's refusals."""
        data = self.data
        path = ' > '.join(call.trace_str() for call in data.curr_tree) or 'the top level'
        if self._evaluating:
            return f', {self._evaluating} (in {path}),'
        if self.resume is not None:
            return f' of an op of a moved table (in {path})'
        return f' of the op at {hex(data.curr_address - self.pool.op_bits)} (in {path})'

    def _emitting(self) -> int:
        """Return the next inline address the expansion emits at."""
        return self.data.curr_address if self.resume is None else self.resume[0]

    def validate_not_reaching_the_pool(self, address: int) -> None:
        """Refuse a program whose code reaches `address`, if that is inside the pool or past the memory
        (labels-resolve checks the wflip areas)."""
        memory_width = self.data.memory_width
        if address > 1 << memory_width:  # (a pool that has placed no table yet starts at the top of the memory)
            raise FlipJumpPreprocessorException(f'Not enough space with the {memory_width}-bits memory-width.')
        if address > self.pool.pool_start():
            raise reached_the_pool_exception(address, self.pool.pool_start())

    # ---- as the expansion goes ----

    def entering(self, macro: Macro) -> Dict[int, bool]:
        """Note that `macro` starts to expand: tell the pool if it names the pointer runtime's words. Return its ops
        that name `$` (_dollar_ops)."""
        facts = self._macro_facts.get(id(macro))
        if facts is None:
            uses_pointers = bool(get_used_labels(macro.ops) & POINTER_RUNTIME_LABELS)
            facts = self._macro_facts[id(macro)] = (_dollar_ops(macro), uses_pointers)
        if facts[1]:
            self.pool.census.reads_words_raw = True
        return facts[0]

    def dollar(
        self, in_sum: bool, labels_prefix: str, op_index: int, code_position: CodePosition, params_dict: Dict[str, Expr]
    ) -> None:
        """Handle an op that names `$`: in a sum, `$` becomes a label at the next op; alone, the op falls through."""
        data = self.data
        if in_sum:
            name = f'{labels_prefix}{MACRO_SEPARATOR_STRING}$:{op_index}' if labels_prefix else f'$:{op_index}'
            data.insert_label(name, code_position)
            self.guard.watch(name)
            params_dict['$'] = Expr(name)
        else:
            self.guard.fell_through(data.curr_address)

    def validate_number(self, expr: Expr, value: int, what: str) -> None:
        """Check a number the expansion evaluated from labels: `what` says what it is and where (`the count of the rep
        at ...`). A table pool must not change it (OffsetGuard.validate_number)."""
        self._evaluating = what
        try:
            self.guard.validate_number(expr, value)
        finally:
            self._evaluating = ''

    def padding(self, ops_alignment: int, ops_to_pad: int) -> None:
        """Note a `pad` at the current address that pads `ops_to_pad` ops. Without the pool it would start `shift`
        ops later, and may pad another number of ops: the guard then lets no operand reach across it."""
        data = self.data
        op_bits = self.pool.op_bits
        plain_pad = (-(data.curr_address // op_bits + self.shift)) % ops_alignment
        if plain_pad != ops_to_pad:
            self.shift += plain_pad - ops_to_pad
            pad_end = data.curr_address + ops_to_pad * op_bits
            self.guard.pad_realigned(data.curr_address, ops_alignment, self.shift * op_bits, pad_end)

    def segment_started(self, previous_end: int) -> None:
        """Note that the segment that was being emitted ended at `previous_end`, and a new one starts at the current
        address: the same address with or without the pool."""
        start = self.data.curr_address
        self.validate_not_reaching_the_pool(previous_end)
        memory_width = self.data.memory_width
        if start >= 1 << memory_width:
            raise FlipJumpPreprocessorException(f'Not enough space with the {memory_width}-bits memory-width.')
        if start >= self.pool.pool_start():
            raise reached_the_pool_exception(start, self.pool.pool_start())
        self.code_end = max(self.code_end, previous_end)
        self.shift = 0
        self.guard.segment_started(start, previous_end)

    # ---- taking a table out of the stream ----

    def begin(self, ops_alignment: int, labels_prefix: str, table_ops: int, word: Optional[Expr], table: str) -> bool:
        """Take the declared table out of the op stream: `table` is its start label, `word` its group's jump word.
        While it is emitted, curr_address counts from 0, so its labels are offsets from its start. A table too wide
        for a slot is emitted inline too (_copy_inline), in case the pool has no room left for it. Return False if
        it only stays inline (the pool's report counts why)."""
        group = None if word is None else str(word)
        site = sys.intern(heat_key(labels_prefix))
        kept = self._why_kept_inline(group, word, ops_alignment, table_ops)
        if kept is not None and kept is not PoolReason.TOO_WIDE:
            self.pool.report.count_kept_inline(kept)
            return False
        # (a raw program's table may have no group: TablePool._place_cheapest)
        self.tables.add(group or '', ops_alignment, table_ops, site, NewSegment(0))  # placed once all are queued
        if kept is PoolReason.TOO_WIDE:
            self._copy_inline(ops_alignment, table_ops, table)
        else:
            self._cut_out(ops_alignment, table_ops, table)
        self._emit_into_table_ops()
        return True

    def _why_kept_inline(
        self, group: Optional[str], word: Optional[Expr], ops_alignment: int, table_ops: int
    ) -> Optional[PoolReason]:
        """Return why the table the expansion reached stays inline, or None if it moves."""
        unsafe = self.guard.why_stay_inline(self.data.curr_address)
        if unsafe is not None:
            return unsafe
        if word is not None and self._is_runtime_word(word):
            return PoolReason.RUNTIME_WORD
        return self.pool.count_table(group, word, ops_alignment, table_ops)

    def _is_runtime_word(self, word: Expr) -> bool:
        """Is `word` one of the runtime's words? Those are declared before the code, so they resolve already (see
        reserved_below)."""
        try:
            return word.exact_eval(self.data.labels) < reserved_below(self.data.memory_width)
        except FlipJumpExprException:
            return False

    def _cut_out(self, ops_alignment: int, table_ops: int, table: str) -> None:
        """Note that the table just queued leaves the inline code here, and with it its `pad`."""
        data = self.data
        op_bits = self.pool.op_bits
        # where the same program without the pool would be now, in ops, and where its `pad` would put the table
        plain = data.curr_address // op_bits + self.shift
        plain_start = plain + (-plain) % ops_alignment
        self.shift = plain_start + table_ops - data.curr_address // op_bits
        self.guard.table_moved(data.curr_address, table, self.shift * op_bits, plain_start * op_bits)

    def _copy_inline(self, ops_alignment: int, table_ops: int, table: str) -> None:
        """Pad the inline code for the table just queued, as the program without the pool does: its ops go there too
        (end), and stay its place if the pool has no room left for them (TablePool._place_in_the_room_left)."""
        data = self.data
        data.align_current_address(ops_alignment)
        self.copies[len(self.tables.sizes) - 1] = data.curr_address
        op_bits = self.pool.op_bits
        inline_end = data.curr_address + table_ops * op_bits
        self.guard.table_copied(table, data.curr_address + self.shift * op_bits, data.curr_address, inline_end)

    def _emit_into_table_ops(self) -> None:
        """Start emitting the table just queued into table_ops, after its NewSegment, with addresses counted from
        0."""
        data = self.data
        self.table_starts.append((len(self.table_ops), len(self.table_ops.vals)))
        self.table_ops.add_object(self.tables.segments[-1])
        self.resume = data.curr_address, data.emit_target
        data.emit_target = self.table_ops
        data.curr_address = 0

    def add_label(self, label: str, code_position: CodePosition, offset: int) -> None:
        """Declare a label of the table being emitted, `offset` bits from its start: an offset now, an address once
        the table is placed."""
        self.label_positions[label] = code_position
        self.tables.add_label(label, offset // self.pool.op_bits)

    def end(self) -> None:
        """Close the queued table (it must hold exactly the ops relocatable_call counted) and resume the inline
        stream. A table copied inline (_copy_inline) is emitted there too."""
        data = self.data
        assert self.resume is not None and data.curr_address == self.tables.sizes[-1] * self.pool.op_bits
        data.curr_address, data.emit_target = self.resume
        self.resume = None
        if len(self.tables.sizes) - 1 in self.copies:
            self._emit_inline_too()

    def _emit_inline_too(self) -> None:
        """Emit the ops of the table just closed at the inline address too (all but its NewSegment)."""
        data = self.data
        op_start, slot_start = self.table_starts[-1]
        ops = self.table_ops
        data.emit_target.extend_slice(ops, op_start + 1, slot_start + 1, len(ops), len(ops.vals))
        data.curr_address += self.tables.sizes[-1] * self.pool.op_bits

    # ---- once the expansion is done ----

    def place_tables(self) -> None:
        """Have the pool place every queued table, and give each table its address and its labels: a moved table's in
        the pool, a copied one's inline if the pool had no room left for it. Append the tables placed in the pool to
        the result stream, by address."""
        data = self.data
        # the program without the moved tables ends where its code ends, or past the highest address an operand reaches.
        # A label may be declared right at the end, so the pool starts above it.
        program_end = max(self.code_end, data.curr_address, self.guard.reach) + 1
        addresses = self.pool.place_deferred(self.tables, data.labels, program_end)
        self.guard.tables_placed(self._extents(addresses), self.pool.pool_start())
        moved = [index for index, address in enumerate(addresses) if address]
        for index in moved:
            self._settle(index, addresses[index])
        for index, inline in self.copies.items():
            if not addresses[index]:
                self._settle(index, inline)
        self._append_by_address(moved, addresses)
        self.tables = DeferredTables()  # release them

    def _extents(self, addresses: Sequence[int]) -> List[Optional[Tuple[int, int]]]:
        """Return each queued table's (start, end) in the pool, or None if the pool did not place it."""
        sizes, op_bits = self.tables.sizes, self.pool.op_bits
        return [
            (address, address + sizes[index] * op_bits) if address else None for index, address in enumerate(addresses)
        ]

    def _settle(self, index: int, start: int) -> None:
        """Give the queued table `index` its place: its segment's address, and its labels' addresses."""
        data = self.data
        op_bits = self.pool.op_bits
        segment = self.tables.segments[index]
        segment.start_address = start
        segment.wflip_start_address = start + self.tables.sizes[index] * op_bits  # a table has no wflips
        for label, offset_ops in self.tables.labels_of(index):
            data.declare_label(label, start + offset_ops * op_bits, self.label_positions.get(label))

    def _append_by_address(self, moved: Sequence[int], addresses: Sequence[int]) -> None:
        """Append the tables placed in the pool (each a NewSegment and its ops) to the result stream, lowest address
        first."""
        data = self.data
        starts = self.table_starts + [(len(self.table_ops), len(self.table_ops.vals))]
        for index in sorted(moved, key=lambda index: (addresses[index], index)):
            data.last_new_segment = self.tables.segments[index]
            data.result_ops.extend_slice(self.table_ops, *starts[index], *starts[index + 1])
        self.table_ops = OpStream(data.op_refs, data.labels, self.guard)  # release them
