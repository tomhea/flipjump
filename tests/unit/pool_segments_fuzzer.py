"""
a differential fuzzer of the table pool over programs of several segments, without the stl. A program is blocks of
code laid out over segments (in and out of address order). Block i prints the letter A+i and goes on to block i+1,
in one of many forms: a label, a label plus a constant, `$` plus a constant, a sum of labels, a wflip that retargets
a jump word, or falling through. Between them lie pads, tables nobody runs, reserves and label distances.
A program is written twice: with plain jumps, to learn its labels' addresses; then with each jump in its form,
computed from those addresses. test_pool_fuzz.py runs it.
"""

import random
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import pytest

from flipjump import assemble
from flipjump.assembler.inner_classes.table_pool import BlockPool
from flipjump.utils.exceptions import FlipJumpException
from tests.unit.pool_fuzzer import run

SCAFFOLD = """
dw = 2 * w
def startup @ code_start > IO {
    ;code_start
  IO:
    ;0
  code_start:
}
def outbit b < IO {
    IO + b;
}
def outc c {
    rep(8, i) outbit (c >> i) & 1
}
def halt @ l {
  l:
    ;l
}
ns my {
  ns __relocatable__ {
    def table start, e0, e1, e2, e3 {
      start:
        ;e0
        ;e1
        ;e2
        ;e3
    }
  }
}
// dispatch through x (a cell: an op whose jump word holds value*dw): prints A..D by x's value
def show x @ T, end, a, b, c, d, fin {
    wflip x+w, T, x
    pad 4
    my.__relocatable__.table T, a, b, c, d
  end:
    wflip x+w, T, fin
  a:
    outc 'A'
    ;end
  b:
    outc 'B'
    ;end
  c:
    outc 'C'
    ;end
  d:
    outc 'D'
    ;end
  fin:
}
def cell val {
    ;val*dw
}
"""

BODIES = ('none', 'show', 'show', 'dist', 'show2')
EXIT_FORMS = ('label', 'offset', 'offset', 'dollar', 'two', 'tramp', 'tramp_offset', 'fall')
JUNK = ('pad', 'rows', 'dead', 'reserve', 'label', 'dead')
LabelsDict = Dict[str, int]


@dataclass
class Junk:
    """code after a block's exit, never run"""

    kind: str  # one of JUNK
    size: int  # a pad's alignment
    count: int  # rows, or a reserve's ops
    cell: int  # the cell a dead table is armed through


@dataclass
class Block:
    body: str  # one of BODIES
    cells: Tuple[int, int]  # the cells its `show`s dispatch through
    exit: str  # one of EXIT_FORMS
    junk: List[Junk]
    picks: Tuple[float, ...]  # which labels its exit and its distance are written from


def _random_block(rng: random.Random, cells: int) -> Block:
    junk = [
        Junk(rng.choice(JUNK), rng.choice([1, 2, 4, 8, 16]), rng.randint(1, 3), rng.randrange(cells))
        for _ in range(rng.randint(0, 2))
    ]
    return Block(
        rng.choice(BODIES),
        (rng.randrange(cells), rng.randrange(cells)),
        rng.choice(EXIT_FORMS),
        junk,
        tuple(rng.random() for _ in range(4)),
    )


def _offset(labels: LabelsDict, target: str, base: str) -> str:
    """`base` plus the constant that makes it `target`"""
    distance = labels[target] - labels[base]
    return f"{base} {'+' if distance >= 0 else '-'} {hex(abs(distance))}"


class SegmentsProgram:
    """a random program of blocks over several segments (see the module docstring)"""

    def __init__(self, rng: random.Random, memory_width: int):
        self.blocks = [_random_block(rng, 3) for _ in range(rng.randint(3, 8))]
        self.cells = [rng.randrange(4) for _ in range(3)]
        spacing = min(0x40000, 1 << (memory_width - 3))  # every segment lies below half the memory
        dw = 2 * memory_width
        later = [spacing * k + rng.randrange(64) * dw * rng.choice([1, 4]) for k in range(1, rng.randint(1, 4))]
        rng.shuffle(later)
        self.segments = [0] + later
        self.layout: List[List[int]] = [[] for _ in self.segments]  # each segment's blocks, in order
        for index in rng.sample(range(len(self.blocks)), len(self.blocks)):
            self.layout[rng.randrange(len(self.segments))].append(index)
        self.data_segment = rng.randrange(len(self.segments))
        self.names: List[str] = []  # the labels the last text() declared, that an exit may be written from
        self._bases: List[str] = []

    def text(self, labels: Optional[LabelsDict] = None) -> str:
        """Return the program. With `labels` (of the program text() returned before), each exit in its form."""
        self._bases = [] if labels is None else [name for name in self.names if name in labels]
        self.names = []
        lines = ['startup', '    ;B0']
        for segment, address in enumerate(self.segments):
            if segment:
                lines.append(f'segment {hex(address)}')
            for position, index in enumerate(self.layout[segment]):
                lines += self._block(segment, position, index, labels)
            if segment == self.data_segment:
                lines += self._data()
        return '\n'.join(lines) + '\n'

    def _block(self, segment: int, position: int, index: int, labels: Optional[LabelsDict]) -> List[str]:
        block = self.blocks[index]
        self.names.append(f'B{index}')
        lines = [f'B{index}:', f'    outc {65 + index}'] + self._body(block, labels)
        if index == len(self.blocks) - 1:
            return lines + ["    outc '.'", '    halt']
        blocks = self.layout[segment]
        if block.exit == 'fall' and position + 1 < len(blocks) and blocks[position + 1] == index + 1:
            return lines  # it falls through to the next block
        return lines + self._exit(index, block, labels) + self._junk(index, block)

    def _pick(self, block: Block, which: int) -> str:
        return self._bases[int(block.picks[which] * len(self._bases))]

    def _body(self, block: Block, labels: Optional[LabelsDict]) -> List[str]:
        if block.body in ('show', 'show2'):
            return [f'    show x{cell}' for cell in block.cells[: 1 if block.body == 'show' else 2]]
        if block.body == 'dist':
            if labels is None:
                return ["    outc 'a'"]
            return [f"    outc 'a' + ((({self._pick(block, 2)} - {self._pick(block, 3)}) / dw) & 7)"]
        return []

    def _exit(self, index: int, block: Block, labels: Optional[LabelsDict]) -> List[str]:
        """the op that goes on to block index+1"""
        target = f'B{index + 1}'
        if block.exit == 'dollar':
            self.names.append(f'H{index}')
            if labels is None:
                return [f'    ;{target}', f'H{index}:']
            distance = labels[target] - labels[f'H{index}']
            return [f"    ;$ {'+' if distance >= 0 else '-'} {hex(abs(distance))}", f'H{index}:']
        if block.exit in ('tramp', 'tramp_offset'):
            value = target if labels is None or block.exit == 'tramp' else _offset(labels, target, self._pick(block, 1))
            return [f'    wflip j{index}+w, {value}, j{index}']
        if labels is None or block.exit in ('label', 'fall'):
            return [f'    ;{target}']
        if block.exit == 'offset':
            return [f'    ;{_offset(labels, target, self._pick(block, 0))}']
        first, second, third = (self._pick(block, which) for which in range(3))
        distance = labels[target] - (labels[first] + labels[second] - labels[third])
        return [f"    ;{first} + ({second} - {third}) {'+' if distance >= 0 else '-'} {hex(abs(distance))}"]

    def _junk(self, index: int, block: Block) -> List[str]:
        lines = []
        for number, junk in enumerate(block.junk):
            tag = f'J{index}_{number}'
            if junk.kind == 'pad':
                lines.append(f'    pad {junk.size}')
            elif junk.kind == 'reserve':
                lines.append(f'    reserve {junk.count}*dw')
            else:
                self.names.append(tag)
                lines += [f'{tag}:'] + self._junk_ops(tag, junk)
        return lines

    @staticmethod
    def _junk_ops(tag: str, junk: Junk) -> List[str]:
        if junk.kind == 'rows':
            return ['    ;0'] * junk.count
        if junk.kind == 'dead':
            pad = min(junk.size, 4) if junk.size > 1 else 4
            table = f'    my.__relocatable__.table D{tag}, 0, 0, 0, 0'
            return [f'    pad {pad}', table, f'    wflip x{junk.cell}+w, D{tag}']
        return ['    ;0']

    def _data(self) -> List[str]:
        """the cells, and the jump words the wflip exits retarget"""
        self.names += [f'x{cell}' for cell in range(len(self.cells))]
        lines = [f'x{cell}: cell {value}' for cell, value in enumerate(self.cells)]
        return lines + [f'j{i}: ;0' for i, block in enumerate(self.blocks) if block.exit in ('tramp', 'tramp_offset')]


def pools(memory_width: int) -> Dict[str, Callable[[], BlockPool]]:
    """name -> a factory: fj --pool-tables's pool, one that pins every word, one based at half the memory, one with
    tiny slots, and one with spread blocks"""
    half = 1 << (memory_width - 1)
    return {
        'cli': lambda: BlockPool(memory_width),
        'pin_all': lambda: BlockPool(memory_width, pin_all_but=[]),
        'half': lambda: BlockPool(memory_width, half),
        'narrow': lambda: BlockPool(memory_width, max_slot_ops=2),
        'spread': lambda: BlockPool(memory_width, half, spread_factor=2, spread_min_tables=1),
    }


def _assemble(files: List[Path], fjm: Path, memory_width: int, pool: Optional[BlockPool] = None) -> LabelsDict:
    return assemble(files, fjm, memory_width=memory_width, use_stl=False, show_progress=False, table_pool=pool)


def _plain_build(program: SegmentsProgram, files: List[Path], plain: Path, memory_width: int) -> None:
    """Write and assemble the program without a pool; skip the case if it does not assemble the same both times."""
    try:
        files[-1].write_text(program.text())
        labels = _assemble(files, plain, memory_width)
        files[-1].write_text(program.text(labels))
        again = _assemble(files, plain, memory_width)
    except FlipJumpException as refused:
        pytest.skip(f'the plain build is refused: {str(refused)[:100]}')
    if any(labels[name] != again[name] for name in program.names):
        pytest.skip('the jumps in their forms changed the layout')


def segments_fuzz_case(seed: int, memory_width: int, scratch: Path, timeout: float = 30.0) -> List[str]:
    """the findings of one random program: a pooled run that differs from the plain one, and a refusal that is no
    table-placement refusal. [] when every pool agrees or refuses; the case is skipped if the plain build fails."""
    program = SegmentsProgram(random.Random(seed), memory_width)  # nosec B311 - deterministic test data
    scaffold, source, plain = scratch / 'scaffold.fj', scratch / f'segments_{seed}.fj', scratch / 'plain.fjm'
    scaffold.write_text(SCAFFOLD)
    files = [scaffold, source]
    _plain_build(program, files, plain, memory_width)
    expected = run(plain, timeout)
    if expected[1] != 'looping':
        pytest.skip(f'{seed} w={memory_width}: the plain run ends by {expected[1]} - inconclusive')
    findings: List[str] = []
    for name, make in pools(memory_width).items():
        pooled = scratch / f'{name}.fjm'
        try:
            _assemble(files, pooled, memory_width, make())
        except FlipJumpException as refused:
            if 'table-placement' not in str(refused):
                findings.append(f'{seed} w={memory_width} {name}: refused with no reason: {str(refused)[:200]}')
            continue
        if run(pooled, timeout) != expected:
            findings.append(f'{seed} w={memory_width} {name}: the pooled run differs from the plain one')
    return findings
