"""合同付款上限校验收口测试(BF-235 发现 3-1/3-2)

12 用例覆盖:上限口径(结算态/非结算态/None/0)、边界(等于/超1分)、
批量逐条隔离、期初已付超限回滚、软删腾额度、quantize 边界、
单条端点双出口契约锁(400 + data.error_code 透传)。
"""

import json
from decimal import Decimal
from typing import Any

import pytest
from django.urls import reverse
from rest_framework import status

from apps.assetmanagement.models import Contract
from apps.assetmanagement.services.contract_service import ContractService
from core.exceptions import AppValidationError


@pytest.fixture
def admin_authenticated_client(api_client: Any, admin_auth_user: Any) -> Any:
    """管理员认证客户端（复用 conftest 的 admin_auth_user）"""
    api_client.force_authenticate(user=admin_auth_user)
    return api_client


def _contract_data(**overrides):
    defaults = {
        "contract_code": "C001",
        "contract_name": "上限测试合同",
        "contract_type": "tender_procurement",
        "contract_amount": Decimal("10000.00"),
        "supplier_name": "供应商A",
        "contract_start_date": "2024-01-01",
        "contract_end_date": "2024-12-31",
        "contract_status": "purchasing",
    }
    defaults.update(overrides)
    return defaults


@pytest.mark.django_db
class TestPaymentCeiling:
    """付款上限校验核心用例(发现 3-1)"""

    def test_cumulative_under_ceiling_succeeds(self):
        """用例1:累计未超上限→成功,amount_unpaid >= 0"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("10000.00")))
        result = ContractService.add_payment_record("C001", Decimal("3000.00"), operator_jobcode="E001")
        assert result.amount_paid == Decimal("3000.00")
        assert result.amount_unpaid == Decimal("7000.00")
        assert result.amount_unpaid >= Decimal("0")

    def test_cumulative_exactly_equals_ceiling_succeeds(self):
        """用例2:累计恰好等于上限→成功(<= 而非 <),amount_unpaid == 0"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("10000.00")))
        ContractService.add_payment_record("C001", Decimal("6000.00"), operator_jobcode="E001")
        result = ContractService.add_payment_record("C001", Decimal("4000.00"), operator_jobcode="E001")
        assert result.amount_paid == Decimal("10000.00")
        assert result.amount_unpaid == Decimal("0")

    def test_cumulative_exceeds_ceiling_by_one_cent_raises(self):
        """用例3:累计超上限 1 分→抛 AppValidationError,error_code == PAYMENT_EXCEEDS_CEILING"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("10000.00")))
        ContractService.add_payment_record("C001", Decimal("10000.00"), operator_jobcode="E001")
        with pytest.raises(AppValidationError) as exc_info:
            ContractService.add_payment_record("C001", Decimal("0.01"), operator_jobcode="E001")
        assert exc_info.value.error_code == "PAYMENT_EXCEEDS_CEILING"

    def test_settlement_status_uses_settlemented_price(self):
        """用例4:结算态(settlement_done + settlemented_price)→上限取 settlemented_price 而非 contract_amount"""
        ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("50000.00"),
                contract_status="settlement_done",
                settlemented_price=Decimal("45000.00"),
            )
        )
        # 付 46000 超结算价 45000 但低于合同额 50000→应拒
        with pytest.raises(AppValidationError) as exc_info:
            ContractService.add_payment_record("C001", Decimal("46000.00"), operator_jobcode="E001")
        assert exc_info.value.error_code == "PAYMENT_EXCEEDS_CEILING"
        # 付 44000 低于结算价→成功
        ContractService.create_contract(
            _contract_data(
                contract_code="C002",
                contract_name="结算测试2",
                contract_amount=Decimal("50000.00"),
                contract_status="settlement_done",
                settlemented_price=Decimal("45000.00"),
            )
        )
        result = ContractService.add_payment_record("C002", Decimal("44000.00"), operator_jobcode="E001")
        assert result.amount_paid == Decimal("44000.00")
        assert result.amount_unpaid == Decimal("1000.00")

    def test_non_settlement_status_uses_contract_amount(self):
        """用例5:非结算态→上限取 contract_amount"""
        ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("10000.00"),
                contract_status="purchasing",
                settlemented_price=Decimal("8000.00"),  # 有结算价但非结算态
            )
        )
        # 付 9000 超合同额 10000? 否;超结算价 8000? 是——但非结算态取合同额→应成功
        result = ContractService.add_payment_record("C001", Decimal("9000.00"), operator_jobcode="E001")
        assert result.amount_paid == Decimal("9000.00")
        # 再付 2000 超合同额→拒
        with pytest.raises(AppValidationError):
            ContractService.add_payment_record("C001", Decimal("2000.00"), operator_jobcode="E001")

    def test_contract_amount_none_skips_validation(self):
        """用例6:contract_amount=None→跳过校验,付款成功(决策①登记口径)"""
        ContractService.create_contract(_contract_data(contract_amount=None))
        result = ContractService.add_payment_record("C001", Decimal("99999.00"), operator_jobcode="E001")
        assert result.amount_paid == Decimal("99999.00")
        # amount_unpaid 为 0 - 99999 = -99999(残余语义,登记口径)
        assert result.amount_unpaid == Decimal("-99999.00")

    def test_contract_amount_zero_rejects_any_positive_payment(self):
        """用例7:contract_amount=0→拒绝任何正数付款"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("0")))
        with pytest.raises(AppValidationError) as exc_info:
            ContractService.add_payment_record("C001", Decimal("0.01"), operator_jobcode="E001")
        assert exc_info.value.error_code == "PAYMENT_EXCEEDS_CEILING"

    def test_batch_cumulative_exceeds_isolates_fail_items(self):
        """用例8:批量回填累计超限→前几条成功、超限条进 fail_items,逐条隔离不整体回滚"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("10000.00")))
        result = ContractService.add_payment_record_batch(
            "C001",
            [
                {"amount": Decimal("4000.00"), "description": "第1笔"},
                {"amount": Decimal("4000.00"), "description": "第2笔"},
                {"amount": Decimal("4000.00"), "description": "第3笔(超限)"},
            ],
            operator_jobcode="E001",
        )
        assert result["total"] == 3
        assert result["success_count"] == 2
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "PAYMENT_EXCEEDS_CEILING"
        # 前两笔已提交(8000),第三笔被拒
        contract = Contract.objects.get(contract_code="C001")
        assert contract.amount_paid == Decimal("8000.00")

    def test_opening_paid_exceeds_ceiling_rolls_back(self):
        """用例9:创建期初已付超限→create_contract 抛异常且整单回滚(exists() is False)"""
        with pytest.raises(AppValidationError) as exc_info:
            ContractService.create_contract(
                _contract_data(contract_amount=Decimal("5000.00"), amount_paid=Decimal("6000.00"))
            )
        assert exc_info.value.error_code == "PAYMENT_EXCEEDS_CEILING"
        assert not Contract.objects.filter(contract_code="C001").exists()

    def test_soft_delete_frees_quota_for_repayment(self):
        """用例10:软删一笔后腾出额度→删除后可再付(sum_active_paid 跳过 deleted 既有口径)"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("10000.00")))
        contract = ContractService.add_payment_record("C001", Decimal("10000.00"), operator_jobcode="E001")
        payment_id = json.loads(contract.paid_record)["payments"][0]["id"]
        # 已付满,再付被拒
        with pytest.raises(AppValidationError):
            ContractService.add_payment_record("C001", Decimal("0.01"), operator_jobcode="E001")
        # 软删第一笔→腾出额度
        ContractService.delete_payment_record("C001", payment_id, operator_jobcode="E001")
        result = ContractService.add_payment_record("C001", Decimal("5000.00"), operator_jobcode="E001")
        assert result.amount_paid == Decimal("5000.00")
        assert result.amount_unpaid == Decimal("5000.00")

    def test_quantize_boundary_round_half_up(self):
        """用例11:quantize 边界→10.005 ROUND_HALF_UP 入账 10.01;0.004 量化后 0.00 拒绝"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("100.00")))
        # 10.005 → 10.01(ROUND_HALF_UP)
        result = ContractService.add_payment_record("C001", Decimal("10.005"), operator_jobcode="E001")
        data = json.loads(result.paid_record)
        assert data["payments"][0]["amount"] == "10.01"
        assert result.amount_paid == Decimal("10.01")
        # 0.004 → 0.00 → INVALID_PAYMENT_AMOUNT
        with pytest.raises(AppValidationError) as exc_info:
            ContractService.add_payment_record("C001", Decimal("0.004"), operator_jobcode="E001")
        assert exc_info.value.error_code == "INVALID_PAYMENT_AMOUNT"

    def test_single_endpoint_dual_exit_error_code(self, admin_authenticated_client, admin_auth_user):
        """双出口契约锁:单条端点 HTTP 超限→400 且 data.error_code == PAYMENT_EXCEEDS_CEILING"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("100.00")))
        contract = Contract.objects.get(contract_code="C001")
        url = reverse("contracts-payment-record", kwargs={"recordcode": contract.recordcode})
        # 第一笔 100 满额
        response = admin_authenticated_client.post(url, {"amount": "100.00"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        # 第二笔超限→400 + data.error_code 透传(出口②)
        response = admin_authenticated_client.post(url, {"amount": "0.01"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["data"]["error_code"] == "PAYMENT_EXCEEDS_CEILING"


@pytest.mark.django_db
class TestPaymentsNullSelfHealing:
    """BF-242 发现 3-3:e2e 自愈回归——payments=null 缺陷形态全链路不崩溃

    时序:直写 null → recalculate(仅金额重算,不写回 paid_record)→ add(归一+自愈
    写回)→ 新 id approve/delete → 再读 paid_record 验证持久形态。
    改前预期:test_payments_null_form_normalized_to_empty_list 及本类用例红。
    """

    def test_null_form_survives_recalculate_add_approve_delete(self):
        ContractService.create_contract(_contract_data(contract_amount=Decimal("10000.00")))
        Contract.objects.filter(contract_code="C001").update(paid_record='{"payments": null}')

        # recalculate_amounts_for_update:不抛异常,金额按空 payments 重算(只写金额字段)
        contract = ContractService.recalculate_amounts_for_update("C001")
        assert contract.amount_paid == Decimal("0.00")
        assert contract.amount_unpaid == Decimal("10000.00")

        # add_payment_record:归一后追加新条目并自愈写回 paid_record
        contract = ContractService.add_payment_record("C001", Decimal("3000.00"), operator_jobcode="E001")
        data = json.loads(contract.paid_record)
        assert isinstance(data["payments"], list) and len(data["payments"]) == 1
        payment_id = data["payments"][0]["id"]
        assert contract.amount_paid == Decimal("3000.00")

        # approve:pending → approved,Q-A 口径金额不变
        contract = ContractService.approve_payment_record("C001", payment_id, operator_jobcode="E001")
        assert json.loads(contract.paid_record)["payments"][0]["status"] == "approved"
        assert contract.amount_paid == Decimal("3000.00")

        # delete:软删腾额度,BF-053 重算回落
        contract = ContractService.delete_payment_record("C001", payment_id, operator_jobcode="E001")
        persisted = json.loads(contract.paid_record)
        assert persisted["payments"][0]["id"] == payment_id  # 持久形态:条目仍在,status=deleted
        assert persisted["payments"][0]["status"] == "deleted"
        assert isinstance(persisted["payments"], list)
        assert contract.amount_paid == Decimal("0.00")
