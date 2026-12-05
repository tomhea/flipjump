"""
a fixed-input io-device (mainly for tests).
reads input from a pre-supplied bytes buffer and collects the program's output in
memory (retrievable via get_output) instead of printing it.
"""

from flipjump.interpreter.io_devices.ByteStreamIO import ByteStreamIO
from flipjump.utils.exceptions import IOReadOnEOF


class FixedIO(ByteStreamIO):
    """
    read from fixed input, don't output (with get_output functionality)
    """

    def __init__(self, _input: bytes):
        super().__init__()
        self._input = _input
        self._input_index = 0  # the next byte of _input to read

    @property
    def remaining_input(self) -> bytes:
        """the input bytes not read yet (a byte that read_bit started is read)"""
        return bytes(self._input[self._input_index :])  # noqa: E203

    def _next_input_byte(self) -> int:
        if self._input_index >= len(self._input):
            raise IOReadOnEOF("Read an empty input on fixed IO (EOF)")
        byte = self._input[self._input_index]
        self._input_index += 1
        return byte
