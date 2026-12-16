"""列表文件别名的编辑与校验。

别名只用于在界面上区分不同目录下的同名文件，不参与实际发送的文件名。
"""

from __future__ import annotations

import os

from PyQt6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

from ..core.common import file_key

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
    key = file_key(path)
    folded = alias.casefold()
    for other_path in paths:
        other_key = file_key(other_path)
        if other_key == key:
            continue
        if aliases.get(other_key, "").casefold() == folded:
            return f"别名“{alias}”已被列表中的其他文件使用，请换一个。"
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
        "输入别名；留空可清除别名。别名只用于在列表中区分同名文件，"
        "不会改变实际发送的文件名。"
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
