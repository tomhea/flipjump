"""
The native (C) engine's memory, for code that drives the engine itself: it loads the words and runs them, and
after `freeze()`, `reset()` restores the memory for another run. `flipjump.run` does all of this for an .fjm file.

    from flipjump import native
    from flipjump.interpreter.io_devices.BrokenIO import BrokenIO

    io_device = BrokenIO()  # any IODevice
    memory = native.Memory(64)  # the memory width: 8, 16, 32 or 64
    memory.add_segment(0, 8)  # the segment's first word, and its length in words
    memory.set_words(0, [256, 0])  # one op: it flips bit 256, and jumps to itself
    memory.attach_device(io_device)  # for a device that reads or writes the memory itself
    result = memory.run(io_device.read_bit, io_device.write_bit)
    assert result.termination_cause == native.TERM_LOOPING and result.op_count == 1

Importing this module raises an ImportError where the native engine is not built.
"""

import importlib
from dataclasses import dataclass
from typing import Any, Callable, List, NamedTuple, Optional, Sequence, Type, Union

from flipjump.interpreter.io_devices.device_memory import NativeDeviceMemory
from flipjump.interpreter.io_devices.IODevice import IODevice
from flipjump.utils.exceptions import IOReadOnEOF

try:
    _fjcore: Any = importlib.import_module('flipjump.interpreter._fjcore')  # the C extension: no type stubs
except ImportError as not_built:
    raise ImportError('the native engine is not built in this flipjump install') from not_built

__all__ = ['Memory', 'RunResult', 'TERM_EOF', 'TERM_LOOPING', 'TERM_MEMORY_ERROR', 'TERM_NULL_IP', 'cpu_calibrate']

cpu_calibrate = _fjcore.cpu_calibrate

# what ended a run: RunResult.termination_cause
TERM_LOOPING: int = _fjcore.TERM_LOOPING
TERM_EOF: int = _fjcore.TERM_EOF
TERM_NULL_IP: int = _fjcore.TERM_NULL_IP
TERM_MEMORY_ERROR: int = _fjcore.TERM_MEMORY_ERROR


class RunResult(NamedTuple):
    """How a Memory.run ended. It is a tuple too, in this order."""

    termination_cause: int  # TERM_LOOPING, TERM_EOF, TERM_NULL_IP or TERM_MEMORY_ERROR
    op_count: int
    error_bit_address: Optional[int]  # the address of the memory error (TERM_MEMORY_ERROR), else None
    last_ops: List[int]  # the addresses of the last ops run (at most last_ops_length of them), oldest first
    paused_seconds: float  # the time the io callbacks took


@dataclass(slots=True, eq=False, init=False)
class Memory:
    """The native engine's segment-aware memory (flat, paged or both), and its run loop."""

    _core: Any  # the extension's own Memory
    memory_width: int

    def __init__(
        self, memory_width: int, garbage_stop: bool = True, flat_max_words: int = 0, flat_required: bool = False
    ) -> None:
        """
        @param memory_width: 8, 16, 32 or 64
        @param garbage_stop: an access outside every segment ends the run (TERM_MEMORY_ERROR); else it reads 0
        @param flat_max_words: the flat window, in words: the memory below it is one array (fast), the memory above
        it is paged. 0: the FLIPJUMP_FLAT_MAX_WORDS environment variable, else 2^23
        @param flat_required: the flat window must be allocated: decide_storage raises MemoryError if it cannot be,
        instead of running paged
        """
        self._core = _fjcore.Memory(memory_width, garbage_stop, flat_max_words, flat_required)
        self.memory_width = memory_width

    def attach_device(self, io_device: IODevice) -> None:
        """let `io_device` read and write this memory during a run (it gets IODevice.attach_memory, as in
        flipjump.run)"""
        io_device.attach_memory(NativeDeviceMemory(self._core, self.memory_width))

    def add_segment(self, start_word_address: int, length_words: int) -> None:
        """declare a segment: the memory the program may use. One that overlaps a declared segment is a ValueError"""
        self._core.add_segment(start_word_address, length_words)

    def set_word(self, word_address: int, value: int) -> None:
        self._core.set_word(word_address, value)

    def get_word(self, word_address: int) -> int:
        return int(self._core.get_word(word_address))

    def set_words(self, start_word_address: int, values: Sequence[int]) -> None:
        self._core.set_words(start_word_address, values)

    def set_words_bytes(
        self,
        start_word_address: int,
        data: Union[bytes, bytearray],
        data_word_offset: int,
        count: int,
        relative_jumps: bool = False,
    ) -> None:
        """store `count` little-endian w-bit words of `data`, from its word `data_word_offset`. relative_jumps: add
        (start_word_address + i) * w to every odd word i (the jump words of a .fjm of version 2 and above)"""
        self._core.set_words_bytes(start_word_address, data, data_word_offset, count, relative_jumps)

    def decide_storage(self) -> None:
        """choose flat, hybrid or paged storage now (else the first run does), after every segment is added, so the
        words set after it go straight into the flat array"""
        self._core.decide_storage()

    def freeze(self) -> None:
        """keep a copy of the memory, for reset() (pure flat storage only: else RuntimeError)"""
        self._core.freeze()

    def reset(self) -> None:
        """restore the memory freeze() kept"""
        self._core.reset()

    def run(
        self,
        read_bit: Callable[[], bool],
        write_bit: Callable[[bool], None],
        eof_exception_type: Type[BaseException] = IOReadOnEOF,
        last_ops_length: int = 0,
        start_ip: int = 0,
        write_byte: Optional[Callable[[int], None]] = None,
        read_byte: Optional[Callable[[], int]] = None,
    ) -> RunResult:
        """
        Run the program from `start_ip` until it ends.
        @param read_bit, write_bit: the io device's bit callbacks
        @param eof_exception_type: when read_bit raises it, the run ends with TERM_EOF (the io devices raise
        IOReadOnEOF)
        @param last_ops_length: how many of the last ops' addresses to keep, for RunResult.last_ops
        @param write_byte, read_byte: if given, the engine moves a whole byte at a time through them, and they must
        act as 8 calls of write_bit / read_bit, lowest bit first
        """
        return RunResult(
            *self._core.run(read_bit, write_bit, eof_exception_type, last_ops_length, start_ip, write_byte, read_byte)
        )

    @property
    def last_run_op_count(self) -> int:
        """the op count of the last run, also when it raised"""
        return int(self._core.last_run_op_count)

    @property
    def last_run_paused_seconds(self) -> float:
        """the time the last run's io callbacks took, also when it raised"""
        return float(self._core.last_run_paused_seconds)

    @property
    def allocated_bytes(self) -> int:
        """the bytes of the memory's pages (the pages the program touched, not its segments' size)"""
        return int(self._core.allocated_bytes)

    @property
    def storage_mode(self) -> Optional[str]:
        """'flat', 'hybrid' or 'paged': chosen by decide_storage or the first run (None before)"""
        mode: Optional[str] = self._core.storage_mode
        return mode
