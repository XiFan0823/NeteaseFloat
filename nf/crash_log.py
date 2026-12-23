"""Keep Python callback errors and native crash stacks across GUI-only exits."""
from __future__ import annotations

import faulthandler
import logging
import os
import sys
import threading
import time
from pathlib import Path

from . import __version__

log = logging.getLogger(__name__)
_fault_file = None
_installed = False


def install_crash_logging(directory: Path) -> None:
    global _fault_file, _installed
    if _installed:
        return
    _installed = True
    try:
        path = directory / "native-crash.log"
        if path.exists() and path.stat().st_size > 256 * 1024:
            path.replace(directory / "native-crash.previous.log")
        # Windows dispatches handled COM disconnects (RPC_E_DISCONNECTED)
        # through this handler too, sometimes on a native thread without the
        # GIL. Walking other threads' changing Python frames here crashed
        # inside _Py_DumpTracebackThreads. UiWatchdog collects full stacks
        # from a regular Python thread on a genuine event-loop stall.
        all_threads = sys.platform != "win32"
        stream = path.open("ab", buffering=0)
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            scope = "all" if all_threads else "current"
            stream.write((f"\n--- {stamp} NeteaseFloat {__version__} "
                          f"pid={os.getpid()} threads={scope} ---\n").encode("utf-8"))
            faulthandler.enable(file=stream, all_threads=all_threads)
        except Exception:
            stream.close()
            raise
        _fault_file = stream
    except Exception:
        log.exception("无法启用崩溃记录")

    previous_hook = sys.excepthook
    def report(kind, value, tb):
        if not issubclass(kind, (KeyboardInterrupt, SystemExit)):
            log.error("界面回调发生未处理异常", exc_info=(kind, value, tb))
        if sys.stderr is not None:
            previous_hook(kind, value, tb)
    sys.excepthook = report

    previous_thread_hook = threading.excepthook
    def report_thread(args):
        if not issubclass(args.exc_type, (KeyboardInterrupt, SystemExit)):
            log.error("后台线程 %s 发生未处理异常", args.thread.name if args.thread else "unknown",
                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        if sys.stderr is not None:
            previous_thread_hook(args)
    threading.excepthook = report_thread
