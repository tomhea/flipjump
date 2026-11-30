"""
unit-tests for the native engine's run(write_byte=...): the output bits gathered into whole bytes in C, so the
device is called once a byte instead of once a bit.

the property pinned here: a device sees EXACTLY the stream it sees bit by bit - the same bits, in the same order,
and the same bits already out at every input read - including output that is not byte-aligned at a read and at
the end of the run. the reference is the pure-python fast loop, which calls write_bit once a bit.
"""

import sys
from pathlib import Path
from typing import Any, List, Tuple

import pytest

from flipjump.interpreter import fjm_run
from flipjump.interpreter.io_devices.FixedIO import FixedIO
from flipjump.interpreter.io_devices.IODevice import IODevice
from tests.unit.unit_utils import (
    CAT_PROGRAM,
    RecordingIO,
    overrides,
    assemble_to_path,
    native_engine_required,
    run_recorded,
)

# 3 bits out, a read (3 bits of a byte pending), 8 + 5 more (back on a byte boundary), a whole byte, an aligned
# read, then 3 bits left pending at the end of the run
UNALIGNED_PROGRAM = '''
    stl.startup
    stl.output_bit 1
    stl.output_bit 0
    stl.output_bit 1
    bit.input_bit b
    stl.output_char 0x41
    rep(5, i) stl.output_bit (i & 1)
    stl.output_char 0x42
    bit.input_bit b
    stl.output_bit 1
    stl.output_bit 1
    stl.output_bit 0
    stl.loop
b:
    bit.vec 1, 0
'''


class BitInputIO(RecordingIO):
    """a RecordingIO whose INPUT stays bit by bit (IODevice's read_byte: not an override), so the whole interleaving
    can be compared with the python loop's - the byte input is test_native_read_byte's"""

    read_byte = IODevice.read_byte


class MsbFirstIO(BitInputIO):
    """unpacks its output bytes msb first: a wrong device"""

    def write_byte(self, byte: int) -> None:
        super().write_byte(int(f'{byte:08b}'[::-1], 2))


def as_bits(events: List[Tuple[Any, ...]]) -> List[Tuple[Any, ...]]:
    """the device's view as single bits: every byte call expanded to its 8 bits"""
    out: List[Tuple[Any, ...]] = []
    for event in events:
        if event[0] == 'byte':
            out += [('bit', (event[1] >> i) & 1) for i in range(8)]
        else:
            out.append(event)
    return out


def _run(fjm_path: Path, fixed_input: bytes, *, native: bool, monkeypatch: pytest.MonkeyPatch) -> BitInputIO:
    io = BitInputIO(fixed_input)
    run_recorded(fjm_path, io, native=native, monkeypatch=monkeypatch)
    return io


@native_engine_required
@pytest.mark.parametrize('program_id,fixed_input', [('unaligned', b'\x01\x00'), ('cat', b'byte by byte!')])
def test_write_byte_delivers_the_bit_by_bit_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program_id: str, fixed_input: bytes
) -> None:
    if program_id == 'unaligned':
        fjm_path = assemble_to_path(UNALIGNED_PROGRAM, tmp_path, use_stl=True)
    else:
        fjm_path = assemble_to_path(CAT_PROGRAM.read_text(), tmp_path, use_stl=True)

    reference = _run(fjm_path, fixed_input, native=False, monkeypatch=monkeypatch)
    native = _run(fjm_path, fixed_input, native=True, monkeypatch=monkeypatch)

    assert all(e[0] != 'byte' for e in reference.events)  # the python loop calls write_bit only
    assert as_bits(native.events) == reference.events
    assert native.get_output(allow_incomplete_output=True) == reference.get_output(allow_incomplete_output=True)
    assert any(e[0] == 'byte' for e in native.events)  # the gathered path ran


@native_engine_required
def test_unaligned_bits_go_out_one_by_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fjm_path = assemble_to_path(UNALIGNED_PROGRAM, tmp_path, use_stl=True)
    events = _run(fjm_path, b'\x01\x00', native=True, monkeypatch=monkeypatch).events
    kinds = [e[0] for e in events]
    # 3 pending bits flushed before the first read; per-bit until the device is back on a byte boundary (5 more);
    # then whole bytes: 0x41's top 3 bits + the 5 single bits (0,1,0,1,0), and 0x42; the aligned read; and the 3
    # bits pending at the end of the run
    assert kinds == ['bit'] * 3 + ['read'] + ['bit'] * 5 + ['byte'] * 2 + ['read'] + ['bit'] * 3
    assert events[9:11] == [('byte', (0x41 >> 5) | (0b01010 << 3)), ('byte', 0x42)]


@native_engine_required
def test_control_a_wrong_write_byte_is_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """the comparison above can fail: a device that unpacks the byte msb first sees another stream"""
    fjm_path = assemble_to_path(CAT_PROGRAM.read_text(), tmp_path, use_stl=True)
    reference = _run(fjm_path, b'ab', native=False, monkeypatch=monkeypatch)
    wrong = MsbFirstIO(b'ab')
    run_recorded(fjm_path, wrong, native=True, monkeypatch=monkeypatch)
    assert wrong.get_output(allow_incomplete_output=True) != reference.get_output(allow_incomplete_output=True)


# 11 bits out: one whole byte and 3 bits left pending at the end of the run
ELEVEN_BITS_PROGRAM = '''
    stl.startup
    stl.output_char 0x41
    stl.output_bit 1
    stl.output_bit 0
    stl.output_bit 1
    stl.loop
'''


@native_engine_required
def test_the_paged_loop_delivers_the_bit_by_bit_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """a last-ops ring routes the native run through the generic (paged) loop, which gathers the same way"""
    fjm_path = assemble_to_path(UNALIGNED_PROGRAM, tmp_path, use_stl=True)
    reference = _run(fjm_path, b'\x01\x00', native=False, monkeypatch=monkeypatch)
    io = BitInputIO(b'\x01\x00')
    run_recorded(fjm_path, io, native=True, monkeypatch=monkeypatch, last_ops_debugging_list_length=16)
    assert as_bits(io.events) == reference.events
    assert any(e[0] == 'byte' for e in io.events)


class RaisingIO(BitInputIO):
    """fails as its second output byte completes -- in write_byte, or in the write_bit that ends it"""

    def write_bit(self, bit: bool) -> None:
        super().write_bit(bit)
        if sum(e[0] == 'bit' for e in self.events) == 16:
            raise ValueError('device failure')

    def write_byte(self, byte: int) -> None:
        super().write_byte(byte)
        if sum(e[0] == 'byte' for e in self.events) == 2:
            raise ValueError('device failure')


@native_engine_required
def test_a_device_error_mid_run_stops_the_run_at_the_same_bit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fjm_path = assemble_to_path(CAT_PROGRAM.read_text(), tmp_path, use_stl=True)
    streams = []
    for native in (False, True):
        io = RaisingIO(b'abcd')
        # the engines report the device's error differently (the native run wraps it), but both stop on it
        with pytest.raises(Exception) as failure:
            run_recorded(fjm_path, io, native=native, monkeypatch=monkeypatch)
        assert 'device failure' in repr(failure.value) + repr(failure.value.__cause__)
        streams.append(as_bits(io.events))
    assert streams[0] == streams[1]


def test_only_a_device_with_its_own_write_byte_gets_bytes() -> None:
    """IODevice's default write_byte is 8 write_bits: gathering for it would only delay each bit to its byte's end"""
    from flipjump.interpreter.io_devices.ScreenIO import InMemoryScreen

    class BitIO(IODevice):
        def read_bit(self) -> bool:
            return False

        def write_bit(self, bit: bool) -> None:
            pass

        def get_output(self, *, allow_incomplete_output: bool = False) -> bytes:
            return b''

    assert not overrides(BitIO(), 'write_byte')
    assert overrides(FixedIO(b''), 'write_byte')
    assert overrides(RecordingIO(b''), 'write_byte')
    assert overrides(InMemoryScreen(), 'write_byte')


@native_engine_required
def test_reset_starts_the_device_stream_on_a_byte_boundary(tmp_path: Path) -> None:
    """a run that ends mid-byte leaves the device's phase at 3; reset() (a fresh stream: the per-frame walker's
    fresh device) must gather the next run's first byte again"""
    from flipjump.fjm import fjm_reader
    from flipjump.utils.exceptions import IOReadOnEOF
    from flipjump.utils.progress import ProgressBar

    fjm_path = assemble_to_path(ELEVEN_BITS_PROGRAM, tmp_path, use_stl=True)
    header = fjm_reader.read_fjm_header(fjm_path)
    with ProgressBar('', show_progress=False) as progress:
        core = fjm_run._load_native(
            fjm_path, header, fjm_run.FlatWindow(fjm_run.DEFAULT_FLAT_MAX_WORDS, False, 'default'), progress
        )
    core.freeze()
    kinds = []
    for _ in range(2):
        core.reset()
        io = BitInputIO(b'')
        core.run(io.read_bit, io.write_bit, IOReadOnEOF, write_byte=io.write_byte)
        kinds.append([e[0] for e in io.events])
    assert kinds[0] == ['byte'] + ['bit'] * 3
    assert kinds[1] == kinds[0]


@native_engine_required
def test_a_run_after_a_failed_one_writes_to_its_own_device(tmp_path: Path) -> None:
    from flipjump.fjm import fjm_reader
    from flipjump.utils.exceptions import IOReadOnEOF
    from flipjump.utils.progress import ProgressBar

    class BrokenIO(BitInputIO):
        def write_byte(self, byte: int) -> None:
            raise ValueError('device failure')

    fjm_path = assemble_to_path(ELEVEN_BITS_PROGRAM, tmp_path, use_stl=True)
    header = fjm_reader.read_fjm_header(fjm_path)
    with ProgressBar('', show_progress=False) as progress:
        core = fjm_run._load_native(
            fjm_path, header, fjm_run.FlatWindow(fjm_run.DEFAULT_FLAT_MAX_WORDS, False, 'default'), progress
        )
    core.freeze()
    broken = BrokenIO(b'')
    with pytest.raises(ValueError, match='device failure'):
        core.run(broken.read_bit, broken.write_bit, IOReadOnEOF, write_byte=broken.write_byte)
    for write_byte in (True, False):
        core.reset()
        io = BitInputIO(b'')
        core.run(io.read_bit, io.write_bit, IOReadOnEOF, write_byte=io.write_byte if write_byte else None)
        assert as_bits(io.events) == as_bits([('byte', 0x41), ('bit', 1), ('bit', 0), ('bit', 1)])


@native_engine_required
@pytest.mark.skipif(sys.version_info >= (3, 12), reason="the int of a byte is immortal there: it has no count to leak")
def test_the_engine_keeps_no_reference_to_a_byte_it_wrote(tmp_path: Path) -> None:
    """the int of a byte is one shared object, so a reference the engine kept for each byte it hands to write_byte
    shows in that object's count"""
    from flipjump.fjm import fjm_reader
    from flipjump.utils.exceptions import IOReadOnEOF
    from flipjump.utils.progress import ProgressBar

    bytes_out = 200
    program = f"stl.startup\nrep({bytes_out}, i) stl.output 'A'\nstl.loop\n"
    fjm_path = assemble_to_path(program, tmp_path, use_stl=True)
    header = fjm_reader.read_fjm_header(fjm_path)
    with ProgressBar('', show_progress=False) as progress:
        core = fjm_run._load_native(
            fjm_path, header, fjm_run.FlatWindow(fjm_run.DEFAULT_FLAT_MAX_WORDS, False, 'default'), progress
        )
    written = [0]

    def write_byte(byte: int) -> None:
        written[0] += byte == ord('A')

    io = BitInputIO(b'')
    references = sys.getrefcount(ord('A'))
    core.run(io.read_bit, io.write_bit, IOReadOnEOF, write_byte=write_byte)
    assert written == [bytes_out] and io.events == []
    assert sys.getrefcount(ord('A')) - references < bytes_out // 2
