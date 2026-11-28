"""
unit-tests for the command-line interface (flipjump/flipjump_cli.py).

drives the public assemble_run_according_to_cmd_line_args entry-point with argument lists,
and checks get_version's defaulting/validation logic.
"""

import importlib
import io
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

import pytest

from flipjump import assemble_run_according_to_cmd_line_args, flipjump_cli
from flipjump.interpreter.io_devices.FixedIO import FixedIO
from flipjump.utils.exceptions import FlipJumpException, FlipJumpParsingException
from flipjump.fjm.fjm_consts import FJMVersion
from flipjump.fjm.fjm_reader import Reader, read_fjm_header
from flipjump.interpreter import fjm_run
from flipjump.flipjump_cli import add_arguments, get_argument_parser, get_version, parse_arguments
from flipjump.interpreter.fjm_run import FLAT_MEMORY_AUTO_MAX_WORDS
from tests.unit.unit_utils import (
    HELLO_NO_STL,
    PROGRAMS_DIR,
    assemble_to_path,
    high_segment_program,
    spy_engine_runs,
)


def _write_hello(tmp_path: Path) -> Path:
    fj_path = tmp_path / 'hello.fj'
    fj_path.write_text(HELLO_NO_STL.read_text())
    return fj_path


@contextmanager
def _exits_saying(capsys: pytest.CaptureFixture[str], message: str) -> Iterator[None]:
    """the command line stops with a usage error (exit code 2) that holds `message`"""
    capsys.readouterr()
    with pytest.raises(SystemExit) as exit_info:
        yield
    assert exit_info.value.code == 2
    assert message in capsys.readouterr().err


HELLO_OUTPUT = 'Hello, World!'


def _programs_stdout(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    """the stream that the standard io device writes the program's output to, from now on"""
    stdout = io.StringIO()
    monkeypatch.setattr(importlib.import_module('flipjump.interpreter.io_devices.StandardIO'), 'stdout', stdout)
    return stdout


def test_cli_assemble_only(tmp_path: Path) -> None:
    fj_path = _write_hello(tmp_path)
    out_path = tmp_path / 'out.fjm'
    assemble_run_according_to_cmd_line_args(
        cmd_line_args=['--asm', '-o', str(out_path), '--no-stl', '-w', '32', '-s', str(fj_path)]
    )
    assert out_path.is_file()
    assert Reader(out_path).memory_width == 32


@pytest.mark.parametrize(
    'flags, version',
    [
        ([], FJMVersion.CompressedSegmentsVersion),
        (['-v', '4'], FJMVersion.CompressedSegmentsVersion),
        (['-v', '3'], FJMVersion.CompressedVersion),
    ],
)
def test_cli_fjm_version_flag(tmp_path: Path, flags: List[str], version: FJMVersion) -> None:
    out_path = tmp_path / 'out.fjm'
    assemble_run_according_to_cmd_line_args(
        cmd_line_args=['--asm', '-o', str(out_path), '--no-stl', '-s', *flags, str(_write_hello(tmp_path))]
    )
    assert read_fjm_header(out_path).version == version
    assert Reader(out_path).version == version


def test_cli_run_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fjm_path = assemble_to_path(HELLO_NO_STL.read_text(), tmp_path)
    stdout = _programs_stdout(monkeypatch)
    assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', str(fjm_path)])
    assert stdout.getvalue() == HELLO_OUTPUT


def test_cli_assemble_and_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fj_path = _write_hello(tmp_path)
    stdout = _programs_stdout(monkeypatch)
    assemble_run_according_to_cmd_line_args(cmd_line_args=['--no-stl', '-s', str(fj_path)])
    assert stdout.getvalue() == HELLO_OUTPUT


from tests.unit.unit_utils import native_engine_required  # noqa: E402


@native_engine_required
def test_cli_flat_max_words_flag_is_plumbed_to_the_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # the flag parses into flat_max_words and the run completes; its storage-mode effect
    # (flat_max_words=4 -> 'hybrid') is covered by test_native_memory.py.
    args, _ = parse_arguments(cmd_line_args=['--run', '--flat-max-words', '4', 'x.fjm'])
    assert args.flat_max_words == 4
    fjm_path = assemble_to_path(HELLO_NO_STL.read_text(), tmp_path, memory_width=32)
    assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '--flat-max-words', '4', str(fjm_path)])
    assert 'Finished by looping' in capsys.readouterr().out


@native_engine_required
def test_cli_non_silent_run_reports_run_statistics(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fjm_path = assemble_to_path(HELLO_NO_STL.read_text(), tmp_path, memory_width=32)
    assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', str(fjm_path)])
    out = capsys.readouterr().out
    assert 'Finished by looping' in out
    assert 'ops executed' in out


def test_cli_mutually_exclusive_asm_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fj_path = _write_hello(tmp_path)
    with _exits_saying(capsys, 'not allowed with argument'):
        assemble_run_according_to_cmd_line_args(cmd_line_args=['-a', '-r', str(fj_path)])


def test_cli_invalid_width(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fj_path = _write_hello(tmp_path)
    out_path = tmp_path / 'out.fjm'
    with _exits_saying(capsys, '7 is not a memory-width'):
        assemble_run_according_to_cmd_line_args(
            cmd_line_args=['--asm', '-o', str(out_path), '--no-stl', '-w', '7', str(fj_path)]
        )


def test_cli_missing_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_path = tmp_path / 'out.fjm'
    with _exits_saying(capsys, 'does_not_exist.fj does not exist'):
        assemble_run_according_to_cmd_line_args(
            cmd_line_args=['--asm', '-o', str(out_path), '--no-stl', str(tmp_path / 'does_not_exist.fj')]
        )


# -D overrides a declaration, it does not make one: so every program here declares the constant it overrides
# (one that does not is test_cli_define_of_an_undeclared_constant_is_refused's)
DEFINE_PROG = """GREET = 0x41
stl.startup
stl.output_char GREET
stl.loop
"""

NAMESPACED_PROG = """ns a {
ns b {
GREET = 0x41
}
}
stl.startup
stl.output_char a.b.GREET
stl.loop
"""


def _assemble_with(tmp_path: Path, name: str, source: str, *defines: str) -> bytes:
    fj_path = tmp_path / f'{name}.fj'
    fj_path.write_text(source)
    out_path = tmp_path / f'{name}.fjm'
    args = ['--asm', '-o', str(out_path), '-w', '32']
    for define in defines:
        args += ['-D', define]
    assemble_run_according_to_cmd_line_args(cmd_line_args=args + [str(fj_path)])
    return out_path.read_bytes()


def test_cli_define_reaches_the_assembled_binary(tmp_path: Path) -> None:
    # two defines give two binaries, and the same define twice the same binary (the control: else "they differ"
    # could be true of any two runs). all three assemble in one process, so the later ones hit the stl-prefix
    # cache: a cache that served a stale override would fail the first assert
    a = _assemble_with(tmp_path, 'a', DEFINE_PROG, 'GREET = 0x41')
    b = _assemble_with(tmp_path, 'b', DEFINE_PROG, 'GREET = 0x58')
    again = _assemble_with(tmp_path, 'again', DEFINE_PROG, 'GREET = 0x41')
    assert a != b, 'the -D value did not reach the binary'
    assert a == again, 'the assembler is not deterministic - the difference above proves nothing'


def test_cli_define_overrides_the_programs_own_declaration(tmp_path: Path) -> None:
    # overriding 0x41 with 0x58 assembles exactly what writing 0x58 does; the inequality is the control
    overridden = _assemble_with(tmp_path, 'ov', DEFINE_PROG, 'GREET = 0x58')
    written = _assemble_with(tmp_path, 'wr', DEFINE_PROG.replace('0x41', '0x58'))
    untouched = _assemble_with(tmp_path, 'un', DEFINE_PROG)
    assert overridden == written, '-D did not replace the declaration'
    assert overridden != untouched, 'the two sources are identical - the equality proves nothing'


def test_cli_define_addresses_a_namespaced_constant_by_its_full_name(tmp_path: Path) -> None:
    # a constant declared in `ns a { ns b {` is a.b.GREET; the bare name names another (here undeclared) constant
    overridden = _assemble_with(tmp_path, 'ns_ov', NAMESPACED_PROG, 'a.b.GREET = 0x58')
    written = _assemble_with(tmp_path, 'ns_wr', NAMESPACED_PROG.replace('0x41', '0x58'))
    assert overridden == written

    with pytest.raises(FlipJumpParsingException):
        _assemble_with(tmp_path, 'ns_bare', NAMESPACED_PROG, 'GREET = 0x58')


def test_cli_define_of_an_undeclared_constant_is_refused(tmp_path: Path) -> None:
    # a define that meets no declaration is a typo
    bare_prog = DEFINE_PROG.replace('GREET = 0x41', '').replace('GREET', '0x41')
    assert 'GREET' not in bare_prog
    with pytest.raises(FlipJumpParsingException):
        _assemble_with(tmp_path, 'undeclared', bare_prog, 'GREET = 0x41')


def test_cli_define_of_a_parser_builtin_is_refused(tmp_path: Path) -> None:
    # `w` is set by -w, not declared by the program. the message is asserted: overriding `w` breaks the build in
    # several ways at once, so the exception alone would pass without the builtin's own refusal
    with pytest.raises(FlipJumpParsingException) as excinfo:
        _assemble_with(tmp_path, 'width', DEFINE_PROG, 'w = 64')
    assert 'override of non-defined constant' in str(excinfo.value), str(excinfo.value)


def test_cli_define_value_may_use_the_builtin_width(tmp_path: Path) -> None:
    # the defines file is read before the stl (see test_ptr_cell_bits.py), so a define's value may use the parser
    # builtin `w` (32 here: w + 33 is 65), but not an stl constant such as `dw` (write 2*w)
    computed = _assemble_with(tmp_path, 'computed', DEFINE_PROG, 'GREET = w + 33')
    literal = _assemble_with(tmp_path, 'literal', DEFINE_PROG, 'GREET = 65')
    assert computed == literal


def test_cli_define_is_repeatable_and_may_use_an_earlier_define(tmp_path: Path) -> None:
    # -D appends, in order: a later define sees an earlier one's overridden value, not the declared one
    source = 'BASE = 0\n' + DEFINE_PROG
    chained = _assemble_with(tmp_path, 'chained', source, 'BASE = 0x40', 'GREET = BASE + 1')
    literal = _assemble_with(tmp_path, 'lit2', source, 'BASE = 0x40', 'GREET = 0x41')
    assert chained == literal


def test_cli_define_without_a_value_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # a bare -D NAME is a typo, not an empty definition
    fj_path = tmp_path / 'defines.fj'
    fj_path.write_text(DEFINE_PROG)
    with _exits_saying(capsys, "-D expects NAME=VALUE, got 'GREET'"):
        assemble_run_according_to_cmd_line_args(
            cmd_line_args=['--asm', '-o', str(tmp_path / 'out.fjm'), '-w', '32', '-D', 'GREET', str(fj_path)]
        )


def test_cli_define_with_a_malformed_name_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # the name must be a (possibly dotted) identifier: else the error would point at the generated defines file
    for bad in ('2GREET', 'a..b', 'a.', 'GREET GREET'):
        with _exits_saying(capsys, 'a define needs a (possibly dotted) name'):
            _assemble_with(tmp_path, 'bad', DEFINE_PROG, bad + ' = 1')


def test_cli_define_repeated_for_one_name_still_needs_a_declaration(tmp_path: Path) -> None:
    # a define does not satisfy itself: a misspelled -D given twice is still refused
    with pytest.raises(FlipJumpParsingException):
        _assemble_with(tmp_path, 'twice', DEFINE_PROG, 'TYPO = 12', 'TYPO = 16')


def test_cli_define_repeated_for_a_declared_name_takes_the_last(tmp_path: Path) -> None:
    # the control of the test above: on a declared name the last -D wins, as two lines of one file would
    twice = _assemble_with(tmp_path, 'lastwins', DEFINE_PROG, 'GREET = 0x58', 'GREET = 0x41')
    once = _assemble_with(tmp_path, 'onceonly', DEFINE_PROG, 'GREET = 0x41')
    assert twice == once


def test_cli_define_refusal_names_the_define(tmp_path: Path) -> None:
    # the error names the -D, not a line of a file: not of the user's program (a position that exists there, and is
    # wrong), and not of the defines file (which the user never wrote)
    fj_path = tmp_path / 'prog.fj'
    fj_path.write_text(DEFINE_PROG)
    with pytest.raises(FlipJumpParsingException) as excinfo:
        assemble_run_according_to_cmd_line_args(
            cmd_line_args=['--asm', '-o', str(tmp_path / 'out.fjm'), '-w', '32', '-D', 'NOPE = 5', str(fj_path)]
        )
    message = str(excinfo.value)
    assert 'Error in the define of "NOPE" (-D NOPE=...)' in message and 'override of non-defined constant' in message
    assert re.search(r'in file .+? \(line', message) is None, message


def _no_error(message: str) -> None:
    raise AssertionError(f'unexpected error: {message}')


def test_get_version_default_with_outfile() -> None:
    assert get_version(None, True, _no_error) == FJMVersion.CompressedSegmentsVersion


def test_get_version_default_without_outfile() -> None:
    assert get_version(None, False, _no_error) == FJMVersion.NormalVersion


def test_get_version_explicit() -> None:
    assert get_version(2, False, _no_error) == FJMVersion.RelativeJumpVersion


def test_get_version_invalid_calls_error() -> None:
    def raise_error(message: str) -> None:
        raise SystemExit(message)

    with pytest.raises(SystemExit, match='version 99'):
        get_version(99, False, raise_error)


def test_cli_invalid_flat_max_words_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fjm_path = assemble_to_path(HELLO_NO_STL.read_text(), tmp_path)
    with _exits_saying(capsys, '0 is an invalid positive int value'):
        assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', '--flat-max-words', '0', str(fjm_path)])


def test_cli_invalid_io_mode_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # --io only accepts the registered mode names; rejected at parse time (no pygame needed)
    fjm_path = assemble_to_path(HELLO_NO_STL.read_text(), tmp_path)
    with pytest.raises(SystemExit):
        assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', '--io', 'hologram', str(fjm_path)])
    assert 'argument --io' in capsys.readouterr().err  # argparse rejected it, before any assemble/run


def test_cli_io_mode_parameters_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # mode parameters (whitespace-separated after the name) parse, but no current mode takes any
    fjm_path = assemble_to_path(HELLO_NO_STL.read_text(), tmp_path)
    with pytest.raises(SystemExit):
        assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', '--io', 'standard loud', str(fjm_path)])
    assert 'no parameters' in capsys.readouterr().err  # the factory's message reaches the user


def test_cli_io_default_is_the_programs_io_mode() -> None:
    # no --io: the io mode compiled into the .fjm decides (standard unless it was assembled with --io-mode)
    args, _ = parse_arguments(cmd_line_args=['prog.fjm'])
    assert args.io is None


def test_cli_no_output_flag_is_gone(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # --no_output was dropped: the standard device is built only by make_io_device()
    fjm_path = assemble_to_path(HELLO_NO_STL.read_text(), tmp_path)
    with _exits_saying(capsys, 'unrecognized arguments: --no_output'):
        assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', '--no_output', str(fjm_path)])


@pytest.mark.parametrize('flag', ['-V', '--flipjump-version'])
def test_cli_flipjump_version_flag(flag: str, capsys: pytest.CaptureFixture[str]) -> None:
    # -V / --flipjump-version print the package version and exit 0, before the required `files` positional.
    from flipjump import __version__

    with pytest.raises(SystemExit) as exc_info:
        parse_arguments(cmd_line_args=[flag])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == f'flipjump {__version__}'


# the options that 1.5.0 spelled with an underscore (and the fjm version, which it spelled --version)
_SPELLINGS = [
    (['--breakpoint-contains', 'x'], 'breakpoint_contains', ['x']),
    (['--lzma-preset', '5'], 'lzma_preset', 5),
    (['--max-recursion-depth', '7'], 'max_recursion_depth', 7),
    (['--no-stl'], 'no_stl', True),
    (['--fjm-version', '2'], 'fjm_version', 2),
    (['-v', '2'], 'fjm_version', 2),
]


@pytest.mark.parametrize('flags, dest, value', _SPELLINGS)
def test_cli_hyphen_spellings(flags: List[str], dest: str, value: object) -> None:
    default = getattr(parse_arguments(cmd_line_args=['a.fj'])[0], dest)
    assert default != value  # the control: the value is not just the default
    args, _ = parse_arguments(cmd_line_args=['a.fj', *flags])
    assert getattr(args, dest) == value


@pytest.mark.parametrize(
    'old',
    ['--breakpoint_contains', '--lzma_preset', '--max_recursion_depth', '--no_stl', '--flipjump_version', '--version'],
)
def test_cli_the_old_option_spellings_are_refused(old: str, capsys: pytest.CaptureFixture[str]) -> None:
    """1.5.0's spellings are an error, not silently accepted or read as another option."""
    with pytest.raises(SystemExit) as exc_info:
        parse_arguments(cmd_line_args=['a.fj', old, '2'])
    assert exc_info.value.code == 2
    assert f'unrecognized arguments: {old}' in capsys.readouterr().err


def _parser_options() -> List[str]:
    parser = get_argument_parser()
    add_arguments(parser)
    return [option for action in parser._actions for option in action.option_strings]


def test_cli_no_option_is_spelled_with_an_underscore() -> None:
    options = _parser_options()
    assert '--no-stl' in options  # the control: the list holds the options
    assert not [option for option in options if '_' in option]


# the span of a high_segment_program decides the flat window (the native engine's default window is 2^23
# words; the CLI's automatic limit is 2^24)
_SMALL_TOP, _BIG_TOP = 1 << 23, FLAT_MEMORY_AUTO_MAX_WORDS


def test_the_header_span_is_the_highest_segment_end(tmp_path: Path) -> None:
    fjm_path = assemble_to_path(high_segment_program(_SMALL_TOP), tmp_path, memory_width=32)
    expected = max(seg.segment_start + seg.segment_length for seg in Reader(fjm_path).memory_segments)
    assert read_fjm_header(fjm_path).span_words == expected == _SMALL_TOP + 4


def test_cli_flat_memory_flag_parses_and_excludes_flat_max_words(capsys: pytest.CaptureFixture[str]) -> None:
    args, _ = parse_arguments(cmd_line_args=['--run', '--flat-memory', 'x.fjm'])
    assert args.flat_memory and args.flat_max_words is None
    with _exits_saying(capsys, '--flat-memory'):
        parse_arguments(cmd_line_args=['--run', '--flat-memory', '--flat-max-words', '4', 'x.fjm'])
    # the control: --no-flat-memory sets no window, so --flat-max-words may come with it
    args, _ = parse_arguments(cmd_line_args=['--run', '--no-flat-memory', '--flat-max-words', '4', 'x.fjm'])
    assert (args.flat_memory, args.flat_max_words) == (False, 4)
    args, _ = parse_arguments(cmd_line_args=['--run', 'x.fjm'])
    assert args.flat_memory is None  # neither: as the .fjm says


def _run_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, top: int, *runs: List[str]
) -> List[Tuple[Optional[int], Optional[str]]]:
    """run the program (span top + 4) once per extra-argument list; -> [(flat_max_words passed, storage mode)]"""
    fjm_path = assemble_to_path(high_segment_program(top), tmp_path, memory_width=32)
    seen = spy_engine_runs(monkeypatch)
    for extra in runs:
        assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', *extra, str(fjm_path)])
    return [(words, mode) for words, _required, mode in seen]


@native_engine_required
@pytest.mark.usefixtures('clean_flat_mode_env')
def test_cli_small_span_runs_flat_without_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # span 2^23 + 4 <= 2^24: automatic --flat-memory (the engine default alone would be 'hybrid');
    # an explicit --flat-max-words still wins
    seen = _run_modes(tmp_path, monkeypatch, _SMALL_TOP, [], ['--flat-max-words', '4'])
    assert seen == [(_SMALL_TOP + 4, 'flat'), (4, 'hybrid')]


@native_engine_required
@pytest.mark.usefixtures('clean_flat_mode_env')
def test_cli_big_span_needs_the_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # span 2^24 + 4 > 2^24: no automatic window (the engine default -> 'hybrid'); --flat-memory -> 'flat'
    seen = _run_modes(tmp_path, monkeypatch, _BIG_TOP, [], ['--flat-memory'])
    assert seen == [(None, 'hybrid'), (_BIG_TOP + 4, 'flat')]


# hexlib programs whose tables are declared relocatable (hex.exact_xor's and its kin's, the bit shifts')
_HEXLIB = PROGRAMS_DIR / 'hexlib_tests'
_POOLED_PROGRAMS = {
    'and': [_HEXLIB / '2params' / 'and.fj'],
    'basic_math': [_HEXLIB / 'basics1' / 'basic_math.fj'],
    'shl_bit': [_HEXLIB / 'basics2' / 'shift_utils.fj', _HEXLIB / 'basics2' / 'shl_bit.fj'],
    'shr_bit': [_HEXLIB / 'basics2' / 'shift_utils.fj', _HEXLIB / 'basics2' / 'shr_bit.fj'],
}


def _cli_assemble(tmp_path: Path, name: str, files: List[Path], *options: str) -> Path:
    out_path = tmp_path / f'{name}.fjm'
    assemble_run_according_to_cmd_line_args(
        cmd_line_args=['--asm', '-s', '-o', str(out_path), *options, *(str(path) for path in files)]
    )
    return out_path


def _output_and_ops(fjm_path: Path) -> Tuple[bytes, int]:
    io_device = FixedIO(b'')
    statistics = fjm_run.run(fjm_path, io_device=io_device, show_progress=False)
    return io_device.get_output(allow_incomplete_output=True), statistics.op_counter


@pytest.mark.parametrize('program', sorted(_POOLED_PROGRAMS))
def test_cli_pool_tables_runs_the_same_program_in_fewer_ops(tmp_path: Path, program: str) -> None:
    files = _POOLED_PROGRAMS[program]
    plain = _cli_assemble(tmp_path, 'plain', files)
    pooled = _cli_assemble(tmp_path, 'pooled', files, '--pool-tables')
    assert pooled.read_bytes() != plain.read_bytes()  # the pool moved tables
    (plain_output, plain_ops), (pooled_output, pooled_ops) = _output_and_ops(plain), _output_and_ops(pooled)
    assert plain_output and pooled_output == plain_output
    assert pooled_ops < plain_ops


def test_cli_pool_tables_runs_a_program_that_reads_through_pointers_the_same(tmp_path: Path) -> None:
    # a pointer may read any word raw, so the pool pins none (pins.unpin): the tables still move
    files = [PROGRAMS_DIR / 'concept_checks' / 'hex_ptr.fj']
    plain, pooled = _cli_assemble(tmp_path, 'plain', files), _cli_assemble(tmp_path, 'pooled', files, '--pool-tables')
    assert pooled.read_bytes() != plain.read_bytes()
    assert _output_and_ops(pooled)[0] == _output_and_ops(plain)[0] != b''


def test_cli_pin_all_but_names_the_pointed_cells_and_the_pool_pins_the_rest(tmp_path: Path) -> None:
    # hex_ptr's pointers reach d0..d3: named raw, the pool lays its blocks out and pins the other words
    files = [PROGRAMS_DIR / 'concept_checks' / 'hex_ptr.fj']
    plain, raw = _cli_assemble(tmp_path, 'plain', files), _cli_assemble(tmp_path, 'raw', files, '--pool-tables')
    named = _cli_assemble(tmp_path, 'named', files, '--pool-tables', '--pin-all-but', 'd0,d1:1,d2,d3')
    assert named.read_bytes() != raw.read_bytes()
    assert _output_and_ops(named)[0] == _output_and_ops(plain)[0] != b''


@pytest.mark.parametrize(
    'options, message',
    [
        (['--pin-all-but', 'd0'], '--pin-all-but needs --pool-tables.'),
        (['--pool-options', 'pool-end=0x1000'], '--pool-options needs --pool-tables.'),
        (['--pool-tables', '--pin-all-but', 'd0:x'], "--pin-all-but expects LABEL or LABEL:OPS"),
        (['--pool-tables', '--pool-options', 'max-slot-ops'], "pin-incomplete-groups), got 'max-slot-ops'"),
        (['--pool-tables', '--pool-options', 'max-slot-ops=x'], "pin-incomplete-groups), got 'max-slot-ops=x'"),
        (['--pool-tables', '--pool-options', 'max_slot_ops=8'], "pin-incomplete-groups), got 'max_slot_ops=8'"),
        (['--pool-tables', '--pool-options', 'heat=1'], "pin-incomplete-groups), got 'heat=1'"),
        (['--pool-tables', '--pool-options', ''], "pin-incomplete-groups), got ''"),
    ],
)
def test_cli_pin_all_but_refuses_a_bad_use(
    tmp_path: Path, options: List[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # a pool flag without --pool-tables, an OPS that is no positive number, or a pool option that is not NAME=NUMBER
    with _exits_saying(capsys, message):
        _cli_assemble(tmp_path, 'bad', [PROGRAMS_DIR / 'concept_checks' / 'hex_ptr.fj'], *options)


def test_cli_pool_tables_refuses_a_program_that_leaves_its_tables_no_room(tmp_path: Path) -> None:
    # prime_sieve reserves the upper half of memory after its code: no room for its tables above the program
    with pytest.raises(FlipJumpException, match='has no room for'):
        _cli_assemble(tmp_path, 'pooled', [PROGRAMS_DIR / 'prime_sieve.fj'], '--pool-tables')


def test_pin_all_but_cells_are_labels_and_labels_with_ops() -> None:
    cells = flipjump_cli.parse_unpinned_cells('a, b:4,f1:l3:go---d,f1:l3:go---d:2', _no_error)
    assert cells == ['a', ('b', 4), 'f1:l3:go---d', ('f1:l3:go---d', 2)]  # a macro's own label holds colons too
    assert flipjump_cli.parse_unpinned_cells('', _no_error) == []  # no cell: pin every word


@pytest.mark.parametrize('text', ['d0:x', 'x:\u00b2', 'x:0', ':2', 'a,,b', ',', 'a:'])
def test_pin_all_but_refuses_a_cell_it_cannot_read(text: str) -> None:
    errors: List[str] = []
    flipjump_cli.parse_unpinned_cells(text, errors.append)
    assert errors and 'expects LABEL or LABEL:OPS' in errors[0]


def _pool_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str, *options: str) -> List[str]:
    """the lines `fj --asm --pool-tables` prints about the pool, for a program"""
    fj_path = tmp_path / 'pool.fj'
    fj_path.write_text(source)
    arguments = [str(fj_path), '--asm', '-o', str(tmp_path / 'pool.fjm'), '--pool-tables', *options]
    assemble_run_according_to_cmd_line_args(cmd_line_args=arguments)
    lines = capsys.readouterr().out.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith('  table pool:'))
    return lines[start:]


def test_cli_pool_summary_says_no_table_moved(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _pool_summary(tmp_path, capsys, '    ;0\n', '--no-stl') == [
        '  table pool:      no table moved; 0 words pinned'
    ]


def test_cli_pool_summary_lists_what_stayed_as_it_was_and_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = (
        'stl.startup\n    hex.zero ret\n    stl.fcall func, ret\n    stl.loop\nfunc:\n    stl.fret ret\nret: hex.hex\n'
    )
    summary = _pool_summary(tmp_path, capsys, source, '--pool-options', 'max-slot-ops=8')
    assert summary[0].startswith('  table pool:      no table moved; 0 words pinned')
    assert summary[1:] == ['    tables kept in place: 1 - it is wider than any slot']
    summary = _pool_summary(tmp_path, capsys, source)
    assert summary[0].startswith('  table pool:      1 tables moved, from 0x') and summary[0].endswith(
        '; 0 words pinned'
    )
    assert summary[1:] == ['    words not pinned: 1 - an op jumps through it without arming it']
