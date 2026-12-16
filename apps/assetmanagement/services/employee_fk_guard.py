"""
员工 FK 写侧守卫三分支 wrapper(G2 写侧竞态收口,BF-223/3-4 尾项)

【职责边界】
本模块只放错误映射(400/404 两 wrapper),锁原语在
apps.usermanagement.selector_locks(弱锁构造 + 批量锁内复检单源,DR-1)。
本文件是唯一跨包 import 点(先例: asset_service.py:18 import EmployeeSelector);
六个消费点(asset_service / out_asset_service / recycle_asset_service)与本文件
同包,接线处零跨包 import。

【三分支消费口径(G2 定稿拍板)】
- 400 _ensure_employees_not_deleted: 挂接语义(人不可用即拒)— 写面 1/2/4/5
- 404 _ensure_employee_not_deleted_404: 挂接语义但口径随 change_outasset_employee
  既有契约(BF-012 拍板,账本:743)— 写面 3
- 降级清空(无 wrapper): 恢复语义(人不可用则还原为空,删除照常成功)— 写面 6/7
  直接消费 lock_employees_for_attach 返回值,缺失置 None;不抛异常是刻意设计:
  拒绝会使 cancel_recycle/cancel_outasset 对「历史人员已软删」的记录永久不可删
  (确定性死锁: 回收时主表人员字段已清空 recycle_asset_service.py:288-289,
  删除守卫只查 Asset 主表三 FK,OutAsset 历史字段无守卫覆盖)。

【None 早退必须每个 wrapper 各自显式写,不可省】
单源返回 None 有二义: 入参 None=合法空 FK(三 serializer 字段均 allow_null=True,
required=False,asset_crud_serializers.py:211/218/225 — 须放行);
锁内复检 None=软删命中(须拒绝)。wrapper 无法从返回值反推入参,故首行早退。
范式对齐 _ensure_contract_not_deleted(asset_service.py:68-69)与
_ensure_department_not_deleted(employee_service.py:57-58): 均自己早退不依赖被调方。
"""

from collections.abc import Sequence
from typing import Any

from apps.usermanagement.selector_locks import lock_employees_for_attach
from core.exceptions import AppValidationError, NotFoundError


def _employee_label(employee: Any) -> str:
    """错误文案员工标识归一(对齐 _ensure_contract_not_deleted:73 的 code 归一范式)"""
    return str(getattr(employee, "employee_jobcode", None) or getattr(employee, "recordcode", None) or employee)


def _ensure_employees_not_deleted(employees: Sequence[Any]) -> None:
    """400 wrapper: 挂接语义写侧守卫(写面 1/2/4/5)。

    None 早退(合法空 FK 放行)→ 批量锁内复检(recordcode 升序)→
    任一缺失抛 EMPLOYEE_NOT_FOUND(400,按入参字段序定位首个缺失者)。
    """
    non_null = [emp for emp in employees if emp is not None]
    if not non_null:
        return
    found = lock_employees_for_attach(non_null)
    for emp in non_null:  # 按入参顺序(调用方按字段固定序组组传入)定位首个缺失者
        if (getattr(emp, "recordcode", None) or "") not in found:
            raise AppValidationError(
                detail=f"员工 {_employee_label(emp)} 不存在或已删除", error_code="EMPLOYEE_NOT_FOUND"
            ) from None


def _ensure_employee_not_deleted_404(employee: Any, jobcode: str) -> None:
    """404 wrapper: change_outasset_employee 专属(写面 3,BF-012 拍板口径)。

    None 早退属防御完好性(该入口前置已对解析失败抛 NotFoundError,
    asset_service.py:452-456);缺失抛 NotFoundError(404),文案逐字
    f"员工 {jobcode} 不存在"(test_asset_service_gaps.py:211-229 逐字断言锁定)。
    """
    if employee is None:
        return
    found = lock_employees_for_attach([employee])
    if (getattr(employee, "recordcode", None) or "") not in found:
        raise NotFoundError(detail=f"员工 {jobcode} 不存在") from None


def resolve_for_degrade(employee: Any) -> Any:
    """降级清空取值器(写面 6/7 恢复语义专用,不抛异常)。

    None 入参原样返回(合法无值);锁内复检缺失返回 None(调用方置 None = 清空);
    存活返回锁内实例。单源 lock_employees_for_attach 的 None 二义在此路径
    无影响 — 两种 None 的处置同为「置空」。
    """
    if employee is None:
        return None
    found = lock_employees_for_attach([employee])
    if (getattr(employee, "recordcode", None) or "") not in found:
        return None
    return found[getattr(employee, "recordcode", None) or ""]
