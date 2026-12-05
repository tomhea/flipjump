"""
the standard io-device.
reads the program's input from stdin and writes its output to stdout (output can be
silenced by turning off the output_verbose flag).
a character is its UTF-8 bytes, both ways: an emoji is read as four bytes, and four such bytes print one.
"""

import codecs
import io
from sys import stdin, stdout
from typing import Any

from flipjump.interpreter.io_devices.ByteStreamIO import ByteStreamIO
from flipjump.utils.exceptions import IOReadOnEOF

ENCODING = 'utf-8'


def _make_utf8(stream: Any, **how: str) -> None:
    """Make the process's own stdin or stdout UTF-8, whatever the system's code page is."""
    try:
        stream.reconfigure(encoding=ENCODING, **how)
    except (AttributeError, io.UnsupportedOperation):
        pass  # a stream the caller put there, or one already read from: left as it is


class StandardIO(ByteStreamIO):
    """
    read from stdin, write to stdout
    """

    def __init__(self, output_verbose: bool):
        """
        @param output_verbose: if true print program's output
        """
        super().__init__()
        self.output_verbose = output_verbose
        self._shown = codecs.getincrementaldecoder(ENCODING)('replace')  # output bytes -> stdout's characters

        self._input = b''  # the bytes of the last character read from stdin, that the program did not read yet
        _make_utf8(stdin, errors='surrogateescape')  # so a stdin byte that is not UTF-8 is read as itself
        _make_utf8(stdout)

    @property
    def outputs_live(self) -> bool:
        # when verbose, each output byte is printed to stdout during the run
        return self.output_verbose

    def _next_input_byte(self) -> int:
        if not self._input:
            # surrogateescape: a stdin byte that python could not decode comes back as that byte
            self._input = stdin.read(1).encode(ENCODING, 'surrogateescape')
            if not self._input:
                raise IOReadOnEOF("Read an empty input on standard IO (EOF)")
        byte, self._input = self._input[0], self._input[1:]
        return byte

    def _output_byte(self, byte: int) -> None:
        if self.output_verbose:
            stdout.write(self._shown.decode(bytes((byte,))))
            stdout.flush()
        super()._output_byte(byte)

    def end_of_run(self) -> None:
        if self.output_verbose:
            stdout.write(self._shown.decode(b'', final=True))  # the bytes of a character the program did not finish
            stdout.flush()
