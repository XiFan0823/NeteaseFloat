"""Record thread stacks once per prolonged GUI stall; never touch widgets off-thread."""
import logging
import sys
import threading
import time
import traceback
from PySide6.QtCore import QTimer

log = logging.getLogger(__name__)


class UiWatchdog:
    def __init__(self, parent, path):
        self.path = path
        self.last_beat = time.monotonic()
        self._stop = threading.Event()
        self.timer = QTimer(parent)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self._beat)
        self.timer.start()
        threading.Thread(target=self._run, name='nf-ui-watchdog', daemon=True).start()

    def _beat(self):
        self.last_beat = time.monotonic()

    def _run(self):
        reported = False
        while not self._stop.wait(1):
            age = time.monotonic() - self.last_beat
            if age < 3:
                reported = False
                continue
            if reported:
                continue
            reported = True
            try:
                parts = [f'GUI stalled for {age:.1f}s at {time.ctime()}\n']
                names = {t.ident: t.name for t in threading.enumerate()}
                for tid, frame in sys._current_frames().items():
                    parts.append(f'\nThread {tid}: {names.get(tid, "unknown")}\n')
                    parts.extend(traceback.format_stack(frame, limit=35))
                # Overwrite the most recent incident; no unbounded diagnostic log.
                self.path.write_text(''.join(parts), encoding='utf-8')
                log.warning('界面超过3秒未响应，线程记录已写入 %s', self.path)
            except Exception:
                log.exception('记录界面卡顿失败')

    def close(self):
        self.timer.stop()
        self._stop.set()
