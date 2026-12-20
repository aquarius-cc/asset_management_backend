"""
支付记录文本解析工具(共享 parser,DR-1 单一实现)

供 0025_backfill_legacy_data 迁移回填与运行期 contract_service._parse_paid_record
的文本回退分支共用。历史背景:paid_record 曾为纯文本格式(见
migrations/0010_migrate_paid_record_to_json.py),该迁移被剥空(Stripped)后,
转换逻辑由 0025 接管;本模块只含纯文本解析,不含任何业务副作用。

纯度约束(F4):无 Model/Service 依赖,仅 stdlib + django.utils.timezone,
可在迁移函数体内延迟导入(避开 utils/__init__ 急切导入链)。
"""

import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.utils import timezone


# AI_REVIEW_NEEDED: regex validation required
_TEXT_PAYMENT_PATTERN = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}): 付款 ([\d.]+) 元(?: - (.+)?)?")


def quantize_amount(value: Decimal) -> Decimal:
    """金额统一量化到 2 位小数(ROUND_HALF_UP,DR-1 单一实现)

    BF-235:文本回填(:47 原内联量化)与 add_payment_record 入口、
    build_payment_entry 明细构造共用同一实现。先例口径见
    parse_text_payment_records docstring:1000.005 → 1000.01。
    """
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def parse_text_payment_records(text: str) -> list[dict[str, Any]]:
    """解析纯文本支付记录为结构化列表。

    文本格式示例(正则与旧 0010 一致):
    "2024-01-15 10:00:00: 付款 10000 元 - 首付款\n2024-02-20 14:30:00: 付款 5000 元"

    每条返回 {date, recorded_at, amount, description}:
    - date: YYYY-MM-DD
    - recorded_at: 带时区 ISO 串(+08:00,settings TIME_ZONE=Asia/Shanghai)
    - amount: Decimal 量化两位(ROUND_HALF_UP,如 1000.005 → 1000.01)
    - description: 尾部描述,无则空串(原 0010 口径:strip 后落库)

    空/空白文本 → [];非法日历时间行(如 2024-13-45 99:99:99)或金额
    无法解析的行(正则允许连续点,如 1.2.3)跳过,不中断整段解析。
    """
    if not text or not text.strip():
        return []

    items: list[dict[str, Any]] = []
    for timestamp, amount_raw, description in _TEXT_PAYMENT_PATTERN.findall(text):
        try:
            naive_dt = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S")
            amount = quantize_amount(Decimal(amount_raw))
        except (ValueError, ArithmeticError):
            # 非法日历时间(strptime ValueError)或畸形金额(Decimal InvalidOperation ⊂ ArithmeticError):
            # 跳过该行,与旧 0010 的 float+ValueError 跳行口径一致
            continue
        items.append(
            {
                "date": timestamp.split(" ")[0],
                "recorded_at": timezone.make_aware(naive_dt).isoformat(),
                "amount": amount,
                "description": description.strip() if description else "",
            }
        )
    return items
