"""services.payment_record 单测(DR-1 共享构造/汇总/未付)

覆盖:builder 默认 created_at=now/显式 created_at 保真/id 前缀/amount=str/
无 operator/默认 pending;sum_active_paid Q-A 口径;calculate_amount_unpaid
结算三态。G5 双路分叉:运行期半边(_parse_paid_record 文本→pending+now)见
本文件 TestParsePaidRecordRuntimeFallback;0025 半边(approved+recorded_at)
接线测试见 test_migration_0025_backfill.py。
"""

import json
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.assetmanagement.services.contract_service import _parse_paid_record
from apps.assetmanagement.services.payment_record import (
    build_payment_entry,
    calculate_amount_unpaid,
    sum_active_paid,
)
from utils.datetime_utils import isoformat_cst


class TestBuildPaymentEntry:
    """单条付款记录构造(期初已付与常规付款共用)"""

    def test_default_created_at_is_ingest_time(self):
        # created_at 缺省 = 录入时间(now),运行期行为零变化
        fixed = timezone.now()
        with patch("django.utils.timezone.now", return_value=fixed):
            entry = build_payment_entry(Decimal("100.00"))
        assert entry["created_at"] == isoformat_cst(fixed)

    def test_explicit_created_at_preserved_verbatim(self):
        # 0025 回填路径:created_at=recorded_at(+08:00 历史时间戳)不被 now 覆写 [G5]
        recorded = "2024-01-15T10:00:00+08:00"
        entry = build_payment_entry(Decimal("100.00"), created_at=recorded)
        assert entry["created_at"] == recorded

    def test_id_prefix_amount_str_no_operator(self):
        entry = build_payment_entry(Decimal("100.005"), "desc")
        assert entry["id"].startswith("pay_")
        assert len(entry["id"]) == len("pay_") + 12
        # BF-235 决策⑤：build_payment_entry 量化 ROUND_HALF_UP 2 位，100.005 → 100.01
        assert entry["amount"] == "100.01"
        assert "operator" not in entry

    def test_field_defaults(self):
        fixed = timezone.now()
        with patch("django.utils.timezone.now", return_value=fixed):
            entry = build_payment_entry(Decimal("1"))
        assert entry["date"] == fixed.strftime("%Y-%m-%d")
        assert entry["description"] == ""
        assert entry["payment_method"] == "bank_transfer"
        assert entry["status"] == "pending"

    def test_payment_date_explicit_overrides_today(self):
        entry = build_payment_entry(Decimal("1"), payment_date="2020-01-01")
        assert entry["date"] == "2020-01-01"


class TestSumActivePaid:
    """Q-A 口径:含 pending、剔 deleted、跳非法 amount、Decimal 精确"""

    def test_includes_pending_and_approved_excludes_deleted(self):
        payments = [
            {"status": "pending", "amount": "100.00"},
            {"status": "approved", "amount": "50.00"},
            {"status": "deleted", "amount": "999.00"},
        ]
        assert sum_active_paid(payments) == Decimal("150.00")

    def test_skip_invalid_amount_non_dict_missing_amount(self):
        payments = [
            {"status": "approved", "amount": "abc"},
            "not-a-dict",
            {"status": "approved"},
            {"status": "approved", "amount": "0.01"},
        ]
        assert sum_active_paid(payments) == Decimal("0.01")

    def test_decimal_precision_exact(self):
        payments = [{"status": "approved", "amount": "0.1"} for _ in range(3)]
        assert sum_active_paid(payments) == Decimal("0.3")

    def test_empty_list_is_zero(self):
        assert sum_active_paid([]) == Decimal("0")


class TestCalculateAmountUnpaid:
    """结算三态 + 有结算价 → 结算价-已付;否则合同金额-已付"""

    @pytest.mark.parametrize("status", ["settlement_done", "final_check", "project_finished"])
    def test_settlement_states_with_price(self, status):
        result = calculate_amount_unpaid(status, Decimal("80000.00"), Decimal("50000.00"), Decimal("30000.00"))
        assert result == Decimal("50000.00")

    def test_settlement_state_without_price_falls_back_to_contract_amount(self):
        result = calculate_amount_unpaid("settlement_done", None, Decimal("50000.00"), Decimal("20000.00"))
        assert result == Decimal("30000.00")

    @pytest.mark.parametrize("status", ["purchasing", "delivering"])
    def test_non_settlement_states_use_contract_amount(self, status):
        result = calculate_amount_unpaid(status, Decimal("80000.00"), Decimal("50000.00"), Decimal("20000.00"))
        assert result == Decimal("30000.00")

    def test_contract_amount_none_treated_as_zero(self):
        # 与现行 ``(contract_amount or 0)`` 口径等价:None 视同 0
        result = calculate_amount_unpaid("purchasing", None, None, Decimal("100.00"))
        assert result == Decimal("-100.00")


class TestParsePaidRecordRuntimeFallback:
    """contract_service._parse_paid_record 不变量 + 【G5】运行期文本分支 = pending + now

    与 0025 回填半边(approved + recorded_at)的分叉对照测试见
    test_migration_0025_backfill.py::test_g5_dual_path_divergence。
    """

    def test_none_and_empty_return_empty_payments(self):
        assert _parse_paid_record(None) == {"payments": []}
        assert _parse_paid_record("") == {"payments": []}

    def test_dict_without_payments_key_gets_empty_list(self):
        assert _parse_paid_record('{"total_paid": 100}') == {"total_paid": 100, "payments": []}

    def test_dict_with_payments_returned_verbatim(self):
        raw = '{"payments": [{"id": "pay_x", "status": "approved", "amount": "1.00"}]}'
        assert _parse_paid_record(raw) == json.loads(raw)

    def test_array_scalar_null_return_empty_payments(self):
        for raw in ("[1, 2]", "5", "null", '"text"'):
            assert _parse_paid_record(raw) == {"payments": []}

    def test_payments_null_form_normalized_to_empty_list(self):
        # BF-242: payments 非 list 形态(null/str/int/dict)一律归一为 []
        assert _parse_paid_record('{"payments": null}') == {"payments": []}

    @pytest.mark.parametrize(
        "raw",
        [
            '{"payments": null}',
            '{"payments": "abc"}',
            '{"payments": 123}',
            '{"payments": {}}',
            '{"total_paid": 100}',
        ],
    )
    def test_payments_field_always_normalized_to_list(self, raw):
        result = _parse_paid_record(raw)
        assert isinstance(result["payments"], list)

    def test_non_dict_elements_filtered_out(self):
        """【BF-261 4-1】payments 列表内非 dict 元素单点过滤(与 sum_active_paid 同口径)。

        delete/approve 的 p["id"]/p["status"] 访问不再因脏数据非 dict 元素 500;
        合法 dict 元素零影响(与 test_dict_with_payments_returned_verbatim 对照)。"""
        raw = '{"payments": ["bad", 42, null, {"id": "pay_ok", "status": "approved", "amount": "1.00"}]}'
        result = _parse_paid_record(raw)
        assert result["payments"] == [{"id": "pay_ok", "status": "approved", "amount": "1.00"}]

    def test_all_non_dict_elements_yield_empty_list(self):
        """【BF-261 4-1】全非 dict 元素 → 过滤后空列表(不崩溃,与 BF-242 归一口径一致)"""
        assert _parse_paid_record('{"payments": ["a", 1, null, true]}') == {"payments": []}

    def test_text_branch_builds_pending_entries_with_now_created_at(self):
        # 【G5】运行期文本回退 = pending + created_at=now(非 recorded_at)
        raw = "2024-01-15 10:00:00: 付款 10000 元 - 首付款"
        fixed = timezone.now()
        with patch("django.utils.timezone.now", return_value=fixed):
            result = _parse_paid_record(raw)
        entry = result["payments"][0]
        assert entry["status"] == "pending"
        assert entry["created_at"] == isoformat_cst(fixed)
        assert entry["date"] == "2024-01-15"
        assert entry["amount"] == "10000.00"
        assert entry["description"] == "首付款"
        assert entry["payment_method"] == "bank_transfer"

    def test_unmatched_text_returns_empty_payments(self):
        assert _parse_paid_record("无付款信息文本") == {"payments": []}
