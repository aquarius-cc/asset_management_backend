"""业务时区时间格式化工具（DR-4/DR-1 单一实现）"""

from datetime import datetime

from django.utils import timezone


def isoformat_cst(value: datetime | None = None) -> str:
    """将 aware datetime 转为业务时区（Asia/Shanghai，+08:00）ISO 8601 串。

    value 缺省取 timezone.now()；与根级 §3 日期时间格式契约对齐。
    """
    if value is None:
        value = timezone.now()
    return timezone.localtime(value).isoformat()
