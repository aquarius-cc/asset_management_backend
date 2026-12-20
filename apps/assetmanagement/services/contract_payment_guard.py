"""合同付款上限守卫(BF-235 发现 3-1,DR-5 行数余量拆分)

从 contract_service.py 拆出(逻辑行超限 500→504),单一职责:
重算后校验 amount_paid 不超付款上限。与 _recalc_paid_amounts 同风格,
仅依赖 services/payment_record.get_payment_ceiling,无副作用。
"""

from apps.assetmanagement.models import Contract
from apps.assetmanagement.services.payment_record import get_payment_ceiling
from core.exceptions import AppValidationError


def validate_payment_ceiling(contract: Contract) -> None:
    """重算后校验付款上限(发现 3-1,BF-235):有上限时 amount_paid 不得超限

    【为何在重算后校验】_recalc_paid_amounts 已把 amount_paid 重算为
    Σ 非 deleted 付款(Q-A 口径含 pending),直接比对即可,不重复解析 paid_record。
    【None 上限】合同金额/结算价均未录入时无定义上限,跳过校验(规则文档登记口径)。
    【豁免路径】update_settlement_status / recalculate_amounts_for_update 不调本
    函数——结算价下调至低于已付属合法场景(调减/退款),拦截反而错。
    """
    ceiling = get_payment_ceiling(
        contract.contract_status,
        contract.settlemented_price,
        contract.contract_amount,
    )
    if ceiling is not None and contract.amount_paid is not None and contract.amount_paid > ceiling:
        raise AppValidationError(
            detail=f"付款金额超限: 累计已付 {contract.amount_paid} 元,超过上限 {ceiling} 元",
            error_code="PAYMENT_EXCEEDS_CEILING",
        )
