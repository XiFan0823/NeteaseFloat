"""Read only NetEase's render sessions when its hidden playback controls go stale."""
from __future__ import annotations

from typing import NamedTuple

# NetEase can close one render session before opening the next track's stream.
INACTIVE_CONFIRM_SECONDS = .65
# A zero-filled stream on Windows can meter at ~1e-9. This is still
# well below a single 24-bit PCM step, even for very quiet music.
SILENCE_FLOOR = 1.e-8


class SessionSample(NamedTuple):
    active: bool
    peak: float | None
    muted: bool


class RenderSessions:
    """The UIA worker owns the WASAPI interfaces and periodically rediscovers devices."""

    def __init__(self):
        self._sessions = []
        self._session_ids = []
        self.sample_sources = frozenset()
        self._next_discovery = 0.
        self._input_at = float('-inf')
        self.sample_window = (float('-inf'), float('-inf'))
        self._sample = None
        self._inactive_at = None

    def close(self) -> None:
        """Drop the COM session interfaces on the worker that acquired them."""
        self._sessions.clear()
        self._session_ids.clear()
        self.sample_sources = frozenset()
        self._sample = None

    @staticmethod
    def _instance_id(stream):
        # COM wrappers change on every enumeration. An instance ID survives
        # that refresh, but not moving the player onto a different endpoint.
        try:
            return stream.GetSessionInstanceIdentifier() or object()
        except Exception:
            # An unplugged stream cannot establish continuity across scans.
            return object()

    @staticmethod
    def _muted(volume):
        return bool(volume.GetMute()) or volume.GetMasterVolume() <= 0.

    def _discover(self):
        from comtypes import CLSCTX_ALL, COMError
        from pycaw.api.audioclient import ISimpleAudioVolume
        from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
        from pycaw.api.endpointvolume import IAudioMeterInformation
        from pycaw.constants import DEVICE_STATE, EDataFlow
        from pycaw.pycaw import AudioUtilities
        from . import win32_api

        pids = win32_api.interactive_netease_pids()
        if not pids:
            return []
        result = []
        devices = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(
            EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value)
        for index in range(devices.GetCount()):
            try:
                device = devices.Item(index)
                manager = device.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
                sessions = manager.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
                count = sessions.GetCount()
            except (OSError, ValueError, COMError):
                continue
            for stream_index in range(count):
                try:
                    stream = sessions.GetSession(stream_index).QueryInterface(IAudioSessionControl2)
                    if stream.GetProcessId() in pids:
                        result.append((stream, stream.QueryInterface(IAudioMeterInformation),
                                       stream.QueryInterface(ISimpleAudioVolume)))
                except (OSError, ValueError, COMError):
                    continue
        return result

    def note_input(self, when: float) -> None:
        self._input_at = max(self._input_at, when)

    def sample(self, now: float) -> SessionSample | None:
        last = self.sample_window[1]
        interval = .025 if 0 <= now - self._input_at <= 1.5 else .09
        if now - last < interval and not last < self._input_at <= now:
            return self._sample
        previous_sources = self.sample_sources
        self.sample_window = (last if self._sample is not None else now, now)
        self._sample = None
        self.sample_sources = frozenset()
        try:
            if now >= self._next_discovery:
                self._sessions = self._discover()
                self._session_ids = [self._instance_id(s) for s, _, _ in self._sessions]
                self._next_discovery = now + (1.5 if self._sessions else .45)
            active = []
            inactive = []
            for sid, (stream, meter, volume) in zip(self._session_ids, self._sessions):
                try:
                    state = stream.GetState()
                    if state == 0:  # AudioSessionStateInactive; expired is distinct.
                        # An already-muted stream restarting is different from
                        # a device opening and changing mute at the same time.
                        try:
                            muted = self._muted(volume)
                        except Exception:
                            muted = None
                        inactive.append((sid, muted))
                    elif state == 1:
                        active.append((sid, float(meter.GetPeakValue()), self._muted(volume)))
                except Exception:
                    # An unplugged endpoint must not hide the other outputs.
                    self._next_discovery = min(self._next_discovery, now + .45)
            if active:
                # Only streams contributing a peak can corroborate it on the
                # next read. Do not pool clicks from two coexisting outputs.
                sounding = frozenset((sid, muted) for sid, peak, muted in active
                                     if peak > SILENCE_FLOOR)
                self.sample_sources = sounding or frozenset((sid, mute) for sid, _, mute in active)
                self._sample = SessionSample(True, max(peak for _, peak, _ in active),
                                             all(muted for _, _, muted in active))
            elif inactive:
                self.sample_sources = frozenset(inactive)
                self._sample = SessionSample(False, None, False)
                if self._inactive_at is None:
                    self._inactive_at = now
                # A cached, closed stream cannot reveal its replacement. During
                # the handoff, rediscover across devices before confirming idle.
                delay = .16 if now - self._inactive_at < INACTIVE_CONFIRM_SECONDS else .65
                self._next_discovery = min(self._next_discovery, now + delay)
        except Exception:
            # A device switch can disconnect all cached COM interfaces.
            self._sessions = []
            self._session_ids = []
            self._next_discovery = now + .45
        if self._sample is None or self._sample.active:
            self._inactive_at = None
        if previous_sources != self.sample_sources:
            self.sample_window = now, now
        return self._sample


class BackgroundPlayback:
    """An active, silent WASAPI stream can mean music, mute, or paused audio."""

    def __init__(self):
        self._confirmed = None
        self._active = None
        self._paused_sources = None
        self._resume_peak = None
        self._request = None
        self._handled = None
        self._quiet_since = None
        self._quiet_edge = None
        self._last_audible = float('-inf')
        self._media_key = None
        self._inactive_since = None
        self._inactive_edge = None
        self._last_observed_at = None
        self.settling_audio_transition = False
        self.transition: tuple[bool, float] | None = None

    def _confirm(self, playing: bool, observed_at: float, *, sources=None) -> bool:
        # Keep the time of the edge, even when later reads confirm it again.
        if self.transition is None or self.transition[0] != playing:
            self.transition = playing, observed_at
        self._confirmed = playing
        if playing:
            self._paused_sources = None
        elif not self._paused_sources:
            self._paused_sources = sources
        self._resume_peak = None
        return playing

    @property
    def last_audible_at(self) -> float:
        return self._last_audible

    @property
    def hold_since(self) -> float | None:
        return self._inactive_edge if self.settling_audio_transition else None

    def command(self, playing: bool, now: float) -> None:
        # One immutable handoff from the command thread to the polling thread.
        self._request = (playing, now)

    def media_key(self, when: float) -> None:
        # A physical key may target another player. It never changes state
        # unless a previously audible NetEase stream also falls silent.
        recent_sound = when - .65 <= self._last_audible <= when
        self._media_key = when if self._confirmed is True and recent_sound else None

    def visible(self, playing: bool) -> None:
        self.transition = None
        self._confirmed = playing
        self._active = None
        self._paused_sources = None if playing else frozenset()
        self._resume_peak = None
        self._quiet_since = None
        self._last_audible = float('-inf')
        self._media_key = None
        self._inactive_since = self._last_observed_at = None
        self.settling_audio_transition = False
        if self._request is not None and self._request[0] == playing:
            self._handled = self._request

    def observe(self, sample: SessionSample | None, now: float, sample_window=None,
                *, sources=None) -> bool | None:
        request = self._request
        sampled_at = edge_at = now
        metered = isinstance(sample_window, tuple) and 0 <= now - sample_window[1] < .2
        if metered:
            previous, sampled_at = sample_window
            # The change happened between two meter reads. Only interpolate
            # across an uninterrupted polling interval on the same output.
            edge_at = (previous + sampled_at) * .5 if 0 <= sampled_at - previous <= .15 else sampled_at
        if sample is None:
            self.transition = None
            self._paused_sources = frozenset()
            self._resume_peak = None
            self._active = self._confirmed = self._quiet_since = None
            self._last_audible = float('-inf')
            self._media_key = None
            self._inactive_since = self._last_observed_at = None
            self.settling_audio_transition = False
            return None
        started = sample.active and self._active is False
        if sample.active:
            self._inactive_since = None
            self.settling_audio_transition = False
        else:
            self._resume_peak = None
            if (self._inactive_since is None or self._last_observed_at is None
                    or now - self._last_observed_at > 1.):
                self._inactive_since = now
                self._inactive_edge = edge_at
                self.settling_audio_transition = (
                    self._confirmed is True or
                    (self._active is True and self._last_audible >= now - 2.))
            if now - self._inactive_since < INACTIVE_CONFIRM_SECONDS:
                self._last_observed_at = now
                self._quiet_since = None
                return None
            self.settling_audio_transition = False
        self._last_observed_at = now
        self._active = sample.active
        audible = sample.active and sample.peak is not None and sample.peak > SILENCE_FLOOR
        quiet = sample.active and sample.peak is not None and 0. <= sample.peak <= SILENCE_FLOOR
        replaced = (sources is not None and self._paused_sources is not None
                    and sources != self._paused_sources)
        requested = (request is not None and request is not self._handled
                     and 0. <= now - request[1] <= 1.5)
        verify_resume = replaced or (metered and bool(sources) and self._confirmed is False)
        if audible and verify_resume and not requested and self._confirmed is not True:
            # Endpoint setup can leave a single peak. Confirm on two distinct
            # hardware reads, never on two returns of the same cached sample.
            first = self._resume_peak
            if first is None or first[0].isdisjoint(sources) or sampled_at - first[1] > .35:
                self._resume_peak = sources, sampled_at, edge_at
                return self._confirmed
            if sampled_at <= first[1]:
                return self._confirmed
            edge_at = first[2]
        self._resume_peak = None
        if audible:
            self._last_audible = sampled_at
        if sample.muted or not quiet:
            self._quiet_since = None
        elif self._quiet_since is None:
            self._quiet_since = sampled_at
            self._quiet_edge = edge_at

        if request is not None and request is not self._handled:
            want, sent = request
            self._confirmed = None
            if now - sent <= 1.5:
                quiet_after_pause = (self._quiet_since is not None
                                     and self._last_audible >= sent - 2.
                                     and now - max(sent, self._quiet_since) >= .22)
                confirmed = ((audible or started) if want else
                             (not sample.active or quiet_after_pause))
                if not confirmed:
                    return None
                self._handled = request
                if want:
                    return self._confirm(True, max(sent, edge_at))
                edge = self._quiet_edge if sample.active else self._inactive_edge
                return self._confirm(False, max(sent, edge), sources=sources)
            self._handled = request
        hint = self._media_key
        if (hint is not None and 0. <= now - hint <= 1.65
                and self._quiet_since is not None and self._quiet_since >= hint - .10
                and now - max(hint, self._quiet_since) >= .45):
            self._confirm(False, max(hint, self._quiet_edge), sources=sources)
            if self._media_key == hint:
                self._media_key = None
        if not sample.active:
            self._confirm(False, self._inactive_edge, sources=sources)
        # Opening an output is not playback. Preserve external muted resume
        # only for the same previously idle stream, not a new Bluetooth route.
        elif audible or (started and sample.muted and not replaced):
            self._confirm(True, edge_at)
        return self._confirmed
