"""Bounded serial I/O worker; UI callers never wait for a player command."""
import logging
import threading
import time
from collections import deque

log = logging.getLogger(__name__)


class CommandQueue:
    def __init__(self, limit=32, max_age=3.0):
        self.limit, self.max_age = limit, max_age
        self._items = deque()
        self._condition = threading.Condition()
        self._thread = None
        self._closed = False
        self._last_overflow_log = 0.0

    def submit(self, callback, *, replace_key=None):
        with self._condition:
            if self._closed:
                return False
            # Keep the last drag in a burst, without skipping an intervening
            # pause or track change. Commands already in flight finish first.
            if replace_key is not None and self._items and self._items[-1][2] == replace_key:
                self._items[-1] = (time.monotonic(), callback, replace_key)
                return True
            if len(self._items) >= self.limit:
                now = time.monotonic()
                if now - self._last_overflow_log > 1.0:
                    log.warning('控制请求过密：队列已满，忽略本次请求')
                    self._last_overflow_log = now
                return False
            if self._thread is None:
                thread = threading.Thread(target=self._run, name='nf-commands', daemon=True)
                try:
                    thread.start()
                except RuntimeError:
                    log.exception('无法启动控制线程')
                    return False
                self._thread = thread
            self._items.append((time.monotonic(), callback, replace_key))
            self._condition.notify()
            return True

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._items)
                if self._closed:
                    return
                created, callback, _ = self._items.popleft()
            if time.monotonic() - created > self.max_age:
                log.warning('丢弃超时积压控制请求，避免恢复后继续连跳')
                continue
            try:
                callback()
            except Exception:
                log.exception('后台控制请求失败；继续处理后续请求')

    def close(self):
        with self._condition:
            self._closed = True
            self._items.clear()
            self._condition.notify_all()
