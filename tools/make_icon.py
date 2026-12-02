"""生成应用图标（离屏 Qt）。"""

from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
if (BASE / "libs").is_dir() and sys.version_info[:2] == (3, 14):
    sys.path.insert(0, str(BASE / "libs"))

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication


def make_icon(size: int = 256) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    rect = QRectF(8, 8, size - 16, size - 16)
    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    grad.setColorAt(0, QColor("#111827"))
    grad.setColorAt(1, QColor("#0B1220"))
    p.setBrush(QBrush(grad))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(rect, size * 0.18, size * 0.18)

    # 上下两条传输箭头
    p.setPen(QPen(QColor("#3B82F6"), size * 0.045, Qt.PenStyle.SolidLine,
                  Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.drawLine(QPointF(size * 0.22, size * 0.36), QPointF(size * 0.72, size * 0.36))
    p.drawLine(QPointF(size * 0.72, size * 0.36), QPointF(size * 0.60, size * 0.26))
    p.drawLine(QPointF(size * 0.72, size * 0.36), QPointF(size * 0.60, size * 0.46))

    p.setPen(QPen(QColor("#22C55E"), size * 0.045, Qt.PenStyle.SolidLine,
                  Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.drawLine(QPointF(size * 0.78, size * 0.60), QPointF(size * 0.28, size * 0.60))
    p.drawLine(QPointF(size * 0.28, size * 0.60), QPointF(size * 0.40, size * 0.50))
    p.drawLine(QPointF(size * 0.28, size * 0.60), QPointF(size * 0.40, size * 0.70))

    # 底部三个指示灯
    for i, color in enumerate(("#3B82F6", "#22C55E", "#E5E7EB")):
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(size * (0.38 + i * 0.12), size * 0.82), size * 0.028, size * 0.028)
    p.end()
    return pix


def main() -> None:
    app = QApplication(sys.argv)
    out = BASE / "assets" / "icon.png"
    out.parent.mkdir(exist_ok=True)
    pix = make_icon(256)
    pix.save(str(out), "PNG")
    pix.save(str(out.with_suffix(".ico")), "ICO")
    print(out)
    app.quit()


if __name__ == "__main__":
    main()
