"""
the high-level programmatic API.
the convenience wrappers for using flipjump from python - assemble, run, debug,
run_test_output, and the combined assemble_and_run / assemble_and_debug /
assemble_and_run_test_output helpers.
"""

import lzma
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Dict, List, Mapping, Optional, Set, Union

from flipjump.assembler import assembler
from flipjump.assembler.inner_classes.table_pool import BlockPool
from flipjump.interpreter.debugging.breakpoints import get_breakpoint_handler
from flipjump.fjm.fjm_consts import DEFAULT_MEMORY_WIDTH, IO_MODE_NAMES, RUN_FLAG_FLAT_MEMORY, FJMVersion
from flipjump.fjm.fjm_writer import Writer
from flipjump.interpreter import fjm_run
from flipjump.interpreter.io_devices.FixedIO import FixedIO
from flipjump.interpreter.io_devices.IODevice import IODevice
from flipjump.fjm.fjm_reader import read_fjm_header
from flipjump.interpreter.io_devices.cli_devices import make_io_device
from flipjump.utils.classes import TerminationCause
from flipjump.utils.constants import (
    IO_BYTES_ENCODING,
    DEFAULT_MAX_MACRO_RECURSION_DEPTH,
)
from flipjump.utils.exceptions import FlipJumpFlatMemoryException
from flipjump.utils.functions import get_file_tuples, get_temp_directory_suffix
from flipjump.interpreter.fjm_run import TerminationStatistics, flat_memory_failure_message, flat_window


def assemble(
    fj_file_paths: List[Path],
    output_fjm_path: Path,
    *,
    memory_width: int = DEFAULT_MEMORY_WIDTH,
    use_stl: bool = True,
    fjm_version: FJMVersion = FJMVersion.CompressedSegmentsVersion,
    warning_as_errors: bool = True,
    debugging_file_path: Optional[Path] = None,
    show_statistics: bool = False,
    show_progress: bool = True,
    max_recursion_depth: int = DEFAULT_MAX_MACRO_RECURSION_DEPTH,
    lzma_preset: int = lzma.PRESET_DEFAULT,
    defines: Optional[Mapping[str, Union[int, str]]] = None,
    table_pool: Optional[BlockPool] = None,
    flat_memory: bool = False,
    io_mode: Union[int, str] = 0,
) -> Dict[str, int]:
    """
    runs the assembly pipeline. assembles the input files to a .fjm.
    :param fj_file_paths:[in]: the list of flipjump code files to compile.
    :param output_fjm_path:[out]: the compiled flipjump will be written into this file.
    :param memory_width: the memory-width
    :param use_stl: if True includes the stl fj files into the assembly process.
    :param fjm_version: The fjm version to be used.
    :param warning_as_errors: treat warnings as errors (stop execution on warnings)
    :param debugging_file_path:[out]: is specified, save debug information in this file
    :param show_statistics: if true shows macro-usage statistics
    :param show_progress: if true, show each assemble stage's time (and on a terminal, its progress bar)
    :param max_recursion_depth: The compiler supports macros that recursively uses other macros,
    up to the specified recursion depth.
    :param lzma_preset: the preset used to compress a version-3 or version-4 .fjm (0-9, faster->smaller).
    :param defines: constants that override the program's own declarations of them (`fj -D NAME=VALUE`), as
    {full name: value}. A namespaced name is `a.b.c`. A value is a number or an fj expression, which may use `w`
    and earlier defines. Overriding a constant that nothing declares is an error.

    :param table_pool: if given, move the tables (the expansions of `__relocatable__` macros) to addresses that are
    cheap to arm, so table dispatches run fewer ops. The program's behavior doesn't change.
    See flipjump/assembler/inner_classes/table_pool.py; `fj --pool-tables` passes BlockPool(memory_width).
    :param flat_memory: written into the .fjm: by default, a run of it must have the whole program in the native
    engine's fast flat array (`fj --flat-memory`), and fails if that array cannot be allocated
    :param io_mode: written into the .fjm: the io device it runs with by default (`fj --io-mode`): 'standard' or
    'pc', or its number (fjm_consts.IO_MODE_*)
    :return: the labels, {full name: address in bits}. With debugging_file_path, also the labels only the debugging
    file needs (`...---:start:` at each macro use, `:wflips:N` at each wflip-chain op).

    :note: This is a wrapper function to the assembler.assemble() function.
    """
    file_tuples = get_file_tuples([str(fj_file.absolute()) for fj_file in fj_file_paths], no_stl=not use_stl)
    fjm_writer = Writer(
        output_fjm_path,
        memory_width,
        fjm_version,
        lzma_preset=lzma_preset,
        run_flags=RUN_FLAG_FLAT_MEMORY if flat_memory else 0,
        io_mode=io_mode,
    )
    return assembler.assemble(
        file_tuples,
        fjm_writer=fjm_writer,
        debugging_file_path=debugging_file_path,
        warning_as_errors=warning_as_errors,
        show_statistics=show_statistics,
        show_progress=show_progress,
        max_recursion_depth=max_recursion_depth,
        defines=defines,
        table_pool=table_pool,
    )


def run(
    fjm_path: Path,
    *,
    debugging_file: Optional[Path] = None,
    io_device: Optional[IODevice] = None,
    show_trace: bool = False,
    show_progress: bool = True,
    print_termination: bool = True,
    last_ops_debugging_list_length: Optional[int] = None,
    profile: bool = False,
    flat_memory: Optional[bool] = None,
    flat_max_words: Optional[int] = None,
) -> TerminationStatistics:
    """
    runs a .fjm file (with the FlipJump interpreter)
    @param fjm_path:[in]: the path to the .fjm file
    @param debugging_file:[in]: the path to the debugging file
    @param io_device:[in,out]: the device handling input/output. if not specified: the io mode compiled into the
    .fjm (`fj --io-mode`; Standard IO unless it was set).
    @param show_trace: if true print every opcode executed
    @param show_progress: if true, show the run's times (and on a terminal, the loading's progress bar)
    @param print_termination: if true print the termination statistics
    @param last_ops_debugging_list_length: The length of the last-ops list
    @param profile: if true collect the full per-op statistics (uses the slower featured run-loop)
    @param flat_memory: if True, the whole program must run in the native engine's fast flat array
    (`fj --flat-memory`): raise FlipJumpFlatMemoryException if it cannot be allocated. If False, ignore the .fjm's
    request for that (`fj --no-flat-memory`). If None, do what the .fjm says (`assemble(flat_memory=)`).
    The FLIPJUMP_FLAT_MAX_WORDS environment variable wins over the .fjm, but not over True. When nothing asks for
    flat memory, a program spanning at most 2^24 words still runs flat if it can (see fjm_run.flat_window).
    @param flat_max_words: the native engine's flat-storage window, in words (`fj --flat-max-words`): memory below it
    runs in the fast flat array, memory above it paged. Give it or flat_memory=True, not both.
    flat_memory and flat_max_words only affect native-engine runs - not a pure-python loop (e.g. when
    breakpoints/tracing/profiling force the featured loop)
    @return: the run's termination-statistics

    :note: This is a wrapper function to the fjm_run.run() function.
    """
    return debug(
        fjm_path,
        debugging_file,
        breakpoints_addresses=None,
        breakpoints=None,
        breakpoints_contains=None,
        io_device=io_device,
        show_trace=show_trace,
        show_progress=show_progress,
        print_termination=print_termination,
        last_ops_debugging_list_length=last_ops_debugging_list_length,
        profile=profile,
        flat_memory=flat_memory,
        flat_max_words=flat_max_words,
    )


def debug(
    fjm_path: Path,
    debugging_file: Optional[Path],
    *,
    breakpoints_addresses: Optional[Set[int]] = None,
    breakpoints: Optional[Set[str]] = None,
    breakpoints_contains: Optional[Set[str]] = None,
    io_device: Optional[IODevice] = None,
    show_trace: bool = False,
    show_progress: bool = True,
    print_termination: bool = True,
    last_ops_debugging_list_length: Optional[int] = None,
    profile: bool = False,
    flat_memory: Optional[bool] = None,
    flat_max_words: Optional[int] = None,
) -> TerminationStatistics:
    """
    debugs a .fjm file (with the FlipJump interpreter+debugger)
    @param fjm_path:[in]: the path to the .fjm file
    @param debugging_file:[in]: the path to the debugging file
    @param breakpoints_addresses: a set of breakpoints addresses (will break if the current address is in this set)
    @param breakpoints: a set of breakpoints names (will break if the current label has the exact name of a label
    in this set)
    @param breakpoints_contains: a set of breakpoints mid-names (will break if the current label contains one of
    the labels in this set in its name)
    @param io_device:[in,out]: the device handling input/output. if not specified: the io mode compiled into the
    .fjm (`fj --io-mode`; Standard IO unless it was set).
    @param show_trace: if true print every opcode executed
    @param show_progress: if true, show the run's times (and on a terminal, the loading's progress bar)
    @param print_termination: if true print the termination statistics
    @param last_ops_debugging_list_length: The length of the last-ops list
    @param profile: if true collect the full per-op statistics (uses the slower featured run-loop)
    @param flat_memory: if True, the whole program must run in the native engine's fast flat array
    (`fj --flat-memory`): raise FlipJumpFlatMemoryException if it cannot be allocated. If False, ignore the .fjm's
    request for that (`fj --no-flat-memory`). If None, do what the .fjm says (`assemble(flat_memory=)`).
    @param flat_max_words: the native engine's flat-storage window, in words (`fj --flat-max-words`): memory below it
    runs in the fast flat array, memory above it paged. Give it or flat_memory=True, not both.
    flat_memory and flat_max_words only affect native-engine runs - not a pure-python loop (e.g. when
    breakpoints/tracing/profiling force the featured loop)
    @return: the run's termination-statistics

    :note: This is a wrapper function to the fjm_run.run() function.
    """
    header = read_fjm_header(fjm_path)
    created_device = io_device is None
    if io_device is None:
        io_device = make_io_device(IO_MODE_NAMES[header.io_mode])
    try:
        window = flat_window(header, flat_memory=flat_memory, flat_max_words=flat_max_words)

        breakpoint_handler = get_breakpoint_handler(
            debugging_file, breakpoints_addresses, breakpoints, breakpoints_contains
        )
        try:
            termination_statistics = fjm_run.run(
                fjm_path,
                io_device=io_device,
                show_trace=show_trace,
                show_progress=show_progress,
                breakpoint_handler=breakpoint_handler if breakpoint_handler.breakpoints else None,
                last_ops_debugging_list_length=last_ops_debugging_list_length,
                profile=profile,
                flat_max_words=window.words,
                flat_required=window.required,
            )
        except FlipJumpFlatMemoryException as flat_error:
            # the engine says what it could not allocate; this says why it was asked for and how to run anyway
            message = flat_memory_failure_message(flat_error, window)
            raise FlipJumpFlatMemoryException(message, flat_error.window_words) from flat_error
        if print_termination:
            # devices that echo output live (e.g. verbose StandardIO) already showed it during the
            # run - don't re-dump the buffered output in the termination summary.
            output_to_print = None if io_device.outputs_live else io_device.get_output(allow_incomplete_output=True)
            termination_statistics.print(labels_handler=breakpoint_handler, output_to_print=output_to_print)

        return termination_statistics
    finally:
        if created_device:
            io_device.close()  # a device the caller never saw (e.g. the pc window) is released here


def run_test_output(
    fjm_path: Path,
    fixed_input: bytes,
    expected_output: bytes,
    *,
    expected_termination_cause: TerminationCause = TerminationCause.Looping,
    should_raise_assertion_error: bool = False,
    debugging_file: Optional[Path] = None,
    show_trace: bool = False,
    show_progress: bool = True,
    print_termination: bool = True,
    last_ops_debugging_list_length: Optional[int] = None,
    profile: bool = False,
    flat_memory: Optional[bool] = None,
    flat_max_words: Optional[int] = None,
) -> bool:
    """
    runs a .fjm file (with the FlipJump interpreter) with the given input, and checks that it finished successfuly and
     generates the expected output.
    @param fjm_path:[in]: the path to the .fjm file
    @param fixed_input: runs the flipjump program with these bytes as input
    @param expected_output: the function checks that the flipjump program output equals to these bytes
    @param expected_termination_cause: the function checks that the flipjump program finished with this
    termination cause
    @param should_raise_assertion_error: in the case that the run finished unexpectedly or with an unexpected output
    - if True it raises the assertion error it failed on, if False it doesn't raise anything and just returns false.
    @param debugging_file:[in]: the path to the debugging file
    @param show_trace: if true print every opcode executed
    @param show_progress: if true, show the run's times (and on a terminal, the loading's progress bar)
    @param print_termination: if true print the termination statistics
    @param last_ops_debugging_list_length: The length of the last-ops list
    @param profile: if true collect the full per-op statistics (uses the slower featured run-loop)
    @param flat_memory: if True, the whole program must run in the native engine's fast flat array
    (`fj --flat-memory`): raise FlipJumpFlatMemoryException if it cannot be allocated. If False, ignore the .fjm's
    request for that (`fj --no-flat-memory`). If None, do what the .fjm says (`assemble(flat_memory=)`).
    @param flat_max_words: the native engine's flat-storage window, in words (`fj --flat-max-words`): memory below it
    runs in the fast flat array, memory above it paged. Give it or flat_memory=True, not both.
    flat_memory and flat_max_words only affect native-engine runs - not a pure-python loop (e.g. when
    breakpoints/tracing/profiling force the featured loop)
    @return: True if the run finished successfully, and with the expected output.
    @raises AssertionError: if should_raise_assertion_error, and the run finished unexpectedly or with an
    unexpected output.

    :note: This is a wrapper function to the fjm_run.run() function.

    :note: If you run this function in an external pytest (not the flipjump one),
           In order to see the assertions errors values and mismatches,
           add the next 2 lines to the __init__.py in your test folder:
               import pytest
               pytest.register_assert_rewrite("flipjump.flipjump_quickstart")
    """
    io_device = FixedIO(fixed_input)
    termination_statistics = run(
        fjm_path,
        debugging_file=debugging_file,
        io_device=io_device,
        show_trace=show_trace,
        show_progress=show_progress,
        print_termination=print_termination,
        last_ops_debugging_list_length=last_ops_debugging_list_length,
        profile=profile,
        flat_memory=flat_memory,
        flat_max_words=flat_max_words,
    )

    try:
        assert termination_statistics.termination_cause == expected_termination_cause
        assert io_device.get_output(allow_incomplete_output=True).decode(IO_BYTES_ENCODING) == expected_output.decode(
            IO_BYTES_ENCODING
        )
        return True
    except AssertionError as assertion_error:
        if should_raise_assertion_error:
            raise assertion_error
        return False


def assemble_and_run(
    fj_file_paths: List[Path],
    *,
    memory_width: int = DEFAULT_MEMORY_WIDTH,
    use_stl: bool = True,
    fjm_version: FJMVersion = FJMVersion.CompressedSegmentsVersion,
    warning_as_errors: bool = True,
    show_statistics: bool = False,
    show_progress: bool = True,
    max_recursion_depth: int = DEFAULT_MAX_MACRO_RECURSION_DEPTH,
    io_device: Optional[IODevice] = None,
    show_trace: bool = False,
    print_termination: bool = True,
    last_ops_debugging_list_length: Optional[int] = None,
    flat_memory: bool = False,
    io_mode: Union[int, str] = 0,
    lzma_preset: int = lzma.PRESET_DEFAULT,
    defines: Optional[Mapping[str, Union[int, str]]] = None,
    table_pool: Optional[BlockPool] = None,
    profile: bool = False,
    flat_max_words: Optional[int] = None,
) -> TerminationStatistics:
    """
    assembles the .fj files into a temporary .fjm file, then runs it.
    @param fj_file_paths:[in]: the list of flipjump code files to compile.
    @param memory_width: the memory-width
    @param use_stl: if True includes the stl fj files into the assembly process.
    @param fjm_version: The fjm version to be used.
    @param warning_as_errors: treat warnings as errors (stop execution on warnings)
    @param show_statistics: if true shows macro-usage statistics
    @param show_progress: if true, show each assemble stage's time and the run's times (and on a terminal, the
    progress bars)
    @param max_recursion_depth: The compiler supports macros that recursively uses other macros,
    up to the specified recursion depth.
    @param io_device:[in,out]: the device handling input/output. if not specified: the device io_mode names.
    @param show_trace: if true print every opcode executed
    @param print_termination: if true print the termination statistics
    @param last_ops_debugging_list_length: The length of the last-ops list
    @param flat_memory: if True, the whole program must run in the native engine's fast flat array
    (`fj --flat-memory`): raise FlipJumpFlatMemoryException if it cannot be allocated.
    @param io_mode: the io device to run with when io_device is not given (`fj --io-mode`): 'standard' or 'pc', or
    its number (fjm_consts.IO_MODE_*)
    @param lzma_preset: the preset used to compress a version-3 or version-4 .fjm (0-9, faster->smaller).
    @param defines: constants that override the program's own declarations of them (`fj -D NAME=VALUE`), as
    {full name: value}. A namespaced name is `a.b.c`. A value is a number or an fj expression, which may use `w`
    and earlier defines. Overriding a constant that nothing declares is an error.
    @param table_pool: if given, move the tables (the expansions of `__relocatable__` macros) to addresses that are
    cheap to arm, so table dispatches run fewer ops. The program's behavior doesn't change.
    See flipjump/assembler/inner_classes/table_pool.py; `fj --pool-tables` passes BlockPool(memory_width).
    @param profile: if true collect the full per-op statistics (uses the slower featured run-loop)
    @param flat_max_words: the native engine's flat-storage window, in words (`fj --flat-max-words`): memory below it
    runs in the fast flat array, memory above it paged. Give it or flat_memory=True, not both.
    flat_memory and flat_max_words only affect native-engine runs - not a pure-python loop (e.g. when
    tracing/profiling force the featured loop)
    @return: the run's termination-statistics.
    """
    return assemble_and_debug(
        fj_file_paths,
        memory_width=memory_width,
        use_stl=use_stl,
        fjm_version=fjm_version,
        warning_as_errors=warning_as_errors,
        show_statistics=show_statistics,
        show_progress=show_progress,
        max_recursion_depth=max_recursion_depth,
        io_device=io_device,
        show_trace=show_trace,
        print_termination=print_termination,
        last_ops_debugging_list_length=last_ops_debugging_list_length,
        flat_memory=flat_memory,
        io_mode=io_mode,
        lzma_preset=lzma_preset,
        defines=defines,
        table_pool=table_pool,
        profile=profile,
        flat_max_words=flat_max_words,
    )


def assemble_and_debug(
    fj_file_paths: List[Path],
    *,
    memory_width: int = DEFAULT_MEMORY_WIDTH,
    use_stl: bool = True,
    fjm_version: FJMVersion = FJMVersion.CompressedSegmentsVersion,
    warning_as_errors: bool = True,
    show_statistics: bool = False,
    show_progress: bool = True,
    max_recursion_depth: int = DEFAULT_MAX_MACRO_RECURSION_DEPTH,
    breakpoints_addresses: Optional[Set[int]] = None,
    breakpoints: Optional[Set[str]] = None,
    breakpoints_contains: Optional[Set[str]] = None,
    io_device: Optional[IODevice] = None,
    show_trace: bool = False,
    print_termination: bool = True,
    last_ops_debugging_list_length: Optional[int] = None,
    flat_memory: bool = False,
    io_mode: Union[int, str] = 0,
    lzma_preset: int = lzma.PRESET_DEFAULT,
    defines: Optional[Mapping[str, Union[int, str]]] = None,
    table_pool: Optional[BlockPool] = None,
    profile: bool = False,
    flat_max_words: Optional[int] = None,
) -> TerminationStatistics:
    """
    assembles the .fj files into a temporary .fjm file, then runs and debugs it.
    @param fj_file_paths:[in]: the list of flipjump code files to compile.
    @param memory_width: the memory-width
    @param use_stl: if True includes the stl fj files into the assembly process.
    @param fjm_version: The fjm version to be used.
    @param warning_as_errors: treat warnings as errors (stop execution on warnings)
    @param show_statistics: if true shows macro-usage statistics
    @param show_progress: if true, show each assemble stage's time and the run's times (and on a terminal, the
    progress bars)
    @param max_recursion_depth: The compiler supports macros that recursively uses other macros,
    up to the specified recursion depth.
    @param breakpoints_addresses: a set of breakpoints addresses (will break if the current address is in this set)
    @param breakpoints: a set of breakpoints names (will break if the current label has the exact name of a label
    in this set)
    @param breakpoints_contains: a set of breakpoints mid-names (will break if the current label contains one of
    the labels in this set in its name)
    @param io_device:[in,out]: the device handling input/output. if not specified: the device io_mode names.
    @param show_trace: if true print every opcode executed
    @param print_termination: if true print the termination statistics
    @param last_ops_debugging_list_length: The length of the last-ops list
    @param flat_memory: if True, the whole program must run in the native engine's fast flat array
    (`fj --flat-memory`): raise FlipJumpFlatMemoryException if it cannot be allocated.
    @param io_mode: the io device to run with when io_device is not given (`fj --io-mode`): 'standard' or 'pc', or
    its number (fjm_consts.IO_MODE_*)
    @param lzma_preset: the preset used to compress a version-3 or version-4 .fjm (0-9, faster->smaller).
    @param defines: constants that override the program's own declarations of them (`fj -D NAME=VALUE`), as
    {full name: value}. A namespaced name is `a.b.c`. A value is a number or an fj expression, which may use `w`
    and earlier defines. Overriding a constant that nothing declares is an error.
    @param table_pool: if given, move the tables (the expansions of `__relocatable__` macros) to addresses that are
    cheap to arm, so table dispatches run fewer ops. The program's behavior doesn't change.
    See flipjump/assembler/inner_classes/table_pool.py; `fj --pool-tables` passes BlockPool(memory_width).
    @param profile: if true collect the full per-op statistics (uses the slower featured run-loop)
    @param flat_max_words: the native engine's flat-storage window, in words (`fj --flat-max-words`): memory below it
    runs in the fast flat array, memory above it paged. Give it or flat_memory=True, not both.
    flat_memory and flat_max_words only affect native-engine runs - not a pure-python loop (e.g. when
    breakpoints/tracing/profiling force the featured loop)
    @return: the run's termination-statistics.
    """
    with TemporaryDirectory(suffix=get_temp_directory_suffix(fj_file_paths)) as temp_dir_name:
        fjm_file = Path(temp_dir_name) / 'out.fjm'
        debug_file = Path(temp_dir_name) / 'debug.fjd'

        assemble(
            fj_file_paths,
            fjm_file,
            memory_width=memory_width,
            use_stl=use_stl,
            fjm_version=fjm_version,
            warning_as_errors=warning_as_errors,
            debugging_file_path=debug_file,
            show_statistics=show_statistics,
            show_progress=show_progress,
            max_recursion_depth=max_recursion_depth,
            flat_memory=flat_memory,
            io_mode=io_mode,
            lzma_preset=lzma_preset,
            defines=defines,
            table_pool=table_pool,
        )

        termination_statistics = debug(
            fjm_file,
            debug_file,
            breakpoints_addresses=breakpoints_addresses,
            breakpoints=breakpoints,
            breakpoints_contains=breakpoints_contains,
            io_device=io_device,
            show_trace=show_trace,
            show_progress=show_progress,
            print_termination=print_termination,
            last_ops_debugging_list_length=last_ops_debugging_list_length,
            profile=profile,
            flat_memory=flat_memory,
            flat_max_words=flat_max_words,
        )

        return termination_statistics


def assemble_and_run_test_output(
    fj_file_paths: List[Path],
    fixed_input: bytes,
    expected_output: bytes,
    *,
    memory_width: int = DEFAULT_MEMORY_WIDTH,
    use_stl: bool = True,
    fjm_version: FJMVersion = FJMVersion.CompressedSegmentsVersion,
    warning_as_errors: bool = True,
    show_statistics: bool = False,
    show_progress: bool = True,
    max_recursion_depth: int = DEFAULT_MAX_MACRO_RECURSION_DEPTH,
    expected_termination_cause: TerminationCause = TerminationCause.Looping,
    should_raise_assertion_error: bool = False,
    show_trace: bool = False,
    print_termination: bool = True,
    last_ops_debugging_list_length: Optional[int] = None,
    flat_memory: bool = False,
    io_mode: Union[int, str] = 0,
    lzma_preset: int = lzma.PRESET_DEFAULT,
    defines: Optional[Mapping[str, Union[int, str]]] = None,
    table_pool: Optional[BlockPool] = None,
    profile: bool = False,
    flat_max_words: Optional[int] = None,
) -> bool:
    """
    assembles the .fj files into a temporary .fjm file, then runs it with the given input, and checks that
    it finishes successfully and generates the expected output.
    @param fj_file_paths:[in]: the list of flipjump code files to compile.
    @param fixed_input: runs the flipjump program with these bytes as input
    @param expected_output: the function checks that the flipjump program output equals to these bytes
    @param memory_width: the memory-width
    @param use_stl: if True includes the stl fj files into the assembly process.
    @param fjm_version: The fjm version to be used.
    @param warning_as_errors: treat warnings as errors (stop execution on warnings)
    @param show_statistics: if true shows macro-usage statistics
    @param show_progress: if true, show each assemble stage's time and the run's times (and on a terminal, the
    progress bars)
    @param max_recursion_depth: The compiler supports macros that recursively uses other macros,
    up to the specified recursion depth.
    @param expected_termination_cause: the function checks that the flipjump program finished with this
    termination cause
    @param should_raise_assertion_error: in the case that the run finished unexpectedly or with an unexpected output
    - if True it raises the assertion error it failed on, if False it doesn't raise anything and just returns false.
    @param show_trace: if true print every opcode executed
    @param print_termination: if true print the termination statistics
    @param last_ops_debugging_list_length: The length of the last-ops list
    @param flat_memory: if True, the whole program must run in the native engine's fast flat array
    (`fj --flat-memory`): raise FlipJumpFlatMemoryException if it cannot be allocated.
    @param io_mode: written into the .fjm (`fj --io-mode`): 'standard' or 'pc', or its number
    (fjm_consts.IO_MODE_*). The run itself uses the fixed input, not this device.
    @param lzma_preset: the preset used to compress a version-3 or version-4 .fjm (0-9, faster->smaller).
    @param defines: constants that override the program's own declarations of them (`fj -D NAME=VALUE`), as
    {full name: value}. A namespaced name is `a.b.c`. A value is a number or an fj expression, which may use `w`
    and earlier defines. Overriding a constant that nothing declares is an error.
    @param table_pool: if given, move the tables (the expansions of `__relocatable__` macros) to addresses that are
    cheap to arm, so table dispatches run fewer ops. The program's behavior doesn't change.
    See flipjump/assembler/inner_classes/table_pool.py; `fj --pool-tables` passes BlockPool(memory_width).
    @param profile: if true collect the full per-op statistics (uses the slower featured run-loop)
    @param flat_max_words: the native engine's flat-storage window, in words (`fj --flat-max-words`): memory below it
    runs in the fast flat array, memory above it paged. Give it or flat_memory=True, not both.
    flat_memory and flat_max_words only affect native-engine runs - not a pure-python loop (e.g. when
    tracing/profiling force the featured loop)
    @return: True if the run finished successfully, and with the expected output.
    @raises AssertionError: if should_raise_assertion_error, and the run finished unexpectedly or with an
    unexpected output.

    :note: If you run this function in an external pytest (not the flipjump one),
           In order to see the assertions errors values and mismatches,
           add the next 2 lines to the __init__.py in your test folder:
               import pytest
               pytest.register_assert_rewrite("flipjump.flipjump_quickstart")
    """
    with TemporaryDirectory(suffix=get_temp_directory_suffix(fj_file_paths)) as temp_dir_name:
        fjm_file = Path(temp_dir_name) / 'out.fjm'
        debug_file = Path(temp_dir_name) / 'debug.fjd'

        assemble(
            fj_file_paths,
            fjm_file,
            memory_width=memory_width,
            use_stl=use_stl,
            fjm_version=fjm_version,
            warning_as_errors=warning_as_errors,
            debugging_file_path=debug_file,
            show_statistics=show_statistics,
            show_progress=show_progress,
            max_recursion_depth=max_recursion_depth,
            flat_memory=flat_memory,
            io_mode=io_mode,
            lzma_preset=lzma_preset,
            defines=defines,
            table_pool=table_pool,
        )

        test_succeeded = run_test_output(
            fjm_file,
            fixed_input,
            expected_output,
            expected_termination_cause=expected_termination_cause,
            should_raise_assertion_error=should_raise_assertion_error,
            debugging_file=debug_file,
            show_trace=show_trace,
            show_progress=show_progress,
            print_termination=print_termination,
            last_ops_debugging_list_length=last_ops_debugging_list_length,
            profile=profile,
            flat_memory=flat_memory,
            flat_max_words=flat_max_words,
        )

        return test_succeeded
