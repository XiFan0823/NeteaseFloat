"""NeteaseFloat 启动入口。

用法：
    python main.py              正常启动
    python main.py --minimized   仅驻留托盘（开机自启使用）
    python main.py --reset-position
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 保证以源码方式运行时也能 import nf 包
sys.path.insert(0, str(Path(__file__).resolve().parent))

def main() -> int:
    # A launcher or login shortcut may start a second process at the same time.
    # Reject it before importing config (which runs migrations) or opening app.log.
    from nf.instance import _acquire_single_instance
    standalone = any(arg in ("--probe-playstate", "--help", "-h") for arg in sys.argv[1:])
    if not standalone and not _acquire_single_instance():
        return 0
    from nf.app import main as run
    return run(instance_acquired=not standalone)


if __name__ == "__main__":
    raise SystemExit(main())
