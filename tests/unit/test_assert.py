"""
`assert condition, "message"`: an op that takes no space, and stops the assembly with its message when the condition
is 0. The condition sees constants, macro parameters and the labels declared above it.

The negative controls: every condition that fails has a twin that holds and assembles (test_the_condition_decides),
and a program whose asserts hold assembles to the same bytes as the program without them.
"""

from pathlib import Path

import pytest

from flipjump.utils.exceptions import FlipJumpParsingException, FlipJumpPreprocessorException
from tests.unit.unit_utils import MINIMAL_STARTUP, assemble_to_path

FIRST_LINE = 9  # the file's line of _program()'s first line


def _program(*lines: str) -> str:
    """a no-stl program: the startup, then `lines`, then a loop"""
    return MINIMAL_STARTUP + 'startup\n' + '\n'.join(lines) + '\nloop:\n;loop\n'


def _refusal(tmp_path: Path, *lines: str) -> str:
    """the error of the program that the preprocessor refuses"""
    with pytest.raises(FlipJumpPreprocessorException) as refused:
        assemble_to_path(_program(*lines), tmp_path)
    return str(refused.value)


@pytest.mark.parametrize(
    'condition, holds',
    [
        ('1', True),
        ('0', False),
        ('7', True),
        ('2 > 1', True),
        ('1 > 2', False),
        ('w == 64', True),
        ('w == 32', False),
        ('"ab" == 0x6261', True),
        ('"ab" == 0x6262', False),
        ('(1 <= 24 && 24 <= 16) || 24 == 24', True),
        ('(1 <= 20 && 20 <= 16) || 20 == 24', False),
    ],
)
def test_the_condition_decides(tmp_path: Path, condition: str, holds: bool) -> None:
    statement = f'assert {condition}, "the rule"'
    if holds:
        assemble_to_path(_program(statement), tmp_path)
    else:
        assert _refusal(tmp_path, statement).startswith('Assertion Error:\n  the rule')


def test_asserts_that_hold_take_no_space(tmp_path: Path) -> None:
    macro = ['def flip bit < IO {', '    assert bit < 8, "a bit of a byte"', '    IO + bit;', '}']
    with_asserts = _program(*macro, 'flip 1') + 'assert loop > 0, "the loop is not at 0"\n'
    without = _program(macro[0], macro[2], macro[3], 'flip 1')
    assert assemble_to_path(with_asserts, tmp_path).read_bytes() == assemble_to_path(without, tmp_path).read_bytes()


def test_a_failed_assert_at_the_top_level_says_where_it_is(tmp_path: Path) -> None:
    error = _refusal(tmp_path, 'assert w == 32, "this program needs w=32"')
    place = f"file {tmp_path / 'prog0.fj'} (line {FIRST_LINE})"
    assert error == f'Assertion Error:\n  this program needs w=32  (the assert at {place})\n'


def test_a_failed_assert_in_a_macro_shows_the_call_that_broke_the_rule(tmp_path: Path) -> None:
    macro = ['def set_fps fps {', '    assert 0 <= fps && fps <= 255, "set_fps: fps must be 0 to 255"', '}']
    error = _refusal(tmp_path, *macro, 'set_fps 255', 'set_fps 256')
    assert error == (
        'Assertion Error:\n  set_fps: fps must be 0 to 255\n'
        f"Macro call trace:\n  0) macro set_fps(1) (file {tmp_path / 'prog0.fj'} (line {FIRST_LINE + 4}))\n"
    )


def test_an_assert_sees_a_rep_index(tmp_path: Path) -> None:
    error = _refusal(tmp_path, 'def below_3 x {', '    assert x < 3, "x must be below 3"', '}', 'rep(5, i) below_3 i')
    assert 'x must be below 3' in error and 'rep(i=3, out of 0..4)' in error


def test_an_assert_sees_the_labels_above_it(tmp_path: Path) -> None:
    assemble_to_path(_program('here:', ';', 'assert here == 4*w, "here is the third op"'), tmp_path)
    assert 'here is at 0' in _refusal(tmp_path, 'here:', ';', 'assert here == 0, "here is at 0"')


def test_a_label_below_the_assert_cannot_be_evaluated(tmp_path: Path) -> None:
    error = _refusal(tmp_path, 'assert later > 0, "needs the label"', 'later:')
    place = f"file {tmp_path / 'prog0.fj'} (line {FIRST_LINE})"
    assert error == f"Macro Resolve Error:\n  Can't evaluate the condition of the assert at {place}.\n"


@pytest.mark.parametrize('statement', ['assert 1', 'assert 1, 5', 'assert , "message"', 'assert "message"'])
def test_a_malformed_assert_is_a_syntax_error(tmp_path: Path, statement: str) -> None:
    with pytest.raises(FlipJumpParsingException, match=f'line {FIRST_LINE}'):
        assemble_to_path(_program(statement), tmp_path)


def test_a_message_that_is_not_utf8_is_still_shown(tmp_path: Path) -> None:
    assert 'not utf-8' in _refusal(tmp_path, r'assert 0, "\xff not utf-8"')
