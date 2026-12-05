"""
unit-tests for the native engine's memory (_fjcore.Memory).

the key property pinned here is the memory footprint at scale: declaring huge segments
(like prime_sieve's half-the-address-space reserve) must
not allocate memory upfront - pages are allocated lazily, so the footprint scales with the
words actually touched, not with the declared segment sizes.

also pins the flat-storage mode selection: the configurable span limit (constructor
parameter / FLIPJUMP_FLAT_MAX_WORDS env var / 2^23-word default), the paged fallback on a
failed flat-array allocation, and the storage_mode observability ('flat'/'paged').
"""

import importlib
import signal
import sys
from typing import Any, List, Sequence, Tuple

import pytest

try:
    _fjcore: Any = importlib.import_module('flipjump.interpreter._fjcore')  # the C extension: no type stubs
except ImportError:
    _fjcore = None

from flipjump.interpreter.fjm_run import DEFAULT_FLAT_MAX_WORDS
from flipjump.utils.exceptions import IOReadOnEOF

pytestmark = pytest.mark.skipif(_fjcore is None, reason='the native engine (_fjcore) is not built')


@pytest.fixture(autouse=True)
def clean_flat_mode_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # the flat-mode env knobs must not leak into (or from) these tests
    monkeypatch.delenv('FLIPJUMP_NO_FLAT', raising=False)
    monkeypatch.delenv('FLIPJUMP_FLAT_MAX_WORDS', raising=False)
    monkeypatch.delenv('FLIPJUMP_TEST_FLAT_ALLOC_FAIL', raising=False)


def _unexpected_io(*args: object) -> bool:
    raise AssertionError('the program must not perform IO')


def _looping_memory(**kwargs: Any) -> Any:
    """a w=32 memory holding one op at address 0: a harmless flip (word 4) + jump-to-self."""
    memory = _fjcore.Memory(32, **kwargs)
    memory.add_segment(0, 8)
    memory.set_words(0, [128, 0])
    return memory


def _run_to_looping(memory: Any) -> None:
    cause, op_count, _, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert cause == _fjcore.TERM_LOOPING
    assert op_count == 1


def test_huge_segment_is_not_allocated_upfront() -> None:
    # half the w=32 address space (2^26 words = 512MB if dense at 8B/word)
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 1 << 26)
    assert memory.allocated_bytes < 1 << 20  # nothing touched - under 1MB


def test_footprint_scales_with_touched_memory_at_scale() -> None:
    # ~1M words of data/code spread over a 2^26-word segment: the footprint must stay
    # near the touched size, far below dense.
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 1 << 26)

    touched_words = 1_000_000
    stride = (1 << 26) // touched_words
    for i in range(0, touched_words, 4096):  # touch one word in each region
        memory.set_word(i * stride, 0xDEADBEEF & 0xFFFFFFFF)

    # each touch allocates at most one 128KB page
    assert memory.allocated_bytes < 256 * (1 << 20)  # well below the 512MB dense equivalent
    assert memory.get_word(0) == 0xDEADBEEF & 0xFFFFFFFF


def test_dense_data_footprint_is_proportional() -> None:
    # a contiguous 1M-word program: footprint ~8MB (8B/word) + page table
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 1 << 20)
    memory.set_words(0, list(range(1 << 20)))
    assert memory.allocated_bytes < 12 * (1 << 20)
    assert memory.get_word(12345) == 12345


def test_get_set_word_roundtrip_and_masking() -> None:
    memory = _fjcore.Memory(16)
    memory.add_segment(0, 1024)
    memory.set_word(7, 0x12345)  # masked to 16 bits
    assert memory.get_word(7) == 0x2345
    assert memory.get_word(8) == 0


def test_storage_mode_is_none_before_the_first_run() -> None:
    assert _looping_memory().storage_mode is None


def test_storage_mode_flat_for_a_compact_program() -> None:
    memory = _looping_memory()
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'


def test_flat_max_words_parameter_limits_the_flat_window() -> None:
    memory = _looping_memory(flat_max_words=4)  # the segment ends at word 8, above the limit
    _run_to_looping(memory)
    assert memory.storage_mode == 'hybrid'  # words 0..3 flat, the rest page-backed


def test_flat_max_words_parameter_can_raise_the_limit() -> None:
    # a segment ending beyond the default 2^23-word limit still runs flat with a raised limit
    memory = _fjcore.Memory(32, flat_max_words=1 << 25)
    memory.add_segment(0, 8)
    memory.set_words(0, [128, 0])
    memory.add_segment((1 << 24) - 8, 8)
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'


@pytest.mark.parametrize(
    'second_segment_start, mode', [(DEFAULT_FLAT_MAX_WORDS - 8, 'flat'), (DEFAULT_FLAT_MAX_WORDS, 'hybrid')]
)
def test_the_engines_default_window_is_the_pythons(second_segment_start: int, mode: str) -> None:
    # fjm_run passes its DEFAULT_FLAT_MAX_WORDS; a Memory made without a window must get the same one
    memory = _looping_memory()
    memory.add_segment(second_segment_start, 8)
    _run_to_looping(memory)
    assert memory.storage_mode == mode


def test_flat_max_words_env_var_limits_the_flat_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('FLIPJUMP_FLAT_MAX_WORDS', '4')
    memory = _looping_memory()
    _run_to_looping(memory)
    assert memory.storage_mode == 'hybrid'


def test_flat_max_words_parameter_overrides_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('FLIPJUMP_FLAT_MAX_WORDS', '4')
    memory = _looping_memory(flat_max_words=1 << 23)
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'


def test_flat_allocation_failure_falls_back_to_paged(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    # a failed flat allocation warns to stderr and falls back to paged (the run still succeeds)
    monkeypatch.setenv('FLIPJUMP_TEST_FLAT_ALLOC_FAIL', '1')
    memory = _looping_memory()
    _run_to_looping(memory)
    assert memory.storage_mode == 'paged'
    assert 'FLIPJUMP_NO_FLAT' in capfd.readouterr().err  # the actionable warning was printed


def test_reinitializing_a_memory_does_not_crash() -> None:
    # __init__ can be called again on a live object - the old allocations must be released
    memory = _looping_memory()
    _run_to_looping(memory)  # builds the flat array
    memory.__init__(16)
    memory.add_segment(0, 8)
    memory.set_word(3, 0x123)
    assert memory.get_word(3) == 0x123


def test_set_words_beyond_the_flat_span_raises() -> None:
    memory = _looping_memory()
    _run_to_looping(memory)  # flat storage is built now
    assert memory.storage_mode == 'flat'
    with pytest.raises(ValueError, match='set_words address is beyond the flat-storage span'):
        memory.set_words(6, [1, 2, 3])  # words 6..8, beyond the 8-word span


def test_no_flat_env_var_forces_paged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('FLIPJUMP_NO_FLAT', '1')
    memory = _looping_memory()
    _run_to_looping(memory)
    assert memory.storage_mode == 'paged'


def test_negative_last_ops_length_behaves_like_no_ring() -> None:
    memory = _looping_memory()
    cause, op_count, _, last_ops, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF, last_ops_length=-1)
    assert cause == _fjcore.TERM_LOOPING
    assert last_ops == []


def test_set_words_near_the_address_space_top_raises() -> None:
    # a wrapping (start + count overflows 64 bits) range must be rejected, not write low pages
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 8)
    with pytest.raises(ValueError, match='set_words range overflows the 64-bit word-address space'):
        memory.set_words((1 << 64) - 2, [1, 2, 3])


def test_huge_flat_limit_overflow_falls_back_to_paged() -> None:
    # a raised limit whose byte-size overflows size_t warns + falls back to paged (not a crash)
    memory = _fjcore.Memory(32, flat_max_words=1 << 62)
    memory.add_segment(0, 8)
    memory.set_words(0, [128, 0])
    memory.add_segment(1 << 61, 8)
    _run_to_looping(memory)
    assert memory.storage_mode == 'paged'


def test_run_with_no_segments_raises() -> None:
    # no segments -> no first op at address 0 -> error, not a silent paged run
    memory = _fjcore.Memory(32)
    with pytest.raises(ValueError, match='the program has no memory segments'):
        memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)


def test_run_with_only_a_far_segment_raises() -> None:
    # a garbage-stop program whose only segment is above the flat window has no first op at
    # address 0 - impossible for a valid program, so it raises (not a silent paged run)
    memory = _fjcore.Memory(32, flat_max_words=4)
    memory.add_segment(100, 8)
    with pytest.raises(ValueError, match='the program has no segment in the low address window'):
        memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)


def test_a_memory_width_with_no_run_loop_raises() -> None:
    with pytest.raises(ValueError, match='memory_width must be 8, 16, 32 or 64'):
        _fjcore.Memory(24)


def test_a_segment_past_the_top_of_the_address_space_raises() -> None:
    with pytest.raises(ValueError, match='segment range overflows the 64-bit word-address space'):
        _fjcore.Memory(32).add_segment((1 << 64) - 2, 4)


def test_set_words_bytes_refuses_a_range_beyond_the_data_or_the_address_space() -> None:
    memory = _fjcore.Memory(16)
    memory.add_segment(0, 4)
    data = bytes(4)  # 2 words
    with pytest.raises(ValueError, match='set_words_bytes range is beyond the data'):
        memory.set_words_bytes(0, data, 1, 2)
    with pytest.raises(ValueError, match='set_words_bytes range overflows the 64-bit word-address space'):
        memory.set_words_bytes((1 << 64) - 1, data, 0, 2)
    memory.set_words_bytes(0, data, 0, 2)  # the control


def test_a_required_flat_window_that_cannot_be_allocated_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('FLIPJUMP_TEST_FLAT_ALLOC_FAIL', '1')
    memory = _looping_memory(flat_required=True)
    with pytest.raises(MemoryError, match=r'allocating the flat-storage window of 8 words failed \(test injection\)'):
        memory.decide_storage()


def test_freeze_needs_pure_flat_storage() -> None:
    with pytest.raises(RuntimeError, match=r"freeze\(\) requires pure flat storage \('flat' mode\)"):
        _looping_memory(flat_max_words=4).freeze()
    _looping_memory().freeze()  # the control


def test_reset_needs_a_prior_freeze() -> None:
    memory = _looping_memory()
    _run_to_looping(memory)
    with pytest.raises(RuntimeError, match=r'reset\(\) needs a prior freeze\(\)'):
        memory.reset()


# ---------------------------------------- self-modifying ops (the flat run-loop's rare paths)


def _self_modifying_memory(**kwargs: Any) -> Any:
    """a w=32 program whose op A gets its jump word rewritten between two executions.
    flow: entry -> A -> B (flips A's jump) -> A -> C (loops).
    5 ops; afterwards A's jump word (word 5) is 320 and data word 16 reads 0b101.

    Ops are placed at ip=0/128/256/320 (word_address 0/4/8/10) to stay outside w=32's
    input range (38, 102] (an ip there would trigger unexpected read_bit calls).
    B flips bit 6 of word 5 (A's jump word): 256 ^ 64 = 320 = C.
    """
    memory = _fjcore.Memory(32, **kwargs)
    memory.add_segment(0, 18)
    #                    flip  jump
    memory.set_words(0, [512, 128])  # entry (ip=0):   flip data bit 512, jump to A (128)
    memory.set_words(4, [513, 256])  # A     (ip=128): flip data bit 513, jump to B (->320=C)
    memory.set_words(8, [166, 128])  # B     (ip=256): flip bit 6 of word 5 (A's jump: 256->320)
    memory.set_words(10, [514, 320])  # C     (ip=320): flip data bit 514, loop
    return memory


def test_a_rewritten_jump_word_dispatches_correctly() -> None:
    # the flat loop reads each op's jump word after its flip - a jump word rewritten by an
    # earlier op (the wflip dispatch idiom) must be honored on the next execution.
    memory = _self_modifying_memory()
    cause, op_count, _, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert cause == _fjcore.TERM_LOOPING
    assert op_count == 5  # entry, A, B, A, C
    assert memory.storage_mode == 'flat'
    assert memory.get_word(5) == 320  # A's rewritten jump word (word_address 5 = ip 128+w)
    assert memory.get_word(16) == 0b101  # bits 512+514 once; 513 twice (A ran twice) = net 0


# --------------------------------------------------- w=64 flat storage (magic gap sentinel)


def _looping_memory_w64(**kwargs: Any) -> Any:
    """a w=64 memory holding one op at address 0: a harmless flip (word 4) + jump-to-self."""
    memory = _fjcore.Memory(64, **kwargs)
    memory.add_segment(0, 8)
    memory.set_words(0, [256, 0])
    return memory


def _self_modifying_memory_w64(**kwargs: Any) -> Any:
    """the w=64 mirror of _self_modifying_memory: entry -> A -> B (flips A's jump) -> A -> C.
    ips 0/256/512/640 stay outside w=64's input range (71, 199]. B flips bit 7 of word 5
    (A's jump word): 512 ^ 128 = 640 = C. afterwards word 5 is 640 and word 16 reads 0b101."""
    memory = _fjcore.Memory(64, **kwargs)
    memory.add_segment(0, 18)
    #                     flip  jump
    memory.set_words(0, [1024, 256])  # entry (ip=0):   flip data bit 1024, jump to A (256)
    memory.set_words(4, [1025, 512])  # A     (ip=256): flip data bit 1025, jump to B (->640=C)
    memory.set_words(8, [327, 256])  # B     (ip=512): flip bit 7 of word 5 (A's jump: 512->640)
    memory.set_words(10, [1026, 640])  # C     (ip=640): flip data bit 1026, loop
    return memory


def _run_self_modifying_w64(memory: Any) -> None:
    cause, op_count, _, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert cause == _fjcore.TERM_LOOPING
    assert op_count == 5  # entry, A, B, A, C
    assert memory.get_word(5) == 640  # A's rewritten jump word
    assert memory.get_word(16) == 0b101  # bits 1024+1026 once; 1025 twice (A ran twice) = net 0


def test_w64_compact_program_runs_flat() -> None:
    memory = _looping_memory_w64()
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'


def test_w64_flat_matches_paged_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    flat = _self_modifying_memory_w64()
    _run_self_modifying_w64(flat)
    assert flat.storage_mode == 'flat'

    monkeypatch.setenv('FLIPJUMP_NO_FLAT', '1')
    paged = _self_modifying_memory_w64()
    _run_self_modifying_w64(paged)
    assert paged.storage_mode == 'paged'


def test_w64_flat_gap_touch_is_a_memory_error() -> None:
    # words 8..15 lie between the two segments - flipping into them must report a memory
    # error at the gap word's bit address, exactly like the paged path does.
    memory = _fjcore.Memory(64)
    memory.add_segment(0, 8)
    memory.add_segment(16, 8)
    memory.set_words(0, [9 * 64, 128])  # flip a bit of gap word 9
    cause, _, error_address, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert memory.storage_mode == 'flat'
    assert cause == _fjcore.TERM_MEMORY_ERROR
    assert error_address == 9 * 64


def test_w64_word_holding_the_garbage_magic_is_real_data() -> None:
    # the magic gap-fill value is a legal 64-bit program word; an in-segment word holding
    # it must read back and flip like any other value (the segment list disambiguates).
    magic = _fjcore.FLAT_GARBAGE_MAGIC
    memory = _fjcore.Memory(64)
    memory.add_segment(0, 16)
    memory.set_words(0, [8 * 64, 0])  # flip bit 0 of word 8 (which holds the magic), loop
    memory.set_word(8, magic)
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'
    assert memory.get_word(8) == magic ^ 1


def test_w64_untouched_in_segment_word_reads_zero() -> None:
    memory = _looping_memory_w64()
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'
    assert memory.get_word(6) == 0  # in-segment, never written


def test_w64_far_segment_makes_hybrid() -> None:
    # sieve-style programs reserve far/huge segments - the low window still runs flat
    memory = _looping_memory_w64()
    memory.add_segment(1 << 50, 8)
    _run_to_looping(memory)
    assert memory.storage_mode == 'hybrid'
    assert memory.get_word(6) == 0  # low in-segment untouched word, via the flat window


def test_w64_api_write_to_a_gap_survives_the_flat_build() -> None:
    # device/debugger pokes outside the declared segments are page-backed in flat mode
    # (set_word/get_word route by segment membership), so they behave exactly as in
    # paged mode - including data written before the storage decision.
    memory = _fjcore.Memory(64)
    memory.add_segment(0, 8)
    memory.add_segment(16, 8)
    memory.set_words(0, [256, 0])  # a looping op
    memory.set_word(9, 0x77)  # gap word, written pre-run (lands in a page)
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'
    assert memory.get_word(9) == 0x77  # survived the flat build, page-backed
    memory.set_word(9, 0x78)  # and still writable post-build
    assert memory.get_word(9) == 0x78


# ------------------------------------------ hybrid storage (low flat window + paged far)

FAR = 1 << 26  # a word address far above the default 2^23-word flat window (w=32: < 2^27)


def test_hybrid_low_code_flips_far_data() -> None:
    # the sieve shape: compact code low, a data table far away. the code runs through the
    # flat window; the flip lands in the far segment through the paged machinery.
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 8)
    memory.add_segment(FAR, 8)
    #                    flip      jump
    # ip=128 (not 64): aligned ips inside w=32's input range (38, 102] would trigger IO
    memory.set_words(0, [FAR * 32, 128])  # ip=0:   flip bit 0 of the far word, jump on
    memory.set_words(4, [224, 128])  # ip=128: flip bit 0 of word 7, loop
    cause, op_count, _, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert cause == _fjcore.TERM_LOOPING
    assert op_count == 2
    assert memory.storage_mode == 'hybrid'
    assert memory.get_word(FAR) == 1
    assert memory.get_word(7) == 1


def test_hybrid_far_gap_touch_is_a_memory_error() -> None:
    # touching out-of-segment memory above the flat window errors through the paged
    # access checks, exactly like a pure-paged run.
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 8)
    memory.add_segment(FAR, 8)
    memory.set_words(0, [(FAR + 100) * 32, 128])
    memory.set_words(4, [224, 128])
    cause, _, error_address, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert memory.storage_mode == 'hybrid'
    assert cause == _fjcore.TERM_MEMORY_ERROR
    assert error_address == (FAR + 100) * 32


def test_hybrid_segment_straddling_the_cut() -> None:
    # one segment crossing the flat window: its low part lives in flat, its high part is
    # page-backed - flips and reads must agree on both sides.
    memory = _fjcore.Memory(32, flat_max_words=4)
    memory.add_segment(0, 8)
    memory.set_words(0, [192, 0])  # flip bit 0 of word 6 (above the cut, in-segment), loop
    _run_to_looping(memory)
    assert memory.storage_mode == 'hybrid'
    assert memory.get_word(6) == 1


def test_hybrid_op_at_the_cut_boundary() -> None:
    # an op whose two words straddle the cut (flip word below, jump word above) takes the
    # slow per-word lanes and must execute exactly like anywhere else.
    memory = _fjcore.Memory(32, flat_max_words=5)
    memory.add_segment(0, 8)
    memory.set_words(0, [224, 128])  # ip=0:   flip bit 0 of word 7, jump to ip 128
    memory.set_words(4, [193, 128])  # ip=128: words 4|5 straddle the cut; flip word 6 bit 1, loop
    cause, op_count, _, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert cause == _fjcore.TERM_LOOPING
    assert op_count == 2
    assert memory.storage_mode == 'hybrid'
    assert memory.get_word(7) == 1
    assert memory.get_word(6) == 2


def test_hybrid_far_code_executes() -> None:
    # code above the cut runs through the slow lanes - correct, just not fast
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 8)
    memory.add_segment(FAR, 8)
    memory.set_words(0, [224, FAR * 32])  # ip=0: flip bit 0 of word 7, jump to the far op
    memory.set_words(FAR, [225, FAR * 32])  # far op: flip bit 1 of word 7, loop
    cause, op_count, _, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert cause == _fjcore.TERM_LOOPING
    assert op_count == 2
    assert memory.storage_mode == 'hybrid'
    assert memory.get_word(7) == 0b11


def test_hybrid_device_pokes_route_correctly() -> None:
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 8)
    memory.add_segment(16, 8)
    memory.add_segment(FAR, 8)
    memory.set_words(0, [128, 0])
    _run_to_looping(memory)
    assert memory.storage_mode == 'hybrid'
    memory.set_word(3, 7)  # below the cut, in-segment -> the flat window
    memory.set_word(9, 5)  # below the cut, gap -> page-backed (device-only memory)
    memory.set_word(FAR + 2, 9)  # above the cut -> page-backed
    assert memory.get_word(3) == 7
    assert memory.get_word(9) == 5
    assert memory.get_word(FAR + 2) == 9


def test_cpu_calibrate_is_deterministic_and_well_formed() -> None:
    # the L1 throughput yardstick: for a fixed iteration count the checksum is deterministic
    # (pure uint64 arithmetic, endianness-independent) - same on every arch, so the work can't be
    # optimized away and a mismatch would flag a miscompiled calibration. ops = 4 lanes x iters.
    result = _fjcore.cpu_calibrate(1_000_000)
    assert result['iterations'] == 1_000_000
    assert result['ops'] == 4_000_000
    assert result['seconds'] > 0.0
    assert _fjcore.cpu_calibrate(1_000_000)['checksum'] == result['checksum']  # deterministic


def test_cpu_calibrate_rejects_degenerate_args() -> None:
    with pytest.raises(ValueError, match='cpu_calibrate: iterations must be >= 1'):
        _fjcore.cpu_calibrate(0)


# --- 4-byte cells at w<=32 ---


@pytest.mark.parametrize('width, cell_bytes', [(32, 4), (64, 8)])
def test_the_flat_cells_are_4_bytes_at_w32_and_8_at_w64(width: int, cell_bytes: int) -> None:
    words = 1 << 20  # the flat array dominates allocated_bytes
    memory = _fjcore.Memory(width)
    memory.add_segment(0, words)
    memory.decide_storage()
    assert memory.storage_mode == 'flat'
    assert words * cell_bytes <= memory.allocated_bytes < words * cell_bytes + (1 << 20)


def test_w32_word_holding_the_32bit_garbage_magic_is_real_data() -> None:
    # a 4-byte cell has no spare bit for the gap sentinel, so the fill is a magic value that a
    # legal word can equal; an in-segment word holding it must flip like any other value
    magic = 0xBB67AE85  # the 4-byte cells' gap fill
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 16)
    memory.set_words(0, [8 * 32, 0])  # flip bit 0 of word 8 (which holds the magic), loop
    memory.set_word(8, magic)
    _run_to_looping(memory)
    assert memory.storage_mode == 'flat'
    assert memory.get_word(8) == magic ^ 1


def test_w32_flat_gap_touch_is_a_memory_error() -> None:
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 8)
    memory.add_segment(16, 8)
    memory.set_words(0, [9 * 32, 64])  # flip a bit of gap word 9
    cause, _, error_address, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert memory.storage_mode == 'flat'
    assert cause == _fjcore.TERM_MEMORY_ERROR
    assert error_address == 9 * 32


@pytest.mark.parametrize('width', [16, 32, 64])
@pytest.mark.parametrize('no_flat', ['0', '1'])
def test_a_jump_word_in_a_gap_is_a_memory_error(monkeypatch: pytest.MonkeyPatch, width: int, no_flat: str) -> None:
    # the op at word 7 ends its segment: its jump word, word 8, is in the gap (the flat array holds the gap fill)
    monkeypatch.setenv('FLIPJUMP_NO_FLAT', no_flat)
    memory = _fjcore.Memory(width)
    memory.add_segment(0, 8)
    memory.add_segment(16, 8)
    memory.set_words(0, [4 * width, 7 * width])
    memory.set_word(7, 4 * width)
    cause, op_count, error_address, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert memory.storage_mode == ('paged' if no_flat == '1' else 'flat')
    assert (cause, op_count, error_address) == (_fjcore.TERM_MEMORY_ERROR, 1, 8 * width)


def _word_is_in_the_memory(segments: Sequence[Tuple[int, int]], word: int) -> bool:
    """does an op at address 0 that flips a bit of `word` run? The segments are added in the given order"""
    memory = _fjcore.Memory(32)
    for segment_start, length in segments:
        memory.add_segment(segment_start, length)
    memory.set_words(0, [word * 32, 0])
    cause, _, error_address, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert cause == _fjcore.TERM_LOOPING or (cause, error_address) == (_fjcore.TERM_MEMORY_ERROR, word * 32)
    return bool(cause == _fjcore.TERM_LOOPING)


@pytest.mark.parametrize(
    'refused, overlapped',
    [
        ((16, 16), (8, 16)),  # its start is inside a declared segment
        ((0, 16), (8, 16)),  # its end is
        ((10, 2), (8, 16)),  # all of it is
        ((8, 16), (8, 16)),  # the same range
        ((23, 1), (8, 16)),  # the declared segment's last word
        ((7, 2), (8, 16)),  # its first word
        ((6, 40), (8, 16)),  # declared segments are inside it: the error names the first
        ((36, 100), (30, 8)),  # the last segment
        ((25, 6), (30, 8)),  # a range that starts in a gap
    ],
)
@pytest.mark.parametrize('declared', [[(8, 16), (30, 8)], [(30, 8), (8, 16)]])
def test_a_segment_that_overlaps_a_declared_one_is_refused(
    declared: List[Tuple[int, int]], refused: Tuple[int, int], overlapped: Tuple[int, int]
) -> None:
    memory = _fjcore.Memory(32)
    for segment in declared:
        memory.add_segment(*segment)
    with pytest.raises(ValueError) as error:
        memory.add_segment(*refused)
    refused_range, overlapped_range = f'[{refused[0]}, {sum(refused)})', f'[{overlapped[0]}, {sum(overlapped)})'
    assert str(error.value) == f'the segment {refused_range} overlaps the segment {overlapped_range} (in words)'


def test_a_refused_segment_is_not_added() -> None:
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 4)
    memory.add_segment(8, 4)
    with pytest.raises(ValueError, match='overlaps'):
        memory.add_segment(10, 10)
    memory.set_words(0, [14 * 32, 0])  # word 14 is only in the refused range
    cause, _, error_address, _, _ = memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)
    assert (cause, error_address) == (_fjcore.TERM_MEMORY_ERROR, 14 * 32)
    assert _word_is_in_the_memory([(0, 4), (8, 4), (12, 8)], 14)  # the control: the range past the declared one


@pytest.mark.parametrize('order', [[0, 1, 2], [2, 1, 0], [1, 0, 2], [1, 2, 0]])
def test_segments_that_only_touch_do_not_overlap(order: List[int]) -> None:
    segments = [[(0, 8), (8, 8), (16, 8)][index] for index in order]
    assert [_word_is_in_the_memory(segments, word) for word in (7, 8, 15, 16, 23, 24)] == [True] * 5 + [False]


@pytest.mark.parametrize('empty_ones_first', [False, True])
def test_an_empty_segment_is_not_kept_and_overlaps_nothing(empty_ones_first: bool) -> None:
    # inside a segment, at both ends of one, and in a gap
    segments, empty_ones = [(0, 10), (20, 10)], [(5, 0), (0, 0), (10, 0), (15, 0), (20, 0), (30, 0)]
    added = empty_ones + segments if empty_ones_first else segments + empty_ones
    in_the_memory = [_word_is_in_the_memory(added, word) for word in (7, 9, 10, 15, 19, 20, 29, 30)]
    assert in_the_memory == [True, True, False, False, False, True, True, False]


def test_a_memory_of_only_an_empty_segment_has_no_segments() -> None:
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 0)
    with pytest.raises(ValueError, match='the program has no memory segments'):
        memory.run(_unexpected_io, _unexpected_io, IOReadOnEOF)


@pytest.mark.parametrize('no_flat', ['0', '1'])
@pytest.mark.parametrize('order', ['ascending', 'descending', 'mixed'])
def test_a_word_is_found_in_its_segment_whatever_order_the_segments_were_added_in(
    monkeypatch: pytest.MonkeyPatch, no_flat: str, order: str
) -> None:
    # 20 segments, more than the 8 the engine's array starts with: words 0..3, then 10..12, 20..22, ..., 190..192.
    # Flat storage holds the gaps' words apart; paged storage searches the segments for a word past the first
    # segment of its page
    monkeypatch.setenv('FLIPJUMP_NO_FLAT', no_flat)
    segments = [(0, 4)] + [(10 * index, 3) for index in range(1, 20)]
    added = {
        'ascending': segments,
        'descending': segments[::-1],
        'mixed': segments[1::2] + segments[0::2][::-1],
    }[order]
    for first_word, _ in segments[1:]:
        around = (first_word - 1, first_word, first_word + 2, first_word + 3)
        assert [_word_is_in_the_memory(added, word) for word in around] == [False, True, True, False], first_word


@pytest.mark.parametrize('segments', [8, 16])
def test_segments_that_fill_their_array_are_searched_within_it(segments: int) -> None:
    # the engine's array of segments holds 8, then doubles: with 8 or 16 segments the last one ends the array, so a
    # read of one more is past it (the sanitizer build reports that read; a plain build can not show it)
    memory = _fjcore.Memory(32)
    for index in reversed(range(segments)):  # (out of order: the engine keeps them sorted)
        memory.add_segment(4 * index, 2)
    last = 4 * (segments - 1)
    memory.set_words(0, [last * 32, 0])
    memory.set_word(last, 6)
    _run_to_looping(memory)
    assert memory.get_word(last) == 7


def test_freeze_and_reset_restore_4_byte_cells() -> None:
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 16)
    memory.set_words(0, [8 * 32, 0])
    memory.set_word(8, 0x12345678)
    _run_to_looping(memory)
    memory.freeze()
    assert memory.get_word(8) == 0x12345678 ^ 1
    _run_to_looping(memory)
    assert memory.get_word(8) == 0x12345678
    memory.reset()
    assert memory.get_word(8) == 0x12345678 ^ 1


# --- Ctrl-C during a run ---

# the run holds the GIL, so a timer thread could not interrupt it: a POSIX interval timer's signal does
posix_timer_required = pytest.mark.skipif(not hasattr(signal, 'setitimer'), reason='needs signal.setitimer (POSIX)')


def _run_until_interrupted(memory: Any, write_bit: Any = _unexpected_io, **run_kwargs: Any) -> None:
    """run, with a SIGALRM in 0.3 seconds whose handler raises KeyboardInterrupt (as Ctrl-C does)"""

    def interrupt(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    if sys.platform != 'win32':  # (SIGALRM and setitimer are POSIX only)
        old_handler = signal.signal(signal.SIGALRM, interrupt)
        signal.setitimer(signal.ITIMER_REAL, 0.3)
        try:
            memory.run(_unexpected_io, write_bit, IOReadOnEOF, **run_kwargs)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)


@posix_timer_required
@pytest.mark.parametrize('width', [32, 64])
@pytest.mark.parametrize('storage', ['flat', 'hybrid', 'paged'])
def test_ctrl_c_stops_a_run_that_never_ends(monkeypatch: pytest.MonkeyPatch, width: int, storage: str) -> None:
    monkeypatch.setenv('FLIPJUMP_NO_FLAT', '1' if storage == 'paged' else '0')
    memory = _fjcore.Memory(width, flat_max_words=4 if storage == 'hybrid' else 0)
    memory.add_segment(0, 16)
    memory.set_words(0, [12 * width, 4 * width])
    memory.set_words(4, [12 * width, 6 * width])  # two ops that jump to each other: never a jump to itself
    memory.set_words(6, [12 * width, 4 * width])
    with pytest.raises(KeyboardInterrupt):
        _run_until_interrupted(memory)
    assert memory.storage_mode == storage
    assert memory.last_run_op_count > 0


@posix_timer_required
@pytest.mark.parametrize('flush_fails', [False, True])
def test_ctrl_c_with_output_bits_pending_still_raises_keyboard_interrupt(flush_fails: bool) -> None:
    memory = _fjcore.Memory(32)
    memory.add_segment(0, 24)
    memory.set_words(0, [64, 4 * 32])  # output 0
    memory.set_words(4, [65, 6 * 32])  # output 1
    memory.set_words(6, [64, 8 * 32])  # output 0: 3 bits of a byte are pending
    memory.set_words(8, [20 * 32, 10 * 32])  # then two ops that jump to each other
    memory.set_words(10, [20 * 32, 8 * 32])
    bits = []

    def write_bit(bit: bool) -> None:
        bits.append(int(bit))
        if flush_fails:
            raise ValueError('the device failed too')

    with pytest.raises(KeyboardInterrupt):  # the first error, not the flush's
        _run_until_interrupted(memory, write_bit, write_byte=_unexpected_io)
    assert bits == ([0] if flush_fails else [0, 1, 0])  # the pending bits go out at the end of the run
