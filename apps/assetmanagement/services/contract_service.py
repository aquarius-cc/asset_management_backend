"""
合同管理服务

提供合同管理的业务逻辑,包括付款记录管理等。
"""

import copy
import json
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, transaction

from apps.assetmanagement.models import Contract
from apps.assetmanagement.selectors import AssetSelector, ContractSelector
from apps.assetmanagement.services.contract_payment_audit import (
    log_payment_added,
    log_payment_approved,
    log_payment_batch_summary,
    log_payment_deleted,
)
from apps.assetmanagement.services.contract_payment_guard import validate_payment_ceiling
from apps.assetmanagement.services.payment_record import (
    build_payment_entry as _build_payment_entry,
)
from apps.assetmanagement.services.payment_record import (
    calculate_amount_unpaid,
)
from apps.assetmanagement.services.payment_record import (
    sum_active_paid as _sum_active_paid,
)
from apps.assetmanagement.state_machine.contract_fsm import ContractFSM, ContractInvalidTransitionError
from core.audit_service import GenericAuditService
from core.batch_mixins import BatchOperationMixin, ensure_batch_size
from core.constants import MAX_BATCH_SIZE
from core.exceptions import AppValidationError, ResourceConflictError, re_raise_or_map_integrity_error
from utils.payment_record import parse_text_payment_records, quantize_amount


def _parse_paid_record(raw: str | None) -> dict[str, Any]:
    """解析 paid_record,兼容纯文本旧格式(不变量:恒返回含 payments 的 dict)。

    - JSON dict:payments 缺失或非 list(null/str/int/dict 等)一律归一为 [];
      合法列表与其他字段原样保留(BF-242 发现 3-3:下游不再依赖 payments 形态)。
    - JSON 数组/标量/null:→ {"payments": []}(与旧实现 TypeError/JSONDecodeError
      捕获后的口径等价,显式化)。
    - 纯文本(JSONDecodeError/TypeError):经共享 parser 解析(DR-1,与 0025
      迁移回填同一实现),构造 pending 条目。

    【G5 双路分叉】运行期文本回退 = pending + created_at=now(新录入待审核);
    0025 迁移回填 = approved + created_at=recorded_at(历史记录默认已审核)。
    同一文本行经两条路结果不同,系有意设计,双向测试锁定。

    """
    if not raw:
        return {"payments": []}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        items = parse_text_payment_records(raw)
        return {
            "payments": [
                _build_payment_entry(i["amount"], i["description"], payment_date=i["date"], status="pending")
                for i in items
            ]
        }
    if isinstance(data, dict):
        # BF-242 发现 3-3 + BF-261 4-1:非 list 归一为 [](单行三元,语义等价)、非 dict 元素单点过滤
        # (与 sum_active_paid 同口径);过滤须在 list 归一之后,否则非 list 标量(如 123)迭代 TypeError
        data["payments"] = [] if not isinstance(data.get("payments"), list) else data["payments"]
        data["payments"] = [p for p in data["payments"] if isinstance(p, dict)]
        return data
    return {"payments": []}


def _recalc_paid_amounts(contract: Contract) -> None:
    """按 paid_record 重算 amount_paid / amount_unpaid(BF-053 单一实现)

    【为何必须单一实现】此前仅 add_payment_record 做「增量 + 重算」,而
    delete_payment_record / approve_payment_record 只改 paid_record 不动金额,
    软删一笔付款后 amount_paid 仍含该笔且永不回落。三处现共用本函数。
    【DR-1】构造/汇总/未付计算已抽至 services/payment_record.py(函数体原样
    迁移,Q-A 口径不变,与 0025 回填共用同一实现)。
    """
    payments = _parse_paid_record(contract.paid_record).get("payments", [])
    contract.amount_paid = _sum_active_paid(payments)
    contract.amount_unpaid = calculate_amount_unpaid(
        contract.contract_status,
        contract.settlemented_price,
        contract.contract_amount,
        contract.amount_paid,
    )


def _log_contract_status_update(
    contract: Contract,
    before_status: str,
    after_status: str,
    operator_jobcode: str | None,
    operator_name: str | None,
) -> None:
    """合同状态变更审计留痕(BF-246 单一实现,DR-1)

    载荷与 update_settlement_status 原内联块逐键一致;update_settlement_status 与
    contract_update_service.update_contract_fields 共用,杜绝双源漂移。定义在本
    模块系依赖单向要求(新模块 → 本模块单向 import,零反向边,防成环)。
    """
    GenericAuditService.log_update(
        record_code=contract.contract_code,
        app_label="contract",
        description=f"更新合同状态: {contract.contract_name}",
        before_data={"contract_status": before_status},
        after_data={"contract_status": after_status},
        operator_jobcode=operator_jobcode,
        operator_name=operator_name,
    )


def _apply_opening_paid(contract: Contract, opening_paid: str | int | float | Decimal | None) -> None:
    """把创建入口的期初已付金额规范化为一条 approved 期初付款记录

    调用方 create_contract 处的【BF-055 / 决策 2a】注释说明了为何要「弹出后规范化」
    而非裸写;本函数只负责该规范化的实现,与常规付款共用 _build_payment_entry(DR-1)。

    卫语句早返回等价于原式 ``opening_paid and Decimal(str(opening_paid)) > 0``:
    falsy 值短路返回,不会走到 ``Decimal(str(None))`` 这条 InvalidOperation 路径。
    非数值字符串(如 "abc")会抛 InvalidOperation——与拆分前一致,由 Serializer 先行校验兜底。
    """
    if not opening_paid or Decimal(str(opening_paid)) <= 0:
        return
    contract.paid_record = json.dumps(
        {
            "payments": [
                _build_payment_entry(
                    Decimal(str(opening_paid)),
                    "期初已付",
                    payment_date=str(contract.contract_start_date) if contract.contract_start_date else None,
                    payment_method="opening_balance",
                    status="approved",
                )
            ]
        },
        ensure_ascii=False,
    )
    contract.save(update_fields=["paid_record", "updated_at"])


class ContractService:
    """
    合同管理服务

    提供合同管理的业务逻辑。
    """

    @staticmethod
    @transaction.atomic
    def create_contract(
        contract_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> Contract:
        """
        创建单个合同

        创建期状态语义【BF-107 / AUD-04 方案②】: 创建(含批量导入)允许指定 8 个合法状态——
        合同批量导入工作流需回填历史状态——但状态取值须经单闸校验, 且创建即记状态审计。
        创建后的状态流转只走 ContractFSM.transition(与更新侧收口一致), 终态合同
        (project_finished 出边为空)须可经创建审计追溯来源。

        Args:
            contract_data: 合同数据字典
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Returns:
            Contract: 创建成功的合同实例

        Raises:
            AppValidationError: 合同编码已存在或合同状态非法时抛出
        """
        contract_code = contract_data.get("contract_code")

        if ContractSelector.exists_by_code(contract_code):  # type: ignore[arg-type]
            raise AppValidationError(detail=f"合同 {contract_code} 已存在", error_code="DUPLICATE_CONTRACT_CODE")

        # 【BF-107 / AUD-04】创建期状态单闸: 与 update_settlement_status 同款校验(DR-1)。
        # 缺省键(序列化器不注入模型默认)按 None 放行, 由模型 default=purchasing 落库;
        # 显式键须 ∈ 8 态, 拦截绕过序列化器的直调(批量/服务层调用方)。
        contract_status = contract_data.get("contract_status")
        if contract_status is not None and contract_status not in dict(Contract.CONTRACT_STATUS_CHOICES):
            raise AppValidationError(detail=f"无效的合同状态: {contract_status}", error_code="INVALID_CONTRACT_STATUS")

        # 【BF-055 / 决策 2a】amount_paid 在创建入口的语义是「期初已付金额」输入,
        # 而非反规范化字段的直接赋值。此处弹出后规范化为一条 approved 期初付款记录,
        # 再由 _recalc_paid_amounts 落库,使 amount_paid 恒等于「Σ 非 deleted 付款」——
        # 全路径不再有绕过明细表的裸写,重算因此恒等无损(无需区分「期初基线」,无 DB 迁移)。
        opening_paid = contract_data.pop("amount_paid", None)
        # 【BF-139 / M-26】锁后并发重复建号兜底: 预检失效窗口内由 DB 约束拦截,
        # 内层 atomic(savepoint) 保证审计写入不受事务 abort 影响,映射为业务错误码
        try:
            with transaction.atomic():
                contract = Contract.objects.create(**contract_data)
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc, "contract_code", "DUPLICATE_CONTRACT_CODE", f"合同 {contract_code} 已存在"
            )

        _apply_opening_paid(contract, opening_paid)

        # 重算无条件执行:新建合同即便无期初已付,amount_unpaid 也应为 contract_amount - 0,
        # 而非模型默认值 0(字段 help_text 明写「自动计算」)。此前该分支被关在 if 内,
        # 导致新建合同在首次付款之前 amount_unpaid 恒为 0,属 D1 同源的反规范化分叉。
        _recalc_paid_amounts(contract)
        validate_payment_ceiling(contract)
        contract.save(update_fields=["amount_paid", "amount_unpaid", "updated_at"])

        GenericAuditService.log_create(
            record_code=contract.contract_code,
            app_label="contract",
            description=f"创建合同: {contract.contract_name}",
            after_data={
                "contract_code": contract.contract_code,
                "contract_name": contract.contract_name,
                "contract_type": contract.contract_type,
                # 【BF-107】创建期状态入审计: 终态创建的合同 allowed_next_states=[] 须可追溯
                "contract_status": contract.contract_status,
            },
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        return contract  # type: ignore[no-any-return]

    @staticmethod
    @transaction.atomic
    def add_payment_record(
        contract_code: str,
        amount: Decimal,
        description: str = "",
        *,
        payment_date: str | None = None,
        payment_method: str = "bank_transfer",
        operator_jobcode: str,
        operator_name: str | None = None,
    ) -> Contract:
        """
        添加付款记录

        Args:
            contract_code: 合同编码
            amount: 付款金额
            description: 付款说明
            payment_date: 付款发生日期(YYYY-MM-DD),缺省取当天。
                【BF-054】原实现硬编码 timezone.now,历史付款无法回填真实日期。
            payment_method: 支付方式(自由文本,仅存于 paid_record 明细,不参与查询)。
            operator_jobcode: 操作人工号(M-05 入审计日志)
            operator_name: 操作人姓名(M-05 入审计日志)

        Returns:
            Contract: 更新后的合同实例

        【防重口径 / M-CONC-03】本端点非幂等：每次成功调用生成新 payment id 并追加条目，
        同一请求重放会产生重复付款。防重依赖两层：① 前端提交按钮 disable + loading
        （ContractPaymentRecord.vue::submitPayment 的 :loading 绑定与 submitting 置位/复位）；
        ② 本方法内 get_contract_for_update 行锁（见下方 # 【BF-092/I-4】注释）保证并发读-改-写一致。该口径符合
        《04-API接口规范》§4「POST 创建（单条）非幂等」。若产品改为要求「重放返回原结果」，
        须另立批次引入请求级幂等键（会改变 paid_record 条目结构，需走跨端契约评审），
        不得在本方法内静默加唯一性判断。
        """
        # 【BF-092/I-4】行锁防并发丢失更新: 读-改-写 paid_record 前锁定行
        try:
            contract = ContractSelector.get_contract_for_update(contract_code)
        except ResourceConflictError:
            raise
        except Contract.DoesNotExist:
            raise AppValidationError(detail=f"合同 {contract_code} 不存在", error_code="CONTRACT_NOT_FOUND")

        # 【BF-235 发现 3-2】入口统一量化(ROUND_HALF_UP 2 位),先于 <=0 判断——
        # 否则 0.004 穿过 >0 检查后被存成 "0.00";量化后 0.004→0.00 正确拒绝。
        # HTTP 面已被序列化器 DecimalField(12,2) 拦截,此处为程序化调用纵深防御。
        amount = quantize_amount(amount)
        if amount <= 0:
            raise AppValidationError(detail="付款金额必须大于0", error_code="INVALID_PAYMENT_AMOUNT")

        current_data = _parse_paid_record(contract.paid_record)
        current_data["payments"].append(
            _build_payment_entry(
                amount,
                description,
                payment_date=payment_date,
                payment_method=payment_method,
            )
        )
        entry = current_data["payments"][-1]
        contract.paid_record = json.dumps(current_data, ensure_ascii=False)
        _recalc_paid_amounts(contract)
        validate_payment_ceiling(contract)

        # 【BF-092/I-4】收敛为定向写字段,消除全字段回写并发风险
        contract.save(update_fields=["paid_record", "amount_paid", "amount_unpaid", "updated_at"])

        # 【M-05】审计留痕(载荷唯一实现见 contract_payment_audit)
        log_payment_added(contract, entry, amount, operator_jobcode=operator_jobcode, operator_name=operator_name)
        return contract

    @staticmethod
    @transaction.atomic
    def add_payment_record_batch(
        contract_code: str,
        payments: list[dict[str, Any]],
        operator_jobcode: str,
        operator_name: str | None = None,
    ) -> dict[str, Any]:
        """批量回填历史付款记录(DR-1: 循环框架复用 BatchOperationMixin,B-5 修法)

        【决策 Q-C】status 不开放为用户输入:每条内部执行 add → approve 两步,回填条目
        一律落在 approved。理由:① approved 保持「仅由 approve_payment_record 产生」这一
        单一入口,不开状态机后门;② approve 承载「谁批准了这笔付款」的业务控制,而
        paid_record 的 payment 结构无 approver 字段,直写会留下不可追溯的审批痕迹;
        ③ 调用方由「N 笔历史付款发 2N 次请求」降为 1 次,目标同样达成。
        需保留 pending 的历史条目时,调用方应改用单条 add_payment_record 端点。

        Args:
            contract_code: 合同编码
            payments: 付款条目列表,每项支持 amount / description / payment_date / payment_method
            operator_jobcode: 操作人工号(M-05 透传逐条审计并记 1 条汇总)
            operator_name: 操作人姓名(M-05 透传逐条审计并记 1 条汇总)

        Returns:
            Dict[str, Any]: 统一格式批量结果(total/success_count/fail_count/success_items/fail_items)
        """
        if not ContractSelector.get_contract_by_code(contract_code):
            raise AppValidationError(detail=f"合同 {contract_code} 不存在", error_code="CONTRACT_NOT_FOUND")

        def _add_item(idx: int, payment: Any) -> dict[str, Any]:
            added = ContractService.add_payment_record(
                contract_code,
                Decimal(str(payment["amount"])),
                str(payment.get("description") or ""),
                payment_date=payment.get("payment_date"),
                payment_method=str(payment.get("payment_method") or "bank_transfer"),
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )
            entry = _parse_paid_record(added.paid_record)["payments"][-1]
            approved = ContractService.approve_payment_record(
                contract_code,
                str(entry["id"]),
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )
            return {
                "id": entry["id"],
                "amount": entry["amount"],
                "date": entry["date"],
                "status": "approved",
                "recordcode": approved.recordcode,
            }

        result = BatchOperationMixin.batch_execute(
            items=payments,
            process_fn=_add_item,
        )

        # 【M-05】批量留痕(冻结决策②): 1 条请求级汇总(逐条 add/approve 已各自成账)
        log_payment_batch_summary(contract_code, result, operator_jobcode=operator_jobcode, operator_name=operator_name)
        return result

    @staticmethod
    @transaction.atomic
    def update_settlement_status(
        contract_code: str,
        status: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> Contract:
        """
        更新合同状态

        Args:
            contract_code: 合同编码
            status: 合同状态
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Returns:
            Contract: 更新后的合同实例
        """
        valid_statuses = dict(Contract.CONTRACT_STATUS_CHOICES)
        if status not in valid_statuses:
            raise AppValidationError(detail=f"无效的合同状态: {status}", error_code="INVALID_CONTRACT_STATUS")

        # 【BF-092/I-10】行锁 + 结算重算: 防陈旧读回写 + 状态流转后金额滞留旧口径
        try:
            contract = ContractSelector.get_contract_for_update(contract_code)
        except ResourceConflictError:
            raise
        except Contract.DoesNotExist:
            raise AppValidationError(detail=f"合同 {contract_code} 不存在", error_code="CONTRACT_NOT_FOUND")

        before_status = contract.contract_status
        try:
            ContractFSM.transition(contract, status)
        except ContractInvalidTransitionError as e:
            raise AppValidationError(detail=str(e), error_code="INVALID_CONTRACT_TRANSITION")
        # 【BF-092/I-10】FSM 已改内存 contract_status,_recalc 的结算分支可正确看到新状态;
        # 定向写字段,消除全字段回写并发风险
        _recalc_paid_amounts(contract)
        contract.save(update_fields=["contract_status", "amount_paid", "amount_unpaid", "updated_at"])

        # 【BF-246】审计载荷收口 _log_contract_status_update(DR-1,载荷零变化)
        _log_contract_status_update(contract, before_status, status, operator_jobcode, operator_name)

        return contract

    @staticmethod
    @transaction.atomic
    def recalculate_amounts_for_update(contract_code: str) -> Contract:
        """合同编辑后重算金额(BF-092/I-10: settlemented_price 可写但编辑不触发重算)

        ContractUpdateSerializer 允许直写 settlemented_price(不在 read_only_fields),
        编辑保存后须重算 amount_paid/amount_unpaid,否则结算价变更金额滞留旧口径。
        """
        try:
            contract = ContractSelector.get_contract_for_update(contract_code)
        except ResourceConflictError:
            raise
        except Contract.DoesNotExist:
            raise AppValidationError(detail=f"合同 {contract_code} 不存在", error_code="CONTRACT_NOT_FOUND")
        _recalc_paid_amounts(contract)
        contract.save(update_fields=["amount_paid", "amount_unpaid", "updated_at"])
        return contract

    @staticmethod
    def get_contract_statistics() -> dict[str, Any]:
        """获取合同统计信息"""
        return ContractSelector.get_contract_statistics()

    @staticmethod
    @transaction.atomic
    def delete_contract(
        contract_code: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> None:
        """
        删除合同(软删除)

        Args:
            contract_code: 合同编码
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名
        """
        try:
            contract = ContractSelector.get_contract_for_update(contract_code)
        except ResourceConflictError:
            raise
        except Contract.DoesNotExist:
            raise AppValidationError(detail=f"合同 {contract_code} 不存在或已删除", error_code="CONTRACT_NOT_FOUND")
        if AssetSelector.exists_by_contract(contract):
            raise AppValidationError(detail="合同存在关联资产,不允许删除", error_code="HAS_RELATED_ASSETS")
        GenericAuditService.log_delete(
            record_code=contract.contract_code,
            app_label="contract",
            description=f"删除合同: {contract.contract_name}",
            before_data={"contract_code": contract.contract_code, "contract_name": contract.contract_name},
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        contract.delete()

    @staticmethod
    def batch_create_contract(
        contract_data_list: list[dict[str, Any]],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> dict[str, Any]:
        """
        【新增】批量创建合同(逐条独立执行,返回详细结果)

        Args:
            contract_data_list: 合同数据列表

        Returns:
            Dict[str, Any]: 批量创建结果
        """
        ensure_batch_size(len(contract_data_list), MAX_BATCH_SIZE, "批量创建")

        def _create_item(idx: int, contract_data: Any) -> Contract:
            return ContractService.create_contract(
                copy.deepcopy(contract_data),
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )

        return BatchOperationMixin.batch_execute(
            items=contract_data_list,
            process_fn=_create_item,
        )

    @staticmethod
    def batch_delete_contract(
        contract_codes: list[str],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> dict[str, Any]:
        """
        批量删除合同(软删除,逐条独立执行)
        """

        def _delete_item(contract_code: str) -> None:
            ContractService.delete_contract(
                contract_code,
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )

        return BatchOperationMixin.batch_delete_execute(
            ids=contract_codes,
            process_fn=_delete_item,
        )

    @staticmethod
    @transaction.atomic
    def delete_payment_record(
        contract_code: str,
        payment_id: str,
        operator_jobcode: str,
        operator_name: str | None = None,
    ) -> Contract:
        """
        删除支付记录(软删除:status → deleted)

        Args:
            contract_code: 合同编码
            payment_id: 支付记录 ID
            operator_jobcode: 操作人工号(M-05 入审计日志)
            operator_name: 操作人姓名(M-05 入审计日志)

        Returns:
            Contract: 更新后的合同实例
        """
        # 【BF-092/I-4】行锁防并发丢失更新
        try:
            contract = ContractSelector.get_contract_for_update(contract_code)
        except ResourceConflictError:
            raise
        except Contract.DoesNotExist:
            raise AppValidationError(detail=f"合同 {contract_code} 不存在", error_code="CONTRACT_NOT_FOUND")

        data = _parse_paid_record(contract.paid_record)
        deleted_amount: str | None = None
        for p in data["payments"]:
            if p["id"] == payment_id:
                deleted_amount = p["amount"]
                p["status"] = "deleted"
                break
        else:
            raise AppValidationError(detail="支付记录不存在", error_code="PAYMENT_NOT_FOUND")

        contract.paid_record = json.dumps(data, ensure_ascii=False)
        # 【BF-053】软删必须重算金额:原实现只改 paid_record,amount_paid 仍含该笔且永不回落
        _recalc_paid_amounts(contract)
        contract.save(update_fields=["paid_record", "amount_paid", "amount_unpaid", "updated_at"])

        # 【M-05】审计留痕(载荷唯一实现见 contract_payment_audit)
        log_payment_deleted(
            contract, payment_id, deleted_amount, operator_jobcode=operator_jobcode, operator_name=operator_name
        )
        return contract

    @staticmethod
    @transaction.atomic
    def approve_payment_record(
        contract_code: str,
        payment_id: str,
        operator_jobcode: str,
        operator_name: str | None = None,
    ) -> Contract:
        """
        审核通过支付记录(status → approved)

        Args:
            contract_code: 合同编码
            payment_id: 支付记录 ID
            operator_jobcode: 操作人工号(M-05 入审计日志)
            operator_name: 操作人姓名(M-05 入审计日志)

        Returns:
            Contract: 更新后的合同实例
        """
        # 【BF-092/I-4】行锁防并发丢失更新
        try:
            contract = ContractSelector.get_contract_for_update(contract_code)
        except ResourceConflictError:
            raise
        except Contract.DoesNotExist:
            raise AppValidationError(detail=f"合同 {contract_code} 不存在", error_code="CONTRACT_NOT_FOUND")

        data = _parse_paid_record(contract.paid_record)
        for p in data["payments"]:
            if p["id"] == payment_id:
                if p["status"] == "deleted":
                    raise AppValidationError(detail="已删除的支付记录不可审核", error_code="PAYMENT_ALREADY_DELETED")
                p["status"] = "approved"
                break
        else:
            raise AppValidationError(detail="支付记录不存在", error_code="PAYMENT_NOT_FOUND")

        contract.paid_record = json.dumps(data, ensure_ascii=False)
        # 【BF-053】与 delete 同理走共用重算:Q-A 口径下 pending 已计入 amount_paid,
        # 故 approve 不改变金额,但仍统一走单一实现,避免日后口径调整时再次分叉
        _recalc_paid_amounts(contract)
        contract.save(update_fields=["paid_record", "amount_paid", "amount_unpaid", "updated_at"])

        # 【M-05】审计留痕(载荷唯一实现见 contract_payment_audit)
        log_payment_approved(contract, payment_id, operator_jobcode=operator_jobcode, operator_name=operator_name)
        return contract
