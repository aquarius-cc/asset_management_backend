"""
支付记录构造与汇总服务(纯函数,DR-1 单一实现)

从 contract_service.py 拆出(BF-053 单一实现脉络),运行期与
0025_backfill_legacy_data 迁移回填共用,四处业务逻辑各单一实现:
- build_payment_entry: 构造单条付款记录(期初已付与常规付款共用)
- sum_active_paid: 汇总非 deleted 付款金额(Q-A 口径:含 pending)
- calculate_amount_unpaid: 未付金额计算(结算三态口径单一实现)

纯度约束(F4):无 Model/Service 依赖,仅 stdlib + django.utils.timezone,
可在迁移函数体内延迟导入(避开 services/__init__ 急切导入链)。
"""

import uuid
from decimal import Decimal
from typing import Any

from django.utils import timezone

from utils.datetime_utils import isoformat_cst
from utils.payment_record import quantize_amount


# 结算口径三态(与 ContractFSM 终态段一致,原 _recalc_paid_amounts 内联元组原样迁出)
_SETTLEMENT_STATES = ("settlement_done", "final_check", "project_finished")


def build_payment_entry(
    amount: Decimal,
    description: str = "",
    *,
    payment_date: str | None = None,
    payment_method: str = "bank_transfer",
    status: str = "pending",
    created_at: str | None = None,
) -> dict[str, Any]:
    """构造单条付款记录(DR-1: 期初已付与常规付款共用同一构造函数)

    payment_date 缺省取当天(BF-054: 原实现硬编码 timezone.now,历史付款无法回填真实日期)。
    created_at 缺省恒为「录入时间」(now),与 payment_date(付款发生时间)语义分离;
    0025 迁移回填显式传 recorded_at(历史时间戳,+08:00 ISO)保真原形态[G5]。
    """
    return {
        "id": f"pay_{uuid.uuid4().hex[:12]}",
        "date": payment_date or timezone.now().strftime("%Y-%m-%d"),
        "amount": str(quantize_amount(amount)),
        "description": description,
        "payment_method": payment_method,
        "status": status,
        "created_at": created_at if created_at is not None else isoformat_cst(),
    }


def sum_active_paid(payments: list[Any]) -> Decimal:
    """汇总非 deleted 付款金额

    【Q-A 口径】含 pending,语义为「已登记付款额」而非「已核销额」——与既有
    add_payment_record 行为一致(新增即计入),故 delete 时扣减、approve 时不变。
    """
    total = Decimal("0")
    for payment in payments:
        if not isinstance(payment, dict) or payment.get("status") == "deleted":
            continue
        try:
            total += Decimal(str(payment.get("amount", "0")))
        except ArithmeticError:
            # 旧格式纯文本记录无合法 amount,跳过该条而非中断整笔重算
            continue
    return total


def get_payment_ceiling(
    contract_status: str,
    settlemented_price: Decimal | None,
    contract_amount: Decimal | None,
) -> Decimal | None:
    """付款上限(单一实现,DR-1,BF-235 发现 3-1)

    结算三态且有结算价 → settlemented_price;否则 contract_amount。
    返回 None 表示无定义上限(合同金额未录入),调用方跳过上限校验。
    falsy 口径与 calculate_amount_unpaid 一致(settlemented_price=0 视同未设)。
    """
    if contract_status in _SETTLEMENT_STATES and settlemented_price:
        return settlemented_price
    return contract_amount


def calculate_amount_unpaid(
    contract_status: str,
    settlemented_price: Decimal | None,
    contract_amount: Decimal | None,
    amount_paid: Decimal,
) -> Decimal:
    """未付金额(BF-053 单一实现)

    结算三态(settlement_done/final_check/project_finished)且有结算价 →
    结算价 - 已付;否则合同金额 - 已付(合同金额 None 视同 0,与现行
    ``(contract_amount or 0)`` 口径等价)。
    """
    ceiling = get_payment_ceiling(contract_status, settlemented_price, contract_amount)
    return (ceiling or Decimal("0")) - amount_paid
