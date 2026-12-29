"""【BF-266 R10】审计日志读侧角色脱敏单源。

非 system_admin 角色读审计日志时，对 authuser 域的 record_code/operator_jobcode
与 before_data/after_data 中的 auth_username/email 字段掩码（库值/关联键不变，零迁移）。
写侧 description 已掩码（BF-261），本模块仅处理读侧序列化面。

形态参照 core/field_visibility.py:79-83 的 list 分支先例：递归 dict+list、只掩码键命中值、
不删键、不处理 description（写侧已掩码）。独立小模块避免 audit_log_views.py 现 479 行
逼近 BR-6 红线（500 行逻辑行上限）。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.permissions import is_system_admin
from core.pii import mask_login_identifier


# authuser 域需掩码的快照字段（before_data/after_data 递归掩码目标）
_AUTHUSER_PII_FIELDS = frozenset({"auth_username", "email"})


def include_audit_pii(request: Any) -> bool:
    """【BF-266 角色判定单源】request is None 或 is_system_admin(request.user) 返 True。

    与 AuditLogSerializer 的 include_ip/include_pii 判定合并为同一布尔（DR-1）。
    request=None（非 HTTP 上下文，如测试/脚本）过声明保留（返 True）。
    """
    if request is None:
        return True
    return is_system_admin(request.user)


def _mask_snapshot_value(value: Any, *, include_pii: bool) -> Any:
    """递归掩码快照 dict/list 中的 auth_username/email 字段（只掩码键命中值，不删键）。

    include_pii=True 时原样返回（过声明保留）；False 时对命中字段应用 mask_login_identifier。
    非容器原样返回；幂等（已掩码值再掩结果不变——mask_login_identifier 对掩码形态如
    "138****5678" 原样透传，零误伤）。
    """
    if include_pii:
        return value
    if isinstance(value, dict):
        return {
            key: (
                mask_login_identifier(val)
                if key in _AUTHUSER_PII_FIELDS and isinstance(val, str)
                else _mask_snapshot_value(val, include_pii=include_pii)
            )
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_mask_snapshot_value(item, include_pii=include_pii) for item in value]
    return value


def _mask_authuser_fields(data: dict[str, Any], *, include_pii: bool) -> dict[str, Any]:
    """【BF-266】authuser 域顶层字段掩码（record_code/operator_jobcode）+ 快照递归掩码。"""
    if include_pii:
        return data
    # authuser 域：record_code/operator_jobcode 掩码
    if data.get("app_label") == "authuser":
        if isinstance(data.get("record_code"), str):
            data["record_code"] = mask_login_identifier(data["record_code"])
        if isinstance(data.get("operator_jobcode"), str):
            data["operator_jobcode"] = mask_login_identifier(data["operator_jobcode"])
    # before_data/after_data 递归掩码
    for field in ("before_data", "after_data"):
        if field in data and data[field] is not None:
            data[field] = _mask_snapshot_value(data[field], include_pii=include_pii)
    return data


def mask_audit_log_for_viewer(record: Any, *, include_pii: bool) -> dict[str, Any]:
    """【BF-266 读侧脱敏单源】非 system_admin 时对 authuser 域记录掩码 PII 字段。

    Args:
        record: AuditLog model 实例或 Mapping（dict 形态，如序列化器已构造的 data）。
        include_pii: True 时返回未脱敏拷贝（system_admin 或 request=None 过声明）；
            False 时对 app_label == "authuser" 的 record_code/operator_jobcode 与
            before_data/after_data 中的 auth_username/email 掩码。

    Returns:
        脱敏后的 dict（不修改原 model/原 dict——拷贝语义）。

    【写侧边界】description 已写侧掩码（BF-261），本函数不重复处理。
    【库值边界】record_code 关联键与历史库值完全不变、零迁移（BF-266 拍板口径）。
    """
    # Mapping 输入：拷贝全部键，按 include_pii 决定脱敏
    if isinstance(record, Mapping):
        data = dict(record)
        return _mask_authuser_fields(data, include_pii=include_pii)

    # model 输入：按固定字段集转 dict（operation_time 保留原始类型）
    data = {
        "record_code": record.record_code,
        "app_label": record.app_label,
        "operation_type": record.operation_type,
        "operation_time": record.operation_time,
        "operator_jobcode": record.operator_jobcode,
        "operator_name": record.operator_name,
        "before_data": record.before_data,
        "after_data": record.after_data,
        "description": record.description,
        "ip_address": record.ip_address,
    }
    return _mask_authuser_fields(data, include_pii=include_pii)
