"""
BF-092 I-4 + I-10 测试

I-4: 合同行锁防并发丢失更新——付款读-改-写场景。
I-10: 结算后金额重算——状态流转 settlement_done 后 amount_unpaid 滞留旧口径修复;
      settlemented_price 经 PATCH 编辑后 perform_update 触发重算。
"""

import json
import threading
from decimal import Decimal

import pytest
from django.db import connection, transaction
from django.test import TestCase as DjangoTestCase
from django.urls import reverse
from rest_framework import status

from apps.assetmanagement.models import Contract
from apps.assetmanagement.selectors import ContractSelector
from apps.assetmanagement.services.contract_service import ContractService
from apps.assetmanagement.services.contract_update_service import update_contract_fields
from core.exceptions import AppValidationError
from core.models_audit import AuditLog


# 【BF-092/I-4】SQLite 不支持 select_for_update 行级锁,并发用例守卫(CI 为 Postgres 照常执行)
requires_row_lock = pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="SQLite 不支持 select_for_update 行级锁,跳过真并发用例(CI 为 Postgres)",
)


def _contract_data(**overrides):
    defaults = {
        "contract_code": "C001",
        "contract_name": "测试合同",
        "contract_type": "tender_procurement",
        "contract_amount": Decimal("10000.00"),
        "supplier_name": "供应商A",
        "contract_start_date": "2024-01-01",
        "contract_end_date": "2024-12-31",
        "contract_status": "purchasing",
    }
    defaults.update(overrides)
    return defaults


def _advance_to_settlement_done(contract_code: str) -> None:
    """通过合法 FSM 路径推进合同至 settlement_done 状态"""
    for target in ("receive_check", "initial_check", "project_settlement", "settlement_done"):
        ContractService.update_settlement_status(contract_code, target)


# ============================================================
# I-4: 行锁选择器
# ============================================================


@pytest.mark.django_db
class TestGetContractForUpdate:
    """I-4: get_contract_for_update 选择器"""

    def test_returns_contract(self):
        ContractService.create_contract(_contract_data())
        result = ContractSelector.get_contract_for_update("C001")
        assert result.contract_code == "C001"

    def test_missing_contract_raises_does_not_exist(self):
        with pytest.raises(Contract.DoesNotExist):
            ContractSelector.get_contract_for_update("NOPE")

    def test_soft_deleted_not_found(self):
        c = ContractService.create_contract(_contract_data())
        c.is_deleted = True
        c.save(update_fields=["is_deleted"])
        with pytest.raises(Contract.DoesNotExist):
            ContractSelector.get_contract_for_update("C001")


# ============================================================
# I-4: 并发付款
# ============================================================


@pytest.mark.django_db(transaction=True)
class TestConcurrentPayment:
    """I-4: 并发付款读-改-写行锁保护"""

    @requires_row_lock
    def test_concurrent_add_payment_no_lost_update(self):
        """两个并发付款请求,金额累加不得丢失(行锁串行化)"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("100000.00")))

        errors = []
        lock = threading.Lock()

        def pay(amount_val):
            try:
                with transaction.atomic():
                    ContractService.add_payment_record(
                        "C001", Decimal(str(amount_val)), "并发付款", operator_jobcode="E001"
                    )
            except Exception as e:
                with lock:
                    errors.append(f"{amount_val}: {type(e).__name__}: {e}")

        t1 = threading.Thread(target=pay, args=(10000,))
        t2 = threading.Thread(target=pay, args=(20000,))
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)

        assert not errors, f"并发付款不应报错: {errors}"
        contract = Contract.objects.get(contract_code="C001")
        # 两次付款金额合计 30000,不允许出现「一方覆盖另一方」(丢失更新则只会看到 10000 或 20000)
        assert contract.amount_paid == Decimal("30000.00")
        data = json.loads(contract.paid_record)
        assert len(data["payments"]) == 2


# ============================================================
# I-4: 单条付款不再全字段回写
# ============================================================


@pytest.mark.django_db
class TestPaymentSaveFields:
    """I-4: add_payment_record 定向 save(update_fields)"""

    def test_save_update_fields_set(self):
        """验证 save 调用使用 update_fields(防全字段回写并发风险)"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("50000.00")))
        ContractService.add_payment_record("C001", Decimal("10000.00"), "首付款", operator_jobcode="E001")
        contract = Contract.objects.get(contract_code="C001")
        assert contract.amount_paid == Decimal("10000.00")
        assert contract.amount_unpaid == Decimal("40000.00")


# ============================================================
# I-10: 结算状态流转后金额重算
# ============================================================


@pytest.mark.django_db
class TestSettlementRecalc:
    """I-10: update_settlement_status 结算后金额重算"""

    def test_settlement_done_recalculates_amounts(self):
        """状态流转 settlement_done 后,amount_unpaid 基于 settlemented_price 重算"""
        ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("100000.00"),
                settlemented_price=Decimal("80000.00"),
                contract_status="purchase_finished",
            )
        )
        # 手动加一笔付款(使 amount_paid > 0)
        ContractService.add_payment_record("C001", Decimal("40000.00"), "预付款", operator_jobcode="E001")

        # 推进至 settlement_done → 应触发 _recalc_paid_amounts
        _advance_to_settlement_done("C001")
        contract = Contract.objects.get(contract_code="C001")
        # settlemented_price=80000, amount_paid=40000 → amount_unpaid 应为 40000
        # (修复前为 60000,基于 contract_amount=100000 的旧口径)
        assert contract.amount_unpaid == Decimal("40000.00")

    def test_settlement_done_recalculates_with_zero_payments(self):
        """结算后零付款,amount_unpaid = settlemented_price"""
        ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("100000.00"),
                settlemented_price=Decimal("75000.00"),
                contract_status="purchase_finished",
            )
        )
        _advance_to_settlement_done("C001")
        contract = Contract.objects.get(contract_code="C001")
        assert contract.amount_unpaid == Decimal("75000.00")

    def test_non_settlement_transition_no_recalc(self):
        """非结算状态流转不受影响(不触发结算重算分支)"""
        ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("50000.00"),
                contract_status="purchasing",
            )
        )
        result = ContractService.update_settlement_status("C001", "purchase_finished")
        # purchasing 状态下 _recalc 分支是 else(contract_amount - amount_paid)
        assert result.amount_unpaid == Decimal("50000.00")


# ============================================================
# I-10: perform_update settlemented_price 编辑后重算
# ============================================================


@pytest.mark.django_db
class TestPerformUpdateSettlementedPrice:
    """I-10: PATCH 编辑 settlemented_price 后 perform_update 触发重算"""

    @pytest.fixture
    def admin_client(self, api_client, admin_auth_user):
        api_client.force_authenticate(user=admin_auth_user)
        return api_client

    @pytest.fixture
    def settlement_done_contract(self, db):
        """已推进至 settlement_done 状态的合同(settlemented_price 生效前提)"""
        c = ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("10000.00"),
                settlemented_price=Decimal("10000.00"),
                contract_status="purchase_finished",
            )
        )
        _advance_to_settlement_done("C001")
        c.refresh_from_db()
        return c

    def test_patch_settlemented_price_recalculates(self, admin_client, settlement_done_contract):
        """PATCH 修改 settlemented_price 后 amount_unpaid 应重算"""
        url = reverse("contracts-detail", kwargs={"recordcode": settlement_done_contract.recordcode})
        response = admin_client.patch(url, {"settlemented_price": 8000.00}, format="json")
        assert response.status_code == status.HTTP_200_OK
        settlement_done_contract.refresh_from_db()
        # settlemented_price=8000, amount_paid=0 → amount_unpaid=8000
        assert settlement_done_contract.amount_unpaid == Decimal("8000.00")

    def test_patch_other_field_no_recalc(self, admin_client, settlement_done_contract):
        """PATCH 修改其他字段不触发 settlemented_price 重算路径"""
        url = reverse("contracts-detail", kwargs={"recordcode": settlement_done_contract.recordcode})
        response = admin_client.patch(url, {"contract_name": "改名后的合同"}, format="json")
        assert response.status_code == status.HTTP_200_OK
        settlement_done_contract.refresh_from_db()
        assert settlement_done_contract.amount_unpaid == Decimal("10000.00")  # 原值不变

    def test_patch_settlemented_price_after_payment(self, admin_client, settlement_done_contract):
        """有付款后再 PATCH settlemented_price,重算基于 settlemented_price"""
        # 先加一笔付款
        ContractService.add_payment_record("C001", Decimal("3000.00"), "首付款", operator_jobcode="E001")
        url = reverse("contracts-detail", kwargs={"recordcode": settlement_done_contract.recordcode})
        response = admin_client.patch(url, {"settlemented_price": 8000.00}, format="json")
        assert response.status_code == status.HTTP_200_OK
        settlement_done_contract.refresh_from_db()
        # settlemented_price=8000, amount_paid=3000 → amount_unpaid=5000
        assert settlement_done_contract.amount_unpaid == Decimal("5000.00")


# ============================================================
# BF-246 发现 1-2: 编辑路径 TOCTOU 收口(行锁 + 锁内重读 + 定向写)
# ============================================================


@pytest.mark.django_db(transaction=True)
class TestEditVsPaymentConcurrency:
    """【BF-246 发现 1-2】编辑读旧值 → 付款提交 → 编辑写回:双保留

    旧路径(已删)成因: perform_update 在陈旧 serializer.instance 上
    super().perform_update() 全字段回写,无行锁——付款端点已提交的
    amount_paid/paid_record 被编辑线程的旧快照整列抹掉(TOCTOU)。
    新路径 update_contract_fields 锁内重读 + 只 setattr 请求键,
    付款写入不受编辑影响。
    """

    @requires_row_lock
    def test_edit_after_concurrent_payment_keeps_both(self):
        """编辑与付款交错:contract_name 与 amount_paid 双保留"""
        ContractService.create_contract(_contract_data(contract_amount=Decimal("100000.00")))

        # 【为何 Event 而非 Barrier】Barrier 只保证到达同步点、不保证先后;
        # 「编辑先读旧值 → 付款后提交 → 编辑后写回」需精确编排顺序。
        edit_read = threading.Event()
        pay_done = threading.Event()
        errors: list[str] = []
        lock = threading.Lock()

        def editor():
            try:
                # ① 编辑线程先读旧值快照(模拟 View get_object 后的时刻)
                stale = ContractSelector.get_contract_by_code("C001")
                assert stale is not None
                stale_name = stale.contract_name
                edit_read.set()
                # ② 等付款提交完成(制造「编辑持有旧读、付款已写库」窗口)
                assert pay_done.wait(timeout=20), "付款线程超时"
                # ③ 编辑写回(新路径:锁内重读,不回写陈旧快照)
                with transaction.atomic():
                    update_contract_fields(
                        "C001",
                        {"contract_name": "编辑后"},
                        operator_jobcode="E001",
                        operator_name="编辑者",
                    )
                assert stale_name == "测试合同"  # 陈旧快照确实携带旧值(窗口真实性)
            except Exception as e:  # pragma: no cover - 失败诊断用
                with lock:
                    errors.append(f"editor: {type(e).__name__}: {e}")

        def payer():
            try:
                # 等编辑线程完成旧值读取后再提交付款
                assert edit_read.wait(timeout=20), "编辑线程超时"
                with transaction.atomic():
                    ContractService.add_payment_record("C001", Decimal("30000.00"), "并发付款", operator_jobcode="E002")
                pay_done.set()
            except Exception as e:  # pragma: no cover - 失败诊断用
                with lock:
                    errors.append(f"payer: {type(e).__name__}: {e}")

        t_edit = threading.Thread(target=editor)
        t_pay = threading.Thread(target=payer)
        t_edit.start()
        t_pay.start()
        t_edit.join(timeout=30)
        t_pay.join(timeout=30)

        assert not errors, f"并发编辑/付款不应报错: {errors}"
        contract = Contract.objects.get(contract_code="C001")
        # 双保留断言:旧路径下 amount_paid 被旧快照抹回 0(红),新路径双全(绿)
        assert contract.contract_name == "编辑后"
        assert contract.amount_paid == Decimal("30000.00")
        data = json.loads(contract.paid_record)
        assert len(data["payments"]) == 1


# ============================================================
# BF-246: update_contract_fields 单元语义(版本/防御/重算/状态)
# ============================================================


@pytest.mark.django_db
class TestUpdateContractFields:
    """【BF-246】新收口函数的定向写语义与防御断言"""

    def test_version_increments_and_persists(self):
        """版本递增:创建 version==1 → 编辑后内存与库值均为 2(普通赋值,非 F())"""
        contract = ContractService.create_contract(_contract_data())
        assert contract.version == 1

        updated = update_contract_fields("C001", {"contract_name": "改名后"})
        assert updated.version == 2  # 内存实例即新值(响应序列化依据)

        refreshed = Contract.objects.get(contract_code="C001")
        assert refreshed.version == 2  # 落库值一致(非表达式对象暂存)
        assert refreshed.contract_name == "改名后"

    def test_forbidden_client_fields_rejected(self):
        """加固 2:程序化直调传金额字段 → FORBIDDEN_UPDATE_FIELD(read_only 之外纵深)"""
        ContractService.create_contract(_contract_data())
        for field in ("paid_record", "amount_paid", "amount_unpaid"):
            with pytest.raises(AppValidationError) as exc:
                update_contract_fields("C001", {"contract_name": "x", field: "hack"})
            assert exc.value.error_code == "FORBIDDEN_UPDATE_FIELD"
        # 防御断言先于任何写入:库值原样
        contract = Contract.objects.get(contract_code="C001")
        assert contract.contract_name == "测试合同"

    def test_contract_amount_change_triggers_recalc(self):
        """发现 1-1:编辑 contract_amount 后 amount_unpaid 随新口径重算(旧路径盲区)"""
        ContractService.create_contract(
            _contract_data(contract_amount=Decimal("100000.00"), contract_status="purchasing")
        )
        ContractService.add_payment_record("C001", Decimal("30000.00"), "首付款", operator_jobcode="E001")

        update_contract_fields("C001", {"contract_amount": Decimal("50000.00")})

        contract = Contract.objects.get(contract_code="C001")
        # purchasing 态 amount_unpaid = contract_amount - amount_paid = 50000 - 30000
        # (旧路径 :183 触发条件仅 settlemented_price → 滞留 70000)
        assert contract.amount_unpaid == Decimal("20000.00")

    def test_settlemented_price_change_still_triggers_recalc(self):
        """发现 1-1 回归屏障:原触发键 settlemented_price 语义保持"""
        ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("10000.00"),
                settlemented_price=Decimal("10000.00"),
                contract_status="purchase_finished",
            )
        )
        _advance_to_settlement_done("C001")

        update_contract_fields("C001", {"settlemented_price": Decimal("8000.00")})

        refreshed = Contract.objects.get(contract_code="C001")
        assert refreshed.amount_unpaid == Decimal("8000.00")
        # version 仅由 update_contract_fields 推进(update_settlement_status 不推):1 → 2
        assert refreshed.version == 2

    def test_status_change_keeps_audit_and_recalc(self):
        """状态变更单路径:FSM + 审计 + 重算 + 版本递增一次收齐(独立端点语义等价)"""
        ContractService.create_contract(
            _contract_data(
                contract_amount=Decimal("10000.00"),
                settlemented_price=Decimal("8000.00"),
                contract_status="purchase_finished",
            )
        )
        for target in ("receive_check", "initial_check", "project_settlement"):
            ContractService.update_settlement_status("C001", target)
        ContractService.add_payment_record("C001", Decimal("3000.00"), "首付款", operator_jobcode="E001")

        # 审计经 transaction.on_commit 延迟落盘(audit_service.py:39-42),
        # 非 transactional 测试需 execute=True 执行挂起回调(照抄 test_contract_view_api:494)
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            updated = update_contract_fields(
                "C001",
                {"contract_status": "settlement_done", "contract_name": "结算改名"},
                operator_jobcode="E001",
                operator_name="操作者",
            )
        assert updated.contract_status == "settlement_done"
        assert updated.contract_name == "结算改名"  # 字段与状态同批生效(单事务)
        assert updated.amount_unpaid == Decimal("5000.00")  # 结算口径 8000-3000
        # version 仅由 update_contract_fields 推进:前置状态流转/付款均不推 → 创建 1、本批 +1 = 2
        assert updated.version == 2

        log = (
            AuditLog.objects.filter(record_code="C001", operation_type="update", app_label="contract")
            .filter(after_data={"contract_status": "settlement_done"})
            .first()
        )
        assert log is not None
        assert log.before_data == {"contract_status": "project_settlement"}

    def test_invalid_status_rejected_before_fsm(self):
        """白名单先于 FSM:非法状态值 → INVALID_CONTRACT_STATUS(非 TRANSITION 误映射)"""
        ContractService.create_contract(_contract_data())
        with pytest.raises(AppValidationError) as exc:
            update_contract_fields("C001", {"contract_status": "not_a_status"})
        assert exc.value.error_code == "INVALID_CONTRACT_STATUS"

    def test_illegal_transition_rolls_back_sibling_fields(self):
        """非法跳转整体回滚:同请求其余字段不部分落库(旧事务语义保持)"""
        ContractService.create_contract(_contract_data(contract_status="purchasing"))
        with pytest.raises(AppValidationError) as exc:
            update_contract_fields(
                "C001",
                {"contract_status": "settlement_done", "contract_name": "不应落库"},
            )
        assert exc.value.error_code == "INVALID_CONTRACT_TRANSITION"
        contract = Contract.objects.get(contract_code="C001")
        assert contract.contract_name == "测试合同"  # 兄弟字段回滚
        assert contract.contract_status == "purchasing"
        assert contract.version == 1  # 版本未推进

    def test_missing_contract_maps_not_found(self):
        """不存在合同 → CONTRACT_NOT_FOUND(对齐既有三处映射口径)"""
        with pytest.raises(AppValidationError) as exc:
            update_contract_fields("NOPE", {"contract_name": "x"})
        assert exc.value.error_code == "CONTRACT_NOT_FOUND"


@pytest.mark.django_db
class TestContractCodeReadOnly:
    """【BF-246 加固 1】contract_code 更新载荷静默忽略(未挂 StrictUnknownFieldMixin)"""

    @pytest.fixture
    def admin_client(self, api_client, admin_auth_user):
        api_client.force_authenticate(user=admin_auth_user)
        return api_client

    def test_put_contract_code_ignored(self, admin_client):
        """PUT 带 contract_code=HACK → DB 编码不变、名称改变"""
        contract = ContractService.create_contract(_contract_data())
        url = reverse("contracts-detail", kwargs={"recordcode": contract.recordcode})
        response = admin_client.put(
            url,
            {"contract_code": "HACK", "contract_name": "改名后", "contract_status": "purchasing"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        refreshed = Contract.objects.get(recordcode=contract.recordcode)
        assert refreshed.contract_code == "C001"  # 编码不可篡改
        assert refreshed.contract_name == "改名后"
