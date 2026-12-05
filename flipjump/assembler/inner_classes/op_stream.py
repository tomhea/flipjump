"""
The compact op stream: the ops the preprocessor (macro resolve) emits and labels-resolve reads, in ~17-60 bytes an
op.

    kinds: bytearray        - one byte per op: its kind (FJ, FJ_POS, WFLIP, PAD, OBJ, FJ_PACKED below)
    vals:  array('q')       - the ops' slots, in order (each kind below lists its slots)
    refs:  list             - what a slot cannot hold as a number: a label name, an Expr, a CodePosition, a
                              NewSegment / ReserveBits. All the streams of one preprocessor share it.

An operand slot is either a literal (0 <= v < 2**63) or ~((r << 2) | tag), which points at refs[r]. The tag says how
to evaluate it: TAG_LABEL is labels[name], TAG_LABEL_PLUS is labels[name] plus the next slot, and TAG_EXPR is
expr.exact_eval(labels).

An operand is folded into a literal only when its value is final: an int, or one declared label plus integer
constants. So a folded value is always the one its Expr would evaluate to. An op with a deferred (not yet literal)
operand keeps its CodePosition, for labels-resolve's error messages.

Only this module reads the slots: OpStream.walk hands each op over with its operands' values, and iter_ops rebuilds
the ops as objects.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from operator import length_hint
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

from flipjump.assembler.inner_classes.expr import Expr
from flipjump.assembler.inner_classes.ops import CodePosition, FlipJump, NewSegment, Padding, ReserveBits, WordFlip

if TYPE_CHECKING:  # only for type hints: offset_guard.py imports this module, so a real import would be circular
    from flipjump.assembler.inner_classes.offset_guard import OffsetGuard

# op kinds. Slots per kind:
FJ = 0  # flip, jump - both literal
FJ_POS = 1  # flip, jump (operands, at least one deferred), the ref of the op's CodePosition
WFLIP = 2  # word_address, flip_value, return_address (operands), the ref of the op's CodePosition
PAD = 3  # ops_count
OBJ = 4  # ref to a NewSegment / ReserveBits (mutable: NewSegment's wflip address is patched later)
# flip << PACKED_JUMP_BITS | jump, both literal: the common op, in one slot instead of two. It packs by the values'
# size, not by the memory width: any op whose jump is below 2**32 and whose flip is below 2**31 fits the slot's 63
# bits (at any width, that is every op of a program under 2 Gbit). Other ops take two slots.
FJ_PACKED = 5

PACKED_JUMP_BITS = 32
PACKED_JUMP_MAX = (1 << PACKED_JUMP_BITS) - 1
PACKED_JUMP_MASK = PACKED_JUMP_MAX
PACKED_FLIP_MAX = (1 << (63 - PACKED_JUMP_BITS)) - 1

TAG_LABEL = 0
TAG_LABEL_PLUS = 1
TAG_EXPR = 2

# a slot is a signed 64-bit number: a literal is a value below 2**63 (a bigger one is kept as an Expr, at any width)
LITERAL_MAX = (1 << 63) - 1
CONST_MIN = -(1 << 63)

# The kinds of a wflip's value (see BinaryData.pinned_value): a number, an address (a label plus a constant), or a
# value computed from labels.
VALUE_NUMBER, VALUE_ADDRESS, VALUE_COMPUTED = 0, 1, 2

_ADD_SUB = ('+', '-')


_NO_PARAMS: Dict[str, Expr] = {}


def linear_sum(expr: Expr, params: Dict[str, Expr] = _NO_PARAMS) -> Optional[Tuple[Optional[str], int]]:
    """Return `(label, constant)` if `expr` is one label plus integer constants (using only + and -), else None.
    The label is None when `expr` names no label.

    With `params` (a macro's arguments), return linear_sum(expr.eval_new(params)) without building the substituted
    tree. It may then return None where the substituted tree is a linear sum; the caller falls back to eval_new (and
    gets its errors)."""
    value: Any = expr.value
    if value.__class__ is int:
        return None, value
    if value.__class__ is str:
        substitute = params.get(value)
        if substitute is None:
            return value, 0
        return _linear_memo(substitute)
    op, args = value
    if len(args) != 2 or op not in _ADD_SUB:
        return None
    left = linear_sum(args[0], params)
    if left is None:
        return None
    right = linear_sum(args[1], params)
    if right is None:
        return None
    if op == '+':
        if left[0] is not None and right[0] is not None:
            return None
        return (left[0] if left[0] is not None else right[0]), left[1] + right[1]
    if right[0] is not None:  # `c - x` / `x - y`: not a +1 coefficient
        return None
    return left[0], left[1] - right[1]


LinearPart = Tuple[Dict[str, int], int]


def linear_parts(expr: Expr) -> List[LinearPart]:
    """Return every maximal linear sum in `expr` (+, - and * by a number) that names a label.
    A linear `expr` like `b - a` is one part; otherwise its linear sub-sums are the parts, like `L + 15*dw` in
    `(L + 15*dw) | 0`. A label whose coefficients cancel (`a - a`) is left out. `c ? a : b` whose condition is a number
    is `a` or `b`: the other is never evaluated.
    Returns: `[({label: coefficient}, constant), ...]`"""
    parts: List[LinearPart] = []

    def collect(side: Optional[LinearPart]) -> None:
        if side is not None and side[0]:
            parts.append(side)

    def linear(node: Expr) -> Optional[LinearPart]:
        value: Any = node.value
        if value.__class__ is int:
            return {}, value
        if value.__class__ is str:
            return {value: 1}, 0
        op, args = value
        if op == '?:' and args[0].value.__class__ is int:
            return linear(args[1] if args[0].value else args[2])
        if len(args) == 2 and op in ('+', '-', '*'):
            left, right = linear(args[0]), linear(args[1])
            if left is not None and right is not None:
                if op != '*':
                    sign = 1 if op == '+' else -1
                    coefficients = dict(left[0])
                    for label, coefficient in right[0].items():
                        coefficients[label] = coefficients.get(label, 0) + sign * coefficient
                    return {label: c for label, c in coefficients.items() if c}, left[1] + sign * right[1]
                if not left[0] or not right[0]:
                    factor, scaled = (left[1], right) if not left[0] else (right[1], left)
                    return {label: c * factor for label, c in scaled[0].items() if c * factor}, scaled[1] * factor
            collect(left)
            collect(right)
            return None
        for arg in args:
            collect(linear(arg))
        return None

    collect(linear(expr))
    return parts


# A cache of linear sums for macro arguments: an argument like `va + 2*dw` is named by many ops of its expansion.
# Keyed by the Expr object (hashed by identity; the key keeps it alive). Cleared when it gets too big.
_LINEAR_MEMO: Dict[Expr, Optional[Tuple[Optional[str], int]]] = {}
_LINEAR_MEMO_LIMIT = 1 << 16
_MISSING: Any = object()


def _linear_memo(expr: Expr) -> Optional[Tuple[Optional[str], int]]:
    value: Any = expr.value
    if value.__class__ is int:
        return None, value
    if value.__class__ is str:
        return value, 0
    linear = _LINEAR_MEMO.get(expr, _MISSING)
    if linear is _MISSING:
        if len(_LINEAR_MEMO) >= _LINEAR_MEMO_LIMIT:
            _LINEAR_MEMO.clear()
        linear = _LINEAR_MEMO[expr] = linear_sum(expr)
    return linear  # type: ignore[no-any-return]


# OpStream.walk reports its progress once per this many ops
PROGRESS_CHUNK = 1 << 16


@dataclass(slots=True, eq=False)
class OpHandlers:
    """What OpStream.walk hands each op to, with its operands' values."""

    flip_jump: Callable[[int, int], None]  # (flip, jump)
    # (word_address, flip_value, value_ref, return_address). value_ref is None if the value was a literal, else what
    # OpStream.value_kind, label_address and computed_value read the value's kind and parts from.
    word_flip: Callable[[int, int, Optional[int], int], None]
    padding: Callable[[int], None]  # (ops_count)
    segment: Callable[[Union[NewSegment, ReserveBits]], None]  # a NewSegment or a ReserveBits
    progress: Optional[Callable[[float], None]] = None  # called every PROGRESS_CHUNK ops, with the share walked
    # Called with an op's exception and the op's index, when the op fails. It may raise an exception of its own
    # instead; otherwise the walk raises the op's exception.
    failed: Optional[Callable[[Exception, int], None]] = None


def _ignore(*_: Any) -> None:
    pass


# the handlers of the ops that OpStream.walk reads but does not hand over (the ops before its start_op)
_SKIPPED = OpHandlers(_ignore, _ignore, _ignore, _ignore)


@dataclass(slots=True, eq=False)
class OpStream:
    """an ordered stream of last-phase ops, stored compactly (see the module docstring)"""

    refs: List[Any]  # the reference list, shared by every stream of one preprocessor
    labels: Dict[str, int]  # the preprocessor's labels. An operand that names a declared label is folded into a literal
    # The table pool's OffsetGuard, or None if there is no pool. It checks every operand folded here that names a label.
    # With a guard, a wflip value that names a label is never folded, so the pool can still tell an address from a
    # number.
    guard: Optional[OffsetGuard] = None
    kinds: bytearray = field(default_factory=bytearray, init=False)
    vals: 'array[int]' = field(default_factory=lambda: array('q'), init=False)

    def __len__(self) -> int:
        return len(self.kinds)

    # ---- writing ----

    def _operand(self, expr: Expr, is_address: bool = True) -> bool:
        """Append `expr`'s slots. Return True if it is deferred (not a literal). `is_address` is False for a wflip's
        value."""
        value: Any = expr.value
        vals = self.vals
        if value.__class__ is int:
            if 0 <= value <= LITERAL_MAX:
                vals.append(value)
                return False
        elif value.__class__ is str:
            if self.guard is not None and value in self.guard.watched:
                self.guard.validate_label(value, 0)
            known = self.labels.get(value)
            if known is not None and 0 <= known <= LITERAL_MAX:
                vals.append(known)
                return False
            refs = self.refs
            vals.append(~(len(refs) << 2 | TAG_LABEL))
            refs.append(value)
            return True
        else:
            linear = linear_sum(expr)
            if linear is not None:
                name, const = linear
                if name is not None and self._label_plus(name, const):
                    return name not in self.labels
            if self.guard is not None:
                self.guard.validate_emitted(expr, is_address)
        refs = self.refs
        vals.append(~(len(refs) << 2 | TAG_EXPR))
        refs.append(expr)
        return True

    def _label_plus(self, name: str, const: int) -> bool:
        """Append the slots of `labels[name] + const`. Return False, appending nothing, if it does not fit in a slot."""
        vals = self.vals
        if self.guard is not None and (const or name in self.guard.watched):
            self.guard.validate_label(name, const)
        known = self.labels.get(name)
        if known is not None:
            if 0 <= known + const <= LITERAL_MAX:
                vals.append(known + const)
                return True
            return False
        if CONST_MIN <= const <= LITERAL_MAX:
            refs = self.refs
            if const == 0:
                vals.append(~(len(refs) << 2 | TAG_LABEL))
            else:
                vals.append(~(len(refs) << 2 | TAG_LABEL_PLUS))
                vals.append(const)
            refs.append(name)
            return True
        return False

    def _operand_with_params(self, expr: Expr, params: Dict[str, Expr], is_address: bool = True) -> bool:
        """Like `_operand(expr.eval_new(params), is_address)`, but faster: a +/- operand builds no Expr.
        This is the expansion's hot path, so the common shapes are handled one by one."""
        value: Any = expr.value
        if value.__class__ is str:
            substitute = params.get(value)
            if substitute is None:
                name, const = value, 0
            else:
                value = substitute.value
                if value.__class__ is int:
                    if 0 <= value <= LITERAL_MAX:
                        self.vals.append(value)
                        return False
                    return self._operand(substitute, is_address)
                if value.__class__ is str:
                    name, const = value, 0
                else:
                    linear = _linear_memo(substitute)
                    if linear is None:
                        return self._operand(substitute, is_address)
                    label, const = linear
                    if label is None:
                        return self._operand(substitute, is_address)
                    name = label
        elif value.__class__ is int:
            if 0 <= value <= LITERAL_MAX:
                self.vals.append(value)
                return False
            return self._operand(expr, is_address)
        else:
            linear = linear_sum(expr, params)
            if linear is None:
                return self._operand(expr.eval_new(params), is_address)
            label, const = linear
            if label is None:
                if 0 <= const <= LITERAL_MAX:
                    self.vals.append(const)
                    return False
                return self._operand(expr.eval_new(params), is_address)
            name = label
        if self.guard is not None and (const or name in self.guard.watched):
            self.guard.validate_label(name, const)
        known = self.labels.get(name)
        if known is not None:
            known += const
            if 0 <= known <= LITERAL_MAX:
                self.vals.append(known)
                return False
        elif CONST_MIN <= const <= LITERAL_MAX:
            refs = self.refs
            if const == 0:
                self.vals.append(~(len(refs) << 2 | TAG_LABEL))
            else:
                self.vals.append(~(len(refs) << 2 | TAG_LABEL_PLUS))
                self.vals.append(const)
            refs.append(name)
            return True
        return self._operand(expr.eval_new(params), is_address)

    def add_flip_jump(
        self, flip: Expr, jump: Expr, code_position: CodePosition, params: Dict[str, Expr] = _NO_PARAMS
    ) -> None:
        """Append a flip-jump op. With `params` (a macro's arguments), it is like
        `add_flip_jump(flip.eval_new(params), jump.eval_new(params))`, but faster: it doesn't build the substituted
        expressions."""
        deferred = self._operand_with_params(flip, params)
        deferred = self._operand_with_params(jump, params) or deferred
        self._end_flip_jump(deferred, code_position)

    def _end_flip_jump(self, deferred: bool, code_position: CodePosition) -> None:
        """End the flip-jump op whose operand slots were just appended: as FJ_POS (with its position) if an operand is
        deferred, else as a literal op."""
        if deferred:
            self.kinds.append(FJ_POS)
            self.vals.append(len(self.refs))
            self.refs.append(code_position)
        else:
            self._literal_flip_jump()

    def _end_word_flip(self, code_position: CodePosition) -> None:
        """End the wflip op whose three operands were just appended, with its position."""
        self.kinds.append(WFLIP)
        self.vals.append(len(self.refs))
        self.refs.append(code_position)

    def _literal_flip_jump(self) -> None:
        """End the flip-jump op whose two literal slots were just appended. Pack them into one FJ_PACKED slot if they
        fit."""
        vals = self.vals
        jump = vals[-1]
        flip = vals[-2]
        if flip <= PACKED_FLIP_MAX and jump <= PACKED_JUMP_MAX:
            vals.pop()
            vals[-1] = flip << PACKED_JUMP_BITS | jump
            self.kinds.append(FJ_PACKED)
        else:
            self.kinds.append(FJ)

    def add_word_flip(
        self,
        word_address: Expr,
        flip_value: Expr,
        return_address: Expr,
        code_position: CodePosition,
        params: Dict[str, Expr] = _NO_PARAMS,
    ) -> None:
        """Append a wflip op. With `params` (a macro's arguments), it is like `add_word_flip` with each operand's
        `eval_new(params)`, but faster: it mostly skips building the substituted expressions."""
        self._operand_with_params(word_address, params)
        if self.guard is not None:
            self._unfolded_value(flip_value.eval_new(params), self.guard)
        else:
            self._operand_with_params(flip_value, params, False)
        self._operand_with_params(return_address, params)
        self._end_word_flip(code_position)

    def _unfolded_value(self, expr: Expr, guard: OffsetGuard) -> None:
        """Append a wflip value's slots for a table pool: a value that names a label is never folded into a literal."""
        if not expr.all_unknown_labels():
            self._operand(expr)
            return
        guard.validate_emitted(expr)
        refs = self.refs
        if isinstance(expr.value, str):
            self.vals.append(~(len(refs) << 2 | TAG_LABEL))
            refs.append(expr.value)
        else:
            self.vals.append(~(len(refs) << 2 | TAG_EXPR))
            refs.append(expr)

    def add_padding(self, ops_count: int) -> None:
        self.kinds.append(PAD)
        self.vals.append(ops_count)

    def add_object(self, op: Union[NewSegment, ReserveBits]) -> None:
        self.kinds.append(OBJ)
        self.vals.append(len(self.refs))
        self.refs.append(op)

    def extend_slice(self, other: OpStream, op_start: int, val_start: int, op_end: int, val_end: int) -> None:
        """Append `other`'s ops [op_start, op_end), whose slots are other.vals[val_start:val_end]. Both streams must
        share `refs`."""
        assert other.refs is self.refs
        self.kinds += other.kinds[op_start:op_end]
        self.vals += other.vals[val_start:val_end]

    # ---- reading ----

    def first_object(self) -> Any:
        """the first op if it is an OBJ (the program's first NewSegment), else None"""
        if not self.kinds or self.kinds[0] != OBJ:
            return None
        return self.refs[self.vals[0]]

    def walk(
        self, handlers: OpHandlers, labels: Dict[str, int], guard: Optional[OffsetGuard] = None, start_op: int = 0
    ) -> None:
        """Hand every op from `start_op` on to `handlers`, in order, with its operands' values (now that every label
        is in `labels`). A table pool's `guard`, if given, checks the deferred operands (see deferred_value). The ops
        before `start_op` are read, but not handed over."""
        next_slot = iter(self.vals).__next__
        self._walk_ops(iter(self.kinds[:start_op]), next_slot, labels, _SKIPPED, None)
        for chunk_start in range(start_op, len(self.kinds), PROGRESS_CHUNK):
            chunk_end = min(chunk_start + PROGRESS_CHUNK, len(self.kinds))
            self._walk_chunk(chunk_start, chunk_end, next_slot, labels, handlers, guard)
            if handlers.progress is not None:
                handlers.progress(chunk_end / len(self.kinds))

    def _walk_chunk(
        self,
        start: int,
        end: int,
        next_slot: Callable[[], int],
        labels: Dict[str, int],
        handlers: OpHandlers,
        guard: Optional[OffsetGuard],
    ) -> None:
        """Walk the ops [start, end). If one fails, tell handlers.failed which op it is."""
        kinds = iter(self.kinds[start:end])
        try:
            self._walk_ops(kinds, next_slot, labels, handlers, guard)
        except Exception as error:
            if handlers.failed is not None:
                # The failed op is the last one `kinds` gave: its index is read off the iterator, so the hot loop
                # counts no ops.
                handlers.failed(error, end - length_hint(kinds) - 1)
            raise

    def _walk_ops(
        self,
        kinds: Iterator[int],
        next_slot: Callable[[], int],
        labels: Dict[str, int],
        handlers: OpHandlers,
        guard: Optional[OffsetGuard],
    ) -> None:
        """Read each op of `kinds` from `next_slot`, and hand it to `handlers`.
        The hot loop of labels-resolve: it runs for every op (twice with a table pool's pins). So it decodes each
        kind right here, in place: a literal operand costs no call, and an op costs one call (its handler) plus one
        per deferred operand (deferred_value)."""
        flip_jump, word_flip = handlers.flip_jump, handlers.word_flip
        padding, segment = handlers.padding, handlers.segment
        value_of, refs = self.deferred_value, self.refs
        for kind in kinds:
            if kind == FJ_POS:
                flip = next_slot()
                if flip < 0:
                    flip = value_of(~flip, next_slot, labels, guard)
                jump = next_slot()
                if jump < 0:
                    jump = value_of(~jump, next_slot, labels, guard)
                next_slot()  # the position
                flip_jump(flip, jump)
            elif kind == FJ_PACKED:
                packed = next_slot()
                flip_jump(packed >> PACKED_JUMP_BITS, packed & PACKED_JUMP_MASK)
            elif kind == WFLIP:
                word_address = next_slot()
                if word_address < 0:
                    word_address = value_of(~word_address, next_slot, labels, guard)
                flip_value = next_slot()
                value_ref = None
                if flip_value < 0:
                    value_ref = ~flip_value
                    flip_value = value_of(value_ref, next_slot, labels, guard, False)
                return_address = next_slot()
                if return_address < 0:
                    return_address = value_of(~return_address, next_slot, labels, guard)
                next_slot()  # the position
                word_flip(word_address, flip_value, value_ref, return_address)
            elif kind == PAD:
                padding(next_slot())
            elif kind == FJ:
                flip_jump(next_slot(), next_slot())
            else:
                segment(refs[next_slot()])

    def keeps_position(self, op_index: int) -> bool:
        """Does the op at `op_index` keep its CodePosition (it has a deferred operand, or it is a wflip)?"""
        return self.kinds[op_index] in (FJ_POS, WFLIP)

    def deferred_value(
        self,
        encoded: int,
        next_slot: Callable[[], int],
        labels: Dict[str, int],
        guard: Optional[OffsetGuard] = None,
        is_address: bool = True,
    ) -> int:
        """Return the value of a deferred operand (its slot holds ~encoded), now that every label is in `labels`.
        `next_slot` reads the operand's second slot, if it has one. A table pool's `guard`, if given, checks the
        operand (see OffsetGuard.validate_expr)."""
        ref = self.refs[encoded >> 2]
        tag = encoded & 3
        if tag == TAG_LABEL:
            value = labels.get(ref)
            if value is None:
                return Expr(ref).exact_eval(labels)  # raises the Expr's own "Can't evaluate label"
            if guard is not None and ref in guard.stranded:
                guard.validate_offset(ref, value, 0)
            return value
        if tag == TAG_LABEL_PLUS:
            const = next_slot()
            value = labels.get(ref)
            if value is None:
                return Expr(ref).exact_eval(labels) + const  # raises, as above
            if guard is not None:
                guard.validate_offset(ref, value, const)
            return value + const
        value = ref.exact_eval(labels)
        if guard is not None:
            guard.validate_expr(ref, value, is_address)
        return value  # type: ignore[no-any-return]

    def value_kind(self, encoded: int) -> int:
        """Return the kind (a VALUE_*) of a wflip's deferred value (its slot holds ~encoded: walk's value_ref)."""
        if encoded & 3 != TAG_EXPR:
            return VALUE_ADDRESS
        value: Expr = self.refs[encoded >> 2]
        if not value.all_unknown_labels():
            return VALUE_NUMBER
        linear = linear_sum(value)
        return VALUE_ADDRESS if linear is not None and linear[0] is not None else VALUE_COMPUTED

    def label_address(self, encoded: int, labels: Dict[str, int]) -> int:
        """Return the address of the label that a VALUE_ADDRESS operand (its slot holds ~encoded) names."""
        label = self.refs[encoded >> 2]
        if encoded & 3 == TAG_EXPR:
            linear = linear_sum(label)
            label = None if linear is None else linear[0]
            assert label is not None  # a VALUE_ADDRESS expression is one label plus a constant
        address = labels.get(label)
        if address is None:
            return Expr(label).exact_eval(labels)  # raises the Expr's own "Can't evaluate label"
        return address

    def computed_value(self, encoded: int) -> Expr:
        """Return the expression of a VALUE_COMPUTED operand (its slot holds ~encoded)."""
        return self.refs[encoded >> 2]  # type: ignore[no-any-return]

    def rebuild_operand(self, slots: Iterator[int]) -> Expr:
        """Read the next operand's slots from `slots` and return its Expr (for messages and iteration)."""
        slot = next(slots)
        if slot >= 0:
            return Expr(slot)
        encoded = ~slot
        ref = self.refs[encoded >> 2]
        tag = encoded & 3
        if tag == TAG_LABEL:
            return Expr(ref)
        if tag == TAG_LABEL_PLUS:
            return Expr(('+', (Expr(ref), Expr(next(slots)))))
        return ref  # type: ignore[no-any-return]

    def iter_ops(self, start_op: int = 0) -> Iterator[Any]:
        """rebuild the ops as objects, from op `start_op` on (slow; for messages, debugging and tests).
        A literal FlipJump keeps no position: it is rebuilt with code_position None."""
        slots = iter(self.vals)
        refs = self.refs
        for index, kind in enumerate(self.kinds):
            if kind == FJ_PACKED:
                packed = next(slots)
                flip, jump = Expr(packed >> PACKED_JUMP_BITS), Expr(packed & PACKED_JUMP_MASK)
                op: Any = FlipJump(flip, jump, None)  # type: ignore[arg-type]
            elif kind == FJ:
                op = FlipJump(Expr(next(slots)), Expr(next(slots)), None)  # type: ignore[arg-type]
            elif kind == FJ_POS:
                flip = self.rebuild_operand(slots)
                jump = self.rebuild_operand(slots)
                op = FlipJump(flip, jump, refs[next(slots)])
            elif kind == WFLIP:
                word_address = self.rebuild_operand(slots)
                flip_value = self.rebuild_operand(slots)
                return_address = self.rebuild_operand(slots)
                op = WordFlip(word_address, flip_value, return_address, refs[next(slots)])
            elif kind == PAD:
                op = Padding(next(slots))
            else:
                op = refs[next(slots)]
            if index >= start_op:
                yield op

    def op_at(self, index: int) -> Any:
        """the op at `index`, rebuilt (slow: decodes the stream up to it)"""
        return next(self.iter_ops(index))
