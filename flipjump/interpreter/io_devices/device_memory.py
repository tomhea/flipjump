"""
the device<->memory hook.
lets an IODevice read and write the interpreter memory by address during a run.

the interpreter attaches a DeviceMemory to the io-device (IODevice.attach_memory) right
before the run-loop starts - one adapter per engine (the python Reader / the native Memory).

addresses: read_word/write_word use word addresses (bit_address >> log2(w)).
"""

from abc import ABC, abstractmethod

from flipjump.fjm.fjm_reader import Reader


class DeviceMemory(ABC):
    """read/write the interpreter memory by address during a run."""

    memory_width: int

    @abstractmethod
    def read_word(self, word_address: int) -> int:
        """read the w-bit word at the word-address (uninitialized words read 0)."""

    @abstractmethod
    def write_word(self, word_address: int, value: int) -> None:
        """write the w-bit word at the word-address (the value is masked to w bits)."""


class ReaderDeviceMemory(DeviceMemory):
    """the DeviceMemory adapter over the pure-python Reader memory (the python run-loops)."""

    def __init__(self, reader: Reader):
        self._reader = reader
        self.memory_width = reader.memory_width

    def read_word(self, word_address: int) -> int:
        # mask like the Reader's own accessors, so device addresses wrap consistently
        return self._reader.memory.get(word_address & ((1 << self.memory_width) - 1), 0)

    def write_word(self, word_address: int, value: int) -> None:
        word_mask = (1 << self.memory_width) - 1
        self._reader.memory[word_address & word_mask] = value & word_mask


class NativeDeviceMemory(DeviceMemory):
    """the DeviceMemory adapter over the native engine's memory (_fjcore.Memory)."""

    def __init__(self, core_memory, memory_width: int):  # type: ignore[no-untyped-def]
        self._core_memory = core_memory
        self.memory_width = memory_width

    def read_word(self, word_address: int) -> int:
        return int(self._core_memory.get_word(word_address))

    def write_word(self, word_address: int, value: int) -> None:
        self._core_memory.set_word(word_address, value & ((1 << self.memory_width) - 1))
