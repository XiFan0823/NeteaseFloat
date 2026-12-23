"""Windows can report a handled COM disconnect on any thread.

Run in a fresh process so real faulthandler registration cannot affect the
test runner. No player, audio device, desktop input or external COM server.
"""
import ctypes
import faulthandler
from pathlib import Path
import subprocess
import sys
import tempfile
import threading


def exercise(directory):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from nf.crash_log import install_crash_logging
    from PySide6.QtCore import QCoreApplication, QTimer

    app = QCoreApplication([])
    install_crash_logging(directory)
    assert faulthandler.is_enabled()
    native = directory / "native-crash.log"
    disconnect = ctypes.WinDLL("kernel32").RaiseException
    disconnect.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    disconnect.restype = None
    code = 0x80010108  # RPC_E_DISCONNECTED

    def handled_disconnect():
        try:
            disconnect(code, 0, 0, None)
        except OSError as exc:
            assert exc.winerror & 0xffffffff == code
        else:
            raise AssertionError("The diagnostic handler swallowed a Windows exception")

    ready = threading.Event()
    stop = threading.Event()

    def unrelated_worker():
        ready.set()
        stop.wait(10)

    worker = threading.Thread(target=unrelated_worker)
    worker.start()
    try:
        assert ready.wait(3)
        handled_disconnect()
        first = native.read_bytes()
        assert b"0x80010108" in first and b"handled_disconnect" in first
        assert b"unrelated_worker" not in first, "native exception inspected an unrelated thread"

        # Exercise delivery while Qt is dispatching, then verify the event loop
        # gets through the following callbacks. Never cause an access violation.
        done = []
        def again():
            handled_disconnect()
            done.append(True)
            if len(done) == 128:
                app.quit()
            else:
                QTimer.singleShot(0, again)
        QTimer.singleShot(0, again)
        QTimer.singleShot(5000, app.quit)
        app.exec()
        assert len(done) == 128
        trace = native.read_bytes()
        assert trace.count(b"0x80010108") == 129
        assert b"unrelated_worker" not in trace
        print("PASS 129 handled disconnects, Qt active, no unrelated stacks")
    finally:
        stop.set()
        worker.join(3)
        faulthandler.disable()


if __name__ == "__main__":
    if sys.platform != "win32":
        print("SKIP Windows SEH test")
    elif len(sys.argv) == 3 and sys.argv[1] == "--child":
        exercise(Path(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()),
                            "--child", tmp], timeout=15, check=True)
