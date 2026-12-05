"""
unit-tests for the assembler's table placement: TablePool (group the tables dispatched through one jump word into an
aligned block, so the arming wflip writes an index instead of an address), the declared tables (`__relocatable__`
macros) and the pin resolver (pins.resolve_pinned).

the property pinned throughout: a blocked program produces the SAME output as the inline one, in fewer ops - a table
is reached only by jump, so its address is free to choose.
"""

import collections
import dataclasses
import gc
import re
import tracemalloc
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

import pytest

import flipjump
import flipjump.assembler.preprocessor as preprocessor
import flipjump.assembler.inner_classes.table_pool as table_pool
from flipjump import assemble
from flipjump.assembler.inner_classes.pins import resolve_pinned
from flipjump.assembler.fj_parser import parse_macro_tree
from flipjump.assembler.inner_classes.expr import Expr
from flipjump.assembler.inner_classes.offset_guard import OffsetGuard
from flipjump.assembler.inner_classes.ops import MacroName, NewSegment
from flipjump.assembler.preprocessor import PreprocessorData, is_relocatable, resolve_macros
from flipjump.assembler.inner_classes.table_pool import (
    TablePool,
    DeferredTables,
    GroupCensus,
    PoolHotSite,
    PoolOptions,
    PoolReason,
    heat_key,
    reserved_below,
)
from flipjump.fjm.fjm_reader import Reader
from flipjump.interpreter import fjm_run
from flipjump.interpreter.io_devices.FixedIO import FixedIO
from flipjump.utils.constants import DEFAULT_MAX_MACRO_RECURSION_DEPTH
from flipjump.utils.exceptions import FlipJumpException, FlipJumpPreprocessorException
from flipjump.utils.functions import load_debugging_labels
from flipjump.utils.functions import get_file_tuples
from tests.unit.unit_utils import build_and_run, labels_off_their_ops, pool_stats, relocatable, sum_expr

W = 32
OP_BITS = 2 * W
POOL_BASE = 1 << 26  # above everything the programs below reach

XOR_PROGRAM = """
stl.startup_and_init_all
    hex.set 4, a, 0x1234
    hex.set 4, b, 0x5678
    rep(24, i) hex.xor 4, a, b
    hex.print_uint 4, a, 1, 1
    stl.loop
a: hex.vec 4
b: hex.vec 4
"""

CMP_PROGRAM = """
stl.startup_and_init_all
    hex.set 4, a, 0x00F5
    hex.set 4, b, 0x0031
    rep(6, i) hex.shl_bit 4, a
    rep(2, i) hex.shr_hex 4, a
    hex.mul 4, r, a, b
    hex.cmp 4, r, b, LT, EQ, GT
LT:
    hex.print_uint 4, r, 1, 1
    ;done
EQ:
    hex.print_uint 4, b, 1, 1
    ;done
GT:
    hex.print_uint 4, a, 1, 1
done:
    stl.loop
a: hex.vec 4
b: hex.vec 4
r: hex.vec 4
"""

# hex.input_hex's table has a `wflip` ENTRY (`flip3: wflip stl.IO+w, flip3, end`): the run of plain
# ops before it is not a table, and a pass that moves them away from it miscompiles every input
INPUT_PROGRAM = """
stl.startup_and_init_all
    hex.input b
    hex.print_uint 2, b, 1, 1
    stl.loop
b: hex.vec 2
"""

# `hex.xor e, d` arms d's jump word, so TablePool pins d; the pointer read of d then jumps
# through that word expecting `value*dw` and lands in the block instead of the decoder
POINTER_PROGRAM = """
stl.startup_and_init_all
    hex.set d, 6
    hex.xor e, d
    hex.set v, 0xD
    hex.xor_hex_from_ptr v, p
    hex.print_as_digit v, 1
    stl.loop
d: hex.hex
e: hex.hex
v: hex.hex
p: hex.vec w/4, d
"""

# bit.exact_xor's table ends in `dst;` - a fall-through into the next op - so it is not declared relocatable
FALL_THROUGH_PROGRAM = """
stl.startup_and_init_all
    rep(16, i) bit.xor a+i*dw, b+i*dw
    bit.print 8, a
    stl.loop
a: bit.vec 16, 0x4A4B
b: bit.vec 16, 0x0102
"""

# every hex digit appears once, so each shift reaches all 16 entries of both of its tables
SHIFT_PROGRAM = """
stl.startup_and_init_all
    hex.shl_bit 16, a
    hex.shr_bit 16, b
    hex.print_as_digit 16, a, 0
    hex.print_as_digit 16, b, 0
    stl.loop
a: hex.vec 16, 0xFEDCBA9876543210
b: hex.vec 16, 0xFEDCBA9876543210
"""

# `b` and `b+0` name one word through two expressions, so its groups come in aliased pairs
ALIAS_PROGRAM = """
stl.startup_and_init_all
    hex.set 4, a, 0x1234
    hex.set 4, b, 0x5678
    hex.xor 4, a, b
    hex.xor 4, a, b+0
    hex.print_uint 4, a, 1, 1
    stl.loop
a: hex.vec 4
b: hex.vec 4
"""

EXT_TABLE = """
def ext_table x @ end < ext_switch {
    wflip x+w, ext_switch, x
    pad 16
    ext_table.__relocatable__.table ext_switch, end
  end:
    wflip x+w, ext_switch
}
""" + relocatable('ext_table', 'switch, end', 'switch', '    ;end\n' * 16)
# an expression the expansion evaluates names a table's label: its address is unknown until the expansion ends
EXPANSION_TIME_TEMPLATE = EXT_TABLE + """
def nothing {
    ;$
}
stl.startup_and_init_all
    hex.set x, 5
    ext_table x
{CODE}
    hex.print_as_digit x, 0
    stl.loop
x: hex.hex
{DATA}
"""
# case: (code, data)
EXPANSION_TIME_CASES = {
    'rep': ('    rep(ext_switch - ext_switch + 1, i) nothing', ''),
    'pad': ('    ;pad_end\n    pad ext_switch - ext_switch + 4\n  pad_end:', ''),
    'segment': ('', 'segment ext_switch - ext_switch + 0x100000'),
    'reserve': ('', 'reserve ext_switch - ext_switch + dw'),
}
# two words that name ext_switch, an unplaced table's label, when the pool is sized
ALIAS_DEFERRED_PROGRAM = (
    EXT_TABLE
    + """
def disp word @ switch, end {
    wflip word, switch, end
    pad 16
    disp.__relocatable__.table switch, end
  end:
    wflip word, switch
}
"""
    + relocatable('disp', 'switch, end', 'switch', '    ;end\n' * 16)
    + """
stl.startup_and_init_all
    hex.set x, 5
    ext_table x
    hex.print_as_digit x, 0
    stl.loop
    disp ext_switch+0+32
    disp ext_switch+32
x: hex.hex
"""
)


# --- helpers ---


def _pool_segments(fjm_path: Path, memory_width: int = W) -> List[int]:
    """the word addresses of the segments that landed in the pool"""
    reader = Reader(fjm_path)
    return [s.segment_start for s in reader.memory_segments if s.segment_start * memory_width >= POOL_BASE]


def _laid_out(width_hist: Dict[str, Dict[int, int]], **kwargs: Any) -> TablePool:
    """a pool with the blocks of this census laid out, as place_deferred lays them out"""
    pool = TablePool(W, POOL_BASE, **kwargs)
    for group, hist in width_hist.items():
        pool.census.groups[group] = GroupCensus(
            Expr(group), dict(hist)
        )  # the group's word, as the expansion records it
    pool.lay_out_blocks({group: dict(hist) for group, hist in width_hist.items()})
    return pool


def _blocked(pool: TablePool) -> Set[str]:
    """the groups that got a block"""
    return {group for group, block in pool.blocks.items() if block.base is not None}


def _base(pool: TablePool, group: str) -> int:
    base = pool.blocks[group].base
    assert base is not None
    return base


def _uniform(counts: Dict[str, int], **kwargs: Any) -> TablePool:
    """_laid_out with every table 16 ops wide"""
    return _laid_out({group: {16: count} for group, count in counts.items()}, **kwargs)


def _reserve(pool: TablePool, width: int = 16, group: str = 'g', site: str = '') -> Optional[int]:
    return pool._slot_in_block(group, max(width, 16), site)  # (every table here follows a `pad 16`)


def _place(pool: TablePool, sites: List[str], width: int = 16) -> Dict[str, int]:
    """{site path: slot index} for tables of `width` ops placed in this order, all in group 'g'"""
    base = _base(pool, 'g')
    out = {}
    for site in sites:
        address = _reserve(pool, width, site=site)
        assert address is not None
        out[site] = (address - base) // (16 * OP_BITS)
    return out


def expand_labels(source: str, tmp_path: Path, pool: Optional[TablePool], name: str = 'p') -> Dict[str, int]:
    """the labels of `source` expanded with the stl and `pool` (macro expansion only)"""
    fj_path = tmp_path / f'{name}.fj'
    fj_path.write_text(source)
    macros = parse_macro_tree(get_file_tuples([str(fj_path)]), W, True)
    _, labels = resolve_macros(W, macros, table_pool=pool, save_debug_labels=False)
    return labels


# --- declared tables: one expansion of a `__relocatable__` macro is one table ---

# `go x` arms x's word and dispatches to its declared table; {PAD} is the pad before the call, {CALL} the
# call, {TABLE} the table's declaration
DECLARED_TEMPLATE = """
def go x @ switch, end {
    wflip x+w, switch, x
{PAD}
{CALL}
  end:
    wflip x+w, switch
}
{TABLE}
stl.startup_and_init_all
    hex.set x, 2
    go x
    hex.print_as_digit x, 0
    stl.loop
x: hex.hex
"""
DECLARED_PARTS = {
    '{PAD}': '    pad 4',
    '{CALL}': '    go.__relocatable__.table switch, end',
    '{TABLE}': relocatable('go', 'switch, end', 'switch', '    ;end\n' * 4),
}
# {case: (the part it changes, to what, the error it is refused with when a pool is on)}
DECLARED_ERRORS = {
    'uses $': ('{TABLE}', relocatable('go', 'switch, end', 'switch', '    ;end\n    ;end\n    ;$\n    ;end\n'), '`$`'),
    'falls through': ('{TABLE}', relocatable('go', 'switch, end', 'switch', '    ;end\n' * 3 + '    end;\n'), '`$`'),
    'no pad': ('{PAD}', '', 'needs a `pad`'),
    'late start label': (
        '{TABLE}',
        'ns go {\n    ns __relocatable__ {\n        def table switch, end {\n            ;end\n          switch:\n'
        + '    ;end\n' * 3
        + '        }\n    }\n}\n',
        'start label',
    ),
    'not only ops': (
        '{TABLE}',
        relocatable('go', 'switch, end', 'switch', '    ;end\n' * 3 + '    wflip end, 1, end\n'),
        'only',
    ),
    'called by rep': ('{CALL}', '    rep(1, i) go.__relocatable__.table switch, end', 'rep'),
}


def _declared(**changes: str) -> str:
    source = DECLARED_TEMPLATE
    for part, text in {**DECLARED_PARTS, **changes}.items():
        source = source.replace(part, text)
    return source


def test_a_relocatable_is_a_macro_whose_innermost_namespace_is_relocatable() -> None:
    assert is_relocatable(MacroName('hex.exact_xor.__relocatable__.table', 6))
    assert is_relocatable(MacroName('__relocatable__.table'))
    assert not is_relocatable(MacroName('hex.exact_xor', 5))
    assert not is_relocatable(MacroName('__relocatable__.inner.table'))  # not the innermost namespace


def test_a_declared_table_moves_and_the_program_runs_the_same(tmp_path: Path) -> None:
    reference, _, _ = build_and_run(_declared(), tmp_path, None, name='inline')
    assert reference == b'2'
    output, _, fjm_path = build_and_run(_declared(), tmp_path, TablePool(W, POOL_BASE))
    assert output == reference and _pool_segments(fjm_path)


def test_a_moved_table_holds_the_ops_its_declaration_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """a declared table holds only labels and `a;b` ops, so its expansion is the ops relocatable_call counts
    (TableMover.end asserts it). The control: a miscount is caught."""
    labels = expand_labels(_declared(), tmp_path, TablePool(W, POOL_BASE))
    assert any(address >= POOL_BASE for address in labels.values())
    counted = preprocessor.relocatable_call

    def miscounted(*args: Any) -> Any:
        table = counted(*args)
        return None if table is None else table._replace(table_ops=table.table_ops + 1)

    monkeypatch.setattr(preprocessor, 'relocatable_call', miscounted)
    with pytest.raises(AssertionError):
        expand_labels(_declared(), tmp_path, TablePool(W, POOL_BASE))


def _refused_with_a_pool_on_only(tmp_path: Path, source: str, message: str) -> None:
    fj_path = tmp_path / 'p.fj'
    fj_path.write_text(source)
    with pytest.raises(FlipJumpPreprocessorException, match=re.escape(message)):
        assemble(
            [fj_path], tmp_path / 'pooled.fjm', memory_width=W, show_progress=False, table_pool=TablePool(W, POOL_BASE)
        )
    # with the pool off nothing is checked and nothing changes
    assemble([fj_path], tmp_path / 'plain.fjm', memory_width=W, show_progress=False)


@pytest.mark.parametrize('case', sorted(DECLARED_ERRORS))
def test_a_declared_table_that_breaks_a_rule_is_refused_with_a_pool_on(tmp_path: Path, case: str) -> None:
    part, text, message = DECLARED_ERRORS[case]
    _refused_with_a_pool_on_only(tmp_path, _declared(**{part: text}), message)


# {case: (the parts it changes, the error it is refused with when a pool is on)}
DECLARED_ERRORS_IN_TWO_PARTS = {
    'no start label': (
        {
            '{CALL}': '  switch:\n    go.__relocatable__.table',
            '{TABLE}': 'ns go {\n    ns __relocatable__ {\n        def table {\n'
            + '    ;0\n' * 4
            + '        }\n    }\n}\n',
        },
        'needs its start label as its first argument',
    ),
    'no op': (
        {'{CALL}': '    go.__relocatable__.table switch', '{TABLE}': relocatable('go', 'switch', 'switch', '')},
        'holds no op',
    ),
    'mixed labels': (
        {'{TABLE}': relocatable('go', 'switch, end', 'switch', '    ;end\n' * 3 + '    ;end+switch-switch\n')},
        'mixes its own labels with others',
    ),
}


@pytest.mark.parametrize('case', sorted(DECLARED_ERRORS_IN_TWO_PARTS))
def test_a_declared_table_with_no_start_label_no_op_or_mixed_labels_is_refused(tmp_path: Path, case: str) -> None:
    changes, message = DECLARED_ERRORS_IN_TWO_PARTS[case]
    _refused_with_a_pool_on_only(tmp_path, _declared(**changes), message)


# --- resolve_pinned ---


def test_resolve_pinned_resolves_each_word_once_labels_are_known() -> None:
    pinned, conflicts = resolve_pinned({sum_expr('x', 32): 0x1000, Expr('y'): 0x2000}, {'x': 4096, 'y': 8192}, 32)
    assert pinned == {4128: 0x1000, 8192: 0x2000} and conflicts == 0


def test_resolve_pinned_drops_both_pins_of_an_aliased_word() -> None:
    # `(x + 32)` and `(x + w)` are different expressions naming one word; either base is wrong
    # for the other block, so the word is left un-pinned (the full address is then written)
    words = {sum_expr('x', 32): 0x1000, sum_expr('x', 'w'): 0x2000}
    pinned, conflicts = resolve_pinned(words, {'x': 4096, 'w': 32}, 32)
    assert pinned == {} and conflicts == 1


def test_resolve_pinned_keeps_an_alias_with_one_base() -> None:
    words = {sum_expr('x', 32): 0x1000, sum_expr('x', 'w'): 0x1000}
    pinned, conflicts = resolve_pinned(words, {'x': 4096, 'w': 32}, 32)
    assert pinned == {4128: 0x1000} and conflicts == 0


def test_resolve_pinned_skips_the_runtime_words_and_unresolvable_ones() -> None:
    pinned, _ = resolve_pinned({Expr(64): 0x1000, Expr('missing'): 0x2000, Expr('z'): 0x3000}, {'z': 1 << 20}, 32)
    assert pinned == {1 << 20: 0x3000}


@pytest.mark.parametrize('memory_width', [8, 16, 32, 64, 128, 1024])
def test_the_runtimes_words_are_reserved_at_every_width(memory_width: int) -> None:
    # G3: stl.IO is op 1, bits [2w, 4w) - the output flips at 2w and 2w+1, the input bit at 3w+#w (fjm_run's
    # _handle_output and _handle_input) - and reserved_below covers exactly the first op and it, at every width
    w = memory_width
    assert 2 * w <= 2 * w + 1 < 4 * w and 2 * w <= 3 * w + w.bit_length() < 4 * w
    assert reserved_below(w) == 4 * w
    words = {Expr(3 * w): 0x1000, Expr(5 * w): 0x2000}  # the IO op's jump word, and the next op's
    assert resolve_pinned(words, {}, w) == ({5 * w: 0x2000}, 0)


def test_resolve_pinned_leaves_a_raw_word_unpinned() -> None:
    words = {Expr('a'): 1, Expr('b'): 2, Expr('c'): 3}
    labels = {'a': 4096, 'b': 8192, 'c': 8192 + 4 * W}
    pinned, _ = resolve_pinned(
        words, labels, W, unpinned_cells=[(0, 64), (8192, 8192 + 4 * W)]
    )  # c starts where b ends
    assert pinned == {4096: 1, 8192 + 4 * W: 3}


def test_the_unpinned_cells_are_address_ranges() -> None:
    # a label alone runs to the next label (the last one: to the pool); (label, ops) runs `ops` ops; cells that
    # overlap are joined; a label the program does not define is skipped and listed
    labels = {'a': 4096, 'b': 4096 + 3 * W, 'c': 8192, 'z': 1 << 20}
    pool = TablePool(W, POOL_BASE, pin_all_but=['a', ('c', 2), ('c', 1), 'z', 'missing'])
    cells, missing = pool.unpinned_cells(labels)
    assert cells == [(4096, 4096 + 3 * W), (8192, 8192 + 4 * W), (1 << 20, POOL_BASE)]
    assert missing == ['missing']
    assert (
        TablePool(W, POOL_BASE).unpinned_cells(labels)
        == ([], [])
        == TablePool(W, POOL_BASE, pin_all_but=[]).unpinned_cells(labels)
    )


def test_a_huge_raw_cell_costs_no_memory() -> None:
    labels = {'buffer': 4096, 'after': 4096 + (1 << 40)}
    cells, _ = TablePool(64, 1 << 50, pin_all_but=['buffer']).unpinned_cells(labels)
    assert cells == [(4096, 4096 + (1 << 40))]
    words = {Expr('inside'): 1 << 50, Expr('after'): 1 << 50}
    labels['inside'] = 4096 + (1 << 39)
    assert resolve_pinned(words, labels, 64, cells) == ({4096 + (1 << 40): 1 << 50}, 0)


# --- TablePool, on synthetic tables ---


def test_a_counted_table_joins_the_census_and_a_too_wide_one_stays_inline() -> None:
    pool = TablePool(W, POOL_BASE)
    word = Expr('g')
    assert [pool.count_table('g', word, 16, width) for width in (16, 16, 31)] == [None] * 3  # they leave the stream
    assert pool.count_table('g', word, 16, 40) == table_pool.PoolReason.TOO_WIDE  # wider than max_slot_ops (32)
    assert pool.count_table(None, None, 16, 16) == table_pool.PoolReason.NO_JUMP_WORD
    assert pool.census == {'g': GroupCensus(word, {16: 2, 31: 1, 40: 1})}


def test_a_table_of_one_op_stays_inline_whatever_its_pad() -> None:
    pool = TablePool(W, POOL_BASE)
    word = Expr('g')
    assert [pool.count_table('g', word, pad, 1) for pad in (1, 16)] == [table_pool.PoolReason.ONE_OP] * 2
    assert [pool.count_table('g', word, pad, 2) for pad in (2, 16)] == [None] * 2  # (shorter than its pad: it moves)
    assert pool.census == {'g': GroupCensus(word, {2: 1, 16: 1})}


# `go x` dispatches through x's word (it rests at 0) to its declared table of {OPS} ops, under a `pad {PAD}`
TABLE_OF_OPS_PROGRAM = """
def go x @ switch, end {
    wflip x+w, switch, x
    pad {PAD}
    go.__relocatable__.table switch, end
  end:
    wflip x+w, switch
}
{TABLE}
stl.startup
    go x
    stl.output 'A'
    stl.loop
x: ;0
"""


@pytest.mark.parametrize('pad, ops, moves', [(1, 1, False), (16, 1, False), (2, 2, True), (4, 2, True)])
def test_a_declared_table_of_one_op_stays_inline_and_the_program_runs_the_same(
    tmp_path: Path, pad: int, ops: int, moves: bool
) -> None:
    table = relocatable('go', 'switch, end', 'switch', '    ;end\n' * ops)
    source = TABLE_OF_OPS_PROGRAM.replace('{PAD}', str(pad)).replace('{TABLE}', table)
    pool = TablePool(W, POOL_BASE)
    assert build_and_run(source, tmp_path, pool)[0] == build_and_run(source, tmp_path, None, name='inline')[0] == b'A'
    assert (pool.moved, pool.kept_inline) == ((1, {}) if moves else (0, {table_pool.PoolReason.ONE_OP: 1}))


@pytest.mark.parametrize('pad, ops, slot_ops', [(16, 17, 32), (16, 31, 32), (16, 33, 64), (2, 31, 32)])
@pytest.mark.parametrize('pool_base', [POOL_BASE, table_pool.AFTER_PROGRAM])
def test_a_declared_table_longer_than_its_pad_moves_whole_to_a_slot_that_holds_it(
    tmp_path: Path, pad: int, ops: int, slot_ops: int, pool_base: Union[int, str]
) -> None:
    # every op of the table jumps to the next one, and the last one to `end`: the run passes through them all
    steps = [f'l{i}' for i in range(1, ops)]
    chain = ''.join(f'    ;{step}\n  {step}:\n' for step in steps) + '    ;end\n'
    table = relocatable('go', f'switch, end @ {", ".join(steps)}', 'switch', chain)
    source = TABLE_OF_OPS_PROGRAM.replace('{PAD}', str(pad)).replace('{TABLE}', table)
    pool = TablePool(W, pool_base)
    assert build_and_run(source, tmp_path, pool)[0] == build_and_run(source, tmp_path, None, name='inline')[0] == b'A'
    assert (pool.moved, pool.kept_inline) == (1, {})
    assert [site.slot_ops for site in pool.report.table_sites] == [slot_ops]


def test_a_block_hands_out_slots_and_pins_the_word() -> None:
    pool = _uniform({'g': 3})
    assert [_reserve(pool) for _ in range(3)] == [POOL_BASE + i * 16 * OP_BITS for i in range(3)]
    assert pool.blocks['g'].taken == {16: 3} and not pool.blocks['g'].broken
    assert pool.pinned_words() == {Expr('g'): POOL_BASE} or list(pool.pinned_words().values()) == [POOL_BASE]


def test_a_table_too_wide_for_any_slot_declines_and_breaks_the_group() -> None:
    pool = _laid_out({'g': {16: 2, 40: 1}})  # the 40-op table is too wide for a slot: the block keeps none for it
    assert pool.blocks['g'].sub_blocks == {16: (0, 2)} and _reserve(pool) == POOL_BASE
    assert _reserve(pool, 40) is None and pool.blocks['g'].broken
    assert pool.pinned_words() == {}  # a broken group is never pinned...
    pool.options = dataclasses.replace(pool.options, pin_incomplete_groups=True)
    assert list(pool.pinned_words().values()) == [POOL_BASE]  # ...unless the caller opts in


def test_where_the_blocks_do_not_fit_the_last_groups_get_none() -> None:
    # big (4 slots) and mid (3 tables, 4 slots) are laid out before small; in 8 slots of span only big keeps its
    # block: mid's 3 tables and small's 1 take 4 slots of the overflow region after it
    slot = 16 * OP_BITS
    assert _blocked(_uniform({'big': 4, 'mid': 3, 'small': 1}, pool_end=POOL_BASE + 9 * slot)) == {
        'big',
        'mid',
        'small',
    }
    pool = _uniform({'big': 4, 'mid': 3, 'small': 1}, pool_end=POOL_BASE + 8 * slot)
    assert _blocked(pool) == {'big'} and _base(pool, 'big') == POOL_BASE and pool.blocks['big'].bits == 4 * slot
    assert _reserve(pool, group='mid') is None and _reserve(pool, group='big') == POOL_BASE  # mid: the overflow
    # a hot group always keeps its block (small: 2 slots, with its rank), laid out first: the others give theirs up
    hot = _uniform({'big': 4, 'mid': 3, 'small': 1}, pool_end=POOL_BASE + 9 * slot, heat={'small': [('h', 0, 16)]})
    assert _blocked(hot) == {'small'}


def test_a_pool_too_small_for_its_tables_is_refused() -> None:
    for heat in (None, {'g': [('h', 0, 16)]}):
        with pytest.raises(FlipJumpPreprocessorException, match='has no room for its tables'):
            _uniform({'a': 1, 'g': 2}, pool_end=POOL_BASE + 16 * OP_BITS, heat=heat)


def test_the_runtime_words_are_never_relocated() -> None:
    # `stl.IO` is a LABEL, declared by stl.startup before any code dispatches through it, so the
    # guard sees it resolved; a program variable, declared after the code, is not resolvable yet
    pool = TablePool(W, POOL_BASE)
    data = PreprocessorData(W, {}, DEFAULT_MAX_MACRO_RECURSION_DEPTH, table_pool=pool)
    data.labels['stl.IO'] = 64
    assert data.mover is not None
    assert not data.mover.begin(16, '', 16, sum_expr('stl.IO', 32), 'T')
    assert pool.kept_inline == {table_pool.PoolReason.RUNTIME_WORD: 1} and not pool.census  # it stayed inline
    assert data.mover.begin(16, '', 16, sum_expr('x', 32), 'T')
    assert len(pool.census) == 1 and len(pool.kept_inline) == 1


def test_sparse_indices_use_the_cheapest_slots_of_a_spread_block() -> None:
    pool = _uniform({'g': 300}, spread_factor=2, spread_min_tables=256)
    assert [_reserve(pool) for _ in range(4)] == [POOL_BASE + i * 16 * OP_BITS for i in (0, 1, 2, 4)]


def test_width_buckets_give_each_width_its_own_sub_block() -> None:
    pool = _laid_out({'g': {16: 3, 64: 1}}, max_slot_ops=512)
    block = pool.blocks['g']
    assert block.sub_blocks == {64: (0, 1), 16: (64 * OP_BITS, 4)}
    assert block.bits == 2 * 64 * OP_BITS
    assert _reserve(pool, 40) == POOL_BASE
    assert _reserve(pool, 16) == POOL_BASE + 64 * OP_BITS
    assert _reserve(pool, 600) is None and block.broken


def test_blocks_are_laid_out_biggest_first() -> None:
    pool = _uniform({'small': 1, 'big': 8, 'mid': 2})
    assert [_base(pool, g) - POOL_BASE for g in ('big', 'mid', 'small')] == [0, 8 * 16 * OP_BITS, 10 * 16 * OP_BITS]


# --- pin protection: TablePool(heat=...) ---


def test_heat_key_strips_the_call_site_coordinates() -> None:
    assert heat_key('f13:l2210:sim.pass(3)---s2:l40:rep3:hex.exact_xor(5)') == 'sim.pass(3)---rep3:hex.exact_xor(5)'
    assert heat_key('((f13:l2210:sim.pass(3)---hp + 128) + 32)') == '((sim.pass(3)---hp + 128) + 32)'
    assert heat_key('(hex.tables.res + 32)') == '(hex.tables.res + 32)'


def test_hot_sites_get_the_cheapest_indices_whatever_the_encounter_order() -> None:
    sites = [f'f1:l{line}:cold' for line in range(5)] + ['f1:l9:hot']  # the hot table comes LAST
    assert _place(_uniform({'g': 6}), sites)['f1:l9:hot'] == 5  # encounter order: popcount 2
    hot = _uniform({'g': 6}, heat={'g': [('hot', 0, 16)]})
    placed = _place(hot, sites)
    assert placed['f1:l9:hot'] == 0  # its rank's index: popcount 0
    assert sorted(placed.values()) == [0, 1, 2, 3, 4, 5]  # the others take the next cheapest, once each


def test_hot_sites_rank_within_their_width_bucket() -> None:
    pool = _laid_out({'g': {16: 2, 64: 2}}, max_slot_ops=512, heat={'g': [('b', 0, 16), ('a', 0, 64)]})
    wide, narrow = 64 * OP_BITS, 16 * OP_BITS
    # each width holds its 2 tables plus its 1 reserved rank: 4 slots; the 64-op bucket comes first
    narrow_bucket = 4 * wide
    got = [_reserve(pool, width, site=site) for site, width in (('x', 64), ('a', 64), ('y', 16), ('b', 16))]
    assert [address - POOL_BASE for address in got] == [  # type: ignore[operator]
        wide,  # x: the rank after `a`'s
        0,  # a: the cheapest 64-op slot
        narrow_bucket + narrow,  # y: the rank after `b`'s
        narrow_bucket,  # b: the cheapest 16-op slot
    ]


def test_three_listed_sites_take_three_distinct_cheapest_indices() -> None:
    pool = _uniform({'g': 4}, heat={'g': [('a', 0, 16), ('b', 0, 16), ('c', 0, 16)]})
    # 4 tables + 3 reserved ranks -> 8 slots, cheapest first 0, 1, 2, 4, 3, ...
    assert _place(pool, ['f1:l1:c', 'f1:l2:x', 'f1:l3:b', 'f1:l4:a']) == {
        'f1:l1:c': 2,
        'f1:l2:x': 4,
        'f1:l3:b': 1,
        'f1:l4:a': 0,
    }


def test_a_listed_site_whose_width_changed_is_placed_as_unlisted() -> None:
    # `a` was profiled as a 16-op table and is now 64 ops wide; `c` is listed at 64 ops. Taking `a`'s
    # old rank in the 64-op width would put it in `c`'s slot.
    pool = _laid_out({'g': {64: 2, 16: 1}}, max_slot_ops=512, heat={'g': [('a', 0, 16), ('c', 0, 64)]})
    got = {
        site: _reserve(pool, width, site=f'f1:l{line}:{site}')
        for line, (site, width) in enumerate((('a', 64), ('c', 64), ('b', 16)))
    }
    assert got['a'] == POOL_BASE + 64 * OP_BITS  # unlisted in its new width: after `c`'s rank
    assert got['c'] == POOL_BASE


def test_occurrences_count_the_tables_that_decline() -> None:
    # the census saw both tables, so the heat list numbers the 16-op one as occurrence 1
    pool = _laid_out({'g': {40: 1, 16: 1}}, heat={'g': [('site', 1, 16)]})
    assert _reserve(pool, 40, site='f1:l1:site') is None  # too wide
    assert _reserve(pool, 16, site='f1:l2:site') == POOL_BASE  # its listed rank's index; the wide table took none


def test_a_listed_site_the_program_lost_pushes_no_table_out() -> None:
    sites = [f'f1:l{line}:t' for line in range(4)]
    for heat in (None, {'g': [('gone', 0, 16)]}):
        pool = _uniform({'g': 4}, heat=heat)
        assert sorted(_place(pool, sites).values()) == ([0, 1, 2, 3] if heat is None else [1, 2, 3, 4])
        assert not pool.blocks['g'].broken


def test_a_hot_width_grows_only_when_its_ranks_do_not_fit() -> None:
    # 300 tables with spread 2 own 1,024 slots, so 300 reserved ranks (600 in all) fit and the block
    # keeps its size; sizing the next power of two of 600 before the spread would double it
    heat = {'g': [(f's{i}', 0, 16) for i in range(300)]}
    plain = _uniform({'g': 300}, spread_factor=2, spread_min_tables=256)
    hot = _uniform({'g': 300}, spread_factor=2, spread_min_tables=256, heat=heat)
    assert hot.blocks['g'].bits == plain.blocks['g'].bits
    # 4 tables own 4 slots: 3 more ranks do not fit, so the block doubles
    grown = _uniform({'g': 4}, heat={'g': [(s, 0, 16) for s in 'abc']})
    assert grown.blocks['g'].bits == 2 * _uniform({'g': 4}).blocks['g'].bits


def test_hot_groups_are_placed_first_from_the_pool_base() -> None:
    assert _base(_uniform({'big': 8, 'small': 1}), 'big') == POOL_BASE  # biggest first
    hot = _uniform({'big': 8, 'small': 1}, heat={'small': [('h', 0, 16)]})
    assert _base(hot, 'small') == POOL_BASE and _base(hot, 'big') > POOL_BASE


def test_sites_that_share_a_key_are_told_apart_by_occurrence() -> None:
    # two calls of one macro on different lines strip to one key; the heat list names the second
    pool = _uniform({'g': 2}, heat={'g': [('site', 1, 16)]})
    assert _place(pool, ['f1:l5:site', 'f1:l8:site']) == {'f1:l5:site': 1, 'f1:l8:site': 0}


def test_a_hot_group_is_pinned_even_when_it_breaks() -> None:
    for heat, pinned in ((None, False), ({'g': [('h', 0, 16)]}, True)):
        pool = _laid_out({'g': {16: 2, 40: 1}}, heat=heat)
        _reserve(pool, 16, site='f1:l1:t')
        _reserve(pool, 40, site='f1:l2:t')  # too wide: the group breaks
        assert pool.blocks['g'].broken and bool(pool.pinned_words()) == pinned


def test_heat_names_are_matched_without_coordinates_and_reported() -> None:
    heat = {'((x + 64) + 32)': [('h', 0, 16)], '(gone + 32)': [('h', 0, 16)], '(twice + 32)': [('h', 0, 16)]}
    pool = _uniform({'((f2:l7:x + 64) + 32)': 1, '(f1:l1:twice + 32)': 1, '(f1:l2:twice + 32)': 1}, heat=heat)
    assert {group for group, block in pool.blocks.items() if block.hot is not None} == {'((f2:l7:x + 64) + 32)'}
    assert pool.heat_unmatched == ['(gone + 32)', '(twice + 32)']  # in none of the program's groups, and in two


def test_the_heat_list_may_not_name_a_site_twice() -> None:
    with pytest.raises(FlipJumpPreprocessorException, match='twice'):
        _uniform({'g': 2}, heat={'g': [('h', 0, 16), ('h', 0, 16)]})


def test_no_heat_and_an_empty_heat_list_change_nothing() -> None:
    sites = [(group, f'f1:l{i}:t') for i in range(40) for group in ('g', 'k') if group == 'g' or i < 5]
    results = []
    for heat in (None, {}, {'(absent + 32)': [('h', 0, 16)]}):
        pool = _uniform({'g': 300, 'k': 5}, spread_factor=2, spread_min_tables=256, heat=heat)
        results.append([_reserve(pool, group=g, site=site) for g, site in sites])
    assert results[0] == results[1] == results[2]


def test_a_heat_ordered_program_is_the_same_program_in_fewer_ops(tmp_path: Path) -> None:
    recorder = TablePool(W, POOL_BASE)
    reference, plain_ops, _ = build_and_run(XOR_PROGRAM, tmp_path, recorder, name='plain')
    # the busiest group's LAST table, which encounter order hands its dearest index
    counts = collections.Counter(table.group for table in recorder.table_sites)
    group = max(counts, key=lambda g: (counts[g], g))
    last = [table for table in recorder.table_sites if table.group == group][-1]
    assert last.site.endswith('hex.exact_xor(5)') and last.address  # a real table's path, and where it went
    placing = TablePool(W, POOL_BASE, heat={group: [PoolHotSite(last.site, last.occurrence, 16)]})
    output, ops, _ = build_and_run(XOR_PROGRAM, tmp_path, placing, name='heat')
    assert output == reference
    assert pool_stats(placing)['heat']['hot_sites_matched'] == 1 and placing.pinned_words()
    assert ops < plain_ops


# --- end to end: a blocked program is the same program, in fewer ops ---


@pytest.mark.parametrize('memory_width', [32, 64])
@pytest.mark.parametrize('source', [XOR_PROGRAM, CMP_PROGRAM, SHIFT_PROGRAM], ids=['xor', 'cmp/shift/mul', 'shifts'])
def test_blocked_tables_leave_the_output_unchanged_and_cost_fewer_ops(
    source: str, tmp_path: Path, memory_width: int
) -> None:
    reference, reference_ops, inline_fjm = build_and_run(
        source, tmp_path, None, name='inline', memory_width=memory_width
    )
    assert reference and not _pool_segments(inline_fjm, memory_width)
    pool = TablePool(memory_width, POOL_BASE)
    output, ops, fjm_path = build_and_run(source, tmp_path, pool, memory_width=memory_width)
    assert output == reference
    assert pool.moved > 0 and pool_stats(pool)['allocated'] == pool.moved and pool.pinned_words()
    assert _pool_segments(fjm_path, memory_width) and ops < reference_ops


def test_the_shift_tables_are_tables_a_pool_can_see(tmp_path: Path) -> None:
    # shl_bit_once / shr_bit_once dispatch like exact_xor, and declare their tables relocatable
    pool = TablePool(W, POOL_BASE)
    output, _, _ = build_and_run(SHIFT_PROGRAM, tmp_path, pool)
    assert output == b'fdb97530eca864207f6e5d4c3b2a1908'
    assert len(pool.table_sites) == pool.moved == 32  # shl_bit 16 + shr_bit 16, one table per call


@pytest.mark.parametrize('memory_width', [32, 64])
def test_an_input_table_is_never_split(tmp_path: Path, memory_width: int) -> None:
    reference, _, _ = build_and_run(INPUT_PROGRAM, tmp_path, None, name='inline', fixed_input=b'A')
    assert reference == b'0x41'
    pool = TablePool(memory_width, POOL_BASE)
    output, _, _ = build_and_run(INPUT_PROGRAM, tmp_path, pool, fixed_input=b'A', memory_width=memory_width)
    assert output == reference and pool.moved > 0


def test_a_pinned_word_read_through_a_pointer_needs_the_callers_exclusion(tmp_path: Path) -> None:
    reference, _, _ = build_and_run(POINTER_PROGRAM, tmp_path, None, name='inline')
    assert reference == b'B'
    # without a declaration of the cells pointers reach, no word is pinned: the same program, slower
    unpinned_pool = TablePool(W, POOL_BASE)
    output, _, _ = build_and_run(POINTER_PROGRAM, tmp_path, unpinned_pool, name='unpinned')
    assert unpinned_pool.reads_words_raw
    assert output == reference and list(unpinned_pool.unpins) == ['the pointer runtime']
    # with the pointed cell named raw (one op at `d`), the blocked program is the same program
    blocked_pool = TablePool(W, POOL_BASE, pin_all_but=[('d', 1)])
    output, _, _ = build_and_run(POINTER_PROGRAM, tmp_path, blocked_pool, name='excluded')
    assert output == reference and blocked_pool.unpins == {}
    assert blocked_pool.pinned_words()  # the other armed words are still pinned


def test_a_pin_all_but_label_the_program_does_not_define_is_an_error_or_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / 'p.fj'
    source.write_text(POINTER_PROGRAM)
    with pytest.raises(FlipJumpException, match='does not define: dd'):  # warnings are errors: the default
        assemble([source], tmp_path / 'e.fjm', memory_width=W, show_progress=False, table_pool=_pin_all_but('dd'))
    pool = _pin_all_but('dd')
    assemble(
        [source], tmp_path / 'w.fjm', memory_width=W, show_progress=False, table_pool=pool, warning_as_errors=False
    )
    assert 'Warning: pin_all_but names labels the program does not define: dd' in capsys.readouterr().out
    # the control: a label the program defines is no warning
    pool = _pin_all_but('d')
    assemble([source], tmp_path / 'd.fjm', memory_width=W, show_progress=False, table_pool=pool)
    assert 'Warning' not in capsys.readouterr().out


@pytest.mark.parametrize('count, shown', [(5, 'm0, m1, m2, m3, m4'), (6, 'm0, m1, m2, m3, m4 and 1 more')])
def test_the_pin_all_but_warning_names_at_most_5_labels(tmp_path: Path, count: int, shown: str) -> None:
    source = tmp_path / 'p.fj'
    source.write_text(POINTER_PROGRAM)
    pool = _pin_all_but(*(f'm{i}' for i in range(count)))
    with pytest.raises(FlipJumpException, match=f'does not define: {shown}$'):
        assemble([source], tmp_path / 'e.fjm', memory_width=W, show_progress=False, table_pool=pool)


def test_the_pool_holds_the_words_it_pinned(tmp_path: Path) -> None:
    # pool.pinned is the final pin map: with `d` left out its jump word is not in it, with [] it is
    source = tmp_path / 'p.fj'
    source.write_text(POINTER_PROGRAM)
    pins = {}
    for name, cells in (('all_but_d', [('d', 1)]), ('all', [])):
        pool = TablePool(W, POOL_BASE, pin_all_but=cells)
        debug = tmp_path / f'{name}.fjd'
        assemble(
            [source],
            tmp_path / f'{name}.fjm',
            memory_width=W,
            show_progress=False,
            table_pool=pool,
            debugging_file_path=debug,
        )
        assert pool.moved > 0
        pins[name] = (pool.pinned, load_debugging_labels(debug)['d'] + W)
    pinned, d_jump = pins['all_but_d']
    assert pinned and d_jump not in pinned
    pinned, d_jump = pins['all']
    assert d_jump in pinned


def _pin_all_but(*cells: str) -> TablePool:
    return TablePool(W, POOL_BASE, pin_all_but=cells)


def test_an_undeclared_table_stays_inline(tmp_path: Path) -> None:
    reference, _, _ = build_and_run(FALL_THROUGH_PROGRAM, tmp_path, None, name='inline')
    pool = TablePool(W, POOL_BASE)
    output, _, _ = build_and_run(FALL_THROUGH_PROGRAM, tmp_path, pool)
    assert output == reference and pool.moved == 0


def test_a_program_that_grows_into_the_pool_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FlipJumpException):
        build_and_run(XOR_PROGRAM, tmp_path, TablePool(W, 1 << 12))


def _blocks_end(pool: TablePool) -> int:
    return max(block.base + block.bits for block in pool.layout.blocks.values() if block.base is not None)


@pytest.mark.parametrize('room', ['roomy', 'tight'])
@pytest.mark.parametrize('pins', ['unpin-incomplete', 'pin-incomplete', 'hot'])
def test_a_table_too_wide_for_any_slot_breaks_its_group_and_the_program_runs_the_same(
    tmp_path: Path, room: str, pins: str
) -> None:
    # no slot of max_slot_ops=16 holds hex.cmp's 31-op table: it breaks its group, whose word is pinned only with
    # pin_incomplete_groups or when the group is hot. It goes to the room the blocks leave, or, in a pool that ends
    # where its blocks do, stays inline: either way a pinned word is armed with it right
    reference, _, _ = build_and_run(CMP_PROGRAM, tmp_path, None, name='inline')

    def pool(**options: Any) -> TablePool:
        return TablePool(W, POOL_BASE, max_slot_ops=16, **options)

    first = pool()
    build_and_run(CMP_PROGRAM, tmp_path, first, name='first')
    hot = next(group for group, block in first.layout.blocks.items() if block.broken and block.taken)
    heat: Optional[Dict[str, List[PoolHotSite]]] = {hot: []} if pins == 'hot' else None
    probe = pool(heat=heat)
    build_and_run(CMP_PROGRAM, tmp_path, probe, name='probe')
    tested = pool(
        heat=heat,
        pin_incomplete_groups=pins == 'pin-incomplete',
        pool_end=_blocks_end(probe) if room == 'tight' else None,
    )
    output, _, _ = build_and_run(CMP_PROGRAM, tmp_path, tested)
    wide = [site for site in tested.report.table_sites if site.slot_ops > 16]
    assert output == reference and wide and pool_stats(tested)['broken_groups']
    assert [bool(site.address) for site in wide] == [room == 'roomy'] * len(wide)
    pinned = set(tested.pinned_words())
    for group, block in tested.layout.blocks.items():
        may_pin = pins == 'pin-incomplete' or block.hot is not None or not block.broken
        assert (tested.census[group].word in pinned) == bool(block.taken and may_pin)
    broken_and_pinned = [g for g, b in tested.layout.blocks.items() if b.broken and tested.census[g].word in pinned]
    assert bool(broken_and_pinned) == (pins != 'unpin-incomplete')


# a span too small for hex.cmp's blocks: the groups at the end of the layout order go to the overflow region
NO_ROOM_SPAN = 0x30000


def _unblocked(pool: TablePool, group: str) -> bool:
    """did the pool have no room for the group's block?"""
    return pool.blocks[pool.alias.get(group, group)].base is None


def _overflow_starts(pool: TablePool, fjm_path: Path) -> List[int]:
    blocks_end = max(block.base + block.bits for block in pool.blocks.values() if block.base is not None)
    return [s.segment_start * W for s in Reader(fjm_path).memory_segments if s.segment_start * W >= blocks_end]


@pytest.mark.parametrize('pin_incomplete', [False, True], ids=['unpin-incomplete', 'pin-incomplete'])
def test_what_gets_no_block_goes_to_the_overflow_region(tmp_path: Path, pin_incomplete: bool) -> None:
    reference, _, _ = build_and_run(CMP_PROGRAM, tmp_path, None, name='inline')
    pool = TablePool(W, POOL_BASE, pool_end=POOL_BASE + NO_ROOM_SPAN, pin_incomplete_groups=pin_incomplete)
    output, _, fjm_path = build_and_run(CMP_PROGRAM, tmp_path, pool)
    assert output == reference
    stats = pool_stats(pool)
    assert stats['overflowed'] > 0 and stats['allocated'] > 0
    starts = _overflow_starts(pool, fjm_path)
    assert (
        len(starts) == stats['overflowed'] and max(starts) < POOL_BASE + NO_ROOM_SPAN
    )  # after the blocks, in the pool
    unblocked = {pool.census[group].word for group in pool.census if _unblocked(pool, group)}
    assert unblocked and pool.pinned_words() and not unblocked & set(pool.pinned_words())


def test_an_overflow_table_moved_off_its_labels_is_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """the control: the first overflow table's labels one slot (16 ops) above its ops - not the same program"""
    reference, _, _ = build_and_run(CMP_PROGRAM, tmp_path, None, name='inline')

    def first_overflow(pool: TablePool, tables: DeferredTables, addresses: Sequence[int]) -> int:
        unblocked = [i for i, group in enumerate(tables.groups) if _unblocked(pool, group)]
        return min((addresses[i], i) for i in unblocked if addresses[i])[1]

    labels_off_their_ops(monkeypatch, 16, first_overflow)
    try:
        output = build_and_run(CMP_PROGRAM, tmp_path, TablePool(W, POOL_BASE, pool_end=POOL_BASE + NO_ROOM_SPAN))[0]
    except FlipJumpException:
        output = None  # (refused: its segment overlaps another)
    assert output != reference


def test_a_program_too_big_for_its_pool_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FlipJumpException, match='has no room for its tables'):
        build_and_run(CMP_PROGRAM, tmp_path, TablePool(W, POOL_BASE, pool_end=POOL_BASE + (1 << 14)), name='tiny')


def test_the_op_stream_does_not_depend_on_what_the_pool_decides(tmp_path: Path) -> None:
    """every label outside the tables lands at the same address whatever the pool does with them"""

    def outside_tables(labels: Dict[str, int]) -> Dict[str, int]:
        return {label: address for label, address in labels.items() if address < POOL_BASE}

    configs: List[Dict[str, Any]] = [{}, {'spread_factor': 2, 'spread_min_tables': 4}, {'max_slot_ops': 512}]
    laid_out = [outside_tables(expand_labels(CMP_PROGRAM, tmp_path, TablePool(W, POOL_BASE, **c))) for c in configs]
    assert all(labels == laid_out[0] for labels in laid_out[1:])
    assert outside_tables(expand_labels(CMP_PROGRAM, tmp_path, None)) != laid_out[0]  # the comparison can see a move


def test_the_pool_merges_the_groups_of_one_word(tmp_path: Path) -> None:
    reference, _, _ = build_and_run(ALIAS_PROGRAM, tmp_path, None, name='inline')
    pool = TablePool(W, POOL_BASE)
    output, _, _ = build_and_run(ALIAS_PROGRAM, tmp_path, pool)
    assert output == reference and pool.alias and pool.pinned_words()
    assert set(pool.blocks) == set(pool.census) - set(pool.alias)  # a group that shares a block has none of its own


def test_words_with_no_address_before_the_pool_is_placed_share_no_block(tmp_path: Path) -> None:
    reference, _, _ = build_and_run(ALIAS_DEFERRED_PROGRAM, tmp_path, None, name='inline')
    pool = TablePool(W, POOL_BASE)
    output, _, _ = build_and_run(ALIAS_DEFERRED_PROGRAM, tmp_path, pool)
    assert output == reference
    assert pool.alias == {}  # both words name ext_switch, unplaced then: they have no address to share a block by


@pytest.mark.parametrize('case', list(EXPANSION_TIME_CASES))
def test_a_table_label_evaluated_during_the_expansion_is_refused(tmp_path: Path, case: str) -> None:
    code, data = EXPANSION_TIME_CASES[case]
    source = EXPANSION_TIME_TEMPLATE.replace('{CODE}', code).replace('{DATA}', data)
    assert build_and_run(source, tmp_path, None, name='inline')[0] == b'5'
    # the error says why: the label is of a table the pool moves
    with pytest.raises(FlipJumpException, match=r'It names \S*ext_switch, a label of a table the pool moves'):
        build_and_run(source, tmp_path, TablePool(W, POOL_BASE), name='pooled')


def test_a_deferred_table_costs_tens_of_bytes() -> None:
    """what the pool keeps per queued table, beyond what an inline table holds too (the op pointers, the
    NewSegment, the label strings, the site path string): see DeferredTables"""
    count = 20000
    groups = [f'((f13:l2210:sim.pass(3)---hp + {128 * (i % 50)}) + 32)' for i in range(count)]
    segments = [NewSegment(0) for _ in range(count)]
    names = [f'f13:l2210:sim.pass(3)---s2:l40:rep{i}:hex.exact_xor(5)---switch' for i in range(count)]
    sites = [name.rpartition('---')[0] for name in names]

    def per_table(labels_per_table: int) -> float:
        tracemalloc.start()
        before = tracemalloc.get_traced_memory()[0]
        tables = DeferredTables()
        for i in range(count):
            tables.add(groups[i], 16, 16, sites[i], segments[i])
            for label in range(labels_per_table):
                tables.add_label(names[i], label * 7)
        cost = (tracemalloc.get_traced_memory()[0] - before) / count
        tracemalloc.stop()
        assert len(tables.sizes) == count
        return cost

    # the least of three: another thread's allocation (xdist's) would be counted too
    one_label, two_labels = (min(per_table(labels) for _ in range(3)) for labels in (1, 2))
    extra_label = two_labels - one_label
    print(f'deferred table: {one_label:.1f} B, a 2nd label +{extra_label:.1f} B')
    assert one_label < 80 and extra_label < 24


def test_the_pool_is_importable_from_the_preprocessor_too() -> None:
    assert getattr(preprocessor, 'TablePool') is table_pool.TablePool


def test_the_pool_and_its_options_are_exported_from_flipjump() -> None:
    assert (flipjump.TablePool, flipjump.PoolOptions) == (table_pool.TablePool, table_pool.PoolOptions)


# --- the pool's parts: its options, what the expansion told it, where it put the tables, what it did ---


def test_a_pool_is_its_options_census_layout_and_report(tmp_path: Path) -> None:
    pool = TablePool(W, POOL_BASE, max_slot_ops=16, pin_all_but=['b'])
    assert pool.options == PoolOptions(W, POOL_BASE, max_slot_ops=16, pin_all_but=('b',))
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(pool.options, 'max_slot_ops', 8)
    build_and_run(XOR_PROGRAM, tmp_path, pool)
    assert pool.census and not pool.census.reads_words_raw and pool.layout.blocks
    assert pool.report.moved == len(pool.report.table_sites) > 0 and pool.report.pinned


def test_a_pool_made_from_options_has_them() -> None:
    options = PoolOptions(W, POOL_BASE, pool_end=POOL_BASE << 1, spread_factor=2, heat={'g': [PoolHotSite('s', 0, 16)]})
    assert TablePool.from_options(options).options == options


def test_a_reason_reads_as_its_text(tmp_path: Path) -> None:
    pool = TablePool(W, POOL_BASE)
    build_and_run(POINTER_PROGRAM, tmp_path, pool)
    assert pool.report.unpins == {'the pointer runtime': 20} and list(pool.report.unpins) == [
        PoolReason.POINTER_RUNTIME
    ]
    assert f'{PoolReason.ONE_OP}' == 'it has one op'


def test_a_pool_told_to_pin_no_word_still_moves_the_tables(tmp_path: Path) -> None:
    # a program with no pointers: the pool pins its words, unless pin_words is off
    pinning, moving = TablePool(W, POOL_BASE), TablePool(W, POOL_BASE, pin_words=False)
    pinned_run, moved_run = build_and_run(XOR_PROGRAM, tmp_path, pinning), build_and_run(XOR_PROGRAM, tmp_path, moving)
    assert pinned_run[0] == moved_run[0] == b'0x1234' and pinned_run[1] < moved_run[1]
    assert pinning.report.pinned and pinning.blocks and not pinning.unpins
    assert moving.moved == pinning.moved > 0 and not moving.report.pinned and not moving.blocks
    assert not moving.reads_words_raw and list(moving.unpins) == [PoolReason.PIN_WORDS_OFF]
    assert moving.options == PoolOptions(W, POOL_BASE, pin_words=False) and pinning.options.pin_words


def test_the_offset_guard_does_not_outlive_the_assembly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guards: List['weakref.ReferenceType[OffsetGuard]'] = []
    real_init = OffsetGuard.__init__

    def recording_init(self: OffsetGuard, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        guards.append(weakref.ref(self))

    monkeypatch.setattr(OffsetGuard, '__init__', recording_init)
    pool = TablePool(W, POOL_BASE)
    build_and_run(XOR_PROGRAM, tmp_path, pool)
    gc.collect()
    assert pool.moved and len(guards) == 1 and guards[0]() is None


# --- the edges of the memory, and what a pool is asked ---

ONE_XOR = """
stl.startup
    hex.xor x, y
{EXTRA}    hex.print_as_digit x, 0
    stl.loop
x: hex.hex 3
y: hex.hex 5
"""


def _xors(count: int) -> str:
    """a w=16 program of `count` hex.xors: its wflip area fills the memory up to its top at 56, and passes it at 58"""
    return (
        'stl.startup\n'
        + ''.join(f'    hex.xor v{i % 4}, s\n' for i in range(count))
        + '    hex.print_as_digit v0, 0\n    hex.print_as_digit v1, 0\n    stl.loop\n'
        + ''.join(f'v{i}: hex.hex {i + 1}\n' for i in range(4))
        + 's: hex.hex 7\n'
    )


@pytest.mark.parametrize('below_the_top', [0x800, 0x1000])
def test_a_pool_whose_last_table_ends_at_the_top_of_the_memory(tmp_path: Path, below_the_top: int) -> None:
    source = ONE_XOR.replace('{EXTRA}', '')
    reference, _, _ = build_and_run(source, tmp_path, None, name='inline', memory_width=64)
    pool = TablePool(64, (1 << 64) - below_the_top)
    output, _, _ = build_and_run(source, tmp_path, pool, memory_width=64)
    assert output == reference == b'6' and pool.moved == 1


def test_a_wflip_area_that_ends_at_the_top_of_the_memory(tmp_path: Path) -> None:
    # the pool puts the wflip area after its tables: [0xf000, 0x10000) at w=16, exactly up to the top
    reference, _, _ = build_and_run(_xors(56), tmp_path, None, name='inline', memory_width=16)
    pool = TablePool(16)
    output, _, _ = build_and_run(_xors(56), tmp_path, pool, memory_width=16)
    assert output == reference and pool.moved and pool.wflips_at() is not None


def test_a_program_that_outgrows_its_memory_says_so(tmp_path: Path) -> None:
    with pytest.raises(FlipJumpException, match='Not enough space with the 16-bits memory-width'):
        build_and_run(_xors(62), tmp_path, None, name='inline', memory_width=16)
    # two ops more than fit after the pool: the wflip area passes the top
    with pytest.raises(FlipJumpException, match='Not enough space with the 16-bits memory-width: the wflip area'):
        build_and_run(_xors(58), tmp_path, TablePool(16), memory_width=16)


@pytest.mark.parametrize('extra', ['    wflip y+w, nowhere\n', '    nowhere;\n'], ids=['wflip-value', 'flip'])
def test_an_undefined_label_is_reported_with_its_op_with_a_pool_too(tmp_path: Path, extra: str) -> None:
    # (with a pinned word, the pins are judged before labels-resolve: the missing label is not theirs to report)
    source = ONE_XOR.replace('{EXTRA}', extra)
    for pool in (None, TablePool(W)):
        with pytest.raises(FlipJumpException, match=r"Can't evaluate label nowhere in expression nowhere in op Flip"):
            build_and_run(source, tmp_path, pool)


def test_a_program_with_no_table_needs_no_room_in_the_pool(tmp_path: Path) -> None:
    source = "stl.startup\n    stl.output 'H'\n    stl.loop\n"
    pool = TablePool(W, pool_end=0x40)  # below the program: no table could go there
    assert build_and_run(source, tmp_path, pool)[0] == b'H' and pool.moved == 0 and not pool.blocks


def test_a_pool_refuses_what_it_cannot_be() -> None:
    with pytest.raises(
        FlipJumpPreprocessorException, match='max_slot_ops is the widest table a block slot holds, not 0'
    ):
        TablePool(W, max_slot_ops=0)
    with pytest.raises(FlipJumpPreprocessorException, match="pool_base is an address or 'after_program'"):
        TablePool(W, 'somewhere')
    with pytest.raises(FlipJumpPreprocessorException, match='spread_factor multiplies .* not 0'):
        TablePool(W, spread_factor=0)
    for base in (-64, 1 << W):
        refusal = f'pool_base must be an address of the memory, not {base}$'
        with pytest.raises(FlipJumpPreprocessorException, match=refusal):
            TablePool(W, base)
    with pytest.raises(FlipJumpPreprocessorException, match='pool_end must be above pool_base, not 4096'):
        TablePool(W, 4096, pool_end=4096)
    asking_for_pins: List[Dict[str, Any]] = [{'pin_all_but': []}, {'heat': {}}, {'pin_incomplete_groups': True}]
    for asks_for_pins in asking_for_pins:
        refusal = f"pin_words=False pins no word, so it can't come with {next(iter(asks_for_pins))}$"
        with pytest.raises(FlipJumpPreprocessorException, match=refusal):
            TablePool(W, pin_words=False, **asks_for_pins)


def test_a_pool_of_another_width_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FlipJumpException, match='the pool is for w=16, and the program is assembled at w=32'):
        build_and_run(ONE_XOR.replace('{EXTRA}', ''), tmp_path, TablePool(16))


POINTER_INTO_A_VEC = """
stl.startup_and_init_all
    hex.set d+dw, 6
    hex.xor e, d+dw
    hex.set v, 0xD
    hex.xor_hex_from_ptr v, p
    hex.print_as_digit v, 1
    stl.loop
d: hex.vec 2
e: hex.hex
v: hex.hex
p: hex.vec w/4, d+dw
"""


@pytest.mark.parametrize('debugging_file', [False, True])
def test_a_cell_named_by_its_label_runs_to_the_next_label_of_the_source(tmp_path: Path, debugging_file: bool) -> None:
    # `d` is a hex.vec of two: the cell `d` runs to `e`. The debugging file's labels (one at each hex.hex's start)
    # are not the source's, and do not end it at d+dw.
    reference, _, _ = build_and_run(POINTER_INTO_A_VEC, tmp_path, None, name='inline')
    assert reference == b'B'
    source = tmp_path / 'pointer.fj'
    source.write_text(POINTER_INTO_A_VEC)
    pool = TablePool(W, pin_all_but=['d'])
    fjm, debug = tmp_path / 'pooled.fjm', tmp_path / 'pooled.fjd'
    labels = assemble(
        [source],
        fjm,
        memory_width=W,
        show_progress=False,
        table_pool=pool,
        debugging_file_path=debug if debugging_file else None,
    )
    assert pool.pinned and not {labels['d'] + W, labels['d'] + OP_BITS + W} & set(pool.pinned)
    assert _run_fjm(fjm) == reference


def _run_fjm(fjm_path: Path) -> bytes:
    io_device = FixedIO(b'')
    fjm_run.run(fjm_path, io_device=io_device, show_progress=False)
    return io_device.get_output()


# --- what a tool reads from a pool ---


def test_a_fresh_pool_lays_out_a_saved_census_as_the_assembly_did(tmp_path: Path) -> None:
    """a tool gets a build's block layout from its census alone: merged_census of the assembled pool, then
    lay_out_blocks on a fresh pool with the same options"""
    options: Dict[str, Any] = {'spread_factor': 2, 'spread_min_tables': 2}
    assembled = TablePool(W, POOL_BASE, **options)
    build_and_run(CMP_PROGRAM, tmp_path, assembled)
    census = assembled.merged_census()
    fresh = TablePool(W, POOL_BASE, **options)
    blocks_end = fresh.lay_out_blocks(census)

    def layout(pool: TablePool) -> Dict[str, Any]:
        return {group: (block.base, block.bits, block.sub_blocks) for group, block in pool.blocks.items()}

    assert len(census) > 1 and layout(fresh) == layout(assembled)
    assert blocks_end == max(block.base + block.bits for block in fresh.blocks.values() if block.base is not None)


def test_a_table_takes_the_slot_of_the_next_power_of_two() -> None:
    assert [TablePool.slot_ops(width) for width in (1, 2, 3, 16, 17, 32, 33, 500)] == [1, 2, 4, 16, 32, 32, 64, 512]


def test_a_group_of_tables_too_wide_to_move_gets_an_empty_block_that_takes_no_place() -> None:
    pool = _laid_out({'wide': {40: 3}, 'g': {16: 2}})
    assert pool.blocks['wide'].bits == 0 and pool.blocks['wide'].sub_blocks == {}
    assert pool.blocks['g'].base == POOL_BASE  # the empty block moves no other block
    assert _reserve(pool, 40, group='wide') is None and pool.pinned_words() == {}


# a function is called and returns through `ret`, which a `hex.zero` also dispatches through: a jump word that an
# `a;b` op (stl.fret's) jumps through, after stl.fcall armed it
FCALL_PROGRAM = """
stl.startup
    hex.zero ret
    stl.fcall func, ret
    stl.output 'B'
    stl.loop
func:
    stl.output 'A'
    stl.fret ret
ret: hex.hex
"""


def test_a_word_an_op_jumps_through_stays_pinned_only_with_pin_all_but(tmp_path: Path) -> None:
    """pin_all_but names the cells that are jumped through at rest, so with it a jump through any other word comes
    after an arm; without it the pool cannot tell, and unpins the word"""
    reference, _, _ = build_and_run(FCALL_PROGRAM, tmp_path, None, name='plain')
    cautious, vouched = TablePool(W, POOL_BASE), TablePool(W, POOL_BASE, pin_all_but=[])
    outputs = [
        build_and_run(FCALL_PROGRAM, tmp_path, pool, name=name)[0] for name, pool in (('a', cautious), ('b', vouched))
    ]
    assert outputs == [reference, reference] and reference == b'AB'
    assert cautious.unpins == {'an op jumps through it without arming it': 1} and not cautious.pinned
    assert not vouched.unpins and len(vouched.pinned) == 1


# --- refusals and reasons that name what to do ---


@pytest.mark.parametrize(
    'pool, advice',
    [
        (lambda: TablePool(W, (1 << W) - 8 * W), 'Lower pool_base'),
        (lambda: TablePool(W, POOL_BASE, pool_end=POOL_BASE + 8 * W), 'Raise pool_end'),
    ],
    ids=['base at the top', 'a tiny span'],
)
def test_a_pool_with_no_room_says_what_to_change(tmp_path: Path, pool: Any, advice: str) -> None:
    with pytest.raises(FlipJumpPreprocessorException, match=f'has no room for its tables. {advice}'):
        build_and_run(XOR_PROGRAM, tmp_path, pool())


def test_tables_too_wide_to_move_need_no_room_in_the_pool(tmp_path: Path) -> None:
    """every table of XOR_PROGRAM is wider than the pool's slots, so they all stay inline: a pool with no room at
    all still assembles it"""
    reference, _, _ = build_and_run(XOR_PROGRAM, tmp_path, None, name='plain')
    pool = TablePool(W, POOL_BASE, max_slot_ops=8, pool_end=POOL_BASE + 2 * W)
    assert build_and_run(XOR_PROGRAM, tmp_path, pool)[0] == reference
    assert pool.moved == 0 and set(pool.kept_inline) == {table_pool.PoolReason.TOO_WIDE}


# a wflip at an address that is no word's start flips bits of two words: x's jump word, and the one after it
SPLIT_WFLIP_PROGRAM = """
stl.startup
    hex.xor y, x
    wflip x+w+8, 1
    wflip x+w+8, 1
    hex.print_as_digit y, 0
    stl.loop
x: hex.hex 3
y: hex.hex 5
"""


def test_a_word_that_a_wflip_across_two_words_flips_is_not_pinned(tmp_path: Path) -> None:
    reference, _, _ = build_and_run(SPLIT_WFLIP_PROGRAM, tmp_path, None, name='plain')
    pool = TablePool(W, POOL_BASE)
    assert build_and_run(SPLIT_WFLIP_PROGRAM, tmp_path, pool)[0] == reference == b'6'
    assert pool.moved and pool.unpins == {'a wflip across two words': 1} and not pool.pinned


# no stl. The op at `go` falls through (`;`) to the declared table after it
FALL_THROUGH_TO_A_TABLE = """
ns my {
  ns __relocatable__ {
    def table start {
      start:
        ;start
        ;start
    }
  }
}
    ;go
    ;0
go:
    ;
    pad 1
    my.__relocatable__.table T
    wflip x+w, T
x:  ;x
"""


def test_a_table_the_op_before_it_falls_through_to_stays_inline(tmp_path: Path) -> None:
    fj_path = tmp_path / 'fall.fj'
    fj_path.write_text(FALL_THROUGH_TO_A_TABLE)
    pool = TablePool(W, POOL_BASE)
    assemble([fj_path], tmp_path / 'fall.fjm', memory_width=W, show_progress=False, use_stl=False, table_pool=pool)
    assert pool.moved == 0 and pool.kept_inline == {'the op before it falls through to it': 1}


# no stl, w=16 (a memory of 2048 ops): the code is ~155 ops, and its wflips need ~2100 ops of wflip area
WFLIP_AREA_OVERFLOW = """
ns my {
  ns __relocatable__ {
    def table start {
      start:
        ;start
        ;start
    }
  }
}
def flip_many < x {
    wflip x+w, 0xfffe
}
    ;go
    ;0
x:  ;x
go:
    rep(150, i) flip_many
    ;skip
    pad 1
    my.__relocatable__.table T
skip:
    wflip x+w, T
end:
    ;end
"""


def test_a_wflip_area_that_does_not_fit_after_the_pool_says_where_it_is(tmp_path: Path) -> None:
    fj_path = tmp_path / 'area.fj'
    fj_path.write_text(WFLIP_AREA_OVERFLOW)
    with pytest.raises(FlipJumpException, match='Not enough space with the 16-bits memory-width') as plain:
        assemble([fj_path], tmp_path / 'plain.fjm', memory_width=16, show_progress=False, use_stl=False)
    assert 'after the table pool' not in str(plain.value)
    with pytest.raises(FlipJumpException, match='The wflip areas come after the table pool'):
        assemble(
            [fj_path],
            tmp_path / 'pooled.fjm',
            memory_width=16,
            show_progress=False,
            use_stl=False,
            table_pool=TablePool(16),
        )


# no stl. A declared table T moves out of its place before `after`, so L (after it) and go / io (before it) are in
# different pieces. {LINE} is an op that the guard refuses
REFUSED_OPERAND_PROGRAM = """
ns my {
  ns __relocatable__ {
    def table start {
      start:
        ;start
        ;start
    }
  }
}
def nop {
    ;$
}
    ;go
io: ;0
go:
    ;after
    pad 1
    my.__relocatable__.table T
after:
    wflip x+w, T
L:
{LINE}
x:  ;x
"""
REFUSED_OPERANDS = {
    'a count that has no value without the pool': (
        '    rep(2 / (6 - L / (2*w)), i) nop',
        'has no value without the pool and is 1 with it',
    ),
    'a sum that names a place which moved otherwise': (
        '    ;2*go - io',
        'does not land where the place it names moved to',
    ),
    'a moved label mixed with others': (
        '    ;L - T',
        "computes from T, a moved table's label, and labels outside that table",
    ),
    'a moved label as a number': ('    ;2 * T', "uses T, a moved table's label, as a number"),
    'an inline label plus a constant that lands in the pool': (
        '    ;L + (1 << 26)',
        'lands at 0x4000100, in the table pool, and is not one of its labels plus a constant',
    ),
}


@pytest.mark.parametrize('case', sorted(REFUSED_OPERANDS))
def test_an_operand_the_guard_refuses_says_why(tmp_path: Path, case: str) -> None:
    line, why = REFUSED_OPERANDS[case]
    fj_path = tmp_path / 'refused.fj'
    fj_path.write_text(REFUSED_OPERAND_PROGRAM.replace('{LINE}', line))
    with pytest.raises(FlipJumpException, match=re.escape(why)):
        assemble(
            [fj_path],
            tmp_path / 'p.fjm',
            memory_width=W,
            show_progress=False,
            use_stl=False,
            table_pool=TablePool(W, POOL_BASE),
        )


# no stl, w=8: 16 ops, the whole memory. The table has no room after the program
NO_ROOM_AFTER_THE_PROGRAM = """
ns my {
  ns __relocatable__ {
    def table start {
      start:
        ;start
        ;start
        ;start
    }
  }
}
def nop {
    ;$
}
    ;go
    ;0
x:  ;x
go:
    ;after
    pad 1
    my.__relocatable__.table T
after:
    wflip x+w, T
    rep(7, i) nop
end:
    ;end
"""


def test_a_pool_after_a_program_that_fills_the_memory_says_to_move_fewer_tables(tmp_path: Path) -> None:
    fj_path = tmp_path / 'full.fj'
    fj_path.write_text(NO_ROOM_AFTER_THE_PROGRAM)
    assemble([fj_path], tmp_path / 'plain.fjm', memory_width=8, show_progress=False, use_stl=False)
    with pytest.raises(FlipJumpPreprocessorException, match=r'move fewer tables \(max_slot_ops\)'):
        assemble(
            [fj_path], tmp_path / 'p.fjm', memory_width=8, show_progress=False, use_stl=False, table_pool=TablePool(8)
        )


def test_a_program_that_outgrows_the_memory_is_told_so_with_a_pool_too(tmp_path: Path) -> None:
    """a pool that has placed no table yet is nowhere: the program has not reached it"""
    fj_path = tmp_path / 'big.fj'
    fj_path.write_text('def nop {\n    ;$\n}\n    rep(2049, i) nop\n')
    with pytest.raises(FlipJumpException, match='Not enough space with the 16-bits memory-width'):
        assemble(
            [fj_path], tmp_path / 'p.fjm', memory_width=16, show_progress=False, use_stl=False, table_pool=TablePool(16)
        )


def test_a_segment_that_starts_past_the_memory_is_told_so_with_a_pool_too(tmp_path: Path) -> None:
    fj_path = tmp_path / 'far.fj'
    fj_path.write_text('    ;0\nsegment 0x10000\n    ;0\n')
    with pytest.raises(FlipJumpException, match='Not enough space with the 16-bits memory-width'):
        assemble(
            [fj_path], tmp_path / 'p.fjm', memory_width=16, show_progress=False, use_stl=False, table_pool=TablePool(16)
        )


# --- tables too wide for a slot: in the room the blocks leave, else inline ---

# the pointer runtime (hex.read_byte, hex.write_hex, hex.ptr_inc, hex.push / pop) and stl.fcall: the cells p and arr
# are read and written through pointers. Some of its tables are wider than the default 32-op slots.
POINTERS_AND_WIDE_TABLES_PROGRAM = """
stl.startup_and_init_all 10
    hex.xor 2, a, b
    hex.read_byte v, p
    hex.print_as_digit 2, v, 0
    hex.ptr_inc p
    hex.ptr_inc p
    hex.write_hex p, a
    hex.read_byte v, p
    hex.print_as_digit 2, v, 0
    hex.push 2, a
    hex.add 2, a, b
    hex.pop 2, c
    hex.print_as_digit 2, c, 0
    hex.print_as_digit 2, arr+2*dw, 0
    stl.fcall f, ret
    stl.output '\\n'
    stl.loop
f:  hex.inc 2, a
    hex.print_as_digit 2, a, 0
    stl.fret ret
a:  hex.vec 2, 0x35
b:  hex.vec 2, 0x0f
c:  hex.vec 2, 0
v:  hex.vec 2, 0
ret: bit.bit 0
p:  hex.vec w/4, arr
arr: hex.vec 6, 0xabcdef
"""


def test_a_program_with_its_raw_cells_named_runs_no_more_ops_than_with_no_word_pinned(tmp_path: Path) -> None:
    # with no word pinned every table goes to a cheap address, the wide ones too; with the raw cells named, the words
    # are pinned, and the tables too wide for a slot go to the room the blocks leave
    run = {
        name: build_and_run(POINTERS_AND_WIDE_TABLES_PROGRAM, tmp_path, pool, name=name, memory_width=64)
        for name, pool in (
            ('plain', None),
            ('raw', TablePool(64)),
            ('blocked', TablePool(64, pin_all_but=['p', 'arr'])),
        )
    }
    assert run['plain'][0] == run['raw'][0] == run['blocked'][0]
    assert run['blocked'][1] <= run['raw'][1] < run['plain'][1]


def _blocks(pool: TablePool) -> Dict[str, Optional[int]]:
    return {group: block.base for group, block in pool.layout.blocks.items()}


def test_a_table_too_wide_for_a_slot_goes_to_the_room_the_blocks_leave(tmp_path: Path) -> None:
    # hex.cmp's 31-op tables are wider than 16-op slots
    reference, _, _ = build_and_run(CMP_PROGRAM, tmp_path, None, name='inline')
    roomy = TablePool(W, POOL_BASE, max_slot_ops=16)
    output, _, _ = build_and_run(CMP_PROGRAM, tmp_path, roomy, name='roomy')
    wide = [site for site in roomy.report.table_sites if site.slot_ops > 16]
    assert output == reference and wide and all(site.address for site in wide) and not roomy.report.kept_inline
    blocks_end = max(block.base + block.bits for block in roomy.layout.blocks.values() if block.base is not None)
    assert min(site.address for site in wide) >= blocks_end
    # a pool that ends where the blocks do: the same blocks, and the wide tables stay inline
    tight = TablePool(W, POOL_BASE, max_slot_ops=16, pool_end=blocks_end)
    output, _, _ = build_and_run(CMP_PROGRAM, tmp_path, tight, name='tight')
    assert output == reference and _blocks(tight) == _blocks(roomy)
    assert tight.report.kept_inline == {PoolReason.TOO_WIDE: len(wide)}
    assert not any(site.address for site in tight.report.table_sites if site.slot_ops > 16)


# --- a wide table in the room the blocks leave, and the wflip areas after it ---


def _narrow_and_wide_tables(wide_ops: int, wflip_ops: int, second_segment_wflip_ops: Optional[int] = None) -> str:
    """a w=16 program (a memory of 2048 ops) that prints NW through a 2-op table and one `wide_ops` wide, the last
    thing in its code. Its wflip area takes `wflip_ops` ops. With `second_segment_wflip_ops`, the code from 0x2000
    on is a second segment, whose wflip area takes that many ops"""
    second_segment = (
        ''
        if second_segment_wflip_ops is None
        else f'segment 0x2000\n    rep({second_segment_wflip_ops}, i) flip_two_bits\n'
    )
    return (
        f"""stl.startup
    ;arm_narrow
    pad 2
    narrow.__relocatable__.table narrow_start, got_narrow
arm_narrow:
    wflip x+w, narrow_start
x:  ;0
got_narrow:
    stl.output 'N'
    rep({wflip_ops}, i) flip_two_bits
    ;arm_wide
{second_segment}got_wide:
    stl.output 'W'
    stl.loop
bad:
    stl.output 'X'
    stl.loop
unused:
    ;unused
    pad {1 << (wide_ops - 1).bit_length()}
    wide.__relocatable__.table wide_start, got_wide, bad
arm_wide:
    wflip y+w, wide_start
y:  ;0

def flip_two_bits < unused {{
    wflip unused+w, 3
}}
"""
        + relocatable('narrow', 'start, a', 'start', '    ;a\n    ;a\n')
        + relocatable('wide', 'start, a, b', 'start', '    ;a\n' + '    ;b\n' * (wide_ops - 1))
    )


def _wide_site(pool: TablePool) -> table_pool.TableSite:
    (wide,) = [site for site in pool.report.table_sites if site.slot_ops > pool.max_slot_ops]
    return wide


# the 500-op table is the last thing below op 1024, so the pool starts there: its block, then the table's 512-op slot
# at [0xc000, 0x10000). The table ends at 0xfe80, which leaves the wflip areas 12 ops below the top of the memory.
WIDE_TABLE_END, WFLIP_OPS_LEFT = 0xFE80, 12
BOTH_PINNING_POOLS = pytest.mark.parametrize('pin_all_but', [None, []], ids=['default', 'pin-all-but'])


@BOTH_PINNING_POOLS
def test_the_wflip_areas_take_the_room_a_wide_table_leaves_up_to_the_top_of_the_memory(
    tmp_path: Path, pin_all_but: Optional[List[str]]
) -> None:
    source = _narrow_and_wide_tables(500, WFLIP_OPS_LEFT)
    reference, _, _ = build_and_run(source, tmp_path, None, name='inline', memory_width=16)
    pool = TablePool(16, pin_all_but=pin_all_but)
    output, _, _ = build_and_run(source, tmp_path, pool, memory_width=16)
    assert output == reference == b'NW' and pool.moved == 2 and not pool.kept_inline
    assert _wide_site(pool).address + 500 * 32 == pool.wflips_at() == WIDE_TABLE_END


@BOTH_PINNING_POOLS
def test_a_wflip_area_with_no_room_after_a_wide_table_says_where_the_pool_ends_and_what_to_do(
    tmp_path: Path, pin_all_but: Optional[List[str]]
) -> None:
    source = _narrow_and_wide_tables(500, WFLIP_OPS_LEFT + 1)  # one op more than the pool leaves
    reference, _, _ = build_and_run(source, tmp_path, None, name='inline', memory_width=16)
    with pytest.raises(FlipJumpException) as refused:
        build_and_run(source, tmp_path, TablePool(16, pin_all_but=pin_all_but), memory_width=16)
    assert str(refused.value).startswith(
        'Not enough space with the 16-bits memory-width: the wflip area of the segment at 0x0 reaches 0x10020. '
        'The wflip areas come after the table pool, which ends at 0xfe80: lower pool_end to leave them more room, '
        'or assemble without the pool. The op: Flip Word (unused + 16) by 3, and return to '
    )
    # as it says: a pool that ends below the wide table's slot keeps that table inline, and the wflip areas fit
    lower = TablePool(16, pool_end=0xC000, pin_all_but=pin_all_but)
    output, _, _ = build_and_run(source, tmp_path, lower, name='lower', memory_width=16)
    assert output == reference == b'NW' and lower.kept_inline == {PoolReason.TOO_WIDE: 1}
    assert lower.wflips_at() == _blocks_end(lower) < 0xC000


def test_a_program_that_outgrows_its_memory_with_no_pool_is_not_told_of_one(tmp_path: Path) -> None:
    # the table ends at op 1524, and the 540 ops of the wflip area after it pass the top of the memory (op 2048)
    with pytest.raises(FlipJumpException) as refused:
        build_and_run(_narrow_and_wide_tables(500, 540), tmp_path, None, memory_width=16)
    message = str(refused.value)
    assert message.startswith('Not enough space with the 16-bits memory-width: the wflip area of the segment at 0x0 ')
    assert 'reaches 0x10020. The op: Flip Word (unused + 16) by 3' in message and 'pool' not in message


def _forget_the_wide_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    """the control: a pool that says the wflip areas go right after its blocks, where its wide tables are"""
    monkeypatch.setattr(TablePool, 'wflips_at', _blocks_end)


def test_control_wflip_areas_placed_at_the_blocks_end_run_over_a_wide_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a 40-op table takes the 64-op slot after the block's: 62 ops lie between the block and it
    source = _narrow_and_wide_tables(40, 63)
    pool = TablePool(16)
    output, _, _ = build_and_run(source, tmp_path, pool, memory_width=16)
    assert output == b'NW' and _wide_site(pool).address == _blocks_end(pool) + 62 * 32
    assert pool.wflips_at() == _wide_site(pool).address + 40 * 32
    _forget_the_wide_tables(monkeypatch)
    with pytest.raises(FlipJumpException, match='Overlapping segments addresses'):
        build_and_run(source, tmp_path, TablePool(16), name='forgot', memory_width=16)


def test_control_wflip_areas_placed_at_the_blocks_end_hide_that_the_memory_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forget_the_wide_tables(monkeypatch)
    pool = TablePool(16)
    output, _, _ = build_and_run(_narrow_and_wide_tables(500, WFLIP_OPS_LEFT + 1), tmp_path, pool, memory_width=16)
    assert (
        output == b'NW' and pool.wflips_at() == _blocks_end(pool) < WIDE_TABLE_END
    )  # no refusal: the area is below the wide table


def _segments_from(fjm_path: Path, first_address: int) -> List[Tuple[int, int]]:
    """the [start, end) bit addresses of the file's segments from `first_address` on, lowest first"""
    reader = Reader(fjm_path)
    width = reader.memory_width
    segments = [
        (segment.segment_start * width, (segment.segment_start + segment.segment_length) * width)
        for segment in reader.memory_segments
    ]
    return sorted(segment for segment in segments if segment[0] >= first_address)


def test_the_wflip_areas_of_two_segments_follow_each_other_after_the_pool(tmp_path: Path) -> None:
    source = _narrow_and_wide_tables(500, 5, WFLIP_OPS_LEFT - 5)
    reference, _, _ = build_and_run(source, tmp_path, None, name='inline', memory_width=16)
    pool = TablePool(16)
    output, _, fjm_path = build_and_run(source, tmp_path, pool, memory_width=16)
    assert output == reference == b'NW' and pool.wflips_at() == WIDE_TABLE_END
    first_area_end = WIDE_TABLE_END + 5 * 32
    assert _segments_from(fjm_path, WIDE_TABLE_END) == [(WIDE_TABLE_END, first_area_end), (first_area_end, 1 << 16)]


@pytest.mark.parametrize(
    'wflip_ops, second_segment_wflip_ops, segment',
    [(WFLIP_OPS_LEFT + 1, 0, 0), (WFLIP_OPS_LEFT, 1, 0x2000), (5, WFLIP_OPS_LEFT - 4, 0x2000)],
    ids=['the-first', 'the-second-after-a-full-first', 'the-second'],
)
def test_a_wflip_area_with_no_room_after_the_pool_names_its_segment(
    tmp_path: Path, wflip_ops: int, second_segment_wflip_ops: int, segment: int
) -> None:
    source = _narrow_and_wide_tables(500, wflip_ops, second_segment_wflip_ops)
    assert build_and_run(source, tmp_path, None, name='inline', memory_width=16)[0] == b'NW'
    refusal = (
        rf'the wflip area of the segment at {hex(segment)} reaches 0x10020\. '
        r'The wflip areas come after the table pool, which ends at 0xfe80: lower pool_end'
    )
    with pytest.raises(FlipJumpException, match=refusal):
        build_and_run(source, tmp_path, TablePool(16), memory_width=16)
