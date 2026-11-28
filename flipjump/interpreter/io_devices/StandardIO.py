"""
the standard io-device.
reads the program's input from stdin and writes its output to stdout (output can be
silenced by turning off the output_verbose flag).
a character is its UTF-8 bytes, both ways: a Hebrew letter is read as two bytes, and two such bytes print one.
"""

import codecs
from sys import stdin, stdout

from flipjump.interpreter.io_devices.IODevice import IODevice
from flipjump.utils.exceptions import IOReadOnEOF, IncompleteOutput

ENCODING = 'utf-8'


class StandardIO(IODevice):
    """
    read from stdin, write to stdout
    """

    def __init__(self, output_verbose: bool):
        """
        @param output_verbose: if true print program's output
        """
        self.output_verbose = output_verbose
        self._output = b''
        self._shown = codecs.getincrementaldecoder(ENCODING)('replace')  # output bytes -> stdout's characters

        self._input = b''  # the bytes of the last character read from stdin, that the program did not read yet
        self.current_input_byte = 0
        self.bits_to_read_in_input_byte = 0

        self.current_output_byte = 0
        self.bits_to_write_in_output_byte = 0

    @property
    def outputs_live(self) -> bool:
        # when verbose, write_bit prints each byte to stdout during the run
        return self.output_verbose

    def _next_input_byte(self) -> int:
        if not self._input:
            # surrogateescape: a stdin byte that python could not decode comes back as that byte
            self._input = stdin.read(1).encode(ENCODING, 'surrogateescape')
            if not self._input:
                raise IOReadOnEOF("Read an empty input on standard IO (EOF)")
        byte, self._input = self._input[0], self._input[1:]
        return byte

    def _show(self, output: bytes) -> None:
        if self.output_verbose:
            stdout.write(self._shown.decode(output))
            stdout.flush()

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
            curr_output: bytes = self.current_output_byte.to_bytes(1, 'little')
            self._show(curr_output)
            self._output += curr_output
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
        self._show(bytes((byte,)))
        self._output += bytes((byte,))

    def get_output(self, *, allow_incomplete_output: bool = False) -> bytes:
        if not allow_incomplete_output and 0 != self.bits_to_write_in_output_byte:
            raise IncompleteOutput(
                "tries to get output when an unaligned number of bits was outputted " "(doesn't divide 8)"
            )

        return self._output
