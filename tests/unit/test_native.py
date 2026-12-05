"""
unit-tests for flipjump.native: the public names of the native engine.
"""

import importlib
import importlib.util
import re
import sys
from typing import Any

import pytest

from flipjump.interpreter import fjm_run
from flipjump.interpreter.io_devices.BrokenIO import BrokenIO
from flipjump.interpreter.io_devices.FixedIO import FixedIO
from flipjump.utils.exceptions import IOReadOnEOF

needs_the_engine = pytest.mark.skipif(fjm_run._fjcore is None, reason='the native engine (_fjcore) is not built')

PUBLIC_NAMES = ['Memory', 'RunResult', 'TERM_EOF', 'TERM_LOOPING', 'TERM_MEMORY_ERROR', 'TERM_NULL_IP', 'cpu_calibrate']
ENGINE_NAMES = ['TERM_EOF', 'TERM_LOOPING', 'TERM_MEMORY_ERROR', 'TERM_NULL_IP', 'cpu_calibrate']


def _looping_memory(native: Any) -> Any:
    memory = native.Memory(64)
    memory.add_segment(0, 8)
    memory.set_words(0, [256, 0])  # one op: flip the first bit of word 4, and jump to itself
    return memory


@needs_the_engine
def test_the_public_names() -> None:
    native = importlib.import_module('flipjump.native')

    assert native.__all__ == PUBLIC_NAMES
    for name in ENGINE_NAMES:
        assert getattr(native, name) is getattr(fjm_run._fjcore, name)


@needs_the_engine
def test_a_program_runs_on_the_public_memory() -> None:
    native = importlib.import_module('flipjump.native')
    memory = _looping_memory(native)
    io_device = BrokenIO()

    result = memory.run(io_device.read_bit, io_device.write_bit)

    assert result == native.RunResult(native.TERM_LOOPING, 1, None, [], result.paused_seconds)
    assert (result.termination_cause, result.op_count, result.error_bit_address) == (native.TERM_LOOPING, 1, None)
    assert memory.get_word(4) == 1


class AttachedDevice(BrokenIO):
    def attach_memory(self, device_memory: Any) -> None:
        self.device_memory = device_memory


@needs_the_engine
@pytest.mark.parametrize('w', [8, 16, 32, 64])
def test_an_attached_device_reads_and_writes_the_memory(w: int) -> None:
    native = importlib.import_module('flipjump.native')
    memory = native.Memory(w)
    memory.add_segment(0, 8)
    device = AttachedDevice()

    memory.attach_device(device)

    assert memory.memory_width == device.device_memory.memory_width == w
    memory.set_word(6, 9)
    assert device.device_memory.read_word(6) == 9
    device.device_memory.write_word(5, (1 << w) + 7)  # a device's value is cut to w bits
    assert memory.get_word(5) == 7


@needs_the_engine
def test_control_a_device_is_attached_only_when_asked() -> None:
    native = importlib.import_module('flipjump.native')
    device = AttachedDevice()

    _looping_memory(native).run(device.read_bit, device.write_bit)

    assert not hasattr(device, 'device_memory')


@needs_the_engine
def test_the_result_still_unpacks_as_five_values() -> None:
    # how fjdoom's FjmRunner reads it
    native = importlib.import_module('flipjump.native')
    io_device = BrokenIO()

    cause, op_count, error_bit_address, last_ops, paused_seconds = _looping_memory(native).run(
        io_device.read_bit, io_device.write_bit, IOReadOnEOF, last_ops_length=2
    )

    assert (cause, op_count, error_bit_address, last_ops) == (native.TERM_LOOPING, 1, None, [0])
    assert paused_seconds >= 0


@needs_the_engine
def test_the_memory_error_result_names_its_address() -> None:
    native = importlib.import_module('flipjump.native')
    memory = native.Memory(64)
    memory.add_segment(0, 2)
    memory.set_words(0, [0, 64 * 16])  # one op: jump to word 16, outside every segment
    io_device = BrokenIO()

    result = memory.run(io_device.read_bit, io_device.write_bit)

    assert result.termination_cause == native.TERM_MEMORY_ERROR
    assert result.error_bit_address == 64 * 16


@needs_the_engine
def test_a_segment_that_overlaps_a_declared_one_is_a_value_error() -> None:
    native = importlib.import_module('flipjump.native')
    memory = native.Memory(64)
    memory.add_segment(0, 8)
    with pytest.raises(ValueError, match=re.escape('the segment [4, 12) overlaps the segment [0, 8) (in words)')):
        memory.add_segment(4, 8)
    memory.add_segment(8, 8)  # the control: the range that starts where the declared one ends


@needs_the_engine
def test_the_default_end_of_input_is_the_io_devices_own() -> None:
    # a program that reads input: the device raises IOReadOnEOF when it has none, and the run ends with TERM_EOF
    native = importlib.import_module('flipjump.native')
    w = 64
    memory = native.Memory(w)
    memory.add_segment(0, 8)
    memory.set_words(0, [5 * w, 2 * w, 5 * w, 2 * w])  # op 1 (bits 2w..4w-1) holds the input bit: it reads
    io_device = FixedIO(b'')

    result = memory.run(io_device.read_bit, io_device.write_bit)

    assert result.termination_cause == native.TERM_EOF


@needs_the_engine
def test_the_memory_keeps_the_engines_other_members() -> None:
    native = importlib.import_module('flipjump.native')
    memory = native.Memory(32, flat_max_words=1 << 10)
    memory.add_segment(0, 8)
    memory.set_word(4, 7)
    memory.set_words_bytes(6, bytes([1, 0, 0, 0, 2, 0, 0, 0]), 0, 2)
    memory.decide_storage()
    memory.freeze()
    memory.set_word(4, 9)
    memory.reset()

    assert [memory.get_word(address) for address in (4, 6, 7)] == [7, 1, 2]
    assert memory.storage_mode == 'flat' and memory.allocated_bytes >= 0
    assert (memory.last_run_op_count, memory.last_run_paused_seconds) == (0, 0.0)


def test_native_imports_the_engine_itself() -> None:
    # it does not reach for a private name of another module
    source = importlib.util.find_spec('flipjump.native').origin  # type: ignore[union-attr]
    with open(str(source), encoding='utf-8') as native_source:
        assert 'fjm_run' not in native_source.read()


def test_without_the_engine_the_import_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, 'flipjump.interpreter._fjcore', None)  # an import of it fails
    monkeypatch.delitem(sys.modules, 'flipjump.native', raising=False)

    with pytest.raises(ImportError, match='the native engine is not built in this flipjump install'):
        importlib.import_module('flipjump.native')
