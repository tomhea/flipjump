"""
unit-tests for the program's own run defaults in the python API (fjm_run.flat_window, used by
flipjump_quickstart.run / debug and by the `fj` command line alike): the io device and the flat-memory window
the .fjm's header asks for, the assemble_and_* helpers compiling them in, and the package's exports.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

import flipjump
from flipjump import assemble_run_according_to_cmd_line_args, flipjump_quickstart
from flipjump.fjm import fjm_reader
from flipjump.fjm.fjm_consts import FJMVersion, IO_MODE_NAMES, IO_MODE_PC, IO_MODE_STANDARD, RUN_FLAG_FLAT_MEMORY
from flipjump.fjm.fjm_reader import FjmHeader, read_fjm_header
from flipjump.interpreter.io_devices.cli_devices import IO_MODES
from flipjump.interpreter.io_devices.StandardIO import StandardIO
from flipjump.interpreter import fjm_run
from flipjump.interpreter.fjm_run import (
    DEFAULT_FLAT_MAX_WORDS,
    FLAT_MEMORY_AUTO_MAX_WORDS,
    FlatWindow,
    env_flat_max_words,
    flat_window,
)
from flipjump.utils.exceptions import FlipJumpFlatMemoryException, IOReadOnEOF
from tests.unit.unit_utils import (
    MINIMAL_STARTUP,
    assemble_to_path,
    high_segment_program,
    native_engine_required,
    patch_run_header,
    spy_engine_runs,
    spy_io_modes,
)

pytestmark = pytest.mark.usefixtures('clean_flat_mode_env')


def test_the_compiled_io_modes_are_the_io_devices() -> None:
    # a mode with no device would break `fj --run`; a device with no mode could not be compiled into a .fjm
    assert set(IO_MODE_NAMES.values()) == set(IO_MODES)


def test_the_package_exports_the_run_header_api() -> None:
    for name in ('IO_MODE_STANDARD', 'IO_MODE_PC', 'RUN_FLAG_FLAT_MEMORY', 'FjmHeader', 'read_fjm_header'):
        assert hasattr(flipjump, name) and name in flipjump.__all__


def test_the_package_exports_the_io_devices() -> None:
    for name in ('IODevice', 'StandardIO', 'FixedIO', 'BrokenIO', 'IODeviceException', 'IOReadOnEOF'):
        assert hasattr(flipjump, name) and name in flipjump.__all__
    for name in ('InMemoryScreen', 'KeyboardIO', 'KeyEvent', 'ScriptedKeyEventSource', 'PcIO'):
        assert hasattr(flipjump, name) and name in flipjump.__all__
    assert issubclass(flipjump.FixedIO, flipjump.IODevice)


def test_a_scripted_pc_device_is_built_from_the_package_names_alone() -> None:
    screen = flipjump.InMemoryScreen()
    keys = flipjump.ScriptedKeyEventSource([flipjump.KeyEvent(tic=0, is_down=True, keycode=0x61)])
    device = flipjump.PcIO(screen, flipjump.KeyboardIO(keys))
    assert sum(int(device.read_bit()) << bit for bit in range(4)) == 0x9  # a key was pressed
    assert sum(int(device.read_bit()) << bit for bit in range(8)) == 0x61
    for byte in bytes([0x01, 1, 0, 1, 0, 1, 0x1F]):  # init_screen 1 x 1 at 1 bit a colour, then present
        device.write_byte(byte)
    assert (screen.width, screen.frame_count) == (1, 1)


def test_the_exported_eof_is_what_the_devices_raise() -> None:
    assert flipjump.IOReadOnEOF is IOReadOnEOF
    with pytest.raises(flipjump.IOReadOnEOF):
        flipjump.InMemoryScreen().read_bit()
    with pytest.raises(flipjump.IOReadOnEOF):
        flipjump.FixedIO(b'').read_bit()


def test_the_package_exports_the_pool_and_debugging_helpers() -> None:
    for name in ('heat_key', 'load_debugging_labels', 'read_fjm_memory'):
        assert hasattr(flipjump, name) and name in flipjump.__all__
    assert flipjump.heat_key('f1:l23:hex.add:f2:l7:hex.tables.add') == 'hex.add:hex.tables.add'


def test_read_fjm_memory_gives_the_words_of_the_file(tmp_path: Path) -> None:
    fjm_path = assemble_to_path(MINIMAL_STARTUP + '\nstartup\n0x100;8\n', tmp_path)
    memory = flipjump.read_fjm_memory(fjm_path)
    assert (memory[4], memory[5]) == (0x100, 8)  # the first op after the startup's two
    assert memory == fjm_reader.Reader(fjm_path).memory
    assert type(memory) is dict and (1 << 40) not in memory  # only the file's words: no entry appears when read


def test_load_debugging_labels_reads_the_file_assemble_wrote(tmp_path: Path) -> None:
    source = tmp_path / 'program.fj'
    source.write_text(MINIMAL_STARTUP + '\nstartup\nhere:\n;here\n')
    labels_path = tmp_path / 'program.fjd'
    flipjump.assemble([source], tmp_path / 'program.fjm', debugging_file_path=labels_path, show_progress=False)
    labels = flipjump.load_debugging_labels(labels_path)
    assert [address for label, address in labels.items() if label.endswith('here')] == [2 * 2 * 64]


def test_the_package_exports_only_names_it_has() -> None:
    assert len(set(flipjump.__all__)) == len(flipjump.__all__)
    assert [name for name in flipjump.__all__ if not hasattr(flipjump, name)] == []


@pytest.mark.parametrize('io_mode, expected', [(0, 'standard'), (IO_MODE_PC, 'pc')])
def test_run_without_a_device_uses_the_compiled_io_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, io_mode: int, expected: str
) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    patch_run_header(fjm_path, io_mode=io_mode)
    modes = spy_io_modes(monkeypatch)
    flipjump_quickstart.run(fjm_path, show_progress=False, print_termination=False)
    assert modes == [expected]
    # an explicit device always wins: the compiled mode is not even looked at
    flipjump_quickstart.run(fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False)
    assert modes == [expected]


@native_engine_required
def test_run_follows_the_compiled_flat_memory_flag_and_the_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = FLAT_MEMORY_AUTO_MAX_WORDS  # a span over the automatic limit
    span = top + 4
    fjm_path = assemble_to_path(high_segment_program(top), tmp_path, memory_width=32)
    seen = spy_engine_runs(monkeypatch)

    def run(**kwargs: Any) -> Tuple[Optional[int], bool, Optional[str]]:
        flipjump_quickstart.run(
            fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False, **kwargs
        )
        return seen[-1]

    assert run() == (DEFAULT_FLAT_MAX_WORDS, False, 'hybrid')
    assert run(flat_memory=True) == (span, True, 'flat')
    assert run(flat_memory=False) == (DEFAULT_FLAT_MAX_WORDS, False, 'hybrid')
    patch_run_header(fjm_path, run_flags=RUN_FLAG_FLAT_MEMORY)
    assert run() == (span, True, 'flat')
    assert run(flat_memory=True) == (span, True, 'flat')
    assert run(flat_memory=False) == (DEFAULT_FLAT_MAX_WORDS, False, 'hybrid')
    assert run(flat_max_words=4) == (4, False, 'hybrid')
    assert run(flat_memory=False, flat_max_words=4) == (4, False, 'hybrid')


@native_engine_required
def test_a_small_program_runs_flat_from_the_api_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    seen = spy_engine_runs(monkeypatch)
    flipjump_quickstart.run(fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False)
    assert seen == [((1 << 10) + 4, False, 'flat')]


@native_engine_required
def test_a_failed_compiled_flat_memory_says_what_asked_for_it_from_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fjm_path = assemble_to_path(high_segment_program(FLAT_MEMORY_AUTO_MAX_WORDS), tmp_path, memory_width=32)
    span = read_fjm_header(fjm_path).span_words
    patch_run_header(fjm_path, run_flags=RUN_FLAG_FLAT_MEMORY)
    monkeypatch.setenv('FLIPJUMP_TEST_FLAT_ALLOC_FAIL', '1')
    for flat_memory, source in ((None, 'fjm'), (True, 'flat_memory')):
        with pytest.raises(FlipJumpFlatMemoryException) as failure:
            flipjump_quickstart.run(
                fjm_path,
                io_device=StandardIO(False),
                show_progress=False,
                print_termination=False,
                flat_memory=flat_memory,
            )
        assert (failure.value.source, failure.value.window_words) == (source, span)
        assert '--' not in str(failure.value)  # a python caller gave no command-line flag: the message names none
    # the control: the advice works - flat_memory=False runs it (paged), whatever the .fjm says
    statistics = flipjump_quickstart.run(
        fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False, flat_memory=False
    )
    assert statistics.storage_mode == 'paged'


def spy_engine_windows(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """record the flat_max_words of every native Memory made from now on (the argument is missing: None)"""
    real_core = fjm_run._fjcore
    windows: List[Any] = []

    class Core:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_core, name)

        @staticmethod
        def Memory(*args: Any, **kwargs: Any) -> Any:
            windows.append(kwargs.get('flat_max_words'))
            return real_core.Memory(*args, **kwargs)

    monkeypatch.setattr(fjm_run, '_fjcore', Core())
    return windows


@native_engine_required
@pytest.mark.parametrize('value, words', [(None, None), ('4', 4), ('0x10', 16), ('010', 8), (' +6', 6), ('many', None)])
def test_python_reads_the_environment_window_and_hands_the_engine_a_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: Optional[str], words: Optional[int]
) -> None:
    # None: the variable sets no window, so the small program gets its span (flat_window's automatic window)
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    if value is not None:
        monkeypatch.setenv('FLIPJUMP_FLAT_MAX_WORDS', value)
    windows = spy_engine_windows(monkeypatch)
    fjm_run.run(fjm_path, io_device=StandardIO(False))
    assert windows == [(1 << 10) + 4 if words is None else words]


@native_engine_required
def test_a_failed_flat_window_reports_the_array_the_engine_tried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the window ends between the program's two segments: the array holds only the low one
    fjm_path = assemble_to_path(high_segment_program(1 << 20), tmp_path, memory_width=32)
    low_segment_end = read_fjm_header(fjm_path).segments[0][1]
    monkeypatch.setenv('FLIPJUMP_TEST_FLAT_ALLOC_FAIL', '1')
    with pytest.raises(FlipJumpFlatMemoryException) as failure:
        fjm_run.run(fjm_path, io_device=StandardIO(False), flat_max_words=1 << 12, flat_required=True)
    assert low_segment_end < 1 << 12 and failure.value.window_words == low_segment_end
    assert f'of {low_segment_end} words' in str(failure.value)  # the engine's own text says the same


def test_the_api_rejects_two_flat_windows(tmp_path: Path) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    run_kwargs: Dict[str, Any] = {'io_device': StandardIO(False), 'show_progress': False, 'print_termination': False}
    with pytest.raises(ValueError, match='give one of them'):
        flipjump_quickstart.run(fjm_path, flat_memory=True, flat_max_words=4, **run_kwargs)
    flipjump_quickstart.run(fjm_path, flat_memory=False, flat_max_words=4, **run_kwargs)  # the control


@pytest.mark.parametrize(
    'value, words',
    [('16', 16), ('0x10', 16), ('0X10', 16), ('010', 8), ('+16', 16), (' 16', 16), ('16 words', 16)]
    + [('', 0), ('0', 0), ('many', 0), ('0x', 0)],  # 0: the engine does not use it
)
def test_the_env_window_is_read_like_the_engine_reads_it(
    monkeypatch: pytest.MonkeyPatch, value: str, words: int
) -> None:
    monkeypatch.setenv('FLIPJUMP_FLAT_MAX_WORDS', value)
    assert env_flat_max_words() == words


@pytest.mark.parametrize('span', [0, 1])
def test_the_flat_window_is_at_least_one_word(span: int) -> None:
    header = FjmHeader(32, FJMVersion.NormalVersion, 0, 0, [(0, span, 0, 0)] if span else [], data_offset=0)
    assert header.span_words == span
    assert flat_window(header, flat_memory=True) == FlatWindow(1, True, 'flat_memory')
    assert flat_window(header) == FlatWindow(1, False, 'auto')


@pytest.mark.parametrize('flat_memory', [False, True])
def test_assemble_compiles_flat_memory_in(tmp_path: Path, flat_memory: bool) -> None:
    fj_path = tmp_path / 'p.fj'
    fj_path.write_text(MINIMAL_STARTUP + '\nstartup\nloop: ;loop\n')
    fjm_path = tmp_path / 'p.fjm'
    flipjump_quickstart.assemble(
        [fj_path], fjm_path, use_stl=False, memory_width=32, show_progress=False, flat_memory=flat_memory
    )
    assert read_fjm_header(fjm_path).run_flags == (RUN_FLAG_FLAT_MEMORY if flat_memory else 0)


def test_a_device_the_api_created_is_closed_and_a_given_one_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    closed: List[str] = []

    class Device(StandardIO):
        def __init__(self, name: str) -> None:
            super().__init__(False)
            self.name = name

        def close(self) -> None:
            closed.append(self.name)

    monkeypatch.setattr(flipjump_quickstart, 'make_io_device', lambda mode: Device('created'))
    flipjump_quickstart.run(fjm_path, show_progress=False, print_termination=False)
    flipjump_quickstart.run(fjm_path, io_device=Device('given'), show_progress=False, print_termination=False)
    assert closed == ['created']


@pytest.mark.parametrize('flat_memory, io_mode', [(True, 0), (False, IO_MODE_PC), (True, IO_MODE_PC)])
@pytest.mark.parametrize('helper', ['assemble_and_run', 'assemble_and_debug', 'assemble_and_run_test_output'])
def test_the_assemble_and_helpers_compile_the_flags_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper: str, flat_memory: bool, io_mode: int
) -> None:
    fj_path = tmp_path / 'p.fj'
    fj_path.write_text(MINIMAL_STARTUP + '\nstartup\nloop: ;loop\n')
    headers = _spy_debugged_headers(monkeypatch)
    flags = {'flat_memory': flat_memory, 'io_mode': io_mode}  # unequal pairs: a swap of the two is caught
    kwargs: Dict[str, Any] = {'use_stl': False, 'memory_width': 32, 'show_progress': False, 'print_termination': False}
    if helper == 'assemble_and_run_test_output':
        getattr(flipjump_quickstart, helper)([fj_path], b'', b'', **kwargs, **flags)
    else:
        getattr(flipjump_quickstart, helper)([fj_path], **kwargs, **flags)
    assert [(h.run_flags, h.io_mode) for h in headers] == [(RUN_FLAG_FLAT_MEMORY if flat_memory else 0, io_mode)]


def _spy_debugged_headers(monkeypatch: pytest.MonkeyPatch) -> List[FjmHeader]:
    """record the header of every .fjm that debug() or run_test_output() runs (on a standard device: whatever io mode
    was compiled in, a test opens no window)"""
    headers: List[FjmHeader] = []
    real_debug = flipjump_quickstart.debug

    def debug(fjm_path: Path, *args: Any, **kwargs: Any) -> Any:
        headers.append(read_fjm_header(fjm_path))
        kwargs['io_device'] = StandardIO(False)
        return real_debug(fjm_path, *args, **kwargs)

    monkeypatch.setattr(flipjump_quickstart, 'debug', debug)
    monkeypatch.setattr(flipjump_quickstart, 'run_test_output', _run_test_output_through(debug))
    return headers


def _run_test_output_through(debug: Any) -> Any:
    """run_test_output, routed through the spying debug (it calls fjm_run directly otherwise)"""

    def run_test_output(fjm_path: Path, fixed_input: bytes, expected_output: bytes, **kwargs: Any) -> bool:
        debug(fjm_path, None, show_progress=False, print_termination=False)
        return True

    return run_test_output


@pytest.mark.parametrize(
    'helper', ['assemble', 'assemble_and_run', 'assemble_and_debug', 'assemble_and_run_test_output']
)
def test_the_compiled_io_mode_is_standard_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper: str
) -> None:
    fj_path = tmp_path / 'p.fj'
    fj_path.write_text(MINIMAL_STARTUP + '\nstartup\nloop: ;loop\n')
    headers = _spy_debugged_headers(monkeypatch)
    kwargs: Dict[str, Any] = {'use_stl': False, 'memory_width': 32, 'show_progress': False}
    if helper == 'assemble':
        flipjump_quickstart.assemble([fj_path], tmp_path / 'p.fjm', **kwargs)
        headers.append(read_fjm_header(tmp_path / 'p.fjm'))
    elif helper == 'assemble_and_run_test_output':
        flipjump_quickstart.assemble_and_run_test_output([fj_path], b'', b'', print_termination=False, **kwargs)
    else:
        getattr(flipjump_quickstart, helper)([fj_path], print_termination=False, **kwargs)
    assert [header.io_mode for header in headers] == [IO_MODE_STANDARD]


# --- one header read per run ---


def _count_header_reads(monkeypatch: pytest.MonkeyPatch) -> List[Path]:
    """record the .fjm of every header parse from now on"""
    reads: List[Path] = []
    real_read_header = fjm_reader._read_header

    def counting(fjm_file: Any, input_file: Path) -> FjmHeader:
        reads.append(input_file)
        return real_read_header(fjm_file, input_file)

    monkeypatch.setattr(fjm_reader, '_read_header', counting)
    return reads


@pytest.mark.parametrize('engine', ['native', 'fast-python'], indirect=True)
@pytest.mark.parametrize('version', [FJMVersion.NormalVersion, FJMVersion.CompressedSegmentsVersion])
def test_a_cli_run_reads_the_header_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, version: FJMVersion
) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32, fjm_version=version)
    reads = _count_header_reads(monkeypatch)

    assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', str(fjm_path)])

    assert reads == [fjm_path]


def test_the_cli_leaves_the_device_to_debug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # --io reaches debug, which makes the device (and closes it)
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    patch_run_header(fjm_path, io_mode=IO_MODE_PC)
    seen: List[Any] = []
    real_debug = flipjump_quickstart.debug

    def debug(*args: Any, **kwargs: Any) -> Any:
        seen.append((kwargs.get('io_device'), kwargs.get('io_mode')))
        kwargs['io_mode'] = 'standard'
        return real_debug(*args, **kwargs)

    monkeypatch.setattr(flipjump_quickstart, 'debug', debug)
    assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', str(fjm_path)])
    assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', '--io', 'standard', str(fjm_path)])
    assert seen == [(None, None), (None, 'standard')]


def test_debug_runs_with_the_io_mode_it_is_given(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    patch_run_header(fjm_path, io_mode=IO_MODE_PC)
    modes = spy_io_modes(monkeypatch)
    run_kwargs: Dict[str, Any] = {'show_progress': False, 'print_termination': False}
    flipjump_quickstart.debug(fjm_path, None, io_mode='standard', **run_kwargs)
    flipjump_quickstart.debug(fjm_path, None, **run_kwargs)  # the control: the compiled mode
    assert modes == ['standard', IO_MODE_NAMES[IO_MODE_PC]]


@native_engine_required
def test_fjm_run_chooses_the_flat_window_like_flipjump_run(tmp_path: Path) -> None:
    # fjm_run.run speaks flat_memory too, and follows the .fjm's flat memory flag
    fjm_path = assemble_to_path(high_segment_program(FLAT_MEMORY_AUTO_MAX_WORDS), tmp_path, memory_width=32)

    def storage_mode(**kwargs: Any) -> Optional[str]:
        return fjm_run.run(fjm_path, io_device=StandardIO(False), **kwargs).storage_mode

    assert (storage_mode(), storage_mode(flat_memory=True)) == ('hybrid', 'flat')
    patch_run_header(fjm_path, run_flags=RUN_FLAG_FLAT_MEMORY)
    assert (storage_mode(), storage_mode(flat_memory=False)) == ('flat', 'hybrid')
    assert storage_mode(flat_max_words=4, flat_required=True) == 'hybrid'


@native_engine_required
def test_fjm_run_says_what_asked_for_the_flat_memory_it_could_not_allocate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fjm_path = assemble_to_path(high_segment_program(FLAT_MEMORY_AUTO_MAX_WORDS), tmp_path, memory_width=32)
    patch_run_header(fjm_path, run_flags=RUN_FLAG_FLAT_MEMORY)
    monkeypatch.setenv('FLIPJUMP_TEST_FLAT_ALLOC_FAIL', '1')
    with pytest.raises(FlipJumpFlatMemoryException) as failure:
        fjm_run.run(fjm_path, io_device=StandardIO(False))
    assert failure.value.source == 'fjm'
