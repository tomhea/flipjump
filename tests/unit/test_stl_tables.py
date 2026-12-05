"""
unit-tests of the stl's written-out lookup tables (the `table` macros in an `ns __relocatable__`): every op of every
table, against what its entry must do - worked out here from the macro's meaning, not from how the table is written.

Each table is assembled alone and read back from the .fjm. Each of its 16 entries is walked op by op until it leaves
the table: the bits it flipped (each once) and where it left to must be the expected ones. An op that no entry runs
must be the `;end` filler. And every table of the stl must be one of the tables checked here.

The controls: the same check on a table with one wrong jump, one wrong flip, and one wrong filler.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

import pytest

import flipjump
from flipjump.fjm.fjm_reader import Reader
from flipjump.utils.functions import load_debugging_labels
from tests.unit.unit_utils import assemble_to_path

STL = Path(flipjump.__file__).parent / 'stl'
ENTRIES = 16
PREFIX = 't_'  # of the labels this test calls a table with

# what entry i must do: (entry, the labels' addresses, dbit) -> (the bit addresses it flips, the label it leaves to)
Expected = Callable[[int, Dict[str, int], int], Tuple[Set[int], str]]


@dataclass(frozen=True)
class Table:
    macro: str
    starts: List[str]  # the labels the table declares (its parameters); a dispatch enters at the first one
    targets: List[str]  # its other parameters: what its ops flip and jump to
    expected: Expected


def _set_bits(value: int) -> List[int]:
    return [bit for bit in range(4) if value >> bit & 1]


def _hex_bits(name: str) -> List[str]:
    return [f'{name}{bit}' for bit in (3, 2, 1, 0)]


def _xors_into(*variables: str) -> Expected:
    """entry i flips bit k of every variable, for each set bit k of i, and leaves to end"""
    return lambda entry, labels, dbit: (
        {labels[f'{PREFIX}{variable}{bit}'] for variable in variables for bit in _set_bits(entry)},
        'end',
    )


def _shifts(next_bit: int, moved_out: Callable[[int], int], shifted: Callable[[int], int]) -> Expected:
    """entry i makes dst's hex `shifted(i)`, flips `next_bit` of next's hex if a bit of i moves out, and leaves to
    end"""

    def expected(entry: int, labels: Dict[str, int], dbit: int) -> Tuple[Set[int], str]:
        flips = {labels[f'{PREFIX}dst'] + dbit + bit for bit in _set_bits(entry ^ shifted(entry))}
        if moved_out(entry):
            flips.add(labels[f'{PREFIX}next'] + dbit + next_bit)
        return flips, 'end'

    return expected


TABLES: Dict[str, Table] = {
    'hex.exact_xor': Table(
        'hex.exact_xor.__relocatable__.table', ['switch'], ['end'] + _hex_bits('d'), _xors_into('d')
    ),
    'hex.double_exact_xor': Table(
        'hex.double_exact_xor.__relocatable__.table',
        ['first_flip', 'second_flip'],
        ['end'] + _hex_bits('t') + _hex_bits('d'),
        _xors_into('t', 'd'),
    ),
    'hex.triple_exact_xor': Table(
        'hex.triple_exact_xor.__relocatable__.table',
        ['first_flip', 'second_flip', 'third_flip'],
        ['end'] + _hex_bits('q') + _hex_bits('t') + _hex_bits('d'),
        _xors_into('q', 't', 'd'),
    ),
    'hex.quadrupled_exact_xor': Table(
        'hex.quadrupled_exact_xor.__relocatable__.table',
        ['first_flip', 'second_flip', 'third_flip', 'fourth_flip'],
        ['end'] + _hex_bits('r') + _hex_bits('q') + _hex_bits('t') + _hex_bits('d'),
        _xors_into('r', 'q', 't', 'd'),
    ),
    'hex.shifts.shl_bit_once': Table(
        'hex.shifts.shl_bit_once.__relocatable__.table',
        ['switch', 'xor_by'],
        ['end', 'dst', 'next'],
        _shifts(0, lambda entry: entry & 8, lambda entry: (entry << 1) & 0xF),
    ),
    'hex.shifts.shr_bit_once': Table(
        'hex.shifts.shr_bit_once.__relocatable__.table',
        ['switch', 'xor_by'],
        ['end', 'dst', 'next'],
        _shifts(3, lambda entry: entry & 1, lambda entry: entry >> 1),
    ),
    'hex.switch': Table(
        'hex.switch.__relocatable__.table',
        ['switch'],
        [f'r{entry}' for entry in range(ENTRIES)],
        lambda entry, labels, dbit: (set(), f'r{entry}'),
    ),
}


def _assembled(tmp_path: Path, table: Table, width: int, definitions: str) -> Tuple[Dict[int, int], Dict[str, int]]:
    """the memory words and the labels of a program that holds the table, and after it an op for each of its targets"""
    arguments = ', '.join(PREFIX + label for label in table.starts + table.targets)
    target_ops = ''.join(f'{PREFIX}{target}: ;{PREFIX}{target}\n' for target in table.targets)
    source = f'{definitions}stl.startup\n;after\npad 256\n{table.macro} {arguments}\n{target_ops}after:\nstl.loop\n'
    fjm_path = assemble_to_path(source, tmp_path, memory_width=width, use_stl=True, with_debug=True)
    return Reader(fjm_path).get_memory(), load_debugging_labels(tmp_path / 'debug.fjd')


def _walk(
    memory: Dict[int, int], start: int, first: int, end: int, width: int
) -> Tuple[Dict[int, int], int, List[int]]:
    """Run the ops from `start` while they are in the table [first, end).
    Return ({bit address: times flipped}, where it left to, the addresses of the ops it ran)."""
    flips: Dict[int, int] = {}
    ran: List[int] = []
    address = start
    while first <= address < end and len(ran) <= ENTRIES * 4:
        flip, jump = memory[address // width], memory[address // width + 1]
        if flip:
            flips[flip] = flips.get(flip, 0) + 1
        ran.append(address)
        address = jump
    return flips, address, ran


def _problems(tmp_path: Path, table: Table, width: int, definitions: str = '') -> List[str]:
    """what is wrong in the table: the entries that do not do the expected, and the ops that no entry runs and are
    not `;end`"""
    memory, labels = _assembled(tmp_path, table, width, definitions)
    op_bits = 2 * width
    dbit = width + op_bits.bit_length() - 1  # dbit = w + #w
    first, end = labels[PREFIX + table.starts[0]], labels[PREFIX + table.targets[0]]  # (the first target follows it)
    filler: Optional[int] = labels.get(f'{PREFIX}end')
    problems: List[str] = []
    ran_ops: Set[int] = set()
    for entry in range(ENTRIES):
        flips, left_to, ran = _walk(memory, first + entry * op_bits, first, end, width)
        ran_ops.update(ran)
        expected_flips, expected_exit = table.expected(entry, labels, dbit)
        if flips != {bit: 1 for bit in expected_flips} or left_to != labels[PREFIX + expected_exit]:
            problems.append(f'entry {entry}')
    for address in range(first, end, op_bits):
        if address not in ran_ops and (memory[address // width] != 0 or memory[address // width + 1] != filler):
            problems.append(f'op {(address - first) // op_bits} (no entry runs it)')
    return problems


@pytest.mark.parametrize('width', [16, 32, 64])
@pytest.mark.parametrize('name', TABLES)
def test_every_entry_of_the_table_does_what_it_must(tmp_path: Path, name: str, width: int) -> None:
    assert _problems(tmp_path, TABLES[name], width) == []


def test_every_table_of_the_stl_is_checked_here() -> None:
    owners = set()  # the namespaces that hold an `ns __relocatable__`
    for path in STL.rglob('*.fj'):
        owners.update(re.findall(r'ns (\w+) \{\s*ns __relocatable__ \{', path.read_text(encoding='utf-8')))
    assert owners == {table.macro.split('.')[-3] for table in TABLES.values()}


# --- the controls: a table of exact_xor's meaning, written here with one wrong row ---


def _exact_xor_like(wrong_rows: Dict[int, str], rows: int = ENTRIES) -> Tuple[str, Table]:
    """A table that xors its entry into {d3,d2,d1,d0} (row i flips i's top bit, and goes on to the row of i's other
    bits), with the rows of `wrong_rows` replaced. Return (its macro's source, its Table)."""
    lines = []
    for row in range(rows):
        top = row.bit_length() - 1
        rest = row ^ (1 << top) if row else 0
        right = f'd{top};' + (f'switch+{rest}*dw' if rest else 'end') if row else ';end'
        lines.append(wrong_rows.get(row, right))
    source = (
        'def control_table switch, end, d3, d2, d1, d0 {\n  switch:\n'
        + ''.join(f'    {line}\n' for line in lines)
        + '}\n'
    )
    return source, Table('control_table', ['switch'], ['end'] + _hex_bits('d'), _xors_into('d'))


def test_control_a_right_table_has_no_problems(tmp_path: Path) -> None:
    source, table = _exact_xor_like({})
    assert _problems(tmp_path, table, 64, source) == []


@pytest.mark.parametrize(
    'wrong_rows, rows, problems',
    [
        ({5: 'd2;end'}, ENTRIES, ['entry 5', 'entry 13']),  # a wrong jump: 5 and 13 (through row 5) lose d0
        ({5: 'd1;switch+1*dw'}, ENTRIES, ['entry 5', 'entry 13']),  # a wrong flip
        ({5: ';switch+1*dw'}, ENTRIES, ['entry 5', 'entry 13']),  # no flip
        ({3: 'd1;switch+2*dw'}, ENTRIES, ['entry 3', 'entry 7', 'entry 11', 'entry 15']),  # d1 twice, no d0
        ({16: 'd0;end'}, ENTRIES + 1, ['op 16 (no entry runs it)']),  # a filler that is not `;end`
    ],
)
def test_control_a_wrong_row_is_reported(
    tmp_path: Path, wrong_rows: Dict[int, str], rows: int, problems: List[str]
) -> None:
    source, table = _exact_xor_like(wrong_rows, rows)
    assert _problems(tmp_path, table, 64, source) == problems
