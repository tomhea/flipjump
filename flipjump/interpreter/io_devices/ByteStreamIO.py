"""
an io-device whose input and output are streams of bytes.
gathers the program's bits into bytes (lsb first) both ways, and keeps the whole output. A subclass gives the input
bytes, and may do more with each output byte.
"""

from abc import abstractmethod

from flipjump.interpreter.io_devices.IODevice import IODevice
from flipjump.utils.exceptions import IncompleteOutput


class ByteStreamIO(IODevice):
    """
    read bytes from the subclass's input, keep the output bytes (get_output)
    """

    def __init__(self) -> None:
        self._output = bytearray()

        self.current_input_byte = 0
        self.bits_to_read_in_input_byte = 0

        self.current_output_byte = 0
        self.bits_to_write_in_output_byte = 0

    @abstractmethod
    def _next_input_byte(self) -> int:
        """
        @raise IOReadOnEOF when the input has no more bytes
        @return: the next byte of the input
        """

    def _output_byte(self, byte: int) -> None:
        """take a whole byte that the program wrote"""
        self._output.append(byte)

    def read_bit(self) -> bool:
        if 0 == self.bits_to_read_in_input_byte:
            self.current_input_byte = self._next_input_byte()
            self.bits_to_read_in_input_byte = 8

        bit = (self.current_input_byte & 1) == 1
        self.current_input_byte >>= 1
        self.bits_to_read_in_input_byte -= 1
        return bit

    def write_bit(self, bit: bool) -> None:
        self.current_output_byte |= bit << self.bits_to_write_in_output_byte
        self.bits_to_write_in_output_byte += 1

        if 8 == self.bits_to_write_in_output_byte:
            self._output_byte(self.current_output_byte)
            self.current_output_byte = 0
            self.bits_to_write_in_output_byte = 0

    def read_byte(self) -> int:
        if self.bits_to_read_in_input_byte:  # mid-byte: the bit path
            return super().read_byte()
        return self._next_input_byte()

    def write_byte(self, byte: int) -> None:
        if self.bits_to_write_in_output_byte:  # mid-byte: the bit path
            super().write_byte(byte)
            return
        self._output_byte(byte)

    def get_output(self, *, allow_incomplete_output: bool = False) -> bytes:
        """
        @raise IncompleteOutput when the number of outputted bits can't be divided by 8
        @return: full output until now
        """
        if not allow_incomplete_output and 0 != self.bits_to_write_in_output_byte:
            raise IncompleteOutput(
                "tries to get output when an unaligned number of bits was outputted " "(doesn't divide 8)"
            )

        return bytes(self._output)
