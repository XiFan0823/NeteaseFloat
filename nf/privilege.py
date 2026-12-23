"""权限相关的辅助。

为什么需要它
------------
读取网易云的播放位置（只读）需要能打开它的进程。实测：
  * 用户从自己的终端/Win32 启动 -> 可以读
  * 进程被某种受限上下文拉起（例如沙箱、服务、计划任务）-> 报错误 5

所以启动时先探一下能不能读；读不了就尝试提权重启。
用户拒绝提权或提权失败时**不能崩**，而是关掉内存方式继续跑 ——
其余功能（歌词、封面、控制）都不依赖它。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import sys

log = logging.getLogger(__name__)

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

k32.GetCurrentProcess.restype = wt.HANDLE


def is_admin() -> bool:
    """当前进程是否以管理员身份运行。"""
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def can_read_process(pid: int) -> bool:
    """能否以只读方式打开指定进程。这正是内存方式的前置条件。"""
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return False
    k32.CloseHandle(h)
    return True


def relaunch_elevated(argv: list[str] | None = None) -> bool:
    """以管理员身份重启自己。成功发起返回 True（当前进程应随即退出）。

    用 ShellExecuteW 的 runas 动作触发 UAC。若用户点了"否"，
    返回 False，调用方应继续以普通权限运行。
    """
    try:
        exe = sys.executable
        # 打包后 sys.executable 就是程序本身；源码运行时是 python.exe，
        # 这时要把脚本路径也带上，否则重启后会变成空的解释器。
        if getattr(sys, "frozen", False):
            params = _join_args(argv or sys.argv[1:])
        else:
            params = _join_args([os.path.abspath(sys.argv[0])] + (argv or sys.argv[1:]))

        SW_SHOWNORMAL = 1
        ret = shell32.ShellExecuteW(None, "runas", exe, params, None, SW_SHOWNORMAL)
        # ShellExecuteW 返回值 > 32 表示成功
        ok = int(ret) > 32
        if not ok:
            log.info("请求提权未成功（返回 %s），将以普通权限继续", ret)
        return ok
    except Exception as exc:
        log.info("请求提权异常：%r，将以普通权限继续", exc)
        return False


def _join_args(args) -> str:
    """把参数拼成命令行，含空格的加引号。"""
    out = []
    for a in args:
        if a is None:
            continue
        s = str(a)
        out.append(f'"{s}"' if (" " in s or "\t" in s) else s)
    return " ".join(out)
