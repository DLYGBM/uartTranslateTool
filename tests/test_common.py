import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "libs"))

from serialtransfer.core.common import TransferResult, format_transfer_summary


class TestTransferSummary(unittest.TestCase):
    def test_shows_frame_errors(self):
        result = TransferResult(["a.bin"], 2048, "接收完成", duration=2.0, frame_errors=3)
        text = format_transfer_summary(result)
        self.assertIn("接收完成", text)
        self.assertIn("用时 2.0 秒", text)
        self.assertIn("数据帧错误 3 次", text)

    def test_zero_errors_still_shown(self):
        """统计了就要报，0 次也是有意义的信息（说明链路干净）。"""
        result = TransferResult(["a.bin"], 2048, "接收完成", duration=2.0, frame_errors=0)
        self.assertIn("数据帧错误 0 次", format_transfer_summary(result))

    def test_hides_when_not_tracked(self):
        """没统计帧错误的协议（如 ASCII）不应凭空显示 0 次。"""
        result = TransferResult(["a.bin"], 2048, "发送完成", duration=2.0)
        self.assertNotIn("数据帧错误", format_transfer_summary(result))

    def test_without_duration(self):
        result = TransferResult(["a.bin"], 2048, "接收完成", frame_errors=1)
        self.assertEqual(format_transfer_summary(result), "接收完成，数据帧错误 1 次")


if __name__ == "__main__":
    unittest.main(verbosity=2)
