"""Acquire the process lock before opening preferences, Qt or log files."""
import ctypes
import logging

log = logging.getLogger(__name__)
_SINGLE_INSTANCE_MUTEX = r"Global\NeteaseFloat_SingleInstance"


def _acquire_single_instance(name: str = _SINGLE_INSTANCE_MUTEX) -> bool:
    """Keep one instance across launches with different privilege levels."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_mutex = kernel32.CreateMutexExW
        create_mutex.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p,
                                 ctypes.c_uint32, ctypes.c_uint32)
        create_mutex.restype = ctypes.c_void_p
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (ctypes.c_void_p,)
        close_handle.restype = ctypes.c_int
        # CreateMutexW asks for MUTEX_ALL_ACCESS on an existing mutex, which
        # can fail when an older administrator instance already holds it.
        synchronize = 0x00100000
        ctypes.set_last_error(0)
        handle = create_mutex(None, name, 0, synchronize)
        error = ctypes.get_last_error()
        if not handle:
            log.warning("无法取得单实例启动锁（Windows 错误 %d），本次启动退出", error)
            return False
        if error == 183:  # ERROR_ALREADY_EXISTS
            close_handle(handle)
            log.info("已有实例在运行，本次启动直接退出")
            return False
        # Keep the first handle alive until process exit.
        _acquire_single_instance._handle = handle
        return True
    except Exception:
        log.exception("单实例启动检查失败，本次启动退出")
        return False
