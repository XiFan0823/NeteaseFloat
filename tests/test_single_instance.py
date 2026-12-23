"""Reject duplicate launches even when an older instance restricts mutex access."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if sys.platform != "win32":
    raise SystemExit("Windows named mutex test")


def child():
    from nf.app import _acquire_single_instance

    acquired = _acquire_single_instance(sys.argv[2])
    if acquired and sys.argv[1] == "--hold":
        Path(sys.argv[3]).touch()
        sys.stdin.read(1)
    return 0 if acquired else 1


class SingleInstanceTests(unittest.TestCase):
    def test_denied_access_does_not_start_a_duplicate(self):
        def deny(*args):
            ctypes.set_last_error(5)
            return None

        kernel = Mock()
        kernel.CreateMutexW.side_effect = deny
        kernel.CreateMutexExW.side_effect = deny
        with patch.object(ctypes, "WinDLL", return_value=kernel):
            self.assertFalse(app._acquire_single_instance())
        kernel.CreateMutexExW.assert_called_once_with(
            None, "Global\\NeteaseFloat_SingleInstance", 0, 0x00100000)
        kernel.CloseHandle.assert_not_called()

    def test_existing_handle_is_closed(self):
        def existing(*args):
            ctypes.set_last_error(183)
            return 0x1234

        kernel = Mock()
        kernel.CreateMutexW.side_effect = existing
        kernel.CreateMutexExW.side_effect = existing
        with patch.object(ctypes, "WinDLL", return_value=kernel):
            self.assertFalse(app._acquire_single_instance())
        kernel.CloseHandle.assert_called_once_with(0x1234)

    def test_one_claim_across_processes_and_reclaim_on_exit(self):
        name = f"Global\\NeteaseFloat_test_{uuid.uuid4().hex}"
        python = [sys.executable, "-B", __file__]
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "ready"
            env = {**os.environ, "NETEASEFLIGHT_HOME": directory}
            options = {"env": env, "creationflags": subprocess.CREATE_NO_WINDOW}
            with subprocess.Popen([*python, "--hold", name, str(marker)],
                                  stdin=subprocess.PIPE, **options) as owner:
                try:
                    deadline = time.monotonic() + 10
                    while not marker.exists() and owner.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(marker.exists(), "first process did not acquire the mutex")
                    duplicate = subprocess.run([*python, "--claim", name], timeout=10, **options)
                    self.assertEqual(duplicate.returncode, 1)
                finally:
                    owner.communicate(b"x", timeout=10)
            self.assertEqual(owner.returncode, 0)
            successor = subprocess.run([*python, "--claim", name], timeout=10, **options)
            self.assertEqual(successor.returncode, 0)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--hold", "--claim"):
        raise SystemExit(child())
    with tempfile.TemporaryDirectory() as home:
        os.environ["NETEASEFLIGHT_HOME"] = home
        from nf import app

        unittest.main()
