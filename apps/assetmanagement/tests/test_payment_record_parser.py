"""utils.payment_record.parse_text_payment_records 单测(DR-1 共享 parser)

覆盖:匹配/多行/空/空白/不匹配/非法日历时间/非法金额/量化(1000.005→1000.01)/
+08:00 时区/描述 strip。该 parser 由 0025 迁移回填与运行期 _parse_paid_record
文本回退共用,任何口径变化需同步核对 migrations/0025 与 contract_service 测试。
"""

from decimal import Decimal

from utils.payment_record import parse_text_payment_records


class TestParseTextPaymentRecords:
    """纯文本支付记录解析:正常路径与边界"""

    def test_single_line_match(self):
        items = parse_text_payment_records("2024-01-15 10:00:00: 付款 10000 元 - 首付款")
        assert len(items) == 1
        item = items[0]
        assert item["date"] == "2024-01-15"
        assert item["amount"] == Decimal("10000.00")
        assert item["description"] == "首付款"
        assert item["recorded_at"].startswith("2024-01-15T10:00:00")

    def test_recorded_at_is_timezone_aware_plus_08(self):
        # settings TIME_ZONE=Asia/Shanghai + USE_TZ=True → make_aware 落 +08:00
        items = parse_text_payment_records("2024-06-01 08:30:00: 付款 1 元")
        assert items[0]["recorded_at"] == "2024-06-01T08:30:00+08:00"

    def test_multiple_lines(self):
        text = "2024-01-15 10:00:00: 付款 10000 元 - 首付款\n2024-02-20 14:30:00: 付款 5000 元\n"
        items = parse_text_payment_records(text)
        assert [item["amount"] for item in items] == [Decimal("10000.00"), Decimal("5000.00")]
        assert [item["date"] for item in items] == ["2024-01-15", "2024-02-20"]
        assert items[1]["description"] == ""

    def test_empty_and_blank_text(self):
        assert parse_text_payment_records("") == []
        assert parse_text_payment_records("   \n\t  ") == []

    def test_unmatched_text_returns_empty(self):
        assert parse_text_payment_records("这是一段没有付款信息的文本") == []

    def test_invalid_calendar_time_line_skipped(self):
        text = "2024-13-45 99:99:99: 付款 100 元\n2024-01-15 10:00:00: 付款 200 元"
        items = parse_text_payment_records(text)
        assert len(items) == 1
        assert items[0]["amount"] == Decimal("200.00")

    def test_invalid_amount_line_skipped(self):
        # 正则允许连续点(1.2.3),Decimal 解析失败(InvalidOperation)应跳过该行不中断
        text = "2024-01-15 10:00:00: 付款 1.2.3 元\n2024-01-16 10:00:00: 付款 5 元"
        items = parse_text_payment_records(text)
        assert len(items) == 1
        assert items[0]["amount"] == Decimal("5.00")

    def test_amount_quantize_round_half_up(self):
        items = parse_text_payment_records("2024-01-15 10:00:00: 付款 1000.005 元")
        assert items[0]["amount"] == Decimal("1000.01")

    def test_description_stripped(self):
        items = parse_text_payment_records("2024-01-15 10:00:00: 付款 100 元 -  首付款  ")
        assert items[0]["description"] == "首付款"
