"""
the flipjump exception hierarchy.
defines FlipJumpException and its specific subtypes for the different failure points -
parsing, preprocessing, assembling, writing the fjm, runtime, and io errors.
"""

from typing import Optional


class FlipJumpException(Exception):
    pass


class FlipJumpParsingException(FlipJumpException):
    pass


class FlipJumpPreprocessorException(FlipJumpException):
    pass


class FlipJumpExprException(FlipJumpException):
    pass


class FlipJumpAssemblerException(FlipJumpException):
    pass


class FlipJumpReadFjmException(FlipJumpException):
    pass


class FlipJumpWriteFjmException(FlipJumpException):
    pass


class FlipJumpRuntimeException(FlipJumpException):
    pass


class FlipJumpRuntimeMemoryException(FlipJumpRuntimeException):
    def __init__(self, message: str, memory_address: int):
        super().__init__(message)
        self.memory_address = memory_address


class FlipJumpFlatMemoryException(FlipJumpRuntimeException):
    """the flat memory a run required could not be allocated"""

    def __init__(self, message: str, window_words: int, source: Optional[str] = None):
        """
        @param window_words: the size of the flat array that could not be allocated, in words
        @param source: what chose the flat window (fjm_run.FlatWindow.source): 'flat_memory' (the run asked for
        flat memory), 'fjm' (the .fjm asks for it), or the window a run that required it chose ('flat_max_words',
        'env', 'auto', 'default'); None if not given
        """
        super().__init__(message)
        self.window_words = window_words
        self.source = source


class IODeviceException(IOError, FlipJumpException):
    pass


class BrokenIOUsed(IODeviceException):
    pass


class IOReadOnEOF(IODeviceException):
    pass


class IOModeException(IODeviceException):
    """the device of an io mode (`fj --run --io MODE`) could not be made"""


class IncompleteOutput(IODeviceException):
    pass
