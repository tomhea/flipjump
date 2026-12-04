"""
a golden test of the table pool: a real stl program assembled with a one-pass TablePool configured as fjdoom's
shipped build is (merged aliases, spread factor 2, max_slot_ops 512, pin_incomplete_groups, width buckets, a heat
list, a pin_all_but), whose .fjm, labels and census are frozen by their sha256. A refactor of the pool may not move
a byte.

The negative controls perturb a real knob (the spread, the heat list's order) or the raw placement's index order,
and require the digests to change. EXTRA freezes more configurations: the CLI's flat pool, a raw program, the
overflow region and the constructor's defaults.

The digests are in pool_golden.json. They follow everything PROGRAM assembles to, so two kinds of change move them:
  - an stl macro that PROGRAM uses takes other ops (or the assembler emits other bytes). The pool is not the cause:
    PROGRAM changes without a pool too ('no pool'), and every configuration fails together.
  - the pool places a table or a pin elsewhere. PROGRAM without a pool stays the same.
A failing test says which of the two it is.

Updating the digests, once the change is one you mean:
    FLIPJUMP_UPDATE_POOL_GOLDENS=1 pytest tests/unit/test_pool_golden.py --unit-tests
(in PowerShell: set $env:FLIPJUMP_UPDATE_POOL_GOLDENS = '1', run the pytest command, then remove the variable.)
It rewrites pool_golden.json with what PROGRAM assembles to now (run it without -n). Read that file's diff, and
commit it with the change.
"""

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from flipjump import assemble
from flipjump.assembler.inner_classes.table_pool import TablePool, PoolHotSite, heat_key
from tests.unit.unit_utils import pool_stats
from flipjump.interpreter import fjm_run
from flipjump.interpreter.io_devices.FixedIO import FixedIO
from flipjump.utils.functions import load_debugging_labels

W = 32
POOL_BASE = 0x80000000  # fjdoom's ship knobs: --pool-base 0x80000000 --span-bits 0x7fffffe0
SPAN_BITS = 0x7FFFFFE0
MAX_SLOT_OPS = 512

# hundreds of tables over many hex.* macros, a pointer read (the pointer runtime) and a pointed cell to exclude
PROGRAM = """
stl.startup_and_init_all
    hex.set 4, a, 0x1234
    hex.set 4, b, 0x5678
    rep(12, i) hex.xor 4, a, b
    rep(6, i) hex.add 4, a, b
    rep(6, i) hex.sub 4, b, a
    rep(4, i) hex.or 4, a, b
    rep(4, i) hex.and 4, b, a
    rep(3, i) hex.shl_bit 4, a
    rep(3, i) hex.shr_hex 4, b
    hex.mul 4, r, a, b
    hex.cmp 4, r, b, LT, EQ, GT
LT:
    hex.print_uint 4, r, 1, 1
    ;after
EQ:
    hex.print_uint 4, b, 1, 1
    ;after
GT:
    hex.print_uint 4, a, 1, 1
after:
    hex.set d, 6
    hex.xor e, d
    hex.set v, 0xD
    hex.xor_hex_from_ptr v, p
    hex.print_as_digit v, 1
    rep(8, i) hex.inc 4, c
    hex.print_uint 4, c, 1, 1
    stl.loop
a: hex.vec 4
b: hex.vec 4
r: hex.vec 4
c: hex.vec 4
d: hex.hex
e: hex.hex
v: hex.hex
p: hex.vec w/4, d
"""

GOLDEN_PATH = Path(__file__).parent / 'pool_golden.json'
UPDATE = 'FLIPJUMP_UPDATE_POOL_GOLDENS'  # set to 1: the tests write the digests instead of checking them
NO_POOL = 'no pool'
# {configuration: its digests}. (A line added to the stl moves none of them: see _labels_digest.)
GOLDEN: Dict[str, Dict[str, Any]] = json.loads(GOLDEN_PATH.read_text())

Heat = Dict[str, List[PoolHotSite]]

# fjdoom's shipped knobs, and a narrow variant whose 32-op tables are too wide for a block slot (they go to the room
# the blocks leave, their groups broken)
CONFIGS: Dict[str, Dict[str, Any]] = {
    'shipped': {'spread_factor': 2, 'max_slot_ops': MAX_SLOT_OPS, 'pin_incomplete_groups': True},
    'narrow': {'spread_factor': 2, 'max_slot_ops': 16, 'pin_incomplete_groups': False},
}


ALL_BUT_D = [('d', 1)]  # the cell the pointer reads


def _pool(heat: Optional[Heat] = None, cls: type = TablePool, pin_all_but: Any = ALL_BUT_D, **knobs: Any) -> TablePool:
    knobs = {**CONFIGS['shipped'], **knobs}
    pool: TablePool = cls(
        W,
        POOL_BASE,
        pool_end=POOL_BASE + SPAN_BITS,
        spread_min_tables=8,
        pin_all_but=pin_all_but,
        **knobs,
        **({'heat': heat} if heat else {}),
    )
    return pool


def _assemble(tmp_path: Path, name: str, pool: Optional[TablePool]) -> Tuple[bytes, Dict[str, int]]:
    """the .fjm bytes and the debugging labels of PROGRAM assembled with `pool`"""
    source = tmp_path / f'{name}.fj'
    source.write_text(PROGRAM)
    fjm, debug = tmp_path / f'{name}.fjm', tmp_path / f'{name}.fjd'
    assemble([source], fjm, memory_width=W, show_progress=False, table_pool=pool, debugging_file_path=debug)
    return fjm.read_bytes(), load_debugging_labels(debug)


def _heat(tmp_path: Path) -> Heat:
    """a heat list over the three biggest groups: each one's last three sites, hottest first"""
    recorder = _pool()
    _assemble(tmp_path, 'record', recorder)
    sites: Heat = {}
    for table in recorder.table_sites:
        sites.setdefault(table.group, []).append(PoolHotSite(table.site, table.occurrence, table.slot_ops))
    biggest = sorted(sites, key=lambda group: (-len(sites[group]), group))[:3]
    return {heat_key(group): sites[group][::-1][:3] for group in biggest}


def _labels_digest(labels: Dict[str, int]) -> str:
    """the sha256 of every label with its address. A label is named by its macro-expansion path without the call
    sites' file and line numbers (heat_key), so a line added to a source file - a comment in the stl, say - does not
    move the digest; a label that moves to another address does."""
    named = sorted((heat_key(name), address) for name, address in labels.items())
    return hashlib.sha256(json.dumps(named).encode()).hexdigest()


def test_the_labels_digest_follows_the_addresses_and_not_the_line_numbers() -> None:
    labels = {'f1:l5:go(1)---s16:l12:hex.exact_xor(5)---switch': 0x100, 'x': 0x40}
    other_lines = {'f2:l9:go(1)---s17:l40:hex.exact_xor(5)---switch': 0x100, 'x': 0x40}
    assert _labels_digest(labels) == _labels_digest(other_lines)
    assert _labels_digest(labels) != _labels_digest({**labels, 'x': 0x80})  # the control: a label that moved


def _digests(tmp_path: Path, heat: Heat, pool: Optional[TablePool] = None, **knobs: Any) -> Dict[str, Any]:
    pool = _pool(heat, **knobs) if pool is None else pool
    fjm, labels = _assemble(tmp_path, 'golden', pool)
    census = pool.merged_census()
    counts = {group: sum(widths.values()) for group, widths in census.items()}
    widest = {group: max(widths) for group, widths in census.items()}
    census_json = json.dumps([counts, widest, census, pool.alias])
    stats = pool_stats(pool)
    return {
        'fjm': hashlib.sha256(fjm).hexdigest(),
        'labels': _labels_digest(labels),
        'census': hashlib.sha256(census_json.encode()).hexdigest(),
        'stats': {
            'allocated': stats['allocated'],
            'deferred': stats['deferred'],
            'ungrouped': stats['ungrouped'],
            'declined': stats['declined'],
            'groups': stats['groups'],
            'pinned_words': len(pool.pinned_words()),
            'broken_groups': stats['broken_groups'],
            'unpins': dict(sorted(pool.unpins.items())),
            'heat': stats['heat'],
        },
    }


@pytest.fixture(scope='module')
def heat(tmp_path_factory: pytest.TempPathFactory) -> Heat:
    return _heat(tmp_path_factory.mktemp('heat'))


def _no_pool_digests(tmp_path: Path) -> Dict[str, Any]:
    """the digests of PROGRAM assembled without a pool"""
    fjm, labels = _assemble(tmp_path, 'plain', None)
    return {'fjm': hashlib.sha256(fjm).hexdigest(), 'labels': _labels_digest(labels)}


@pytest.fixture(scope='module')
def program_changed(tmp_path_factory: pytest.TempPathFactory) -> bool:
    """Does PROGRAM assemble, without a pool, to something else than when the digests were made?"""
    return _no_pool_digests(tmp_path_factory.mktemp('plain')) != GOLDEN.get(NO_POOL)


def _check_golden(config: str, digests: Dict[str, Any], program_changed: bool) -> None:
    """Fail, saying why and what to do, unless `digests` are the configuration's golden ones.
    With FLIPJUMP_UPDATE_POOL_GOLDENS=1: write them to pool_golden.json instead."""
    if os.environ.get(UPDATE) == '1':
        goldens = json.loads(GOLDEN_PATH.read_text())
        goldens[config] = digests
        GOLDEN_PATH.write_text(json.dumps(goldens, indent=2) + '\n', newline='\n')
        return
    if digests == GOLDEN.get(config):
        return
    moved = sorted(key for key in digests if digests[key] != GOLDEN.get(config, {}).get(key))
    if program_changed:
        why = (
            'PROGRAM assembles to something else without a pool too, so the pool is not the cause: an stl macro '
            'that PROGRAM uses takes other ops (or the assembler emits other bytes). Every configuration here '
            'fails together.'
        )
    else:
        why = (
            'PROGRAM without a pool is as it was, so the pool is the cause: it places a table or a pin elsewhere, '
            'or reports other numbers. Check that this is meant.'
        )
    pytest.fail(
        f"the pool golden {config!r} changed in: {', '.join(moved)}.\n{why}\n"
        f'To take the new digests: {UPDATE}=1 pytest tests/unit/test_pool_golden.py --unit-tests\n'
        f'(it rewrites {GOLDEN_PATH.name}; read its diff and commit it with the change).',
        pytrace=False,
    )


def test_golden_program_without_a_pool(tmp_path: Path, program_changed: bool) -> None:
    _check_golden(NO_POOL, _no_pool_digests(tmp_path), program_changed)


@pytest.mark.parametrize('config', sorted(CONFIGS))
def test_golden(tmp_path: Path, heat: Heat, program_changed: bool, config: str) -> None:
    digests = _digests(tmp_path, heat, **CONFIGS[config])
    assert digests['stats']['allocated'] >= 200 and digests['stats']['heat']['hot_sites_listed'] == 9
    _check_golden(config, digests, program_changed)


# more configurations, {name: the pool}: the CLI's flat pool (with pin_all_but it lays blocks out above the program;
# without it the pointer read makes the program raw: each table takes a cheap address), a raw program at POOL_BASE,
# a span too small for every block (the overflow region) and the constructor's defaults
EXTRA: Dict[str, Callable[[Heat], TablePool]] = {
    'flat': lambda heat: TablePool(W, pin_all_but=ALL_BUT_D),
    'flat_raw': lambda heat: TablePool(W),
    'raw': lambda heat: _pool(pin_all_but=None),
    'overflow': lambda heat: TablePool(
        W,
        POOL_BASE,
        pool_end=POOL_BASE + 0x278000,
        spread_factor=2,
        spread_min_tables=8,
        max_slot_ops=MAX_SLOT_OPS,
        heat=heat,
        pin_all_but=ALL_BUT_D,
    ),
    'defaults': lambda heat: TablePool(W, POOL_BASE, pin_all_but=ALL_BUT_D),
}


@pytest.mark.parametrize('config', sorted(EXTRA))
def test_golden_extra(tmp_path: Path, heat: Heat, program_changed: bool, config: str) -> None:
    pool = EXTRA[config](heat)
    digests = _digests(tmp_path, heat, pool)
    digests['stats']['overflowed'] = pool_stats(pool)['overflowed']
    digests['stats']['end'] = pool.layout.end
    assert digests['stats']['allocated'] >= 200
    _check_golden(config, digests, program_changed)


def test_golden_program_runs_as_without_the_pool(tmp_path: Path, heat: Heat) -> None:
    outputs = []
    for name, pool in (('plain', None), ('pooled', _pool(heat))):
        _assemble(tmp_path, name, pool)
        io_device = FixedIO(b'')
        fjm_run.run(tmp_path / f'{name}.fjm', io_device=io_device, show_progress=False)
        outputs.append(io_device.get_output(allow_incomplete_output=True))
    assert outputs[0] == outputs[1] and outputs[0]


def test_golden_negative_control_spread(tmp_path: Path, heat: Heat) -> None:
    """R9: another spread is another layout - the golden digests must see it"""
    digests = _digests(tmp_path, heat, spread_factor=1)
    assert digests['fjm'] != GOLDEN['shipped']['fjm'] and digests['labels'] != GOLDEN['shipped']['labels']


def test_golden_negative_control_heat_order(tmp_path: Path, heat: Heat) -> None:
    """R9: the heat list's order ranks the hot groups and their sites - reversed, the layout changes"""
    reversed_heat = {group: sites[::-1] for group, sites in reversed(list(heat.items()))}
    digests = _digests(tmp_path, reversed_heat)
    assert digests['fjm'] != GOLDEN['shipped']['fjm'] and digests['labels'] != GOLDEN['shipped']['labels']


def test_golden_negative_control_raw_span(tmp_path: Path, heat: Heat) -> None:
    """R9: a raw program's tables take the cheapest addresses of a region 256 times their slots - in a span with no
    room for that, of their slots alone: the layout changes"""
    golden = GOLDEN['flat_raw']
    probe = EXTRA['flat_raw'](heat)
    _digests(tmp_path, heat, probe)  # where the pool goes: the first power of two above the program
    pool = TablePool(W, pool_end=probe.pool_base + (1 << 24))  # 256 times the slots: 2^27.8 bits; the slots: 2^20
    digests = _digests(tmp_path, heat, pool)
    assert digests['fjm'] != golden['fjm'] and digests['labels'] != golden['labels']
