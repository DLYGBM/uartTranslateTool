"""测试临时目录（避开 Python 3.14 tempfile 的受限 ACL）。"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

TMP_ROOT = Path(__file__).resolve().parent.parent / ".tmp" / "tests"
TMP_ROOT.mkdir(parents=True, exist_ok=True)


def make_temp_dir() -> Path:
    path = TMP_ROOT / f"case_{uuid.uuid4().hex[:10]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def remove_temp_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
