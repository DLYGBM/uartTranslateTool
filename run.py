"""串口传输终端启动脚本。

直接运行：python run.py
依赖已放在 libs/ 时无需额外安装；否则请先 pip install -r requirements.txt。
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LIBS = BASE_DIR / "libs"
# 便携 libs 里的 PyQt6-sip 是针对当前开发环境 Python 3.14 编译的。
# 其它 Python 版本请用 pip 安装 requirements.txt，避免加载不兼容的扩展。
if LIBS.is_dir() and sys.version_info[:2] == (3, 14):
    sys.path.insert(0, str(LIBS))

try:
    import PyQt6  # noqa: F401
except ImportError:
    print("缺少 PyQt6 运行库。")
    print("请双击“安装依赖.bat”，或执行：")
    print("    python -m pip install -r requirements.txt")
    try:
        input("按 Enter 退出…")
    except EOFError:
        pass
    raise SystemExit(1)

try:
    import serial  # noqa: F401
except ImportError:
    print("缺少 pyserial。请双击“安装依赖.bat”，或执行：")
    print("    python -m pip install -r requirements.txt")
    try:
        input("按 Enter 退出…")
    except EOFError:
        pass
    raise SystemExit(1)

from serialtransfer.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
