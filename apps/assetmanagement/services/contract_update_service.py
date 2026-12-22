"""合同编辑收口服务(BF-246 发现 1-1/1-2 + 两项加固)

唯一写入路径:视图 perform_update 与本模块共用,杜绝「无锁读 + 全字段回写」
TOCTOU 与「状态路径写先于锁」两处分叉。

【依赖方向(冻结决策,零成环)】本模块 → contract_service 单向 import
(_recalc_paid_amounts / _log_contract_status_update 两个模块级 helper),
零反向边——contract_service 不 import 本模块,防 services/__init__.py:36
急切导入链成环(启动期 ImportError)。独立函数而非 ContractService 类方法
系 DR-5 行数余量(487/500)与成环双重约束下的拍板方案。

【与 update_settlement_status 的分工】独立端点(:260-275)与既有测试仍走
ContractService.update_settlement_status(保留公开,不删不标 deprecated);
本函数收口的是 PUT/PATCH 编辑面(字段编辑 + 可选状态变更单事务单锁)。
"""

from typing import Any

from django.db import transaction

from apps.assetmanagement.models import Contract
from apps.assetmanagement.selectors import ContractSelector
from apps.assetmanagement.services.contract_service import _log_contract_status_update, _recalc_paid_amounts
from apps.assetmanagement.state_machine.contract_fsm import ContractFSM, ContractInvalidTransitionError
from core.exceptions import AppValidationError, ResourceConflictError


# 客户端金额字段黑名单(加固 2):序列化器 read_only 之外的纵深防御。
# 注意边界:仅约束「客户端来源的键」——重算产生的 amount_paid/amount_unpaid
# 是服务端合法写入(见 _recalc_paid_amounts),不受此断言约束。
_FORBIDDEN_CLIENT_FIELDS = frozenset({"paid_record", "amount_paid", "amount_unpaid"})

# 重算触发键(发现 1-1):状态变更 或 金额口径字段变更均需重算,
# 原视图触发条件仅 settlemented_price,contract_amount 变更滞留旧口径。
_RECALC_TRIGGER_FIELDS = frozenset({"settlemented_price", "contract_amount"})


@transaction.atomic
def update_contract_fields(
    contract_code: str,
    validated_data: dict[str, Any],
    *,
    operator_jobcode: str | None = None,
    operator_name: str | None = None,
) -> Contract:
    """合同编辑唯一写入路径(七步收口,BF-246)

    Args:
        contract_code: 合同编码(定位键,不可变——contract_code 已入序列化器
            read_only_fields,本函数亦不接收其作为可写字段)
        validated_data: 序列化器校验后的载荷拷贝(仅含客户端提交的键)
        operator_jobcode: 操作人工号(状态变更审计用)
        operator_name: 操作人姓名(状态变更审计用)

    Returns:
        Contract: 锁内重读并写库后的新实例(调用方须以返回值替换
        serializer.instance,否则响应序列化旧快照)

    Raises:
        ResourceConflictError: 行锁超时(409,经 lock_row_or_409 统一映射)
        AppValidationError: CONTRACT_NOT_FOUND / FORBIDDEN_UPDATE_FIELD /
            INVALID_CONTRACT_STATUS / INVALID_CONTRACT_TRANSITION

    【为何锁内重读而非接收旧实例】发现 1-2 的成因即「View 传入陈旧
    serializer.instance 上 setattr + save」——即使加行锁,写入的仍是旧快照值
    (TOCTOU 窗口在读取与加锁之间)。本函数自取锁重读,窗口闭合。

    【为何 version 普通赋值禁 F()】行锁已持有不会丢更新;F() 会让内存实例
    暂存 CombinedExpression,而视图侧 refresh_from_db() 仅在重算触发时执行,
    纯编辑响应会序列化出表达式对象。
    """
    # ① 唯一取锁点:行锁 + 锁内重读(DR-1 复用 contract_selector 既有实现)
    try:
        contract = ContractSelector.get_contract_for_update(contract_code)
    except ResourceConflictError:
        raise
    except Contract.DoesNotExist:
        raise AppValidationError(detail=f"合同 {contract_code} 不存在", error_code="CONTRACT_NOT_FOUND") from None

    data = dict(validated_data)

    # ② 客户端金额字段防御断言(加固 2,仅约束客户端来源的键)
    forbidden = _FORBIDDEN_CLIENT_FIELDS & set(data)
    if forbidden:
        raise AppValidationError(
            detail=f"金额字段不可直接更新: {', '.join(sorted(forbidden))}",
            error_code="FORBIDDEN_UPDATE_FIELD",
        )

    # ③ 弹出状态键(状态变更走 FSM,不直接 setattr 绕过状态机)
    target_status = data.pop("contract_status", None)

    # ④ 定向 setattr:仅写请求中出现的键,其余字段保持库值(防陈旧快照回写)
    keys = list(data.keys())
    for key in keys:
        setattr(contract, key, data[key])

    # ⑤ 状态变更:白名单校验 + 内联 FSM(单实现,DR-1)
    before_status = contract.contract_status
    status_changed = target_status is not None and target_status != before_status
    if target_status is not None:
        # 白名单先于 FSM:FSM 对非法值抛 ContractInvalidTransitionError,
        # 会被错误映射成 INVALID_CONTRACT_TRANSITION——与 update_settlement_status
        # :393-395 既有语义对齐(test_contract_service.py:135 锁定)
        valid_statuses = dict(Contract.CONTRACT_STATUS_CHOICES)
        if target_status not in valid_statuses:
            raise AppValidationError(detail=f"无效的合同状态: {target_status}", error_code="INVALID_CONTRACT_STATUS")
        if status_changed:
            try:
                ContractFSM.transition(contract, target_status)
            except ContractInvalidTransitionError as e:
                raise AppValidationError(detail=str(e), error_code="INVALID_CONTRACT_TRANSITION") from e

    # ⑥ 重算触发(发现 1-1):状态变更 或 金额口径字段变更;同实例自洽,
    #    不调 validate_payment_ceiling(上限豁免口径沿用 contract_payment_guard.py:19,不动)
    recalc = status_changed or bool(_RECALC_TRIGGER_FIELDS & set(data))
    if recalc:
        _recalc_paid_amounts(contract)

    # ⑦ version 推进(普通赋值,禁 F(),理由见模块 docstring)+ 定向 save
    contract.version = contract.version + 1
    update_fields = [*keys, "version", "updated_at"]
    if status_changed:
        update_fields.append("contract_status")
    if recalc:
        update_fields += ["amount_paid", "amount_unpaid"]
    contract.save(update_fields=update_fields)

    # ⑧ 审计(载荷与 update_settlement_status 逐键一致,helper 单一实现)
    if status_changed:
        _log_contract_status_update(contract, before_status, target_status, operator_jobcode, operator_name)

    return contract
