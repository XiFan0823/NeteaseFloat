"""GUI callback exceptions and background thread exceptions reach app logging."""
import io
import logging
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import crash_log

with tempfile.TemporaryDirectory() as tmp:
    directory = Path(tmp)
    (directory / 'native-crash.log').write_bytes(b'x' * (256 * 1024 + 1))
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    crash_log.log.addHandler(handler)
    before, before_thread = sys.excepthook, threading.excepthook
    try:
        with patch.object(crash_log.faulthandler, 'enable') as enable, patch.object(sys, 'stderr', None):
            crash_log.install_crash_logging(directory)
            crash_log.install_crash_logging(directory)
            enable.assert_called_once_with(file=crash_log._fault_file, all_threads=sys.platform != "win32")
            header = (directory / "native-crash.log").read_text("utf8")
            assert "pid=" in header and ("threads=current" if sys.platform == "win32" else "threads=all") in header
            assert (directory / 'native-crash.previous.log').stat().st_size > 256 * 1024
            try:
                raise ValueError('callback marker')
            except ValueError:
                sys.excepthook(*sys.exc_info())
            def failed_work():
                raise RuntimeError('worker marker')
            worker = threading.Thread(target=failed_work, name='test-worker')
            worker.start()
            worker.join()
            assert 'callback marker' in output.getvalue() and 'worker marker' in output.getvalue()
    finally:
        sys.excepthook, threading.excepthook = before, before_thread
        crash_log.log.removeHandler(handler)
        crash_log._fault_file.close()
print('PASS GUI errors, thread errors, bounded native-crash log, one-time installation')
