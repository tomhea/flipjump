"""
the flipjump interpreter.
executes a compiled .fjm program one flipjump op at a time - managing the memory,
routing input/output through an IODevice, handling breakpoints, detecting termination,
and collecting run statistics (returned as TerminationStatistics).

three run-loops (engines) are implemented:
- the native engine (the default when built, for memory widths up to 64): the _fjcore C-extension - segment-aware paged
  memory and the fetch-flipjump loop in C, calling back into python only for IO. ~500x
  faster than the featured loop. disable it with the FLIPJUMP_NO_NATIVE=1 environment variable.
- the fast loop (the default otherwise): pure-python, the memory accesses and IO/termination
  checks are inlined, and the per-op statistics (flip/jump counters) are skipped. ~20x faster.
- the featured loop: supports breakpoints, tracing, and full statistics. selected when
  debugging features are requested, or explicitly with profile=True.
"""

import importlib
import re
from os import environ
from pathlib import Path
from typing import Any, Callable, Deque, Literal, NamedTuple, Optional, Union

from flipjump.fjm import fjm_reader
from flipjump.fjm.fjm_consts import RUN_FLAG_FLAT_MEMORY
from flipjump.fjm.fjm_reader import FjmHeader

try:
    _fjcore: Any = importlib.import_module('flipjump.interpreter._fjcore')  # the C extension: no type stubs
except ImportError:  # the native engine is optional - fall back to the pure-python loops
    _fjcore = None
from flipjump.interpreter.debugging.breakpoints import BreakpointHandler, handle_breakpoint
from flipjump.utils.classes import TerminationCause, RunStatistics
from flipjump.utils.constants import LAST_OPS_DEBUGGING_LIST_DEFAULT_LENGTH
from flipjump.utils.progress import ProgressBar
from flipjump.utils.exceptions import (
    FlipJumpFlatMemoryException,
    FlipJumpReadFjmException,
    FlipJumpRuntimeMemoryException,
    IOReadOnEOF,
    FlipJumpException,
    FlipJumpRuntimeException,
)
from flipjump.interpreter.io_devices.BrokenIO import BrokenIO
from flipjump.interpreter.io_devices.IODevice import IODevice
from flipjump.interpreter.io_devices.device_memory import NativeDeviceMemory, ReaderDeviceMemory


class TerminationStatistics:
    """
    saves the run-statistics and data of the fj program-termination, to be presented nicely.
    also saves the program's output.
    """

    def __init__(
        self,
        run_statistics: RunStatistics,
        termination_cause: TerminationCause,
        *,
        memory_error_address: Optional[int] = None,
    ) -> None:
        self.run_time = run_statistics.get_run_time()

        self.op_counter = run_statistics.op_counter
        self.flip_counter = run_statistics.flip_counter
        self.jump_counter = run_statistics.jump_counter
        self.detailed_statistics = run_statistics.detailed_statistics
        self.storage_mode = run_statistics.storage_mode
        self.last_ops_addresses: Optional[Deque[int]] = run_statistics.last_ops_addresses

        self.termination_cause = termination_cause
        self.memory_error_address = memory_error_address

    @staticmethod
    def beautify_address(address: int, breakpoint_handler: Optional[BreakpointHandler]) -> str:
        if not breakpoint_handler:
            return hex(address)

        return breakpoint_handler.get_address_str(address)

    def print(
        self, *, labels_handler: Optional[BreakpointHandler] = None, output_to_print: Optional[bytes] = None
    ) -> None:
        """
        Prints the termination cause, run times, ops-statistics.
        If ended not by looping - Then print the last-opcodes` addresses as well (and their label names if possible).
        @param labels_handler: Used to find the label name for each address (from the last-opcodes` addresses).
        @param output_to_print: if specified and terminated not by looping - print the given output.
        """
        abnormal = TerminationCause.Looping != self.termination_cause
        print(
            f'\n'
            f'{self._output_str(output_to_print) if abnormal else ""}'
            f'Finished by {self._termination_cause_str()} after {self.run_time:.3f}s '
            f'({self.op_counter:,} ops executed{self._flips_jumps_str()}).'
            f'{self._last_ops_str(labels_handler) if abnormal else ""}'
        )

    @staticmethod
    def _output_str(output_to_print: Optional[bytes]) -> str:
        if output_to_print is None:
            return ''
        return f"Program's output before it was terminated:  {output_to_print!r}\n\n"

    def _termination_cause_str(self) -> str:
        if self.memory_error_address is None:
            return str(self.termination_cause)
        return f"{self.termination_cause} (address {hex(self.memory_error_address)})"

    def _flips_jumps_str(self) -> str:
        if not self.detailed_statistics or not self.op_counter:
            return ''
        flips_percentage = self.flip_counter / self.op_counter * 100
        jumps_percentage = self.jump_counter / self.op_counter * 100
        return f'; {flips_percentage:.2f}% flips, {jumps_percentage:.2f}% jumps'

    def _last_ops_str(self, labels_handler: Optional[BreakpointHandler]) -> str:
        if self.last_ops_addresses is None:
            # last-ops tracking is off by default (it slows the engine); on an abnormal
            # finish, point the user at how to get the last executed ops.
            return '\n\n**** Re-run with --debug-ops-list N (or the -d debug flags) to see the last executed ops ****'
        labels_handler_missing_string = (
            ''
            if labels_handler is not None and labels_handler.address_to_label
            else '**** You may want to use debugging flags for more debugging info ****\n\n'
        )
        addresses = [self.beautify_address(address, labels_handler) for address in self.last_ops_addresses][::-1]
        return (
            f'\n\n{labels_handler_missing_string}'
            f'Last {len(self.last_ops_addresses)} ops were at these addresses '
            f'(The most-recent op, the one that failed, is first):\n  ' + '\n  '.join(addresses)
        )


def _handle_input(io_device: IODevice, ip: int, mem: fjm_reader.Reader, statistics: RunStatistics) -> None:
    """
    if the ip is in the input-bit range, read a bit from the io_device into the memory.
    """
    w = mem.memory_width
    in_addr = 3 * w + w.bit_length()  # 3w + #w

    if ip <= in_addr < ip + 2 * w:
        with statistics.pause_timer:
            input_bit = io_device.read_bit()
        mem.write_bit(in_addr, input_bit)


def _handle_output(flip_address: int, io_device: IODevice, w: int, statistics: RunStatistics) -> None:
    """
    if the ip is in the output-bit range, output the corresponding bit to the io_device.
    the write is timed as paused (like input), so it doesn't inflate the net fj-run-time.
    """
    out_addr = 2 * w
    if out_addr <= flip_address <= out_addr + 1:
        with statistics.pause_timer:
            io_device.write_bit(out_addr + 1 == flip_address)


def _trace_jump(jump_address: int, show_trace: bool) -> None:
    """
    if show_trace is enabled, print the current jump-address.
    """
    if show_trace:
        print(hex(jump_address)[2:])


def _trace_flip(ip: int, flip_address: int, show_trace: bool) -> None:
    """
    if show_trace is enabled, print the current ip-address and flip-address.
    """
    if show_trace:
        print(hex(ip)[2:].rjust(7), end=':   ')
        print(hex(flip_address)[2:], end='; ', flush=True)


# The flat window: which one the native engine gets when a .fjm runs, and what chose it. run() chooses it with
# flat_window(), for flipjump_quickstart.run / debug and the `fj` command line too, which run through it.
#
# The flat window is a part of the program's memory, not a window on the screen: the engine keeps the words at
# addresses 0 .. window-1 in one array (fast), and the memory above it in pages (slower). Every run has one, with
# any io device.
#
# A .fjm's header can ask for flat memory (the run flag fjm_consts.RUN_FLAG_FLAT_MEMORY), set at assembly by
# `fj --asm --flat-memory` or `flipjump_quickstart.assemble(flat_memory=)`. A choice made at run time always wins
# over the header: a window (`--flat-max-words`), or `--flat-memory` / `--no-flat-memory`.
#
# when nothing chooses the window, a program spanning at most 2^24 words runs fully flat: the array takes at most
# 64 MB (4-byte cells, w<=32) or 128 MB (w=64), small enough to allocate without being asked. A larger program
# gets DEFAULT_FLAT_MAX_WORDS.
FLAT_MEMORY_AUTO_MAX_WORDS = 1 << 24
# the window when nothing chooses one, and no FLIPJUMP_FLAT_MAX_WORDS sets one: 32 MB at w<=32, 64 MB at w=64. It is
# the engine's own default too (FLAT_MAX_WORDS_DEFAULT in _fjcore.c), for a _fjcore.Memory made without a window.
DEFAULT_FLAT_MAX_WORDS = 1 << 23


class FlatWindow(NamedTuple):
    """the native engine's flat window for a run, and what chose it"""

    words: int
    required: bool  # failing to allocate it is an error, not a slow fallback
    source: str  # 'flat_max_words', 'flat_memory' (given at run time), 'env', 'fjm' (compiled in), 'auto', 'default'


def env_flat_max_words() -> int:
    """Return the window FLIPJUMP_FLAT_MAX_WORDS sets: its leading number, read like C's strtoull(text, 0) (after
    spaces and an optional sign, which is ignored; a 0x or 0 prefix for hex or octal). 0 if it is unset or not a
    number: it sets no window.
    The engine is always given the window, so this is the one place that reads the variable."""
    match = re.match(r'\s*[+-]?(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)', environ.get('FLIPJUMP_FLAT_MAX_WORDS', ''))
    digits = match.group(1) if match else '0'
    return int(digits, 16 if digits[:2].lower() == '0x' else 8 if digits[0] == '0' else 10)


def flat_window(
    header: FjmHeader,
    *,
    flat_memory: Optional[bool] = None,
    flat_max_words: Optional[int] = None,
    flat_required: bool = False,
) -> FlatWindow:
    """
    Return the native engine's flat window for the run, in words. The first rule that applies wins:
      flat_max_words (--flat-max-words N)   - that window;
      flat_memory=True (--flat-memory)       - the program's span (its highest segment end), required;
      FLIPJUMP_FLAT_MAX_WORDS                - its window (see env_flat_max_words);
      the .fjm asks for flat memory          - the span, required; unless flat_memory=False (--no-flat-memory);
      otherwise                              - the span if it is at most FLAT_MEMORY_AUTO_MAX_WORDS, else
                                               DEFAULT_FLAT_MAX_WORDS.
    @param flat_memory: None - as the .fjm says; True / False - run in flat memory, or not, whatever it says
    @param flat_required: the window is required, whatever chose it
    @raises ValueError: if both flat_memory=True and flat_max_words are given (each one chooses a window)
    """
    window = _chosen_flat_window(header, flat_memory, flat_max_words)
    return window._replace(required=True) if flat_required else window


def _chosen_flat_window(header: FjmHeader, flat_memory: Optional[bool], flat_max_words: Optional[int]) -> FlatWindow:
    """the window the first rule of flat_window chooses"""
    if flat_max_words is not None:
        if flat_memory:
            raise ValueError('flat_memory=True and flat_max_words each choose the flat window: give one of them')
        return FlatWindow(int(flat_max_words), False, 'flat_max_words')
    span = max(1, header.span_words)
    if flat_memory:
        return FlatWindow(span, True, 'flat_memory')
    env_words = env_flat_max_words()
    if env_words:
        return FlatWindow(env_words, False, 'env')
    if flat_memory is None and header.run_flags & RUN_FLAG_FLAT_MEMORY:
        return FlatWindow(span, True, 'fjm')
    if span <= FLAT_MEMORY_AUTO_MAX_WORDS:
        return FlatWindow(span, False, 'auto')
    return FlatWindow(DEFAULT_FLAT_MAX_WORDS, False, 'default')


def run(
    fjm_path: Path,
    *,
    breakpoint_handler: Optional[BreakpointHandler] = None,
    io_device: Optional[IODevice] = None,
    show_trace: bool = False,
    show_progress: bool = False,
    last_ops_debugging_list_length: Optional[int] = None,
    profile: bool = False,
    flat_max_words: Optional[int] = None,
    flat_required: bool = False,
    flat_memory: Optional[bool] = None,
    header: Optional[FjmHeader] = None,
) -> TerminationStatistics:
    """
    run / debug a .fjm file (a FlipJump interpreter)
    @param fjm_path: the path to the .fjm file
    @param breakpoint_handler:[in]: the breakpoint handler (if not None - debug, and break on its breakpoints)
    @param io_device:[in,out]: the device handling input/output
    @param show_trace: if true print every opcode executed
    @param show_progress: if true, show the run's times (and on a terminal, the loading's progress bar)
    @param last_ops_debugging_list_length: The length of the last-ops list
    @param profile: if true use the featured loop and collect the full per-op statistics
    (flip/jump counters). by default the fast loop is used (which skips them).
    @param flat_max_words: the native engine's flat-storage window, in words (`fj --flat-max-words`): memory below it
    runs in the fast flat array, memory above it paged (hybrid). raising it costs startup time + footprint (4 or 8
    bytes a word, w<=32 / w=64), never per-op speed. Give it or flat_memory=True, not both.
    @param flat_required: the flat window must be allocated, whatever chose it: if it cannot be, raise
    FlipJumpFlatMemoryException instead of falling back to the slower paged memory
    @param flat_memory: if True, the whole program must run in the fast flat array (`fj --flat-memory`). If False,
    ignore the .fjm's request for that (`fj --no-flat-memory`). If None, do what the .fjm says.
    When nothing chooses the window, a program spanning at most 2^24 words runs flat if it can (see flat_window).
    The flat options only affect native-engine runs.
    @param header: the .fjm's header, if the caller has read it (read_fjm_header): then it is not read again
    @return: the run's termination-statistics
    """
    io_device = BrokenIO() if io_device is None else io_device
    featured = profile or show_trace or breakpoint_handler is not None  # the featured loop (see the module docstring)
    header = fjm_reader.read_fjm_header(fjm_path) if header is None else header
    header.assert_runnable()  # a program must hold its first op at address 0 (both engines)
    statistics = RunStatistics(header.memory_width, _last_ops_length(last_ops_debugging_list_length, featured))
    # the native engine loads the .fjm's words straight from its (decompressed) bytes: no python object per word
    native = not featured and is_native_engine_active() and header.memory_width <= NATIVE_MAX_MEMORY_WIDTH
    window = flat_window(header, flat_memory=flat_memory, flat_max_words=flat_max_words, flat_required=flat_required)
    try:
        mem = _load_memory(fjm_path, header, native, window, show_progress)
    except KeyboardInterrupt:
        return TerminationStatistics(statistics, TerminationCause.KeyboardInterrupt)
    loop: RunLoop = 'native' if native else 'featured' if featured else 'fast'
    return _run_loop(loop, mem, header.memory_width, io_device, statistics, breakpoint_handler, show_trace)


def _last_ops_length(requested: Optional[int], featured: bool) -> Optional[int]:
    """the length of the last-ops list: the featured loop (tracing, breakpoints, profiling) keeps one by default"""
    if requested is None and featured:
        return LAST_OPS_DEBUGGING_LIST_DEFAULT_LENGTH
    return requested


def _load_memory(fjm_path: Path, header: FjmHeader, native: bool, window: FlatWindow, show_progress: bool) -> Any:
    """load the program: into the native engine's memory if `native`, else into a Reader (see run's parameters)"""
    with ProgressBar('  loading memory:  ', show_progress=show_progress) as progress:
        if native:
            return _load_native(fjm_path, header, window, progress)
        return fjm_reader.Reader(fjm_path, header=header)


RunLoop = Literal['native', 'featured', 'fast']  # the run-loops (see the module docstring)


def _run_loop(
    loop: RunLoop,
    mem: Any,
    memory_width: int,
    io_device: IODevice,
    statistics: RunStatistics,
    breakpoint_handler: Optional[BreakpointHandler],
    show_trace: bool,
) -> TerminationStatistics:
    """Run the loaded program on the `loop` ('native', 'featured' or 'fast'). A memory error and Ctrl+C end the run
    with their termination cause."""
    try:
        if loop == 'native':
            return _end_of_run(io_device, _run_native(mem, memory_width, io_device, statistics))
        io_device.attach_memory(ReaderDeviceMemory(mem))
        if loop == 'featured':
            return _end_of_run(io_device, _run_featured(mem, io_device, statistics, breakpoint_handler, show_trace))
        return _end_of_run(io_device, _run_fast(mem, io_device, statistics))

    except FlipJumpRuntimeMemoryException as mem_e:
        return TerminationStatistics(
            statistics, TerminationCause.RuntimeMemoryError, memory_error_address=mem_e.memory_address
        )
    except FlipJumpException as fj_exception:
        raise fj_exception
    except KeyboardInterrupt:
        return TerminationStatistics(statistics, TerminationCause.KeyboardInterrupt)
    except Exception as unknown_exception:
        raise FlipJumpRuntimeException(
            "Unknown exception during running an .fjm file, please report this bug"
        ) from unknown_exception


# the ways a run ends by itself; after these, the device is told its output is complete (IODevice.end_of_run)
_ENDED_BY_ITSELF = (TerminationCause.Looping, TerminationCause.NullIP, TerminationCause.EOF)


def _end_of_run(io_device: IODevice, termination: TerminationStatistics) -> TerminationStatistics:
    """tell the device the run is over (exactly once, on every engine), when the program ended by itself"""
    if termination.termination_cause in _ENDED_BY_ITSELF:
        io_device.end_of_run()
    return termination


# the native engine holds a word in a C uint64; a wider program runs on the python loops
NATIVE_MAX_MEMORY_WIDTH = 64


def is_native_engine_active() -> bool:
    """
    is the native (C) engine present and enabled - i.e. will runs use it (for the programs it
    supports) rather than silently falling back to the ~200x-slower pure-python loop?

    a wheel can import cleanly yet have a broken/absent _fjcore (an ABI/libc/arch mismatch made
    the extension unimportable), in which case runs degrade to the python loop with no error at
    all. this predicate is the hard, cpu-independent signal for that: True iff _fjcore imported
    and FLIPJUMP_NO_NATIVE is not set. (whether a *specific* program also takes the native path
    additionally needs the default Stop garbage-handling - which every fjm_run.run uses.)
    """
    return _fjcore is not None and environ.get('FLIPJUMP_NO_NATIVE') != '1'


# the share of the loading bar that decompression takes; loading the words into the engine is the rest
# (decompressing takes about as long as loading the words).
_DECOMPRESS_SHARE = 0.5
# report the loading progress every this many segments
_LOAD_PROGRESS_SEGMENTS = 4096


# the largest window the engine takes: it holds the window in a C uint64
_ENGINE_MAX_FLAT_WORDS = (1 << 64) - 1


def _flat_array_words(header: FjmHeader, flat_max_words: int) -> int:
    """the size of the flat array the engine allocates for the window: it ends where the highest segment part below
    the window ends (mem_decide_storage in _fjcore.c)"""
    ends = (min(start + length, flat_max_words) for start, length, _, _ in header.segments if start < flat_max_words)
    return max(ends, default=0)


def _load_native(fjm_path: Path, header: FjmHeader, window: FlatWindow, progress: ProgressBar) -> Any:
    """
    Load the .fjm straight into a native _fjcore.Memory: read its raw data bytes (which checks the segments), add its
    segments, choose its storage (so the words go straight into the flat array), then copy in the words.
    @param header: the .fjm's header (read_fjm_header)
    @param window: the flat window (flat_window)
    @return: the loaded core
    """
    _, data = fjm_reader.read_fjm_raw(fjm_path, _decompress_progress(progress), header=header)
    progress.update(_DECOMPRESS_SHARE)
    core = _native_memory(fjm_path, header, window, progress)
    _copy_words(core, header, data, progress)
    return core


def _decompress_progress(progress: ProgressBar) -> Optional[Callable[[float], None]]:
    """what reports the decompression's progress on the loading bar (None if it is not shown)"""
    if not progress.active:
        return None
    return lambda fraction: progress.update(fraction * _DECOMPRESS_SHARE)


def _native_memory(fjm_path: Path, header: FjmHeader, window: FlatWindow, progress: ProgressBar) -> Any:
    """Return a native _fjcore.Memory of the .fjm's segments, its storage chosen for the flat window."""
    assert _fjcore is not None
    flat_max_words = min(window.words, _ENGINE_MAX_FLAT_WORDS)
    core = _fjcore.Memory(header.memory_width, flat_max_words=flat_max_words, flat_required=window.required)
    try:
        for segment_start, segment_length, _data_start, _data_length in header.segments:
            core.add_segment(segment_start, segment_length)
    except ValueError as bad_segment:
        raise FlipJumpReadFjmException(f"Bad .fjm file {fjm_path}: {bad_segment}") from bad_segment
    try:
        progress.clear()  # the engine may warn on stderr (a flat allocation that fell back to paged)
        core.decide_storage()
    except MemoryError as memory_error:
        array_words = _flat_array_words(header, flat_max_words)
        raise FlipJumpFlatMemoryException(str(memory_error), array_words, window.source) from memory_error
    return core


def _copy_words(core: Any, header: FjmHeader, data: Union[bytes, bytearray], progress: ProgressBar) -> None:
    """copy the .fjm's words from its raw data bytes into the native memory, segment by segment"""
    relative_jumps = header.version.relative_jumps
    segments_count = max(1, len(header.segments))
    for index, (segment_start, _segment_length, data_start, data_length) in enumerate(header.segments):
        if data_length:
            core.set_words_bytes(segment_start, data, data_start, data_length, relative_jumps)
        if progress.active and index % _LOAD_PROGRESS_SEGMENTS == 0:
            progress.update(_DECOMPRESS_SHARE + (1 - _DECOMPRESS_SHARE) * index / segments_count)
    progress.update(1.0)


def _run_native(
    core: Any,
    memory_width: int,
    io_device: IODevice,
    statistics: RunStatistics,
) -> TerminationStatistics:
    """
    Run the program in the native (C) engine, over a _fjcore.Memory that _load_native loaded.
    It behaves exactly like the python fast loop.
    """
    assert _fjcore is not None
    io_device.attach_memory(NativeDeviceMemory(core, memory_width))

    last_ops = statistics.last_ops_addresses
    statistics.detailed_statistics = False
    try:
        cause, op_count, error_bit_address, native_last_ops, _ = core.run(
            io_device.read_bit,
            io_device.write_bit,
            IOReadOnEOF,
            last_ops_length=last_ops.maxlen if last_ops is not None and last_ops.maxlen else 0,
            # pass the byte callbacks only for a device that overrides them: the default write_byte just makes
            # 8 write_bit calls, and gathering bits into bytes would only delay each bit (and any device error)
            # to the end of its byte
            write_byte=io_device.write_byte if type(io_device).write_byte is not IODevice.write_byte else None,
            read_byte=io_device.read_byte if type(io_device).read_byte is not IODevice.read_byte else None,
        )
    finally:
        # keep op_counter, the IO-paused time and the storage mode valid on the exception
        # paths too (Ctrl+C, IO-device errors)
        statistics.op_counter = core.last_run_op_count
        statistics.pause_timer.paused_time += core.last_run_paused_seconds
        statistics.storage_mode = core.storage_mode

    statistics.op_counter = op_count
    if last_ops is not None:
        last_ops.extend(native_last_ops)

    if cause == _fjcore.TERM_LOOPING:
        return TerminationStatistics(statistics, TerminationCause.Looping)
    if cause == _fjcore.TERM_EOF:
        return TerminationStatistics(statistics, TerminationCause.EOF)
    if cause == _fjcore.TERM_NULL_IP:
        return TerminationStatistics(statistics, TerminationCause.NullIP)
    return TerminationStatistics(
        statistics, TerminationCause.RuntimeMemoryError, memory_error_address=error_bit_address
    )


def _run_featured(
    mem: fjm_reader.Reader,
    io_device: IODevice,
    statistics: RunStatistics,
    breakpoint_handler: Optional[BreakpointHandler],
    show_trace: bool,
) -> TerminationStatistics:
    """
    the featured run-loop: supports breakpoints and tracing, and collects the full
    per-op statistics (the flip/jump counters and the last-ops debugging list).
    """
    ip = 0
    w = mem.memory_width

    while True:
        statistics.register_op_address(ip)

        # handle breakpoints
        if breakpoint_handler and breakpoint_handler.should_break(ip, statistics.op_counter):
            breakpoint_handler = handle_breakpoint(breakpoint_handler, ip, mem, statistics)

        # read flip word
        flip_address = mem.get_word(ip)
        _trace_flip(ip, flip_address, show_trace)

        # handle IO
        _handle_output(flip_address, io_device, w, statistics)
        try:
            _handle_input(io_device, ip, mem, statistics)
        except IOReadOnEOF:
            return TerminationStatistics(statistics, TerminationCause.EOF)

        # FLIP!
        mem.write_bit(flip_address, not mem.read_bit(flip_address))

        # read jump word
        jump_address = mem.get_word(ip + w)
        _trace_jump(jump_address, show_trace)
        statistics.register_op(ip, flip_address, jump_address)

        # check finish?
        if jump_address == ip and not ip <= flip_address < ip + 2 * w:
            return TerminationStatistics(statistics, TerminationCause.Looping)
        if jump_address < 2 * w:
            return TerminationStatistics(statistics, TerminationCause.NullIP)

        # JUMP!
        ip = jump_address


def _run_fast(  # noqa: C901
    mem: fjm_reader.Reader, io_device: IODevice, statistics: RunStatistics
) -> TerminationStatistics:
    """
    the fast run-loop. behaves exactly like the featured loop, but the memory accesses and
    the IO/termination checks are inlined into the loop, and the per-op flip/jump counters
    are skipped (op_counter is still maintained). last-ops tracking, when requested, costs
    one predictable branch + one deque-append per op (~10%).
    """
    memory = mem.memory
    w = mem.memory_width
    ww = w.bit_length() - 1  # log2(w)
    dw = 2 * w
    bit_mask = w - 1
    in_addr = 3 * w + w.bit_length()  # 3w + #w
    in_lo = in_addr - dw  # the input bit is in the current op iff in_lo < ip <= in_addr
    out1 = dw + 1  # the output bits are dw, dw+1

    get_word = mem.get_word
    read_missing_word = mem._get_memory_word
    write_bit = mem.write_bit
    io_write_bit = io_device.write_bit
    io_read_bit = io_device.read_bit
    pause_timer = statistics.pause_timer

    last_ops = statistics.last_ops_addresses
    append_last_op = last_ops.append if last_ops is not None else None

    statistics.detailed_statistics = False
    ip = 0
    ops = 0
    try:
        while True:
            if append_last_op is not None:
                append_last_op(ip)

            # read flip word
            bit_offset = ip & bit_mask
            if bit_offset:
                flip_address = get_word(ip)
            else:
                word_address = ip >> ww
                try:
                    flip_address = memory[word_address]
                except KeyError:
                    flip_address = read_missing_word(word_address)

            # handle IO (both checks fail after a single comparison for almost all ops)
            if flip_address <= out1:
                if flip_address >= dw:
                    with pause_timer:
                        io_write_bit(out1 == flip_address)
            if in_addr >= ip > in_lo:
                try:
                    with pause_timer:
                        input_bit = io_read_bit()
                except IOReadOnEOF:
                    statistics.op_counter = ops
                    return TerminationStatistics(statistics, TerminationCause.EOF)
                write_bit(in_addr, input_bit)

            # FLIP!
            flip_word_address = flip_address >> ww
            try:
                flip_word_value = memory[flip_word_address]
            except KeyError:
                flip_word_value = read_missing_word(flip_word_address)
            memory[flip_word_address] = flip_word_value ^ (1 << (flip_address & bit_mask))

            # read jump word (after the flip - the flip may modify it)
            if bit_offset:
                jump_address = get_word(ip + w)
            else:
                jump_word_address = (ip >> ww) + 1
                try:
                    jump_address = memory[jump_word_address]
                except KeyError:
                    jump_address = read_missing_word(jump_word_address)
            ops += 1

            # check finish?
            if jump_address == ip and not ip <= flip_address < ip + dw:
                statistics.op_counter = ops
                return TerminationStatistics(statistics, TerminationCause.Looping)
            if jump_address < dw:
                statistics.op_counter = ops
                return TerminationStatistics(statistics, TerminationCause.NullIP)

            # JUMP!
            ip = jump_address
    finally:
        # keep op_counter valid on the exception paths too (memory errors, Ctrl+C)
        statistics.op_counter = ops
