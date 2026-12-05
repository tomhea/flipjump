"""
the preprocessor (macro-resolution stage).
expands macro calls and rep (repetition) blocks recursively, starting from the main
macro, and produces the flat op-list that the assembler then resolves into addresses.
"""

from __future__ import annotations

import collections
import dataclasses
import sys
from typing import Any, Dict, Tuple, Iterable, NamedTuple, Union, Deque, Set, List, Optional, NoReturn, Callable

from flipjump.interpreter.debugging.macro_usage_graph import show_macro_usage_pie_graph
from flipjump.utils.constants import (
    MACRO_SEPARATOR_STRING,
    STARTING_LABEL_IN_MACROS_STRING,
    DEFAULT_MAX_MACRO_RECURSION_DEPTH,
    GAP_BETWEEN_PYTHONS_AND_PREPROCESSOR_MACRO_RECURSION_DEPTH,
)
from flipjump.utils.exceptions import FlipJumpPreprocessorException, FlipJumpExprException
from flipjump.utils.functions import readable_int
from flipjump.assembler.inner_classes.expr import Expr
from flipjump.assembler.inner_classes.ops import (
    Assert,
    FlipJump,
    WordFlip,
    Label,
    Segment,
    Reserve,
    MacroCall,
    RepCall,
    CodePosition,
    Macro,
    MacroName,
    NewSegment,
    ReserveBits,
    Pad,
    Op,
    INITIAL_MACRO_NAME,
    INITIAL_ARGS,
    INITIAL_LABELS_PREFIX,
)
from flipjump.assembler.inner_classes.op_stream import LITERAL_MAX, OpStream
from flipjump.assembler.inner_classes.table_mover import TableMover
from flipjump.assembler.inner_classes.table_pool import TablePool

CurrTree = Deque[Union[MacroCall, RepCall]]
OpsQueue = OpStream  # the preprocessor's output
LabelsDict = Dict[str, int]

wflip_start_label = '_.wflip_area_start_'


# a macro call is this many python calls deep: _expand_macro_call (or _expand_rep), and its resolve_macro_aux
PYTHON_CALLS_PER_MACRO_CALL = 2

# a macro whose innermost namespace is this declares a table a pool may move: see relocatable_call
RELOCATABLE_NAMESPACE = '__relocatable__'


def macro_resolve_error(
    curr_tree: CurrTree, msg: str = '', *, orig_exception: Optional[BaseException] = None, kind: str = 'Macro Resolve'
) -> NoReturn:
    """
    raise a descriptive error (with the macro-expansion trace).
    @param curr_tree: the ops in the macro-calling path to arrive in this macro
    @param msg: the message to show on error
    @param orig_exception: if not None, raise from this base error.
    @param kind: the error's kind, which its first line names.
    """
    error_str = f"{kind} Error" + (f':\n  {msg}\n' if msg else '.\n')
    if curr_tree:
        error_str += 'Macro call trace:\n'
        for i, op in enumerate(curr_tree):
            error_str += f'  {i}) {op.trace_str()}\n'
    raise FlipJumpPreprocessorException(error_str) from orig_exception


class PreprocessorData:
    """
    maintains the preprocessor "global" data structures, throughout its recursion.
     e.g. current address, resulting ops, labels' dictionary, macros' dictionary...
    also offer many functions to manipulate its data.
    @note should call finish before get_result...().
    """

    @dataclasses.dataclass(slots=True, eq=False)
    class _PrepareMacroCall:
        """Validates that the called macro exists, and that the macro depth is ok. Updates the curr_tree variable."""

        curr_tree: CurrTree  # the ops in the macro-calling path to arrive in this macro (not including the calling op)
        calling_op: Union[MacroCall, RepCall]  # the current macro call
        macros: Dict[MacroName, Macro]  # parser's result; the dictionary from the macro names to the macro declaration
        max_recursion_depth: int  # macros may use other macros recursively, up to this depth

        def __enter__(self) -> None:
            macro_name = self.calling_op.macro_name
            if macro_name not in self.macros:
                macro_resolve_error(
                    self.curr_tree,
                    f"macro {macro_name} is used but isn't defined. " f"In {self.calling_op.code_position}.",
                )
            self.curr_tree.append(self.calling_op)
            if len(self.curr_tree) > self.max_recursion_depth:
                macro_resolve_error(
                    self.curr_tree,
                    "The maximal macro-expansion recursive depth was reached. "
                    "change the max_recursion_depth variable.",
                )

        def __exit__(self, exc_type, exc_val, exc_tb):  # type: ignore[no-untyped-def]
            self.curr_tree.pop()

    def __init__(
        self,
        memory_width: int,
        macros: Dict[MacroName, Macro],
        max_recursion_depth: int,
        *,
        save_debug_labels: bool = True,
        table_pool: Optional[TablePool] = None,
    ):
        """
        @param memory_width: the memory-width
        @param macros: parser's result; the dictionary from the macro names to the macro declaration
        @param max_recursion_depth: The compiler supports macros that recursively uses other macros,
        up to the specified recursion depth.
        @param save_debug_labels: record the `...---:start:` macro-start labels (see insert_macro_start_label)
        @param table_pool: if given, move the declared tables (see relocatable_call, TablePool)
        """
        self.memory_width = memory_width
        self.macros = macros
        self.save_debug_labels = save_debug_labels

        self.curr_address: int = 0
        self.curr_tree: CurrTree = collections.deque()
        self.curr_segment_index: int = 0
        self.macro_code_size: Dict[str, int] = collections.defaultdict(lambda: 0)

        self.labels: Dict[str, int] = {}
        # Where each label was declared, in the labels dict's insertion order (labels are never removed). Only a
        # "declared twice" error reads it (label_position).
        self._label_positions: List[Optional[CodePosition]] = []
        self.addresses_with_labels: Set[int] = set()
        self.macro_start_labels: List[Tuple[int, str, CodePosition]] = []  # (address, label, code_position)

        # what an op's slot cannot hold as a number (see OpStream). Every stream of this preprocessor shares it.
        self.op_refs: List[Any] = []
        # with a table pool: moves the declared tables to it (see relocatable_call, TableMover)
        self.mover: Optional[TableMover] = None if table_pool is None else TableMover(self, table_pool)
        # the emitted ops
        self.result_ops: OpStream = OpStream(
            self.op_refs, self.labels, None if self.mover is None else self.mover.guard
        )
        self.emit_target: OpStream = self.result_ops  # where the ops go now: result_ops, or a moved table's stream

        first_segment: NewSegment = NewSegment(0)
        self.last_new_segment: NewSegment = first_segment
        self.result_ops.add_object(first_segment)

        self.max_recursion_depth = max_recursion_depth
        # set python's recursion-limit so the preprocessor's own depth-check (at max_recursion_depth)
        #  triggers before python's RecursionError. Set it unconditionally - whether it's higher or lower than the
        #  current limit - so that raising max_recursion_depth actually allows deeper macro-recursion.
        sys.setrecursionlimit(
            PYTHON_CALLS_PER_MACRO_CALL * max_recursion_depth
            + GAP_BETWEEN_PYTHONS_AND_PREPROCESSOR_MACRO_RECURSION_DEPTH
        )

    def patch_last_wflip_address(self) -> None:
        self.last_new_segment.wflip_start_address = self.curr_address

    def finish(self, show_statistics: bool) -> None:
        self.patch_last_wflip_address()
        if self.mover is not None:
            self.mover.validate_not_reaching_the_pool(self.curr_address)
            self.mover.place_tables()
        self.insert_macro_start_labels_if_their_address_not_used()
        if show_statistics:
            op_size = 2 * self.memory_width  # the sizes are counted in bits, and shown in ops
            ops = {macro: size // op_size for macro, size in self.macro_code_size.items()}
            show_macro_usage_pie_graph(ops, self.curr_address // op_size)

    def prepare_macro_call(self, calling_op: Union[MacroCall, RepCall]) -> PreprocessorData._PrepareMacroCall:
        return PreprocessorData._PrepareMacroCall(self.curr_tree, calling_op, self.macros, self.max_recursion_depth)

    def get_result_ops_and_labels(self) -> Tuple[OpsQueue, LabelsDict]:
        return self.result_ops, self.labels

    def insert_segment(self, next_segment_start: int) -> None:
        previous_end = self.curr_address
        self.labels[f'{wflip_start_label}{self.curr_segment_index}'] = previous_end
        self._label_positions.append(None)
        self.curr_segment_index += 1
        self.patch_last_wflip_address()

        new_segment = NewSegment(next_segment_start)
        self.last_new_segment = new_segment
        self.result_ops.add_object(new_segment)

        self.curr_address = next_segment_start
        if self.mover is not None:
            self.mover.segment_started(previous_end)

    def insert_reserve(self, reserved_bits_size: int) -> None:
        self.curr_address += reserved_bits_size
        if self.mover is not None:
            self.mover.validate_not_reaching_the_pool(self.curr_address)
        self.result_ops.add_object(ReserveBits(self.curr_address))

    def insert_label(self, label: str, code_position: CodePosition, *, address: Optional[int] = None) -> None:
        if address is None:
            address = self.curr_address

        mover = self.mover
        # (a moved table's label waits in the mover until the table is placed)
        if label in self.labels or (mover is not None and label in mover.label_positions):
            other_position = self.label_position(label)
            macro_resolve_error(
                self.curr_tree, f'label declared twice - "{label}" on ' f'{code_position} and {other_position}'
            )
        if mover is not None and mover.resume is not None:
            mover.add_label(label, code_position, address)
            return
        self.declare_label(label, address, code_position)

    def declare_label(self, label: str, address: int, code_position: Optional[CodePosition]) -> None:
        """Add a label that is known to be new."""
        self.labels[label] = address
        self._label_positions.append(code_position)
        if self.save_debug_labels:
            # only insert_macro_start_labels_if_their_address_not_used reads this set
            self.addresses_with_labels.add(address)

    def label_position(self, label: str) -> Optional[CodePosition]:
        """Return where `label` was declared (None if insert_label didn't declare it). Slow: it walks every label, so
        only error messages use it."""
        if self.mover is not None and label in self.mover.label_positions:
            return self.mover.label_positions[label]
        for index, name in enumerate(self.labels):
            if name == label:
                return self._label_positions[index] if index < len(self._label_positions) else None
        return None

    def insert_macro_start_label(self, labels_prefix: str, code_position: CodePosition) -> None:
        """Record that a macro expansion starts here, so a `<path>---:start:` label can name it.
        The label is unreachable from fj source, and only the debugging file reads it.

        @note must be called at the start of the expansion.
        @note takes the PREFIX, not the finished label: when labels are off the string is never built.
        """
        if self.save_debug_labels and (self.mover is None or self.mover.resume is None):  # (not in a moved table)
            label = f'{labels_prefix}{MACRO_SEPARATOR_STRING}{STARTING_LABEL_IN_MACROS_STRING}'
            self.macro_start_labels.append((self.curr_address, label, code_position))

    def insert_macro_start_labels_if_their_address_not_used(self) -> None:
        for address, label, code_position in self.macro_start_labels[::-1]:
            if address not in self.addresses_with_labels:
                self.insert_label(label, code_position, address=address)

    def register_macro_code_size(self, macro_path: str, init_curr_address: int) -> None:
        if 1 <= len(self.curr_tree) <= 2:
            self.macro_code_size[macro_path] += self.curr_address - init_curr_address

    def align_current_address(self, ops_alignment: int) -> None:
        op_size = 2 * self.memory_width
        if self.curr_address % op_size != 0:
            macro_resolve_error(
                self.curr_tree,
                f"'pad' requires the current address to be op-aligned (a multiple of 2*w={op_size} bits), "
                f"but it's currently {readable_int(self.curr_address)} bits "
                f"(this usually happens after a 'reserve' or 'segment' that isn't 2*w-aligned).",
            )
        ops_to_pad = (-self.curr_address // op_size) % ops_alignment
        self._validate_pad_fits(ops_alignment, ops_to_pad)
        if self.mover is not None:
            self.mover.padding(ops_alignment, ops_to_pad)
        self.curr_address += ops_to_pad * op_size
        self.emit_target.add_padding(ops_to_pad)
        if ops_alignment > 1:
            bits = ops_alignment * op_size
            self.record_alignment(self.curr_address, (bits & -bits).bit_length() - 1)

    def _validate_pad_fits(self, ops_alignment: int, ops_to_pad: int) -> None:
        """Check that the `ops_to_pad` padding ops of a `pad` here end inside the memory, and that their count fits
        an op-stream slot."""
        fits_the_memory = self.curr_address + ops_to_pad * 2 * self.memory_width <= 1 << self.memory_width
        if fits_the_memory and ops_to_pad <= LITERAL_MAX:
            return
        pad = (
            f"'pad {readable_int(ops_alignment, separators=False)}' at {hex(self.curr_address)} adds "
            f"{readable_int(ops_to_pad)} "
            f"padding ops"
        )
        if not fits_the_memory:
            macro_resolve_error(
                self.curr_tree, f'Not enough space with the {self.memory_width}-bits memory-width: {pad}.'
            )
        macro_resolve_error(self.curr_tree, f'{pad}: too many to assemble.')

    def record_alignment(self, address: int, bits: int) -> None:
        """Note that a `pad` aligned `address` to 2^bits bits. The mover's guard keeps these."""
        if self.mover is not None:
            self.mover.guard.pad_aligned(address, bits)

    def moved_label_note(self, expr: Expr) -> str:
        """Return what to add to the error of a number the expansion can't evaluate, if `expr` names a label of a
        table the pool moves: such a label has an address only once every table is placed."""
        moved = sorted(expr.all_unknown_labels() & self.mover.label_positions.keys()) if self.mover else []
        if not moved:
            return ''
        return (
            f' It names {moved[0]}, a label of a table the pool moves: that label has an address only once every '
            f'table is placed. Assemble without a table pool.'
        )

    def validate_evaluated(self, expr: Expr, value: int, what: str) -> None:
        """Check a number the expansion evaluated from labels: `what` says what it is and where. A table pool must not
        change it (OffsetGuard.validate_number)."""
        if self.mover is not None and expr.all_unknown_labels():
            self.mover.validate_number(expr, value, what)


def get_rep_times(op: RepCall, preprocessor_data: PreprocessorData) -> int:
    try:
        return op.calculate_times(preprocessor_data.labels)
    except FlipJumpExprException as e:
        macro_resolve_error(
            preprocessor_data.curr_tree,
            f"Can't evaluate how many times to repeat in 'rep {op.macro_name}'. In {op.code_position}."
            + preprocessor_data.moved_label_note(op.repeat_times),
            orig_exception=e,
        )


def get_pad_ops_alignment(op: Pad, preprocessor_data: PreprocessorData) -> int:
    try:
        ops_alignment = op.calculate_ops_alignment(preprocessor_data.labels)
    except FlipJumpExprException as e:
        macro_resolve_error(
            preprocessor_data.curr_tree,
            f"Can't evaluate how much to pad in 'pad {op.ops_alignment}'. In {op.code_position}."
            + preprocessor_data.moved_label_note(op.ops_alignment),
            orig_exception=e,
        )
    if ops_alignment <= 0:
        macro_resolve_error(
            preprocessor_data.curr_tree,
            f"'pad' must get a positive ops-alignment, but got {readable_int(ops_alignment)}. "
            f"In {op.code_position}.",
        )
    return ops_alignment


def get_next_segment_start(op: Segment, preprocessor_data: PreprocessorData) -> int:
    try:
        next_segment_start = op.calculate_address(preprocessor_data.labels)
        if next_segment_start % preprocessor_data.memory_width != 0:
            macro_resolve_error(
                preprocessor_data.curr_tree,
                f'segment ops must have a w-aligned '
                f'(memory-width-aligned) address: '
                f'{hex(next_segment_start)}. In {op.code_position}.',
            )
        return next_segment_start
    except FlipJumpExprException as e:
        note = preprocessor_data.moved_label_note(op.start_address)
        macro_resolve_error(
            preprocessor_data.curr_tree, f'segment failed. In {op.code_position}.{note}', orig_exception=e
        )


def get_reserved_bits_size(op: Reserve, preprocessor_data: PreprocessorData) -> int:
    try:
        reserved_bits_size = op.calculate_reserved_bit_size(preprocessor_data.labels)
        if reserved_bits_size % preprocessor_data.memory_width != 0:
            macro_resolve_error(
                preprocessor_data.curr_tree,
                f'reserve ops must have a w-aligned '
                f'(memory-width aligned) value: '
                f'{hex(reserved_bits_size)}. In {op.code_position}.',
            )
        return reserved_bits_size
    except FlipJumpExprException as e:
        note = preprocessor_data.moved_label_note(op.reserved_bit_size)
        macro_resolve_error(
            preprocessor_data.curr_tree, f'reserve failed. In {op.code_position}.{note}', orig_exception=e
        )


def get_params_dictionary(current_macro: Macro, args: Iterable[Expr], labels_prefix: str) -> Dict[str, Expr]:
    """
    generates the dictionary between the labels (params and local-params) defined by the macro, and their Expr-values.
    @param current_macro: the current macro
    @param args: the macro's arguments (Expressions)
    @param labels_prefix: the path to the currently-preprocessed macro
    @return: the parameters' dictionary
    """
    params_dict: Dict[str, Expr] = dict(zip(current_macro.params, args))

    for local_param in current_macro.local_params:
        params_dict[local_param] = Expr(f'{labels_prefix}{MACRO_SEPARATOR_STRING}{local_param}')

    # namespaced_params is empty for a macro with no namespace
    for namespaced_name, name in current_macro.namespaced_params:
        params_dict[namespaced_name] = params_dict[name]

    return params_dict


def is_relocatable(macro_name: MacroName) -> bool:
    """does the macro declare a relocatable table: is its innermost namespace RELOCATABLE_NAMESPACE?"""
    return macro_name.name.rpartition('.')[0].rpartition('.')[2] == RELOCATABLE_NAMESPACE


class TableCall(NamedTuple):
    """A relocatable table's call, found right after a `pad`."""

    op_index: int  # the call's index in its macro's ops
    table_ops: int  # how many ops the table is
    word: Optional[Expr]  # its group's jump word; None if no wflip after the call disarms it
    start_label: str


def _next_op_index(ops: List[Op], after: int) -> Optional[int]:
    """Return the index of the first op after ops[after] that is no label, or None if there is none."""
    for index in range(after + 1, len(ops)):
        if not isinstance(ops[index], Label):
            return index
    return None


def relocatable_call(
    preprocessor_data: PreprocessorData, ops: List[Op], pad_index: int, params_dict: Dict[str, Expr], ops_alignment: int
) -> Optional[TableCall]:
    """If the op after the `pad` at `ops[pad_index]` (skipping labels) calls a relocatable table, return its
    TableCall. Else return None.

    The table is one expansion of a macro whose innermost namespace is `__relocatable__`; its first argument is its
    start label. It may hold only labels and `a;b` ops, and no `$` (see _validate_relocatable_table). Its jump word
    is the word of the `wflip` right after the call that disarms the start label.
    """
    index = _next_op_index(ops, pad_index)
    op = None if index is None else ops[index]
    if index is None or not isinstance(op, MacroCall) or not is_relocatable(op.macro_name):
        return None
    call = op.eval_new(params_dict)
    macro = preprocessor_data.macros.get(call.macro_name)
    if macro is None:
        return None  # the expansion says so
    table_ops = _validate_relocatable_table(preprocessor_data, macro, call)
    if ops_alignment & (ops_alignment - 1):
        macro_resolve_error(
            preprocessor_data.curr_tree,
            f'the relocatable table after `pad {readable_int(ops_alignment, separators=False)}` '
            f'(at {ops[pad_index].code_position}) needs a '
            f'power-of-two pad: a pool places tables in power-of-two slots',
        )
    group_expr: Optional[Expr] = None
    disarm_index = _next_op_index(ops, index)
    disarm = None if disarm_index is None else ops[disarm_index]
    if isinstance(disarm, WordFlip) and disarm.flip_value.eval_new(params_dict).value == call.arguments[0].value:
        # bind the macro's parameters (`src + w` names the caller's variable); unknown labels
        # stay as names, so two sites on the same variable compare equal
        group_expr = disarm.word_address.eval_new(params_dict)
    return TableCall(index, table_ops, group_expr, str(call.arguments[0].value))


def _refuse_relocatable(preprocessor_data: PreprocessorData, op: Union[MacroCall, RepCall], why: str) -> NoReturn:
    macro_resolve_error(
        preprocessor_data.curr_tree, f'the relocatable table {op.macro_name} (called at {op.code_position}) {why}'
    )


def _validate_relocatable_table(preprocessor_data: PreprocessorData, macro: Macro, call: MacroCall) -> int:
    """Check that the relocatable `call` expands to a table a pool can move (see relocatable_call), or raise a
    compilation error. Return how many ops it expands to."""

    def refuse(why: str) -> NoReturn:
        _refuse_relocatable(preprocessor_data, call, why)

    if not macro.params or not call.arguments or not isinstance(call.arguments[0].value, str):
        refuse("needs its start label as its first argument")
    start = macro.params[0]
    op_bits = 2 * preprocessor_data.memory_width
    offsets: Dict[str, int] = {}  # its labels (local and full names) -> their bit offsets in the table
    entries: List[FlipJump] = []
    for op in macro.ops:
        if isinstance(op, Label):
            if op.name.rpartition('.')[2] == start or offsets:
                offsets[op.name] = offsets[op.name.rpartition('.')[2]] = len(entries) * op_bits
        elif isinstance(op, FlipJump):
            if not offsets:
                refuse(f'must declare its start label ({start}, its first parameter) before its first op')
            if '$' in op.flip.all_unknown_labels() or '$' in op.jump.all_unknown_labels():
                refuse(f'uses `$` in {op} (a `dst;` falls through to `$`): a moved table has no next address')
            entries.append(op)
        else:
            refuse(f'may hold only labels and `a;b` ops, not {op}')
    if not entries:
        refuse('holds no op')
    size = len(entries) * op_bits
    if max(offsets.values()) >= size:
        refuse('declares a label after its last op: it names the op after the table, which a moved table does not have')
    for op in entries:
        for operand in (op.flip, op.jump):
            named = operand.all_unknown_labels()
            if not named & offsets.keys():
                continue
            if named - offsets.keys():
                refuse(f'mixes its own labels with others in {op}: whether it stays inside the table cannot be known')
            if not 0 <= operand.exact_eval(offsets) < size:
                refuse(f'leaves the table through {op}: an offset from its own label must land inside it')
    return len(entries)


class TopLevelTracker:
    """Follows the expansion along the program's top-level ops (the ops of the main macro).

    Right before each top-level op is expanded, it does two things:
      - It reports the progress: this op's index, out of all the top-level ops.
      - If `release` is set, it frees the op before it (the one that was just expanded), by setting it to None in
        the list. So a big program's macro tree is freed while it expands, and not only at the end. An expanded op
        is not read again: a `pad` reads only the ops after it (relocatable_call).
    """

    def __init__(self, ops: List[Op], release: bool, on_progress: Optional[Callable[[float], None]]):
        """
        @param ops: the main macro's ops
        @param release: free the ops as they expand. Set it only if nothing reads the main macro's ops again
        @param on_progress: if given, called with the expansion's progress (a fraction in [0, 1))
        """
        self.ops = ops
        self.release = release
        self.on_progress = on_progress

    def about_to_expand(self, op_index: int) -> None:
        """Called right before the top-level op at `op_index` is expanded: for every top-level op, in order."""
        if self.on_progress is not None:
            self.on_progress(op_index / len(self.ops))
        if self.release and op_index > 0:
            self.ops[op_index - 1] = None  # type: ignore[call-overload]


def _sub_path(labels_prefix: str, part: str) -> str:
    """Return the macro-expansion path of `part` (a call, or a rep's name) inside the macro at `labels_prefix`."""
    return (f"{labels_prefix}{MACRO_SEPARATOR_STRING}" if labels_prefix else "") + part


def _expand_pad(
    preprocessor_data: PreprocessorData, ops: List[Op], pad_index: int, params_dict: Dict[str, Expr], labels_prefix: str
) -> Tuple[Optional[int], bool]:
    """Expand the `pad` at ops[pad_index].
    With a table pool, a `pad` right before a relocatable call aligns a declared table, and the table may go to the
    pool instead of being padded here. Return (the index of that call, or None if there is none; whether its table
    is moving to the pool)."""
    pad = ops[pad_index]
    assert isinstance(pad, Pad)
    pad = pad.eval_new(params_dict)
    ops_alignment = get_pad_ops_alignment(pad, preprocessor_data)
    preprocessor_data.validate_evaluated(
        pad.ops_alignment, ops_alignment, f'the alignment of the pad at {pad.code_position}'
    )
    mover = preprocessor_data.mover
    table = None if mover is None else relocatable_call(preprocessor_data, ops, pad_index, params_dict, ops_alignment)
    if mover is not None and table is not None:
        if mover.begin(ops_alignment, labels_prefix, table.table_ops, table.word, table.start_label):
            return table.op_index, True
    preprocessor_data.align_current_address(ops_alignment)
    return (None if table is None else table.op_index), False


def _expand_macro_call(
    preprocessor_data: PreprocessorData,
    op: MacroCall,
    params_dict: Dict[str, Expr],
    labels_prefix: str,
    padded: bool,
    moving: bool,
) -> None:
    """Expand a macro call. `padded` says a `pad` right before it found it to be a relocatable table's call, and
    `moving` that the table is moving to the pool (_expand_pad): the mover ends the table after the expansion."""
    mover = preprocessor_data.mover
    declared = op.macro_name in preprocessor_data.macros  # (if not, prepare_macro_call says so)
    if mover is not None and declared and not padded and is_relocatable(op.macro_name):
        _refuse_relocatable(
            preprocessor_data, op, 'needs a `pad` right before its call: the pool places it at that alignment'
        )
    op = op.eval_new(params_dict)
    next_macro_path = _sub_path(labels_prefix, f"{op.code_position.short_str()}:{op.macro_name}")
    with preprocessor_data.prepare_macro_call(op):
        resolve_macro_aux(preprocessor_data, op.macro_name, op.arguments, next_macro_path)
    if moving:
        assert mover is not None
        mover.end()


def _expand_rep(
    preprocessor_data: PreprocessorData, op: RepCall, params_dict: Dict[str, Expr], labels_prefix: str
) -> None:
    """Expand a rep: its macro, once per iteration."""
    if preprocessor_data.mover is not None and is_relocatable(op.macro_name):
        _refuse_relocatable(
            preprocessor_data, op, 'is called by rep: each table needs its own `pad` right before its call'
        )
    # Make the rep iterator hygienic: rename it (and its references in the rep's arguments)
    # to a per-expansion-unique name BEFORE substituting params/@-labels, so a caller label
    # named like the iterator (e.g. `d`, `i`) can't be captured by it. The `:rep:` marker
    # keeps it distinct from any @-label global name (`labels_prefix---<name>`, no `:`).
    hygienic_iterator = _sub_path(labels_prefix, f"{op.code_position.short_str()}:rep:{op.iterator_name}")
    op = op.rename_iterator(hygienic_iterator)
    op = op.eval_new(params_dict)
    times = op.repeat_times  # (get_rep_times replaces it with its value)
    rep_times = get_rep_times(op, preprocessor_data)
    preprocessor_data.validate_evaluated(times, rep_times, f'the count of the rep at {op.code_position}')
    if rep_times == 0:
        return
    next_macro_path = _sub_path(labels_prefix, f"{op.code_position.short_str()}:rep{{}}:{op.macro_name}")
    with preprocessor_data.prepare_macro_call(op):
        for i in range(rep_times):
            op.current_index = i
            resolve_macro_aux(preprocessor_data, op.macro_name, op.calculate_arguments(i), next_macro_path.format(i))


def _expand_segment(preprocessor_data: PreprocessorData, op: Segment) -> None:
    next_segment_start = get_next_segment_start(op, preprocessor_data)
    preprocessor_data.validate_evaluated(
        op.start_address, next_segment_start, f'the address of the segment at {op.code_position}'
    )
    preprocessor_data.insert_segment(next_segment_start)


def _expand_reserve(preprocessor_data: PreprocessorData, op: Reserve) -> None:
    reserved_bits_size = get_reserved_bits_size(op, preprocessor_data)
    preprocessor_data.validate_evaluated(
        op.reserved_bit_size, reserved_bits_size, f'the size of the reserve at {op.code_position}'
    )
    preprocessor_data.insert_reserve(reserved_bits_size)


def resolve_macro_aux(
    preprocessor_data: PreprocessorData,
    macro_name: MacroName,
    args: Iterable[Expr],
    labels_prefix: str,
    top_level: Optional[TopLevelTracker] = None,
) -> None:
    """
    recursively unwind the current macro into a serialized stream of ops and add them to the result_ops-queue.
    also add every label's value to the labels-dictionary. both saved in preprocessor_data.
    @param preprocessor_data: maintains the preprocessor "global" data structures
    @param macro_name: the name of the macro to unwind
    @param args: the arguments for the macro to unwind
    @param labels_prefix: The prefix for all labels defined in this macro
    @param top_level: given for the top-level macro only: it is told before each of its ops is expanded
    """
    init_curr_address = preprocessor_data.curr_address
    current_macro = preprocessor_data.macros[macro_name]
    mover = preprocessor_data.mover
    dollar_ops = None if mover is None else mover.entering(current_macro)
    params_dict = get_params_dictionary(current_macro, args, labels_prefix)
    preprocessor_data.insert_macro_start_label(labels_prefix, current_macro.code_position)

    ops = current_macro.ops
    op_bits = 2 * preprocessor_data.memory_width
    # with a table pool: the relocatable call that the last `pad` aligns, and whether its table is moving to the pool
    table_call: Optional[int] = None
    table_moves = False

    for op_index, op in enumerate(ops):
        if top_level is not None:
            top_level.about_to_expand(op_index)

        if isinstance(op, Label):
            preprocessor_data.insert_label(op.eval_name(params_dict), op.code_position)

        elif isinstance(op, (FlipJump, WordFlip)):
            # Most ops are these, so they are expanded right here, straight into the compact stream: no _expand_*
            # call, and no FlipJump/WordFlip object.
            preprocessor_data.curr_address += op_bits
            params_dict['$'] = Expr(preprocessor_data.curr_address)
            if dollar_ops and op_index in dollar_ops:
                assert mover is not None
                mover.dollar(dollar_ops[op_index], labels_prefix, op_index, op.code_position, params_dict)
            if isinstance(op, FlipJump):
                preprocessor_data.emit_target.add_flip_jump(op.flip, op.jump, op.code_position, params_dict)
            else:
                preprocessor_data.emit_target.add_word_flip(
                    op.word_address, op.flip_value, op.return_address, op.code_position, params_dict
                )
            del params_dict['$']

        elif isinstance(op, Pad):
            table_call, table_moves = _expand_pad(preprocessor_data, ops, op_index, params_dict, labels_prefix)

        elif isinstance(op, MacroCall):
            padded = op_index == table_call
            _expand_macro_call(preprocessor_data, op, params_dict, labels_prefix, padded, padded and table_moves)

        elif isinstance(op, RepCall):
            _expand_rep(preprocessor_data, op, params_dict, labels_prefix)

        elif isinstance(op, Segment):
            _expand_segment(preprocessor_data, op.eval_new(params_dict))

        elif isinstance(op, Reserve):
            _expand_reserve(preprocessor_data, op.eval_new(params_dict))

        elif isinstance(op, Assert):
            tree, where = preprocessor_data.curr_tree, f'the assert at {op.code_position}'
            condition = op.condition.eval_new(params_dict)
            try:
                holds = condition.exact_eval(preprocessor_data.labels)
            except FlipJumpExprException as e:
                macro_resolve_error(tree, f"Can't evaluate the condition of {where}.", orig_exception=e)
            preprocessor_data.validate_evaluated(condition, holds, f'the condition of {where}')
            if not holds:  # (inside a macro the call trace says where; at the top level, the assert's own place)
                macro_resolve_error(tree, op.message if tree else f'{op.message}  ({where})', kind='Assertion')

        else:
            macro_resolve_error(preprocessor_data.curr_tree, f"Can't assemble this opcode - {str(op)}")

    preprocessor_data.register_macro_code_size(labels_prefix, init_curr_address)


def resolve_macros(
    memory_width: int,
    macros: Dict[MacroName, Macro],
    *,
    show_statistics: bool = False,
    max_recursion_depth: int = DEFAULT_MAX_MACRO_RECURSION_DEPTH,
    save_debug_labels: bool = True,
    table_pool: Optional[TablePool] = None,
    on_progress: Optional[Callable[[float], None]] = None,
    consume_main: bool = False,
) -> Tuple[OpsQueue, LabelsDict]:
    """
    unwind the macro tree to a serialized-queue of ops,
    and creates a dictionary from label's name to its address.
    @param memory_width: the memory-width
    @param macros: parser's result; the dictionary from the macro names to the macro declaration
    @param show_statistics: if True then prints the macro-usage statistics
    @param max_recursion_depth: The compiler supports macros that recursively uses other macros,
    up to the specified recursion depth.
    @param table_pool: if given, move the declared tables (see relocatable_call, TablePool)
    @param save_debug_labels: record the `...---:start:` macro-start labels (only the debugging file reads them)
    @param on_progress: if given, called with the expansion's progress (a fraction in [0, 1))
    @param consume_main: the caller won't use `macros` again, so the top-level ops are freed as they expand
    @return: tuple of the queue of ops, and the labels' dictionary
    """
    preprocessor_data = PreprocessorData(
        memory_width, macros, max_recursion_depth, save_debug_labels=save_debug_labels, table_pool=table_pool
    )
    top_level = TopLevelTracker(macros[INITIAL_MACRO_NAME].ops, consume_main, on_progress)
    resolve_macro_aux(preprocessor_data, INITIAL_MACRO_NAME, INITIAL_ARGS, INITIAL_LABELS_PREFIX, top_level)

    preprocessor_data.finish(show_statistics)
    result = preprocessor_data.get_result_ops_and_labels()
    # The mover refers back to the data. Unlinked, both are freed by reference counting alone (the assembler runs
    # with the cyclic collector off).
    preprocessor_data.mover = None
    return result
