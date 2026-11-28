"""
unit-tests for the IO devices (flipjump/interpreter/io_devices/).

covers FixedIO's LSB-first bit ordering, output assembly, EOF and incomplete-output
errors, BrokenIO raising on any access, StandardIO on a real stdin / stdout (its bit path, its
byte path and a byte asked mid-byte), and the --io mode selector (the non-windowed
paths - the windowed `pc` device is in test_screen_window.py).
"""

import importlib
import io
import subprocess  # nosec B404 - a test drives the fj CLI
import sys
from typing import Tuple

import pytest

from flipjump.interpreter.io_devices.BrokenIO import BrokenIO
from flipjump.interpreter.io_devices.FixedIO import FixedIO
from flipjump.interpreter.io_devices.StandardIO import StandardIO
from flipjump.interpreter.io_devices.cli_devices import make_io_device
from flipjump.utils.exceptions import BrokenIOUsed, IncompleteOutput, IODeviceException, IOReadOnEOF
from tests.unit.unit_utils import CAT_PROGRAM, REPO_ROOT


def test_fixed_io_reads_lsb_first() -> None:
    device = FixedIO(b'\x01')
    assert device.read_bit() is True
    assert [device.read_bit() for _ in range(7)] == [False] * 7


def test_fixed_io_reads_msb_last() -> None:
    device = FixedIO(b'\x80')
    assert [device.read_bit() for _ in range(7)] == [False] * 7
    assert device.read_bit() is True


def test_fixed_io_output_round_trip() -> None:
    device = FixedIO(b'')
    for bit in [True, False, False, False, False, False, True, False]:  # 'A' == 0x41, LSB first
        device.write_bit(bit)
    assert device.get_output() == b'A'


def test_fixed_io_eof_on_empty_input() -> None:
    with pytest.raises(IOReadOnEOF):
        FixedIO(b'').read_bit()


def test_fixed_io_eof_after_exhausting_a_byte() -> None:
    device = FixedIO(b'\x00')
    for _ in range(8):
        device.read_bit()
    with pytest.raises(IOReadOnEOF):
        device.read_bit()


def test_fixed_io_incomplete_output_raises() -> None:
    device = FixedIO(b'')
    for _ in range(3):
        device.write_bit(True)
    with pytest.raises(IncompleteOutput):
        device.get_output()


def test_fixed_io_incomplete_output_allowed() -> None:
    device = FixedIO(b'')
    for _ in range(3):
        device.write_bit(True)
    assert device.get_output(allow_incomplete_output=True) == b''


def test_broken_io_raises_on_any_access() -> None:
    with pytest.raises(BrokenIOUsed):
        BrokenIO().read_bit()
    with pytest.raises(BrokenIOUsed):
        BrokenIO().write_bit(True)
    with pytest.raises(BrokenIOUsed):
        BrokenIO().get_output()


class TestIoModes:
    """the --io mode selector (the windowed `pc` mode lives in test_screen_window.py)."""

    def test_standard_mode_is_a_plain_standard_io(self) -> None:
        assert isinstance(make_io_device('standard'), StandardIO)

    def test_unknown_mode_lists_the_supported_modes(self) -> None:
        with pytest.raises(IODeviceException) as error:
            make_io_device('hologram')
        assert 'unknown --io mode' in str(error.value)
        assert 'standard' in str(error.value) and 'pc' in str(error.value)

    def test_empty_mode_string_is_rejected(self) -> None:
        with pytest.raises(IODeviceException) as error:
            make_io_device('  ')
        assert 'empty --io mode' in str(error.value)

    def test_mode_string_is_split_into_name_and_parameters(self) -> None:
        # the first whitespace-separated part is the mode name; current modes take no parameters
        assert isinstance(make_io_device('  standard  '), StandardIO)
        with pytest.raises(IODeviceException) as error:
            make_io_device('standard loud')
        assert 'no parameters' in str(error.value)

    def test_pc_mode_rejects_parameters_before_importing_pygame(self) -> None:
        # the parameter check precedes the lazy pygame import, so it works without pygame
        with pytest.raises(IODeviceException) as error:
            make_io_device('pc fullscreen')
        assert 'no parameters' in str(error.value)


# ---------------------------------------------------------------- StandardIO

standard_io_module = importlib.import_module('flipjump.interpreter.io_devices.StandardIO')


def _standard_io(
    monkeypatch: pytest.MonkeyPatch, stdin_text: str = '', output_verbose: bool = True
) -> Tuple[StandardIO, io.StringIO]:
    """a StandardIO whose stdin holds `stdin_text`, and the stdout it writes to"""
    stdout = io.StringIO()
    monkeypatch.setattr(standard_io_module, 'stdin', io.StringIO(stdin_text))
    monkeypatch.setattr(standard_io_module, 'stdout', stdout)
    return StandardIO(output_verbose), stdout


def test_standard_io_reads_stdin_bits_lsb_first(monkeypatch: pytest.MonkeyPatch) -> None:
    device, _ = _standard_io(monkeypatch, 'A\x80')
    bits = [device.read_bit() for _ in range(16)]
    assert bits == [bool((0x8041 >> i) & 1) for i in range(16)]  # 'A' = 0x41 first, each byte lsb first
    with pytest.raises(IOReadOnEOF):
        device.read_bit()


def test_standard_io_reads_whole_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    device, _ = _standard_io(monkeypatch, 'hi\xff')
    assert [device.read_byte() for _ in range(3)] == [ord('h'), ord('i'), 0xFF]
    with pytest.raises(IOReadOnEOF):
        device.read_byte()


def test_standard_io_a_byte_read_mid_byte_continues_the_bit_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, third = 0b10110101, 0b01100110, 0x5A
    device, _ = _standard_io(monkeypatch, bytes([first, second, third]).decode('latin-1'))
    assert [device.read_bit() for _ in range(3)] == [True, False, True]  # the low 3 bits of `first`
    # the next 8 bits of the stream: the high 5 bits of `first`, then the low 3 bits of `second`
    assert device.read_byte() == (first >> 3) | ((second & 0b111) << 5)
    assert [device.read_bit() for _ in range(5)] == [bool((second >> i) & 1) for i in range(3, 8)]
    assert device.read_byte() == third  # on a byte boundary again: the whole next byte


def test_standard_io_writes_bits_and_bytes_to_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    device, stdout = _standard_io(monkeypatch)
    for i in range(8):
        device.write_bit(bool((ord('A') >> i) & 1))
    device.write_byte(ord('B'))
    assert stdout.getvalue() == 'AB' and device.get_output() == b'AB'


def test_standard_io_a_byte_written_mid_byte_continues_the_bit_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    device, stdout = _standard_io(monkeypatch)
    for bit in (True, False, True):
        device.write_bit(bit)
    device.write_byte(0b11001010)
    assert device.get_output(allow_incomplete_output=True) == bytes([0b101 | ((0b11001010 & 0b11111) << 3)])
    with pytest.raises(IncompleteOutput):
        device.get_output()  # 3 bits of the second byte wait for 5 more
    for i in range(5):
        device.write_bit(False)
    assert device.get_output() == bytes([0b01010101, 0b00000110]) and stdout.getvalue() == 'U\x06'


def test_standard_io_not_verbose_keeps_the_output_off_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    device, stdout = _standard_io(monkeypatch, output_verbose=False)
    device.write_byte(ord('A'))
    for i in range(8):
        device.write_bit(bool((ord('B') >> i) & 1))
    assert stdout.getvalue() == '' and device.get_output() == b'AB'
    assert not device.outputs_live


def test_fj_reads_a_piped_stdin() -> None:
    """the whole path, in a real process: `fj cat.fj < input` echoes the input's first line."""
    result = subprocess.run(  # nosec B603: our own interpreter, on our own program
        [sys.executable, '-m', 'flipjump.flipjump_cli', '-s', str(CAT_PROGRAM)],
        input=b'piped input\nnot echoed',
        capture_output=True,
        cwd=REPO_ROOT,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b'piped input'
