"""
unit-tests for the assembler: the language rules compile (and, where there's arithmetic,
produce the expected memory-word), and the error/edge cases raise the right exceptions.

the rule-tests assemble a tiny inline no-stl program; MINIMAL_STARTUP is exactly two ops,
so the first user op always lands at word-index 4 (flip-word) / 5 (jump-word).
"""

from pathlib import Path
from typing import List, Tuple

import pytest

from flipjump import assemble
from flipjump.assembler.fj_parser import parse_macro_tree
from flipjump.assembler.inner_classes.ops import INITIAL_MACRO_NAME
from flipjump.fjm.fjm_reader import Reader
from flipjump.utils.exceptions import (
    FlipJumpException,
    FlipJumpAssemblerException,
    FlipJumpParsingException,
    FlipJumpPreprocessorException,
)
from tests.unit.unit_utils import MINIMAL_STARTUP, assemble_to_path, compile_and_get_reader, add_segment_with_data

# the word-indices of the first user op (right after the 2-op MINIMAL_STARTUP).
FIRST_OP_FLIP_WORD = 4
FIRST_OP_JUMP_WORD = 5
OP = 2 * 64  # an op's size in bits, at the default memory width
FIRST_OP = 2 * OP  # the first user op's address


def _user_ops(reader: Reader) -> List[Tuple[int, int]]:
    """the (flip word, jump word) of every op after MINIMAL_STARTUP's two"""
    memory = reader.get_memory()
    return [(memory[i], memory[i + 1]) for i in range(FIRST_OP_FLIP_WORD, max(memory) + 1, 2)]


# --- language rules: each program should assemble into a valid .fjm ---


def _program(body: str) -> str:
    return MINIMAL_STARTUP + '\nstartup\n' + body


def test_flip_jump_op(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('a:\n8;a\n'), tmp_path)
    assert reader.get_memory()[FIRST_OP_FLIP_WORD] == 8


def test_jump_only_op(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('loop:\n;loop\n'), tmp_path)
    assert _user_ops(reader) == [(0, FIRST_OP)]


def test_flip_only_op(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('here:\n8;\nloop:\n;loop\n'), tmp_path)
    assert _user_ops(reader) == [(8, FIRST_OP + OP), (0, FIRST_OP + OP)]


def test_forward_and_backward_label_reference(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program(';forward\nback:\n;back\nforward:\n;back\n'), tmp_path)
    assert _user_ops(reader) == [(0, FIRST_OP + 2 * OP), (0, FIRST_OP + OP), (0, FIRST_OP + OP)]


def test_constant_definition_and_use(tmp_path: Path) -> None:
    # the constant X must be substituted into the jump-word of ";X".
    reader = compile_and_get_reader(_program('X = 5\n;X\n'), tmp_path)
    assert reader.get_memory()[FIRST_OP_JUMP_WORD] == 5


def test_expression_in_address(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('here:\n;(here + 2*w)\nl:\n;l\n'), tmp_path)
    assert _user_ops(reader) == [(0, FIRST_OP + OP), (0, FIRST_OP + OP)]


def test_rep_macro_call(tmp_path: Path) -> None:
    source = MINIMAL_STARTUP + '\ndef m a < IO {\n a+IO;\n}\nstartup\nrep(4, i) m i\nl:\n;l\n'
    reader = compile_and_get_reader(source, tmp_path)
    # IO is the second startup op, at address OP: op i flips IO + i and goes on to the next op
    flips = [(OP + i, FIRST_OP + (i + 1) * OP) for i in range(4)]
    assert _user_ops(reader) == flips + [(0, FIRST_OP + 4 * OP)]


def test_macro_definition_and_call(tmp_path: Path) -> None:
    source = MINIMAL_STARTUP + '\ndef m a {\n a;a\n}\nstartup\nm 8\nl:\n;l\n'
    reader = compile_and_get_reader(source, tmp_path)
    assert _user_ops(reader) == [(8, 8), (0, FIRST_OP + OP)]


def test_nested_macro_call(tmp_path: Path) -> None:
    source = MINIMAL_STARTUP + '\ndef inner a {\n a;a\n}\ndef outer b {\n inner b\n}\nstartup\nouter 8\nl:\n;l\n'
    reader = compile_and_get_reader(source, tmp_path)
    assert _user_ops(reader) == [(8, 8), (0, FIRST_OP + OP)]


def test_wflip_op(tmp_path: Path) -> None:
    # wflip of word 0x100 with bits {0, 2} set emits a first fj-op that flips address 0x100.
    reader = compile_and_get_reader(_program('wflip 0x100, 0x5, l\nl:\n;l\n'), tmp_path)
    assert reader.get_memory()[FIRST_OP_FLIP_WORD] == 0x100


def test_wflip_of_the_word_at_address_0(tmp_path: Path) -> None:
    # address 0 is a number like any other, not a reference to resolve
    reader = compile_and_get_reader(_program('wflip 0, 0x5, l\nl:\n;l\n'), tmp_path)
    assert reader.get_memory()[FIRST_OP_FLIP_WORD] == 0


def test_wflip_zero_value(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('wflip 0x100, 0, l\nl:\n;l\n'), tmp_path)
    # nothing to flip: one op that only jumps on
    assert _user_ops(reader) == [(0, FIRST_OP + OP), (0, FIRST_OP + OP)]


def test_pad_directive(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('pad 4\nl:\n;l\n'), tmp_path)
    # two ops came before it: two zero ops pad to the 4-op boundary
    assert _user_ops(reader) == [(0, 0), (0, 0), (0, FIRST_OP + 2 * OP)]


def test_reserve_directive(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('reserve 2*w\nl:\n;l\n'), tmp_path)
    # one op of zeros, kept out of the stored data
    assert _user_ops(reader) == [(0, 0), (0, FIRST_OP + OP)]
    assert [(s.segment_start, s.segment_length) for s in reader.memory_segments] == [(0, 6), (6, 2)]


def test_segment_directive(tmp_path: Path) -> None:
    reader = compile_and_get_reader(_program('segment 0x400\nl:\n;l\n'), tmp_path)
    # the op is alone in a segment at bit 0x400 (word 16); nothing lies between the startup and it
    memory = reader.get_memory()
    assert sorted(memory) == [0, 1, 2, 3, 16, 17] and (memory[16], memory[17]) == (0, 0x400)


def test_namespace(tmp_path: Path) -> None:
    source = 'ns A {\n def m {\n 5;6\n }\n}\n' + MINIMAL_STARTUP + '\nstartup\nA.m\nl:\n;l\n'
    reader = compile_and_get_reader(source, tmp_path)
    assert reader.get_memory()[FIRST_OP_FLIP_WORD] == 5


def test_multi_file_macro_sharing(tmp_path: Path) -> None:
    # file B calls a macro defined in file A; the macro's "5;6" op lands at the first word.
    file_a = MINIMAL_STARTUP + '\ndef shared {\n 5;6\n}\n'
    file_b = 'startup\nshared\nl:\n;l\n'
    reader = compile_and_get_reader([file_a, file_b], tmp_path)
    assert reader.get_memory()[FIRST_OP_FLIP_WORD] == 5
    assert reader.get_memory()[FIRST_OP_JUMP_WORD] == 6


# --- error handling / edge cases ---


def test_syntax_error_raises(tmp_path: Path) -> None:
    with pytest.raises(FlipJumpParsingException):
        assemble_to_path('this is not valid fj $$$ {{{', tmp_path)


def test_undefined_label_raises(tmp_path: Path) -> None:
    with pytest.raises(FlipJumpAssemblerException):
        assemble_to_path(_program(';undefined_label\n'), tmp_path)


def test_wrong_macro_argument_count_raises(tmp_path: Path) -> None:
    source = MINIMAL_STARTUP + '\ndef m a {\n a;a\n}\nstartup\nm 1, 2\nl:\n;l\n'
    with pytest.raises(FlipJumpPreprocessorException):
        assemble_to_path(source, tmp_path)


def test_duplicate_label_raises(tmp_path: Path) -> None:
    with pytest.raises(FlipJumpPreprocessorException):
        assemble_to_path(_program('dup:\ndup:\n;dup\n'), tmp_path)


def test_macro_recursion_depth_exceeded_raises(tmp_path: Path) -> None:
    source = 'def loop {\n    loop\n}\nloop\n'
    with pytest.raises(FlipJumpPreprocessorException):
        assemble_to_path(source, tmp_path, max_recursion_depth=50)


def test_address_beyond_memory_width_raises(tmp_path: Path) -> None:
    source = _program('segment 0x1000\n;0\n')
    with pytest.raises(FlipJumpAssemblerException):
        assemble_to_path(source, tmp_path, memory_width=8)


def test_assert_first_op_assembled_requires_a_segment_at_address_zero(tmp_path: Path) -> None:
    # the assembler must reject a program whose first op is not at address 0
    from flipjump.assembler.assembler import assert_first_op_assembled
    from flipjump.fjm.fjm_consts import FJMVersion
    from flipjump.fjm.fjm_writer import Writer

    not_at_zero = Writer(tmp_path / 'a.fjm', 16, FJMVersion.NormalVersion)
    add_segment_with_data(not_at_zero, 2, [10, 20])  # first op at word 2, not 0
    with pytest.raises(FlipJumpAssemblerException):
        assert_first_op_assembled(not_at_zero)

    at_zero = Writer(tmp_path / 'b.fjm', 16, FJMVersion.NormalVersion)
    add_segment_with_data(at_zero, 0, [10, 20])  # a segment holds the first op
    assert_first_op_assembled(at_zero)  # no raise


def test_assemble_rejects_program_not_starting_at_address_zero(tmp_path: Path) -> None:
    # a program with real ops but whose first segment is at a non-zero address has no first
    # op at 0 - the assembler must reject it (memory starts at another segment)
    source = 'segment 0x100\n;0\n'
    with pytest.raises(FlipJumpAssemblerException, match='no first op at address 0'):
        assemble_to_path(source, tmp_path, use_stl=False)


@pytest.mark.parametrize('body', ['loop', 'rep(1, i) loop'], ids=['a call', 'a rep'])
def test_endless_macro_recursion_is_refused_at_the_default_depth(tmp_path: Path, body: str) -> None:
    """the default depth is far deeper than python's own recursion limit allows by default: the preprocessor's
    limit must fire first, for a call and for a rep (each is more than one python call deep)"""
    source = f'def loop {{\n    {body}\n}}\n    loop\n'
    fj_path = tmp_path / 'loop.fj'
    fj_path.write_text(source)
    with pytest.raises(FlipJumpPreprocessorException, match='maximal macro-expansion recursive depth'):
        assemble([fj_path], tmp_path / 'loop.fjm', memory_width=64, show_progress=False, use_stl=False)


@pytest.mark.parametrize(
    'memory_width, message',
    [(64, 'Not enough space with the 64-bits memory-width'), (128, 'too many to assemble')],
)
def test_a_pad_of_too_many_ops_is_refused_by_name(tmp_path: Path, memory_width: int, message: str) -> None:
    fj_path = tmp_path / 'pad.fj'
    fj_path.write_text(';\n;\n;\npad 1 << 70\n;0\n')
    with pytest.raises(FlipJumpPreprocessorException, match=message):
        assemble([fj_path], tmp_path / 'pad.fjm', memory_width=memory_width, show_progress=False, use_stl=False)


# a program whose constants N and a.b.N a define may override
DEFINABLE_PROGRAM = MINIMAL_STARTUP + '''
N = 3
ns a {
  ns b {
    N = 4
  }
}
startup
loop:
    ;loop + N - N
'''


@pytest.mark.parametrize(
    'defines, error',
    [
        (
            {'N': 'undefined_name'},
            'Syntax Error in the define of "N" (-D N=undefined_name):\n  Can\'t evaluate expression:  undefined_name.',
        ),
        ({'N': '1 +'}, 'Syntax Error in the define of "N" (-D N=1 +)'),
        ({'a.b.N': '1 +'}, 'Syntax Error in the define of "a.b.N" (-D a.b.N=1 +)'),
        ({'N': '5 $ 6'}, 'Syntax Error in the define of "N" (-D N=5 $ 6)'),
        ({'N': '5 ` 6'}, 'Lexing Error in the define of "N" (-D N=5 ` 6): `'),
        ({'N': '..x'}, 'Syntax Error in the define of "N" (-D N=..x)'),
        ({'N': '5 ; 6'}, 'Syntax Error in the define of "N" (-D N=5 ; 6)'),
        ({'M': 7}, 'Error in the define of "M" (-D M=...):\n  override of non-defined constant "M"'),
        ({'2M': 7}, 'Error in the define of "2M" (-D 2M=...):\n  a define needs a (possibly dotted) name'),
    ],
    ids=[
        'a value with no value',
        'a syntax error',
        'a namespaced syntax error',
        'a bad token',
        'a lexing error',
        'too many leading dots',
        'an op for a value',
        'an unused define',
        'a bad name',
    ],
)
def test_an_error_in_a_define_names_the_define_and_never_a_file(
    tmp_path: Path, defines: dict, error: str  # type: ignore[type-arg]
) -> None:
    fj_path = tmp_path / 'p.fj'
    fj_path.write_text(DEFINABLE_PROGRAM)
    with pytest.raises(FlipJumpException) as raised:
        assemble([fj_path], tmp_path / 'p.fjm', memory_width=64, show_progress=False, use_stl=False, defines=defines)
    message = str(raised.value)
    assert error in message and 'Errors found in the -D defines.' in message
    assert 'file ' not in message and '.fj' not in message and str(tmp_path) not in message


def test_a_define_overrides_a_namespaced_constant(tmp_path: Path) -> None:
    fj_path = tmp_path / 'p.fj'
    fj_path.write_text(DEFINABLE_PROGRAM.replace(';loop + N - N', ';loop + a.b.N - 4'))
    jumps = []
    for defines in ({}, {'a.b.N': 'w - 59'}):  # the control: no define, a.b.N = 4. w - 59 is 5
        assemble([fj_path], tmp_path / 'p.fjm', memory_width=64, show_progress=False, use_stl=False, defines=defines)
        jumps.append(Reader(tmp_path / 'p.fjm').get_memory()[FIRST_OP_JUMP_WORD])
    assert jumps[1] == jumps[0] + 1


def test_the_defines_are_parsed_in_memory(tmp_path: Path) -> None:
    # the parser takes the defines themselves: the program starts at its own first file
    fj_path = tmp_path / 'p.fj'
    fj_path.write_text(DEFINABLE_PROGRAM)

    macros = parse_macro_tree([('f1', fj_path)], 64, True, {'N': '5', 'a.b.N': 'N + 1'})

    assert macros[INITIAL_MACRO_NAME].code_position.file == str(fj_path.absolute())


def test_a_pooled_assembly_leaves_none_of_its_data_to_the_cyclic_collector(tmp_path: Path) -> None:
    """assemble() runs with the cyclic collector off, so what it builds must be freed without it. (The lexer library
    leaves a few closures per parse; nothing that grows with the program.)"""
    import gc

    from flipjump.assembler.inner_classes.table_pool import TablePool

    fj_path = tmp_path / 'p.fj'
    fj_path.write_text('stl.startup\n    hex.xor x, y\n    stl.loop\nx: hex.hex 3\ny: hex.hex 5\n')
    gc.collect()
    gc.set_debug(gc.DEBUG_SAVEALL)  # keep what a collection finds, in gc.garbage
    try:
        assemble([fj_path], tmp_path / 'p.fjm', memory_width=64, show_progress=False, table_pool=TablePool(64))
        gc.collect()
        left = {type(found).__name__ for found in gc.garbage}
    finally:
        gc.set_debug(0)
        gc.garbage.clear()
    assert not left & {'PreprocessorData', 'TableMover', 'OpStream', 'OffsetGuard', 'Macro'}, left
