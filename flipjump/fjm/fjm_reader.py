"""
the .fjm file reader.
parses an .fjm binary's header and segments, decompresses the data when needed, and
exposes the program as a word-addressable memory dictionary for the interpreter.
"""

import dataclasses
import lzma
import os
import struct
import sys
from array import array
from collections import defaultdict
from enum import IntEnum
from pathlib import Path
from struct import unpack
from time import sleep
from typing import BinaryIO, Callable, Iterable, List, Sequence, Tuple, Dict, Optional, Union

from flipjump.fjm.fjm_consts import (
    FJ_MAGIC,
    _reserved_dict_threshold,
    HEADER_BASE_FORMAT,
    HEADER_EXTENSION_FORMAT,
    HEADER_BASE_SIZE,
    HEADER_EXTENSION_SIZE,
    SEGMENT_FIELDS,
    segment_field_size,
    unpack_segments,
    SEGMENTS_SIZE_FORMAT,
    SEGMENTS_SIZE_SIZE,
    SUPPORTED_VERSIONS_NAMES,
    SUPPORTED_MEMORY_WIDTHS_TEXT,
    ARRAY_TYPECODE_BY_WIDTH,
    is_supported_memory_width,
    LZMA_FORMAT,
    LZMA_DECOMPRESSION_FILTERS,
    _LZMA_MAX_DICT_DECOMPRESSION_FILTERS,
    _new_garbage_val,
    unpack_ints,
    FJMVersion,
    bad_io_mode_message,
    bad_run_flags_message,
)
from flipjump.utils.exceptions import FlipJumpReadFjmException, FlipJumpRuntimeMemoryException
from flipjump.utils.functions import readable_int


class GarbageHandling(IntEnum):
    """
    What to do when reading garbage memory (memory outside any segment).
    """

    Stop = 0  # Stop and finish
    SlowRead = 1  # Continue after a small waiting time, very slow and print a warning
    OnlyWarning = 2  # Continue and print a warning
    Continue = 3  # Continue normally


@dataclasses.dataclass
class MemorySegment:
    """
    Start and length are in word addresses, not bit addresses.
    """

    segment_start: int
    segment_length: int


class Reader:
    """
    Used for reading a .fjm file from memory.
    """

    garbage_handling: GarbageHandling
    magic: int
    memory_width: int
    version: FJMVersion
    memory: Dict[int, int]
    zeros_boundaries: List[Tuple[int, int]]

    def __init__(
        self,
        input_file: Path,
        *,
        garbage_handling: GarbageHandling = GarbageHandling.Stop,
        header: Optional['FjmHeader'] = None,
    ):
        """
        The .fjm-file reader
        @param input_file: the path to the .fjm file
        @param garbage_handling: how to handle access to memory not in any segment
        @param header: the file's header, if the caller has read it (read_fjm_header): then it is not read again
        """
        self.garbage_handling = garbage_handling

        try:
            with open(input_file, 'rb') as fjm_file:
                header = _header_and_skip_to_data(fjm_file, input_file, header)
                self.magic, self.reserved = FJ_MAGIC, 0  # (_read_header checked both)
                self.memory_width, self.version = header.memory_width, header.version
                self.run_flags, self.io_mode = header.run_flags, header.io_mode
                data = self._read_decompressed_data(fjm_file)
                self._init_memory(header.segments, data)
        except struct.error as se:
            exception_message = f"Bad file {input_file}, can't unpack. Maybe it's not a .fjm file?"
            raise FlipJumpReadFjmException(exception_message) from se

    @staticmethod
    def _decompress_data(compressed_data: bytes) -> bytes:
        return bytes(_decompress_in_chunks(compressed_data, None))

    def _read_decompressed_data(self, fjm_file: BinaryIO) -> Sequence[int]:
        """
        @param fjm_file: [in]: read from this file the data words.
        @return: the data words (decompressed if it was compressed).
        """
        file_data = fjm_file.read()
        if self.version.compressed:
            file_data = self._decompress_data(file_data)
        return _unpack_words_little_endian(file_data, self.memory_width)

    def _init_memory(self, segments: List[Tuple[int, int, int, int]], data: Sequence[int]) -> None:
        validate_segments(segments, len(data))
        self.memory = {}
        self.zeros_boundaries = []

        self.memory_segments: List[MemorySegment] = []
        for segment_start, segment_length, data_start, data_length in segments:
            # data is laid out as (flip-word, jump-word) op-pairs, so its length must be even
            #  (the relative-jump reconstruction below relies on this).
            self.memory_segments.append(MemorySegment(segment_start, segment_length))
            if self.version.relative_jumps:
                word = (1 << self.memory_width) - 1
                for i in range(0, data_length, 2):
                    self.memory[segment_start + i] = data[data_start + i]
                    self.memory[segment_start + i + 1] = (
                        data[data_start + i + 1] + (segment_start + i + 1) * self.memory_width
                    ) & word
            else:
                for i in range(data_length):
                    self.memory[segment_start + i] = data[data_start + i]
            if segment_length > data_length:
                if segment_length - data_length < _reserved_dict_threshold:
                    for i in range(data_length, segment_length):
                        self.memory[segment_start + i] = 0
                else:
                    self.zeros_boundaries.append((segment_start + data_length, segment_start + segment_length))

    def _get_memory_word(self, word_address: int) -> int:
        word_address &= (1 << self.memory_width) - 1
        if word_address not in self.memory:
            for start, end in self.zeros_boundaries:
                if start <= word_address < end:
                    self.memory[word_address] = 0
                    return 0

            garbage_val = _new_garbage_val()
            memory_address = word_address << (self.memory_width.bit_length() - 1)
            garbage_message = f'Reading garbage word at mem[{hex(memory_address)[2:]}] = {hex(garbage_val)[2:]}'

            if GarbageHandling.Stop == self.garbage_handling:
                raise FlipJumpRuntimeMemoryException(garbage_message, memory_address)
            elif GarbageHandling.OnlyWarning == self.garbage_handling:
                print(f'\nWarning:  {garbage_message}')
            elif GarbageHandling.SlowRead == self.garbage_handling:
                print(f'\nWarning:  {garbage_message}')
                sleep(0.1)

            self.memory[word_address] = garbage_val

        return self.memory[word_address]

    def _set_memory_word(self, word_address: int, value: int) -> None:
        word_address &= (1 << self.memory_width) - 1
        value &= (1 << self.memory_width) - 1
        self.memory[word_address] = value

    def _bit_address_decompose(self, bit_address: int) -> Tuple[int, int]:
        """
        @param bit_address: the address
        @return: tuple of the word address and the bit offset
        """
        word_address = (bit_address >> (self.memory_width.bit_length() - 1)) & ((1 << self.memory_width) - 1)
        bit_offset = bit_address & (self.memory_width - 1)
        return word_address, bit_offset

    def read_bit(self, bit_address: int) -> bool:
        """
        read a bit from memory.
        @param bit_address: the address
        @return: True/False for 1/0
        """
        word_address, bit_offset = self._bit_address_decompose(bit_address)
        return (self._get_memory_word(word_address) >> bit_offset) & 1 == 1

    def write_bit(self, bit_address: int, bit_value: bool) -> None:
        """
        write a bit to memory.
        @param bit_address: the address
        @param bit_value: True/False for 1/0
        """
        word_address, bit_offset = self._bit_address_decompose(bit_address)
        word_value = self._get_memory_word(word_address)
        if bit_value:
            word_value |= 1 << bit_offset
        else:
            word_value &= (1 << self.memory_width) - 1 - (1 << bit_offset)
        self._set_memory_word(word_address, word_value)

    def get_word(self, bit_address: int) -> int:
        """
        read a word from memory (can be unaligned).
        @param bit_address: the address
        @return: the word value
        """
        word_address, bit_offset = self._bit_address_decompose(bit_address)
        if bit_offset == 0:
            return self._get_memory_word(word_address)
        if word_address == ((1 << self.memory_width) - 1):
            raise FlipJumpRuntimeMemoryException('Accessed outside of memory (beyond the last bit).', bit_address)

        lsw = self._get_memory_word(word_address)
        msw = self._get_memory_word(word_address + 1)
        return ((lsw >> bit_offset) | (msw << (self.memory_width - bit_offset))) & ((1 << self.memory_width) - 1)

    def get_memory(self) -> Dict[int, int]:
        """
        Return a dictionary from word_address to word_value (e.g. word address 3 is bit_address 3*w).
        Note that it ignores "garbage handling", and it's ment to be used to just read the memory.
        Uninitialized addresses will return zero.
        """
        return defaultdict(lambda: 0, self.memory)

    def assert_runnable(self) -> None:
        """
        A FlipJump program starts executing at address 0, so a segment must hold its first op
        (bits 0..2w-1, i.e. words 0 and 1). A loaded .fjm without it is not a runnable program.
        Raise FlipJumpReadFjmException if no segment covers the first op.
        """
        _assert_first_op((seg.segment_start, seg.segment_length) for seg in self.memory_segments)


def _unpack_words_little_endian(data: bytes, memory_width: int) -> Sequence[int]:
    """Return the little-endian `memory_width`-bit words of `data`: a typed array where one fits the width, else a list
    of ints."""
    word_bytes = memory_width // 8
    if len(data) % word_bytes != 0:
        raise struct.error(f'the data is {len(data)} bytes, not a whole number of {memory_width}-bit words')
    typecode = ARRAY_TYPECODE_BY_WIDTH.get(memory_width)
    if typecode is None:
        return unpack_ints(data, word_bytes)
    words = array(typecode)
    words.frombytes(data)
    if sys.byteorder != 'little':
        words.byteswap()
    return words


def _assert_first_op(starts_and_lengths: Iterable[Tuple[int, int]]) -> None:
    """Raise FlipJumpReadFjmException unless a (segment_start, segment_length) holds the first op (words 0 and 1)."""
    if not any(start == 0 and length >= 2 for start, length in starts_and_lengths):
        raise FlipJumpReadFjmException(
            "the program has no first op at address 0: no segment holds bits 0..2w-1 "
            "(words 0 and 1), but execution starts at address 0."
        )


@dataclasses.dataclass
class FjmHeader:
    """
    The .fjm's header and segment table, read without the data (see read_fjm_header).
    Each segment is (segment_start, segment_length, data_start, data_length), in words.
    """

    memory_width: int
    version: FJMVersion
    run_flags: int
    io_mode: int
    segments: List[Tuple[int, int, int, int]]
    data_offset: int  # where the data starts in the file, in bytes

    @property
    def span_words(self) -> int:
        """The end of the highest segment, in words: the smallest flat window that holds every segment (the one
        `fj --run --flat-memory` uses). 0 if there are no segments."""
        return max((start + length for start, length, _data_start, _data_length in self.segments), default=0)

    def assert_runnable(self) -> None:
        """Check that a segment holds the first op (words 0 and 1), since execution starts at address 0."""
        _assert_first_op((start, length) for start, length, _, _ in self.segments)


def _validate_header(
    magic: int, memory_width: int, version: FJMVersion, run_flags: int, io_mode: int, reserved: int
) -> None:
    if magic != FJ_MAGIC:
        raise FlipJumpReadFjmException(f'Error: bad magic code ({hex(magic)}, should be {hex(FJ_MAGIC)}).')
    if version not in SUPPORTED_VERSIONS_NAMES:
        raise FlipJumpReadFjmException(
            f'Error: unsupported version ({version}, this program supports {str(SUPPORTED_VERSIONS_NAMES)}).'
        )
    if not is_supported_memory_width(memory_width):
        raise FlipJumpReadFjmException(
            f'Error: unsupported memory width ({memory_width},'
            f' this program supports {SUPPORTED_MEMORY_WIDTHS_TEXT}).'
        )
    if reserved != 0:
        raise FlipJumpReadFjmException(f'Error: bad reserved value ({reserved}, should be 0).')
    for bad_flags in (bad_run_flags_message(run_flags), bad_io_mode_message(io_mode)):
        if bad_flags is not None:
            raise FlipJumpReadFjmException(f'Error: bad flags in the .fjm header - {bad_flags}.')


def _read_segments(
    fjm_file: BinaryIO, memory_width: int, version: FJMVersion, segment_num: int
) -> List[Tuple[int, int, int, int]]:
    # read the whole table at once (a read per segment is slow on some file systems), but never more than the rest
    # of the file, so a damaged segment_num can't make it allocate more memory than the file's size.
    segment_size = SEGMENT_FIELDS * segment_field_size(memory_width)
    table_size = segment_num * segment_size
    stored_size = table_size
    if version.compressed_segments:
        (stored_size,) = unpack(SEGMENTS_SIZE_FORMAT, fjm_file.read(SEGMENTS_SIZE_SIZE))
    try:
        remaining = max(0, os.fstat(fjm_file.fileno()).st_size - fjm_file.tell())
    except (OSError, ValueError):  # not a regular file (a pipe, an in-memory buffer): read what is asked
        remaining = stored_size
    table = fjm_file.read(min(stored_size, remaining))
    if len(table) != stored_size:
        raise struct.error(f'the segment table needs {stored_size} bytes, the file has {len(table)} left')
    if version.compressed_segments:
        table = bytes(_decompress_in_chunks(table, None, table_size, 'segment table', max_size=table_size))
        if len(table) != table_size:
            actual = len(table) if len(table) < table_size else f'more than {table_size}'
            raise FlipJumpReadFjmException(
                f'Error: the segment table is {actual} bytes; {segment_num} segments take {table_size}.'
            )
    return unpack_segments(table, memory_width)


def _read_header(fjm_file: BinaryIO, input_file: Path) -> FjmHeader:
    """Read and check the .fjm's header and segment table. The file is left at the start of the data."""
    try:
        magic, memory_width, version_number, segment_num = unpack(HEADER_BASE_FORMAT, fjm_file.read(HEADER_BASE_SIZE))
        try:
            version = FJMVersion(version_number)
        except ValueError:
            raise FlipJumpReadFjmException(
                f'Error: unsupported version ({version_number}, this program supports {str(SUPPORTED_VERSIONS_NAMES)}).'
            ) from None
        if FJMVersion.BaseVersion == version:
            run_flags, io_mode, reserved = 0, 0, 0
        else:
            run_flags, io_mode, reserved = unpack(HEADER_EXTENSION_FORMAT, fjm_file.read(HEADER_EXTENSION_SIZE))
        _validate_header(magic, memory_width, version, run_flags, io_mode, reserved)
        segments = _read_segments(fjm_file, memory_width, version, segment_num)
    except struct.error as se:
        raise FlipJumpReadFjmException(f"Bad file {input_file}, can't unpack. Maybe it's not a .fjm file?") from se
    return FjmHeader(memory_width, version, run_flags, io_mode, segments, fjm_file.tell())


def _header_and_skip_to_data(fjm_file: BinaryIO, input_file: Path, header: Optional[FjmHeader]) -> FjmHeader:
    """Return the .fjm's header, and leave the file at the start of the data: read the header, or skip `header`, the
    one the caller has read."""
    if header is None:
        return _read_header(fjm_file, input_file)
    fjm_file.seek(header.data_offset)
    return header


def read_fjm_header(input_file: Path) -> FjmHeader:
    """
    Read only the .fjm's header and segment table, not the data (version 4 decompresses just the segment table),
    so this is cheap even for a huge program.
    @param input_file: the path to the .fjm file
    """
    with open(input_file, 'rb') as fjm_file:
        return _read_header(fjm_file, input_file)


# the decompression buffer starts at most this many times the compressed size, and grows if needed
# (a typical program expands ~10x)
_INITIAL_EXPANSION = 16
# the decompression is fed in chunks of this many compressed bytes, so its progress can be shown
_DECOMPRESS_CHUNK = 1 << 20


def read_fjm_raw(
    input_file: Path, on_progress: Optional[Callable[[float], None]] = None, *, header: Optional[FjmHeader] = None
) -> Tuple[FjmHeader, Union[bytes, bytearray]]:
    """
    Read the .fjm's header and its data as raw bytes: the decompressed data, as little-endian w-bit words, indexed by
    the segments. Jump words stay relative in versions 2-4 (see FJMVersion.relative_jumps). No python object is made
    per word, so this is the fast way to load.
    @param input_file: the path to the .fjm file
    @param on_progress: if given, called with the decompression's progress, a fraction in [0, 1]
    @param header: the file's header, if the caller has read it (read_fjm_header): then it is not read again
    @return: the header, and the data (a bytearray when it was decompressed)
    """
    with open(input_file, 'rb') as fjm_file:
        header = _header_and_skip_to_data(fjm_file, input_file, header)
        stored_data = fjm_file.read()
    file_data: Union[bytes, bytearray] = stored_data
    if header.version.compressed:
        data_words = max((start + length for _, _, start, length in header.segments), default=0)
        file_data = _decompress_in_chunks(stored_data, on_progress, data_words * header.memory_width // 8)
        del stored_data
    word_bytes = header.memory_width // 8
    if len(file_data) % word_bytes != 0:
        raise FlipJumpReadFjmException(
            f"Bad file {input_file}, can't unpack: its data is {len(file_data)} bytes, "
            f"not a whole number of {header.memory_width}-bit words."
        )
    validate_segments(header.segments, len(file_data) // word_bytes)
    return header, file_data


def _decompress_in_chunks(
    file_data: bytes,
    on_progress: Optional[Callable[[float], None]],
    expected_size: int = 0,
    stream: str = 'data',
    max_size: Optional[int] = None,
) -> bytearray:
    """
    Return lzma.decompress(file_data, format=LZMA_FORMAT, filters=...), but feed it in chunks so its progress can be
    reported. Like lzma.decompress, decode the streams one after the other and ignore junk after the last one.
    A stream the default filters cannot decode is decoded again with the presets 7-9 dictionary.
    The output is allocated once at `expected_size`, and grows past it if needed. `expected_size` comes from segments
    that are not validated yet, so it is trusted only up to _INITIAL_EXPANSION x the compressed size.
    @param stream: what the stream holds, for the error message (the data, or version 4's segment table)
    @param max_size: if given, stop once the output is longer than this (and return it, one byte longer), so a
    damaged stream does not make the reader allocate much more than it should
    """
    damaged = f'Error: The compressed {stream} is damaged; Unable to decompress.'
    output = _DecompressedOutput(bytearray(min(max(0, expected_size), _INITIAL_EXPANSION * len(file_data))), max_size)
    remaining, first_stream = file_data, True
    while first_stream or (remaining and not output.full):
        stream_start = output.size
        progress = _stream_progress(on_progress, len(file_data) - len(remaining), len(file_data))
        try:
            remaining = _decompress_stream_with_any_dictionary(remaining, output, progress, damaged)
        except lzma.LZMAError as e:
            output.size = stream_start
            if first_stream:
                raise FlipJumpReadFjmException(damaged) from e
            break  # junk after the last stream
        first_stream = False
    return output.result()


@dataclasses.dataclass(slots=True, eq=False)
class _DecompressedOutput:
    """the decompressed bytes: in a buffer allocated once, at the size expected, and grown past it if needed"""

    buffer: bytearray
    max_size: Optional[int]  # stop once the output is longer than this (see _decompress_in_chunks)
    size: int = 0  # the bytes written so far

    @property
    def room(self) -> int:
        """how much more to decompress (-1: no limit), as a size the decompressor takes"""
        return -1 if self.max_size is None else min(self.max_size + 1 - self.size, sys.maxsize)

    @property
    def full(self) -> bool:
        return self.max_size is not None and self.size > self.max_size

    def write(self, piece: bytes) -> None:
        if self.size + len(piece) > len(self.buffer):
            del self.buffer[self.size :]  # noqa: E203
            self.buffer.extend(piece)
        else:
            with memoryview(self.buffer) as view:
                view[self.size : self.size + len(piece)] = piece  # noqa: E203 - in place, no copy of the piece
        self.size += len(piece)

    def result(self) -> bytearray:
        del self.buffer[self.size :]  # noqa: E203
        return self.buffer


def _stream_progress(
    on_progress: Optional[Callable[[float], None]], stream_offset: int, total: int
) -> Optional[Callable[[int], None]]:
    """Return what tells `on_progress` the fraction of the `total` compressed bytes done, given how many bytes of the
    stream at `stream_offset` are done. None if there is no `on_progress`."""
    if on_progress is None:
        return None
    return lambda stream_done: on_progress(min(1.0, (stream_offset + stream_done) / total))


def _decompress_stream_with_any_dictionary(
    data: bytes, output: _DecompressedOutput, progress: Optional[Callable[[int], None]], damaged: str
) -> bytes:
    """Decompress the lzma stream at the start of `data` into `output` (see _decompress_stream). A stream the default
    filters cannot decode is decoded again with the presets 7-9 dictionary.
    @raise lzma.LZMAError: if neither can decode it"""
    stream_start = output.size
    try:
        return _decompress_stream(data, output, LZMA_DECOMPRESSION_FILTERS, progress, damaged)
    except lzma.LZMAError:
        output.size = stream_start
        return _decompress_stream(data, output, _LZMA_MAX_DICT_DECOMPRESSION_FILTERS, progress, damaged)


def _decompress_stream(
    data: bytes,
    output: _DecompressedOutput,
    filters: List[Dict[str, int]],
    progress: Optional[Callable[[int], None]],
    damaged: str,
) -> bytes:
    """Decompress the lzma stream at the start of `data` into `output`, a chunk at a time (telling `progress` how
    many bytes of `data` are done), and return the bytes after the stream. Stop early once the output is full.
    @raise FlipJumpReadFjmException: with the `damaged` message, if the stream ends early"""
    decompressor = lzma.LZMADecompressor(format=LZMA_FORMAT, filters=filters)
    position = 0
    while position < len(data) and not decompressor.eof:
        output.write(decompressor.decompress(data[position : position + _DECOMPRESS_CHUNK], output.room))  # noqa: E203
        position += _DECOMPRESS_CHUNK
        if output.full:
            return b''
        if progress is not None:
            progress(position)
    if not decompressor.eof:
        raise FlipJumpReadFjmException(damaged)
    return decompressor.unused_data + data[position:]


def validate_segments(segments: List[Tuple[int, int, int, int]], data_words: Optional[int]) -> None:
    """
    Check the segments of a .fjm before loading it: each data length is even and inside the data pool (of
    `data_words` words; None skips this one check), each segment's data fits in the segment, and no segments
    overlap. The writer guarantees all of these, so a file that breaks one is damaged.
    """
    for segment_start, segment_length, data_start, data_length in segments:
        if data_length % 2 != 0:
            raise FlipJumpReadFjmException(
                f"Bad .fjm file: segment data-length must be even (an integer number of ops), "
                f"got {readable_int(data_length)}."
            )
        if data_words is not None and data_start + data_length > data_words:
            raise FlipJumpReadFjmException(
                f"Bad .fjm file: segment data range "
                f"[{readable_int(data_start)}, {readable_int(data_start + data_length)})"
                f" exceeds data pool length {readable_int(data_words)}."
            )
        if data_length > segment_length:
            raise FlipJumpReadFjmException(
                f"Bad .fjm file: segment data-length {readable_int(data_length)} exceeds its segment-length "
                f"{readable_int(segment_length)}."
            )
    ordered = sorted((start, start + length) for start, length, _, _ in segments)
    for (start, end), (next_start, next_end) in zip(ordered, ordered[1:]):
        if next_start < end:
            raise FlipJumpReadFjmException(
                f"Bad .fjm file: segments [{hex(start)}, {hex(end)}) and [{hex(next_start)}, {hex(next_end)}) "
                "overlap (in words)."
            )
