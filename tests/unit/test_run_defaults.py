"""
unit-tests for the program's own run defaults in the python API (fjm_run.flat_window, used by
flipjump_quickstart.run / debug and by the `fj` command line alike): the io device and the flat-memory window
the .fjm's header asks for, the assemble_and_* helpers compiling them in, and the package's exports.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

import flipjump
from flipjump import flipjump_quickstart
from flipjump.fjm.fjm_consts import FJMVersion, IO_MODE_NAMES, IO_MODE_PC, IO_MODE_STANDARD, RUN_FLAG_FLAT_MEMORY
from flipjump.fjm.fjm_reader import FjmHeader, read_fjm_header
from flipjump.interpreter.io_devices.cli_devices import IO_MODES
from flipjump.interpreter.io_devices.StandardIO import StandardIO
from flipjump.interpreter.fjm_run import FLAT_MEMORY_AUTO_MAX_WORDS, FlatWindow, env_flat_max_words, flat_window
from flipjump.utils.exceptions import FlipJumpFlatMemoryException
from tests.unit.unit_utils import (
    MINIMAL_STARTUP,
    assemble_to_path,
    high_segment_program,
    native_engine_required,
    patch_run_header,
    spy_engine_runs,
)

pytestmark = pytest.mark.usefixtures('clean_flat_mode_env')


def test_every_compiled_io_mode_names_a_real_io_device() -> None:
    # the header's io modes and the --io devices are two tables; a mode with no device would break `fj --run`
    assert set(IO_MODE_NAMES.values()) <= set(IO_MODES)


def test_the_package_exports_the_run_header_api() -> None:
    for name in ('IO_MODE_STANDARD', 'IO_MODE_PC', 'RUN_FLAG_FLAT_MEMORY', 'FjmHeader', 'read_fjm_header'):
        assert hasattr(flipjump, name) and name in flipjump.__all__


@pytest.mark.parametrize('io_mode, expected', [(0, 'standard'), (IO_MODE_PC, 'pc')])
def test_run_without_a_device_uses_the_compiled_io_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, io_mode: int, expected: str
) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    patch_run_header(fjm_path, io_mode=io_mode)
    modes: List[str] = []

    def make(mode: str) -> Any:
        modes.append(mode)
        return StandardIO(False)

    monkeypatch.setattr(flipjump_quickstart, 'make_io_device', make)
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

    assert run() == (None, False, 'hybrid')
    assert run(flat_memory=True) == (span, True, 'flat')
    assert run(flat_memory=False) == (None, False, 'hybrid')
    patch_run_header(fjm_path, run_flags=RUN_FLAG_FLAT_MEMORY)
    assert run() == (span, True, 'flat')
    assert run(flat_memory=True) == (span, True, 'flat')
    assert run(flat_memory=False) == (None, False, 'hybrid')
    assert run(flat_max_words=4) == (4, False, 'hybrid')
    assert run(flat_memory=False, flat_max_words=4) == (4, False, 'hybrid')


@native_engine_required
def test_a_small_program_runs_flat_from_the_api_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fjm_path = assemble_to_path(high_segment_program(1 << 10), tmp_path, memory_width=32)
    seen = spy_engine_runs(monkeypatch)
    flipjump_quickstart.run(fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False)
    assert seen == [((1 << 10) + 4, False, 'flat')]


@native_engine_required
def test_a_failed_compiled_flat_memory_says_how_to_run_it_from_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fjm_path = assemble_to_path(high_segment_program(FLAT_MEMORY_AUTO_MAX_WORDS), tmp_path, memory_width=32)
    patch_run_header(fjm_path, run_flags=RUN_FLAG_FLAT_MEMORY)
    monkeypatch.setenv('FLIPJUMP_TEST_FLAT_ALLOC_FAIL', '1')
    with pytest.raises(
        FlipJumpFlatMemoryException,
        match=r'(?s)compiled into the \.fjm with --flat-memory.*Running it with --no-flat-memory might fix that',
    ):
        flipjump_quickstart.run(fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False)
    with pytest.raises(
        FlipJumpFlatMemoryException, match=r'(?s)--flat-memory was given.*Running it with --no-flat-memory might'
    ):
        flipjump_quickstart.run(
            fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False, flat_memory=True
        )
    # the control: the advice works - flat_memory=False runs it (paged), whatever the .fjm says
    statistics = flipjump_quickstart.run(
        fjm_path, io_device=StandardIO(False), show_progress=False, print_termination=False, flat_memory=False
    )
    assert statistics.storage_mode == 'paged'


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
    header = FjmHeader(32, FJMVersion.NormalVersion, 0, 0, [(0, span, 0, 0)] if span else [])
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
    headers: List[Any] = []
    real_debug = flipjump_quickstart.debug

    def debug(fjm_path: Path, *args: Any, **kwargs: Any) -> Any:
        headers.append(read_fjm_header(fjm_path))
        kwargs['io_device'] = StandardIO(False)  # the compiled mode is pc: no window in a test
        return real_debug(fjm_path, *args, **kwargs)

    monkeypatch.setattr(flipjump_quickstart, 'debug', debug)
    monkeypatch.setattr(flipjump_quickstart, 'run_test_output', _run_test_output_through(debug))
    flags = {'flat_memory': flat_memory, 'io_mode': io_mode}  # unequal pairs: a swap of the two is caught
    kwargs: Dict[str, Any] = {'use_stl': False, 'memory_width': 32, 'show_progress': False, 'print_termination': False}
    if helper == 'assemble_and_run_test_output':
        getattr(flipjump_quickstart, helper)([fj_path], b'', b'', **kwargs, **flags)
    else:
        getattr(flipjump_quickstart, helper)([fj_path], **kwargs, **flags)
    assert [(h.run_flags, h.io_mode) for h in headers] == [(RUN_FLAG_FLAT_MEMORY if flat_memory else 0, io_mode)]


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
    io_modes: List[int] = []
    real_debug = flipjump_quickstart.debug

    def debug(fjm_path: Path, *args: Any, **kwargs: Any) -> Any:
        io_modes.append(read_fjm_header(fjm_path).io_mode)
        kwargs['io_device'] = StandardIO(False)  # whatever was compiled in: no window in a test
        return real_debug(fjm_path, *args, **kwargs)

    monkeypatch.setattr(flipjump_quickstart, 'debug', debug)
    monkeypatch.setattr(flipjump_quickstart, 'run_test_output', _run_test_output_through(debug))
    kwargs: Dict[str, Any] = {'use_stl': False, 'memory_width': 32, 'show_progress': False}
    if helper == 'assemble':
        flipjump_quickstart.assemble([fj_path], tmp_path / 'p.fjm', **kwargs)
        io_modes.append(read_fjm_header(tmp_path / 'p.fjm').io_mode)
    elif helper == 'assemble_and_run_test_output':
        flipjump_quickstart.assemble_and_run_test_output([fj_path], b'', b'', print_termination=False, **kwargs)
    else:
        getattr(flipjump_quickstart, helper)([fj_path], print_termination=False, **kwargs)
    assert io_modes == [IO_MODE_STANDARD]
