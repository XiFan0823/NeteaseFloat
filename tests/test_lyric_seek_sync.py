"""A backward seek replaces the visible cue even during a lyric transition."""
import os
from copy import copy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
home = TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = home.name

from PySide6.QtWidgets import QApplication

from nf.config import CONFIG
from nf.ui import motion
from nf.netease import Lyrics, SongInfo
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import Snapshot, State, SyncEngine


def check_clock_acquisition(engine, window) -> None:
    """A cold attach and a clock correction settle, while adjacent lyrics still push."""
    lines = [(0.0, "first"), (3.0, "second"), (4.0, "third"), (5.0, "fourth")]
    sample = Snapshot(state=State.READY, song_id=456, name="Clock test",
                      is_playing=True, index=0, lines=lines, position_ready=False)
    engine.snapshot = lambda: copy(sample)

    window.refresh_from_engine()
    assert window._lyric_pair_now() == ("", "")
    assert window._island_lyric_text(window._snap) == "Clock test"
    assert not window._lyric_win.isVisible()

    # The playhead can arrive before the timed text. Retain the correction
    # until both surfaces can actually display the selected line.
    sample.state = State.RESOLVING
    sample.lines = []
    sample.position_ready = True
    sample.position_revision = 1
    window.refresh_from_engine()
    assert window._lyric_clock_revision == window._lyric_window_clock_revision == 0

    sample.state = State.READY
    sample.lines = lines
    sample.position = 3.3
    sample.index = 1
    window.refresh_from_engine()
    lyrics = window._lyric_win
    assert lyrics.isVisible() and lyrics._cue == (456, 1)
    assert lyrics._line1 == "second" and not lyrics._anim_active
    assert window._island_scroll == 0.0

    sample.position = 4.3
    sample.index = 2
    window._tick()
    assert lyrics._cue == (456, 2) and lyrics._anim_active
    assert window._anim_t < 1.0

    # One forward cue could be mistaken for ordinary motion without a clock
    # revision, including when the previous line is still entering.
    sample.position = 5.2
    sample.index = 3
    sample.position_revision = 2
    window._tick()
    assert lyrics._cue == (456, 3) and not lyrics._anim_active
    assert lyrics._pending_pair is None and lyrics._line1 == "fourth"
    assert window._anim_t == 1.0 and window._island_scroll == 0.0

    # An expanded panel hides the independent window. Its last visible line
    # cannot be used to freeze the clock after a seek within the open panel.
    window._expanded = True
    sample.position = 3.4
    sample.index = 1
    sample.position_revision += 1
    window.refresh_from_engine()
    assert not lyrics.isVisible() and lyrics._cue == (456, 3)
    sample.is_playing = False
    window.refresh_from_engine()
    assert window._snap.index == 1, "pausing in the panel restored the hidden window's old cue"
    window._expanded = False
    window.refresh_from_engine()
    assert lyrics._cue == (456, 1) and lyrics._line1 == "second"

    # Seek back before the first timestamp. Keep the original intro preview
    # for a fresh song, but never promote an unheard line to current on seek.
    sample.song_id = 789
    sample.name = "Long intro"
    sample.lines = [(12., "first vocal"), (20., "next vocal")]
    sample.position = 0.
    sample.index = -1
    sample.is_playing = True
    window.refresh_from_engine()
    assert window._lyric_pair_now()[0] == "first vocal" and window._snap.index == -1
    sample.position = 21.
    sample.index = 1
    window.refresh_from_engine()
    sample.position = .15
    sample.index = -1
    sample.position_revision += 1
    window.refresh_from_engine()
    assert window._snap.index == -1 and window._lyric_pair_now() == ("", "")
    assert window._island_lyric_text(window._snap) == sample.name
    assert not lyrics.isVisible() and lyrics._cue is None and lyrics._pending_pair is None
    sample.position = 11.99
    window._tick()
    assert not lyrics.isVisible()
    sample.position = 12.
    sample.index = 0
    window._tick()
    assert lyrics.isVisible() and lyrics._cue == (789, 0) and lyrics._line1 == "first vocal"


def main() -> None:
    app = QApplication([])
    CONFIG.set("lyric.enabled", True, save=False)
    CONFIG.set("behavior.lyric_offset_ms", 0, save=False)
    engine = SyncEngine()
    engine._nstate = False
    engine.song = SongInfo(song_id=123, name="Test", duration_ms=100000)
    engine.lyrics = Lyrics(song_id=123, lines=[(0., "first"), (3., "second"),
                                             (6., "third"), (9., "fourth")])
    engine.state = State.READY
    engine._is_playing = False
    engine._rate = 0.
    engine._reanchor(6.5)
    engine._index = 2
    window = Overlay(engine)
    window._poll_timer.stop()
    window._config_show = True
    try:
        window.show()
        window.refresh_from_engine()
        lyrics = window._lyric_win
        assert lyrics is not None and lyrics._cue == (123, 2)
        lyrics._last_anim_at = motion.now()

        # A redraw of the old snapshot races a position read from the new seek.
        engine._reanchor(.5)
        window._sync_lyric_window()
        assert lyrics._cue == (123, 2)
        engine._index = engine.current_index()
        window.refresh_from_engine()
        assert lyrics._cue == (123, 0)
        assert lyrics._line1 == "first" and not lyrics._anim_active

        check_clock_acquisition(engine, window)
    finally:
        window.release_resources()
        engine.close()
        app.quit()


if __name__ == "__main__":
    main()
    print("PASS cue timing, clock correction, pause after panel seek, and seeking into the intro")
