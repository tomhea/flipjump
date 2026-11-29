"""
the --io device selector.

The CLI picks ONE complete IODevice (a "mode"); each device owns all of its channels (and
its window, if any). A new mode is its number and name in fjm_consts.IO_MODE_NAMES (a .fjm's
header holds the number), its factory in _DEVICE_FACTORIES here, and its device class.

an --io mode string is the mode name, optionally followed by whitespace-separated parameters
that are passed to the mode's factory (no current mode takes parameters).

modes:
  standard - terminal input/output (the default).
  pc       - an interactive window: live keyboard input + a scaled screen (io_devices/README.md).

headless/scripted devices (e.g. scripted keys + PNG frames, or a plain InMemoryScreen) are
built programmatically and passed straight to fjm_run.run(io_device=...) - e.g.
PcIO.headless(events_file, frames_dir) - they are not --io modes.
"""

from typing import Callable, Dict, List, Tuple

from flipjump.fjm.fjm_consts import IO_MODE_NAMES, IO_MODE_PC, IO_MODE_STANDARD
from flipjump.interpreter.io_devices.IODevice import IODevice
from flipjump.interpreter.io_devices.StandardIO import StandardIO
from flipjump.utils.exceptions import IODeviceException, IOModeException


def _require_no_parameters(mode: int, parameters: List[str]) -> None:
    if parameters:
        raise IODeviceException(
            f'the {IO_MODE_NAMES[mode]!r} --io mode takes no parameters, got: {" ".join(parameters)!r}'
        )


def _make_standard(parameters: List[str]) -> IODevice:
    _require_no_parameters(IO_MODE_STANDARD, parameters)
    return StandardIO(True)


def _make_pc(parameters: List[str]) -> IODevice:
    _require_no_parameters(IO_MODE_PC, parameters)
    # imported lazily: the interactive window needs pygame-ce (the optional `io` extra)
    from flipjump.interpreter.io_devices.pygame_window import PcIO

    return PcIO.interactive()


# the device of each io mode, by its number. Each factory gets the mode's parameter list (the whitespace-split tail
# of the --io string).
_DEVICE_FACTORIES: Dict[int, Callable[[List[str]], IODevice]] = {
    IO_MODE_STANDARD: _make_standard,
    IO_MODE_PC: _make_pc,
}

# the --io modes, by their names (fjm_consts.IO_MODE_NAMES)
IO_MODES: Dict[str, Callable[[List[str]], IODevice]] = {
    IO_MODE_NAMES[mode]: factory for mode, factory in _DEVICE_FACTORIES.items()
}


def split_io_mode(io_mode: str) -> Tuple[str, List[str]]:
    """split an --io mode string into (mode_name, parameters), on whitespace."""
    parts = io_mode.split()
    return (parts[0] if parts else '', parts[1:])


def make_io_device(io_mode: str) -> IODevice:
    """build the complete io-device for the given --io mode string: the mode name,
    optionally followed by whitespace-separated parameters for the mode's factory.
    @raises IOModeException: if the mode is unknown, or its device could not be made"""
    mode_name, parameters = split_io_mode(io_mode)
    if not mode_name:
        raise IOModeException(f'empty --io mode. supported: {", ".join(IO_MODES)}')
    factory = IO_MODES.get(mode_name)
    if factory is None:
        raise IOModeException(f'unknown --io mode: {mode_name!r}. supported: {", ".join(IO_MODES)}')
    try:
        return factory(parameters)
    except IODeviceException as cannot_make:
        raise IOModeException(str(cannot_make)) from cannot_make
