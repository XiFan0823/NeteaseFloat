"""Bounded background asset work. Superseded pending jobs are never replayed."""
import logging
import threading


class LatestWork:
    def __init__(self, workers=4, name='nf-assets'):
        self._workers = workers
        self._name = name
        self._condition = threading.Condition()
        self._pending = {}
        self._threads = []
        self._closed = False

    def submit(self, kind, callback):
        with self._condition:
            if self._closed:
                return
            self._pending[kind] = callback
            if not self._threads:
                for i in range(self._workers):
                    thread = threading.Thread(target=self._run, daemon=True,
                                              name=f'{self._name}-{i}')
                    thread.start()
                    self._threads.append(thread)
            self._condition.notify()

    def discard_pending(self):
        with self._condition:
            self._pending.clear()

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending)
                if self._closed:
                    return
                kind = next(iter(self._pending))
                callback = self._pending.pop(kind)
            try:
                callback()
            except Exception:
                logging.getLogger(__name__).exception('歌曲资源加载失败')

    def close(self):
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._condition.notify_all()
