"""utils.datetime_utils.isoformat_cst 单测（BF-247 时间契约收口）"""

from datetime import UTC, datetime
from unittest.mock import patch

from django.utils import timezone

from utils.datetime_utils import isoformat_cst


class TestIsoformatCst:
    def test_default_now_is_cst(self):
        """缺省 timezone.now() 输出 +08:00（settings TIME_ZONE=Asia/Shanghai）"""
        assert isoformat_cst().endswith("+08:00")

    def test_patched_now_outputs_fixed_cst_string(self):
        """patch django.utils.timezone.now 后输出该固定时刻的 CST 串"""
        fixed = datetime(2024, 1, 15, 2, 0, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=fixed):
            assert isoformat_cst() == "2024-01-15T10:00:00+08:00"

    def test_utc_input_converted_to_cst(self):
        """UTC 输入 → +08:00 等瞬时串"""
        value = datetime(2024, 1, 15, 2, 0, tzinfo=UTC)
        assert isoformat_cst(value) == "2024-01-15T10:00:00+08:00"

    def test_dual_offset_inputs_equivalent_and_cst_preserved(self):
        """双偏移解析等价 + 对 +08:00 输入保真（历史 paid_record JSON 兼容锚定）"""
        utc_str = datetime.fromisoformat("2024-01-15T02:00:00+00:00")
        cst_str = datetime.fromisoformat("2024-01-15T10:00:00+08:00")
        assert utc_str == cst_str
        assert isoformat_cst(utc_str) == "2024-01-15T10:00:00+08:00"
        assert isoformat_cst(cst_str) == "2024-01-15T10:00:00+08:00"
        # 与 django 当前时区口径一致性（localtime 语义锚定）
        assert isoformat_cst(utc_str) == timezone.localtime(utc_str).isoformat()
