"""Commit the expanded panel's seek through the background NetEase service."""
import time
from dataclasses import dataclass
from math import isfinite

from . import ncm_boot, ncm_console


def _same_track(state, title, artist, song_id):
    if not state:
        return False
    if state.get('id') and song_id:
        return str(state['id']) == str(song_id)
    return bool(title) and (state.get('title'), state.get('artist')) == (title, artist)


@dataclass(frozen=True, slots=True)
class SeekReceipt:
    position: float
    observed_at: float
    playing: bool


def seek_with_receipt(title: str, artist: str, song_id, position: float,
                      duration: float) -> SeekReceipt | None:
    """Read the client's actual playhead and its observation time as one sample."""
    if not (isfinite(duration) and 0 <= position <= duration and duration > 0) or not ncm_boot.port_open():
        return None
    console = ncm_console.console()
    if not _same_track(console.state(timeout=.65), title, artist, song_id):
        return None
    started = time.monotonic()
    if not console.control('seek', round(position * 1000)):
        return None
    # Delivery only means the client received a click. Confirm against its
    # own playhead, which some versions expose in whole seconds.
    requested_at = time.monotonic()
    deadline = requested_at + .85
    while True:
        state = console.state(timeout=.45)
        received_at = time.monotonic()
        if state:
            if not _same_track(state, title, artist, song_id):
                return None
            sample = state.get('positionMs')
            # Older bridges use zero as a placeholder for a missing slider.
            # Positive samples are unambiguous on those versions; a genuine
            # zero is accepted from versions that report the slider's presence.
            known = state.get('positionKnown', sample != 0)
            if known and type(sample) in (int, float) and isfinite(sample) and sample >= 0:
                observed_at = ncm_console.observed_monotonic(state.get('observedAt'), requested_at, received_at)
                playing = bool(state.get('playing'))
                elapsed = max(0., observed_at - started) if playing else 0.
                # Some client builds report thousandths of the whole track.
                # Accept that measured step, but keep returning the actual
                # playhead so the panel and lyrics stay on the client clock.
                slider_step = min(.75, duration / 1000.)
                tolerance = .999 if sample % 1000 == 0 else max(.12, slider_step)
                seconds = sample / 1000.0
                if position - tolerance <= seconds <= position + elapsed + tolerance:
                    return SeekReceipt(seconds, observed_at, playing)
        if received_at >= deadline:
            return None
        time.sleep(.06)
        requested_at = time.monotonic()


def seek(source, title: str, artist: str, song_id, position: float, duration: float) -> float | None:
    """Seconds-only interface for existing callers."""
    receipt = seek_with_receipt(title, artist, song_id, position, duration)
    if receipt is None:
        return None
    notify = getattr(source, 'note_seek_request', None)
    if callable(notify):
        notify(receipt.position, song_id)
    return receipt.position
