"""
unit-tests for the IO devices (flipjump/interpreter/io_devices/).

covers FixedIO's LSB-first bit ordering, output assembly, EOF and incomplete-output
errors, BrokenIO raising on any access, StandardIO on a real stdin / stdout (its bit path, its
byte path and a byte asked mid-byte), and the --io mode selector (the non-windowed
paths - the windowed `pc` device is in test_screen_window.py).
"""

import importlib
import io
import os
import subprocess  # nosec B404 - a test drives the fj CLI
import sys
import time
from pathlib import Path
from typing import Callable, Tuple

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


def test_fixed_io_bits_and_bytes_share_one_stream() -> None:
    device = FixedIO(b'\x35\x66\x5a')
    assert [device.read_bit() for _ in range(3)] == [True, False, True]  # the low 3 bits of 0x35
    assert device.read_byte() == (0x35 >> 3) | ((0x66 & 0b111) << 5)  # mid-byte: the next 8 bits of the stream
    assert [device.read_bit() for _ in range(5)] == [bool((0x66 >> i) & 1) for i in range(3, 8)]
    assert device.read_byte() == 0x5A
    with pytest.raises(IOReadOnEOF):
        device.read_byte()
    for bit in (True, False, True):
        device.write_bit(bit)
    device.write_byte(0b11001010)
    for _ in range(5):
        device.write_bit(False)
    device.write_byte(ord('A'))
    assert device.get_output() == bytes([0b01010101, 0b00000110]) + b'A'


# a program's whole output can be this big (a frame stream, a long print): each byte must cost the same
BIG_IO_BYTES = 400_000


def _seconds(times: int, action: Callable[[], None]) -> float:
    start = time.perf_counter()
    for _ in range(times):
        action()
    return time.perf_counter() - start


def test_fixed_io_reads_and_writes_a_big_stream_in_linear_time() -> None:
    data = bytes(range(256)) * (BIG_IO_BYTES // 256)
    device = FixedIO(data)
    assert _seconds(len(data), lambda: device.write_byte(device.read_byte())) < 1
    assert device.get_output() == data
    with pytest.raises(IOReadOnEOF):
        device.read_byte()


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
    device, _ = _standard_io(monkeypatch, 'Az')
    bits = [device.read_bit() for _ in range(16)]
    assert bits == [bool((0x7A41 >> i) & 1) for i in range(16)]  # 'A' = 0x41 first, each byte lsb first
    with pytest.raises(IOReadOnEOF):
        device.read_bit()


def test_standard_io_reads_whole_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    device, _ = _standard_io(monkeypatch, 'hi\x7f')
    assert [device.read_byte() for _ in range(3)] == [ord('h'), ord('i'), 0x7F]
    with pytest.raises(IOReadOnEOF):
        device.read_byte()


def test_standard_io_a_byte_read_mid_byte_continues_the_bit_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, third = 0b00110101, 0b01100110, 0x5A
    device, _ = _standard_io(monkeypatch, bytes([first, second, third]).decode('ascii'))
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


def test_standard_io_writes_a_big_stream_in_linear_time(monkeypatch: pytest.MonkeyPatch) -> None:
    device, _ = _standard_io(monkeypatch, output_verbose=False)
    assert _seconds(BIG_IO_BYTES, lambda: device.write_byte(0x41)) < 1
    assert device.get_output() == b'A' * BIG_IO_BYTES


EMOJI = '\U0001f600'  # a grinning face: the UTF-8 bytes F0 9F 98 80
SAMPLE_TEXT = 'a\xe9\u20ac' + EMOJI  # characters of 1, 2, 3 and 4 UTF-8 bytes


def test_standard_io_reads_a_character_as_its_utf8_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    device, _ = _standard_io(monkeypatch, SAMPLE_TEXT)
    assert bytes(device.read_byte() for _ in range(10)) == SAMPLE_TEXT.encode('utf-8')
    with pytest.raises(IOReadOnEOF):
        device.read_byte()


def test_standard_io_an_emoji_is_32_bits_of_input(monkeypatch: pytest.MonkeyPatch) -> None:
    device, _ = _standard_io(monkeypatch, EMOJI)
    assert [device.read_bit() for _ in range(32)] == [bool((0x80989FF0 >> i) & 1) for i in range(32)]
    with pytest.raises(IOReadOnEOF):
        device.read_bit()


def test_standard_io_bits_and_bytes_share_a_characters_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    device, _ = _standard_io(monkeypatch, EMOJI + 'b')
    assert [device.read_bit() for _ in range(8)] == [bool((0xF0 >> i) & 1) for i in range(8)]
    assert [device.read_byte() for _ in range(4)] == [0x9F, 0x98, 0x80, ord('b')]


def test_standard_io_a_stdin_byte_that_python_could_not_decode_is_read_as_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # how python hands over such a byte, when stdin's error handler is surrogateescape (python -X utf8)
    device, _ = _standard_io(monkeypatch, b'a\xe9\xff'.decode('utf-8', 'surrogateescape'))
    assert [device.read_byte() for _ in range(3)] == [ord('a'), 0xE9, 0xFF]


def test_standard_io_shows_utf8_output_bytes_as_their_character(monkeypatch: pytest.MonkeyPatch) -> None:
    device, stdout = _standard_io(monkeypatch)
    for byte in (0xF0, 0x9F, 0x98):
        device.write_byte(byte)
    assert stdout.getvalue() == ''  # three of the emoji's four bytes
    for i in range(8):
        device.write_bit(bool((0x80 >> i) & 1))
    assert stdout.getvalue() == EMOJI and device.get_output() == b'\xf0\x9f\x98\x80'
    for byte in SAMPLE_TEXT.encode('utf-8'):
        device.write_byte(byte)
    assert stdout.getvalue() == EMOJI + SAMPLE_TEXT


def test_standard_io_shows_an_output_byte_that_is_not_utf8_as_the_replacement_character(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device, stdout = _standard_io(monkeypatch)
    for byte in b'\xe9a\xffb':
        device.write_byte(byte)
    assert stdout.getvalue() == '\ufffda\ufffdb' and device.get_output() == b'\xe9a\xffb'


def _fj_piped(program: Path, piped_input: bytes, utf8_mode: str) -> bytes:
    """Return what `fj program < piped_input` writes to its piped stdout, in a real process. With `utf8_mode` '0',
    python's own stdin and stdout are in the system's code page (the default on Windows before python 3.15)."""
    result = subprocess.run(  # nosec B603: our own interpreter, on our own program
        [sys.executable, '-m', 'flipjump.flipjump_cli', '-s', str(program)],
        input=piped_input,
        capture_output=True,
        cwd=REPO_ROOT,
        env={**os.environ, 'PYTHONUTF8': utf8_mode},
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


UTF8_MODES = ['0', '1']


@pytest.mark.parametrize('utf8_mode', UTF8_MODES)
@pytest.mark.parametrize('text', ['piped input', 'a ' + SAMPLE_TEXT])
def test_fj_reads_a_piped_stdin(text: str, utf8_mode: str) -> None:
    """the whole path: `fj cat.fj < input` echoes the input's first line."""
    assert _fj_piped(CAT_PROGRAM, (text + '\nnot echoed').encode('utf-8'), utf8_mode) == text.encode('utf-8')


@pytest.mark.parametrize('utf8_mode', UTF8_MODES)
def test_fj_reads_a_piped_byte_that_is_not_utf8_as_itself(utf8_mode: str) -> None:
    program = REPO_ROOT / 'programs' / 'catalog' / 'bits' / 'and_with_constant_0f.fj'  # prints its input byte & 0x0f
    assert _fj_piped(program, b'\xab', utf8_mode) == b'\x0b'


@pytest.mark.parametrize('utf8_mode', UTF8_MODES)
@pytest.mark.parametrize('output, shown', [(b'A\xa9B', 'A�B'), (b'A\xd7', 'A�')], ids=['inside', 'at-end'])
def test_fj_shows_a_piped_output_byte_that_is_not_utf8_as_the_replacement_character(
    tmp_path: Path, output: bytes, shown: str, utf8_mode: str
) -> None:
    # (0xd7 starts a character of two bytes: the run ends before the second)
    program = tmp_path / 'output.fj'
    program.write_text('stl.startup\n' + ''.join(f'stl.output_char {byte}\n' for byte in output) + 'stl.loop\n')
    assert _fj_piped(program, b'', utf8_mode) == shown.encode('utf-8')
