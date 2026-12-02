"""允许 ``python -m serialtransfer`` 启动。"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
LIBS = BASE_DIR / "libs"
if LIBS.is_dir() and sys.version_info[:2] == (3, 14):
    sys.path.insert(0, str(LIBS))

from serialtransfer.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
