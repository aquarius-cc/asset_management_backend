"""员工快照派生微纯函数（BF-230 批次 1，DR-1 跨域共用单源）。

【职责边界】
本模块只放「员工 → (姓名, 工号) 快照对」的无副作用纯函数，供 assetmanagement（Asset
三组 6 列快照）与 unregisteredasset（发现人 2 列快照）两侧共用。独立成模块的理由：
- 放入任一 models.py 会造成 models→models 加载环（Employee 与 Asset/UnregisteredAsset
  互有字符串引用）；
- 放入 utils/ 违反 DR-4 业务语义归属（快照派生是员工域业务规则，非通用工具）。
落位先例：apps/usermanagement/selector_locks.py（员工域跨包共用原语，被
assetmanagement 侧 employee_fk_guard 消费）。

【调用约定】
- 入参为 Employee 实例或 None（FK 目标物理缺失时调用方已捕获 ObjectDoesNotExist，
  不会传 None 进来——本函数对 None 的归一仅防御编程契约完整性）。
- 字段缺失（如 Employee 子集查询未 select 对应列）归一为 ""，不抛异常。
- 返回 (name, jobcode)，空值一律 ""（非 None）——与 Asset 侧既有快照空值口径一致。
"""

from typing import Any


def employee_name_jobcode(employee: Any) -> tuple[str, str]:
    """员工 → (姓名, 工号)；None 或字段缺失归一为 ("", "")。

    Args:
        employee: Employee 实例（或任何带 employee_name/employee_jobcode 属性的对象），
            可为 None。

    Returns:
        tuple[str, str]: (employee_name or "", employee_jobcode or "")。
    """
    if employee is None:
        return ("", "")
    return (getattr(employee, "employee_name", "") or "", getattr(employee, "employee_jobcode", "") or "")
