"""
the .fjm file writer.
writes a compiled flipjump program to an .fjm binary - emitting the header, the data
and segments, and the metadata (the run flags and io mode) - with support for the different fjm versions
and optional LZMA compression.
"""

import array
import bisect
import lzma
import sys
from dataclasses import dataclass, field
from pathlib import Path
from struct import pack
from typing import Callable, Dict, Iterable, List, MutableSequence, Optional, Tuple, Union

from flipjump.fjm.fjm_consts import (
    FJ_MAGIC,
    HEADER_BASE_FORMAT,
    HEADER_EXTENSION_FORMAT,
    pack_segments,
    segment_field_size,
    SEGMENTS_SIZE_FORMAT,
    IO_MODE_NUMBERS,
    SUPPORTED_VERSIONS_NAMES,
    SUPPORTED_MEMORY_WIDTHS_TEXT,
    ARRAY_TYPECODE_BY_WIDTH,
    is_supported_memory_width,
    LZMA_FORMAT,
    lzma_compression_filters,
    pack_ints,
    FJMVersion,
    bad_io_mode_message,
    bad_run_flags_message,
)
from flipjump.utils.exceptions import FlipJumpWriteFjmException

# the data is compressed in chunks of this many bytes, so its progress can be shown. The output is the same as
# compressing it in one call (test_run_flags.py::test_chunked_compression_equals_one_shot).
_COMPRESS_CHUNK = 1 << 20

WordBuffer = MutableSequence[int]


def new_word_buffer(word_size: int) -> WordBuffer:
    """Return an empty buffer of `word_size`-bit words: a typed array where one fits the width (8, 16, 32, 64), else a
    list of ints. Fill it with extend(): `+=` on an array takes only another array."""
    typecode = ARRAY_TYPECODE_BY_WIDTH.get(word_size)
    return [] if typecode is None else array.array(typecode)


def _same_buffer_type(data: Iterable[int], buffer: WordBuffer) -> bool:
    if isinstance(buffer, array.array):
        return isinstance(data, array.array) and data.typecode == buffer.typecode
    return type(data) is list


def _pack_words_little_endian(words: WordBuffer, word_size: int) -> 'bytes | memoryview':
    """Return `words` as the bytes of little-endian `word_size`-bit words. For a typed array on a little-endian machine
    this is a view of the array's own bytes, not a copy."""
    if not isinstance(words, array.array):
        return pack_ints(words, word_size // 8)
    if sys.byteorder != 'little':
        words = words[:]
        words.byteswap()
    return memoryview(words).cast('B')


@dataclass(slots=True, eq=False)
class _DisjointRanges:
    """Ranges that don't overlap, each with an index (its segment's). Finding the one a new range overlaps is a
    bisect: since the ranges are disjoint, if any of them overlaps the new one, one of its two sorted neighbours does.
    """

    starts: List[int] = field(default_factory=list)  # sorted
    length_and_index: Dict[int, Tuple[int, int]] = field(default_factory=dict)  # by start

    def overlapping(self, start: int, length: int) -> Optional[int]:
        """Return the index of a range that [start, start + length) overlaps, or None. An empty range overlaps none."""
        if length == 0:
            return None
        position = bisect.bisect_left(self.starts, start)
        for neighbour in self.starts[max(0, position - 1) : position + 1]:  # noqa: E203
            neighbour_length, index = self.length_and_index[neighbour]
            if neighbour < start + length and start < neighbour + neighbour_length:
                return index
        return None

    def add(self, start: int, length: int, index: int) -> None:
        """add the range [start, start + length) (an empty one is not kept: it overlaps nothing)"""
        if length:
            bisect.insort(self.starts, start)
            self.length_and_index[start] = length, index


class Writer:
    """
    Used for creating a .fjm file in memory.
    The process is:
        1. add_data(...)
        2. add_segment(...)
        repeat steps 1-2 until you finished updating the fjm
        3. write_to_file()
    """

    def __init__(
        self,
        output_file: Path,
        memory_width: int,
        version: FJMVersion,
        *,
        run_flags: int = 0,
        io_mode: Union[int, str] = 0,
        lzma_preset: int = lzma.PRESET_DEFAULT,
    ):
        """
        the .fjm-file writer
        @param output_file: [in,out]: the path to the .fjm file
        @param memory_width: the memory-width
        @param version: the file's version
        @param run_flags: how the program runs by default (fjm_consts.RUN_FLAG_*; `fj --[no-]flat-memory` overrides it)
        @param io_mode: the io device it runs with by default: 'standard' or 'pc', or its number
        (fjm_consts.IO_MODE_*); `fj --io` overrides it
        @param lzma_preset: the preset to be used when compressing the .fjm data
        """
        if not is_supported_memory_width(memory_width):
            raise FlipJumpWriteFjmException(f"Word size {memory_width} is not {SUPPORTED_MEMORY_WIDTHS_TEXT}.")
        if version not in SUPPORTED_VERSIONS_NAMES:
            raise FlipJumpWriteFjmException(
                f'Error: unsupported version ({version}, this program supports {str(SUPPORTED_VERSIONS_NAMES)}).'
            )
        for bad_flags in (bad_run_flags_message(run_flags), bad_io_mode_message(io_mode)):
            if bad_flags is not None:
                raise FlipJumpWriteFjmException(bad_flags)
        io_mode = IO_MODE_NUMBERS[io_mode] if isinstance(io_mode, str) else io_mode
        if FJMVersion.BaseVersion == version and (run_flags != 0 or io_mode != 0):
            raise FlipJumpWriteFjmException("version 0 does not support the run flags and io mode options")
        if version.compressed:
            if lzma_preset not in range(10):
                raise FlipJumpWriteFjmException("versions 3 and 4 require an LZMA preset (0-9, faster->smaller).")
            else:
                self.lzma_preset = lzma_preset

        self.output_file = output_file
        self.word_size = memory_width
        self.version = version
        self.run_flags = run_flags
        self.io_mode = io_mode
        self.reserved: int = 0

        self.segments: List[Tuple[int, int, int, int]] = []
        # the segments' memory ranges, and their (non-empty) data ranges: each kind must not overlap
        self._segment_ranges = _DisjointRanges()
        self._data_ranges = _DisjointRanges()
        self.data = new_word_buffer(memory_width)

    def _compress_data(self, data: 'bytes | memoryview', progress: Optional[Callable[[float], None]] = None) -> bytes:
        """lzma-compress the data, in chunks (telling `progress`, if given, the fraction done)"""
        try:
            compressor = lzma.LZMACompressor(
                format=LZMA_FORMAT,
                filters=lzma_compression_filters(2 * self.word_size, self.lzma_preset),
            )
            parts = []
            for offset in range(0, len(data), _COMPRESS_CHUNK):
                parts.append(compressor.compress(data[offset : offset + _COMPRESS_CHUNK]))  # noqa: E203
                if progress is not None:
                    progress(min(1.0, (offset + _COMPRESS_CHUNK) / len(data)))
            parts.append(compressor.flush())
            return b''.join(parts)
        except lzma.LZMAError as e:
            raise FlipJumpWriteFjmException('Error: Unable to compress the data.') from e

    def write_to_file(self, progress: Optional[Callable[[float], None]] = None) -> None:
        """
        writes the .fjm headers, segments and data into the output_file. Versions 3 and 4 compress the data; version 4
        compresses the segment table too, which makes a much smaller file for a program of many segments (as a table
        pool makes).
        @param progress: if given, called with the data compression's progress, a fraction in [0, 1]
        @note call this after finished adding data and segments and editing the Writer.
        """
        with open(self.output_file, 'wb') as f:
            f.write(pack(HEADER_BASE_FORMAT, FJ_MAGIC, self.word_size, self.version.value, len(self.segments)))
            if FJMVersion.BaseVersion != self.version:
                f.write(pack(HEADER_EXTENSION_FORMAT, self.run_flags, self.io_mode, self.reserved))

            segment_table = pack_segments(self.segments, self.word_size)
            if self.version.compressed_segments:
                segment_table = self._compress_data(segment_table)
                f.write(pack(SEGMENTS_SIZE_FORMAT, len(segment_table)))
            f.write(segment_table)

            fjm_data = _pack_words_little_endian(self.data, self.word_size)
            if self.version.compressed:
                fjm_data = self._compress_data(fjm_data, progress)

            f.write(fjm_data)

    def get_segment_addresses_repr(self, word_start_address: int, word_length: int) -> str:
        """
        @param word_start_address: the start address of the segment in memory (in words)
        @param word_length: the number of words the segment takes in memory
        @return: a nice looking segment-representation string by its addresses
        """
        return (
            f'[{hex(self.word_size * word_start_address)}, '
            f'{hex(self.word_size * (word_start_address + word_length))})'
        )

    def _validate_segment_addresses_not_overlapping(self, new_segment_start: int, new_segment_length: int) -> None:
        i = self._segment_ranges.overlapping(new_segment_start, new_segment_length)
        if i is not None:
            segment_start, segment_length, _, _ = self.segments[i]
            raise FlipJumpWriteFjmException(
                f"Overlapping segments addresses: "
                f"seg[{i}]={self.get_segment_addresses_repr(segment_start, segment_length)}"
                f" and "
                f"seg[{len(self.segments)}]="
                f"{self.get_segment_addresses_repr(new_segment_start, new_segment_length)}"
            )

    def _validate_segment_data_not_overlapping(self, new_data_start: int, new_data_length: int) -> None:
        i = self._data_ranges.overlapping(new_data_start, new_data_length)
        if i is not None:
            _, _, data_start, data_length = self.segments[i]
            raise FlipJumpWriteFjmException(
                f"Overlapping segments data: "
                f"seg[{i}]=data[{hex(data_start)}, {hex(data_start + data_length)})"
                f" and "
                f"seg[{len(self.segments)}]=data[{hex(new_data_start)}, {hex(new_data_start + new_data_length)})"
            )

    def _validate_segment_not_overlapping(
        self, segment_start: int, segment_length: int, data_start: int, data_length: int
    ) -> None:
        self._validate_segment_addresses_not_overlapping(segment_start, segment_length)

        if self.version.relative_jumps:
            self._validate_segment_data_not_overlapping(data_start, data_length)

    def _update_to_relative_jumps(self, segment_start: int, data_start: int, data_length: int) -> None:
        data = self.data
        word_size = self.word_size
        word_mask = (1 << word_size) - 1
        subtrahend = (segment_start + 1) * word_size
        step = 2 * word_size
        for i in range(data_start + 1, data_start + data_length, 2):
            data[i] = (data[i] - subtrahend) & word_mask
            subtrahend += step

    def _validate_segment_fits_its_fields(self, segment: Tuple[int, int, int, int], segment_addresses_str: str) -> None:
        field_bits = 8 * segment_field_size(self.word_size)
        if not all(0 <= field < 1 << field_bits for field in segment):
            raise FlipJumpWriteFjmException(
                f"a segment's addresses and lengths must be in [0, 2^{field_bits}), what the .fjm holds at "
                f"w={self.word_size} (in {segment_addresses_str})."
            )

    def add_segment(self, segment_start: int, segment_length: int, data_start: int, data_length: int) -> None:
        """
        inserts a new segment to the fjm file. checks that it doesn't overlap with any previously inserted segments.
        @param segment_start: the start address of the segment in memory (in words)
        @param segment_length: the number of words the segment takes in memory (if bigger that the data_length,
         the segment is padded with zeros after the end of the data).
        @param data_start: the index of the data's start in the inner data array
        @param data_length: the number of words in the segment's data
        """
        segment_addresses_str = (
            f'seg[{len(self.segments)}]={self.get_segment_addresses_repr(segment_start, segment_length)}'
        )

        if segment_length <= 0:
            raise FlipJumpWriteFjmException(f"segment-length must be positive (in {segment_addresses_str}).")

        if segment_length < data_length:
            raise FlipJumpWriteFjmException(
                f"segment-length must be at-least data-length " f"(in {segment_addresses_str})."
            )

        self._validate_segment_fits_its_fields(
            (segment_start, segment_length, data_start, data_length), segment_addresses_str
        )

        if segment_start % 2 == 1 or segment_length % 2 == 1:
            raise FlipJumpWriteFjmException(
                f"segment-start and segment-length must be 2*w (2 * memory-width) aligned "
                f"(in {segment_addresses_str})."
            )

        self._validate_segment_not_overlapping(segment_start, segment_length, data_start, data_length)

        if self.version.relative_jumps:
            self._update_to_relative_jumps(segment_start, data_start, data_length)

        self._segment_ranges.add(segment_start, segment_length, len(self.segments))
        self._data_ranges.add(data_start, data_length, len(self.segments))
        self.segments.append((segment_start, segment_length, data_start, data_length))

    def add_data(self, data: Iterable[int], *, take: bool = False) -> int:
        """
        append the data to the current data
        @param data: [in]: the words
        @param take: the caller gives `data` away and won't use it again. If no data was added yet and `data` is a word
        buffer of this writer's kind (new_word_buffer), the writer keeps it instead of copying it. This saves copying
        the program's main stream, which is added first and is most of the binary.
        @return: the data start index
        """
        data_start = len(self.data)
        if take and data_start == 0 and _same_buffer_type(data, self.data):
            self.data = data  # type: ignore[assignment]
            return 0
        # `+=` on an array only accepts another array; extend() takes any iterable of ints.
        self.data.extend(data)
        return data_start
