"""列表文件别名的编辑与校验。

别名既用于在界面上区分不同目录下的同名文件，也会作为接收端保存的文件名。
"""

from __future__ import annotations

import os

from PyQt6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

from ..core.common import file_key, safe_filename

#: 别名最大长度，避免一行完全放不下
ALIAS_MAX_LENGTH = 80


def alias_error(
    path: str,
    alias: str,
    paths: list[str],
    aliases: dict[str, str],
) -> str:
    """返回别名不可用的原因；空别名表示清除，不视为错误。"""
    if len(alias) > ALIAS_MAX_LENGTH:
        return f"别名太长了，请控制在 {ALIAS_MAX_LENGTH} 个字符以内。"
    if any(character in alias for character in "\r\n\t"):
        return "别名不能包含换行或制表符。"
    if not alias:
        return ""
    if safe_filename(alias) != alias:
        return (
            "别名会作为接收端文件名，不能包含 \\ / : * ? \" < > | 等字符，"
            "也不能使用系统保留名、结尾的点或空格。"
        )
    key = file_key(path)
    folded = alias.casefold()
    for other_path in paths:
        other_key = file_key(other_path)
        if other_key == key:
            continue
        other_name = aliases.get(other_key) or os.path.basename(other_path)
        if other_name.casefold() == folded:
            return (
                f"别名“{alias}”会与列表中另一个文件的接收文件名"
                f"“{other_name}”重复，请换一个。"
            )
    return ""


def prompt_alias(
    parent,
    path: str,
    current: str,
    paths: list[str],
    aliases: dict[str, str],
):
    """弹出输入框编辑别名；返回新别名（空串表示清除），取消返回 None。"""
    label = (
        f"文件：{os.path.basename(path)}\n\n"
        "输入别名；留空可清除别名。别名会作为接收端保存的文件名，"
        "如需保留原扩展名，请在别名中一起填写。"
    )
    prefill = current
    while True:
        alias, accepted = QInputDialog.getText(
            parent, "设置别名", label,
            QLineEdit.EchoMode.Normal, prefill,
        )
        if not accepted:
            return None
        alias = str(alias).strip()
        error = alias_error(path, alias, paths, aliases)
        if error:
            QMessageBox.warning(parent, "设置别名", error)
            prefill = alias
            continue
        return alias
