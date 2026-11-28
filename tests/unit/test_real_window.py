"""
unit-tests for the interactive window on the system's own video driver. The other window tests (test_screen_window.py)
use SDL's dummy driver, which opens no window.

pinned: a real window opens, shows a frame, delivers a key and closes, and `fj --io pc` runs a screen program on it.

They open a window on the desktop, so they run only when FLIPJUMP_REAL_WINDOW_TESTS is set. CI sets it, on Linux
(under xvfb), Windows and macOS.
"""

import os
from pathlib import Path
from typing import Iterator

import pytest

pygame = pytest.importorskip('pygame')

from flipjump import assemble_run_according_to_cmd_line_args  # noqa: E402
from flipjump.interpreter.io_devices.pygame_window import PcIO  # noqa: E402
from flipjump.interpreter.io_devices.ScreenIO import XTERM256  # noqa: E402
from tests.unit import screen_stream as ss  # noqa: E402
from tests.unit.test_devices_e2e import SCREEN_PROGRAM  # noqa: E402
from tests.unit.test_screen_window import painted, post_key  # noqa: E402
from tests.unit.unit_utils import assemble_to_path  # noqa: E402

pytestmark = pytest.mark.skipif(
    not os.environ.get('FLIPJUMP_REAL_WINDOW_TESTS'), reason='it opens a real window: set FLIPJUMP_REAL_WINDOW_TESTS=1'
)

WIDTH, HEIGHT = 64, 48


@pytest.fixture(autouse=True)
def the_systems_video_driver(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv('SDL_VIDEODRIVER', raising=False)
    yield
    pygame.quit()


def test_a_real_window_shows_a_frame_delivers_a_key_and_closes() -> None:
    pc = PcIO.interactive()
    pixels = [(x + 3 * y) % 256 for y in range(HEIGHT) for x in range(WIDTH)]
    ss.feed(pc, ss.init_screen(WIDTH, HEIGHT, 8) + ss.draw_raw(pixels, 8) + ss.PRESENT)
    assert pygame.display.get_driver() != 'dummy'
    assert pygame.display.get_surface().get_size() == (WIDTH, HEIGHT)
    assert pygame.display.get_caption()[0] == 'FlipJump'
    assert painted() == [XTERM256[pixel] for pixel in pixels]

    post_key(pygame.K_a)
    assert sum(int(pc.read_bit()) << i for i in range(4)) == 0x9  # status: a key went down
    assert sum(int(pc.read_bit()) << i for i in range(8)) == ord('a')

    pc.close()
    assert not pygame.display.get_init()


def test_fj_runs_a_screen_program_on_a_real_window(tmp_path: Path) -> None:
    fjm_path = assemble_to_path(SCREEN_PROGRAM, tmp_path, use_stl=True)
    assemble_run_according_to_cmd_line_args(cmd_line_args=['--run', '-s', '--io', 'pc', str(fjm_path)])
    assert not pygame.display.get_init()  # the run closed its window
