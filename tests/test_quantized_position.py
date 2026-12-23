"""A second-quantized slider must not move the lyric clock backwards."""
from __future__ import annotations

import math
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import ncm_console, netease_state


class Source:
    sample = None

    def state(self):
        return self.sample


src = Source()
clock = [0.0]
reader = netease_state.NcmPlayState(lambda playing: None)

with patch.object(ncm_console, "console", lambda: src), \
     patch.object(netease_state.time, "monotonic", lambda: clock[0]):
    positions = []
    for step in range(100):
        clock[0] = step * 0.15
        actual = 3.4 + clock[0]
        src.sample = {"id": 101, "positionMs": int((3.4 + math.floor(clock[0])) * 1000),
                      "durationMs": 100000, "playing": True}
        assert reader._refresh()
        positions.append(reader.position())
    assert all(b >= a for a, b in zip(positions, positions[1:])), positions
    assert max(b - a for a, b in zip(positions, positions[1:])) < 0.25
    assert abs(positions[-1] - actual) < 0.25, (positions[-1], actual)

    src.sample = {"id": 102, "positionMs": 0,
                  "durationMs": 100000, "playing": True}
    reader._refresh()
    assert reader.position() < 1, "track change did not reset the clock"

    clock[0] += 0.15
    src.sample = {"id": 102, "positionMs": 45000,
                  "durationMs": 100000, "playing": True}
    reader._refresh()
    assert 45 <= reader.position() <= 46, "seek did not reset the clock"

    src.sample["playing"] = False
    reader._refresh()
    frozen = reader.position()
    clock[0] += 2
    assert math.isclose(reader.position(), frozen), "pause did not freeze the clock"

print("PASS quantized position is continuous; track/seek/pause reanchor")
