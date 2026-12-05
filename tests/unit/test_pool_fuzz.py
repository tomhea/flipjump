"""
the table pool's differential fuzzers: tests/unit/pool_fuzzer.py (stl programs in one segment) and
tests/unit/pool_segments_fuzzer.py (programs of several segments, without the stl). A few random programs in every
run, the full runs with --slow, and their controls - a pool that moves a table one op below its labels, one that
rewrites no arm of a pinned word, and a guard that refuses nothing - which they must report.
"""

from pathlib import Path
from typing import List

import pytest

from flipjump.assembler import assembler
from tests.unit.pool_fuzzer import fuzz_case
from tests.unit.pool_segments_fuzzer import segments_fuzz_case
from tests.unit.unit_utils import labels_off_their_ops, no_refusals

WIDTHS = (16, 32, 64)


@pytest.mark.parametrize('case', range(3))
def test_random_programs_run_the_same_with_every_pool(tmp_path: Path, case: int) -> None:
    assert fuzz_case(100 + case, WIDTHS[case % 3], tmp_path) == []


@pytest.mark.slow
@pytest.mark.parametrize('case', range(90))
def test_random_programs_run_the_same_with_every_pool_full(tmp_path: Path, case: int) -> None:
    assert fuzz_case(100000 + case, WIDTHS[case % 3], tmp_path) == []


# the controls' case: with either defect, fj --pool-tables' pool runs it differently
CONTROL_FINDING = '700 w=16 cli: the pooled run differs from the plain one'


def _findings(tmp_path: Path) -> List[str]:
    return fuzz_case(700, 16, tmp_path, 10)


def test_the_controls_case_runs_the_same_with_every_pool(tmp_path: Path) -> None:
    assert _findings(tmp_path) == []


def test_the_fuzzer_reports_a_table_moved_one_op_below_its_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the first table that left the stream: its labels one op (w=16) above its ops
    labels_off_their_ops(monkeypatch, 1, lambda pool, tables, addresses: next(i for i, a in enumerate(addresses) if a))
    findings = _findings(tmp_path)
    assert CONTROL_FINDING in findings, findings


def test_the_fuzzer_reports_a_pin_whose_arms_are_not_rewritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assembler.BinaryData, 'pinned_value', lambda self, word, value, kind: value)
    findings = _findings(tmp_path)
    assert CONTROL_FINDING in findings, findings


@pytest.mark.parametrize('case', range(3))
def test_random_segment_programs_run_the_same_with_every_pool(tmp_path: Path, case: int) -> None:
    assert segments_fuzz_case(200 + case, WIDTHS[case % 3], tmp_path) == []


@pytest.mark.slow
@pytest.mark.parametrize('case', range(60))
def test_random_segment_programs_run_the_same_with_every_pool_full(tmp_path: Path, case: int) -> None:
    assert segments_fuzz_case(200000 + case, WIDTHS[case % 3], tmp_path) == []


def test_the_segments_fuzzer_reports_a_guard_that_refuses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert segments_fuzz_case(18, 64, tmp_path) == []
    no_refusals(monkeypatch)
    findings = segments_fuzz_case(18, 64, tmp_path)
    assert '18 w=64 cli: the pooled run differs from the plain one' in findings, findings
