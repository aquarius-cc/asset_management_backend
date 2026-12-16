"""
行锁原语与员工 FK 锁内复检(G2 写侧竞态收口,BF-223/3-4 尾项)

【边界声明 — import 禁令(硬约束,破即模块加载期崩)】
本模块只允许 import:
- django.db / django.db.models(框架层)
- apps 模型(apps.usermanagement.models 等;链终端已验:models.py 只依赖
  utils.department_cache + core.models,core/department_scope.py 只到 models 层)
禁止 import 任何 selectors 模块(DepartmentSelector / EmployeeSelector 等)。
一旦写成 `from apps.usermanagement.selectors import ...` 即闭合为
selector_locks → selectors → selector_locks 环,Python 在模块加载期抛 ImportError。
DR-1: 弱锁 queryset 构造在此单源收敛,DepartmentSelector / EmployeeSelector 均改调本模块。

【两域排序键差异 — 刻意设计,禁"统一"】
- 部门侧(lock_rows_for_move)按 department_code 排序: 部门编码是唯一行标识且不复用。
- 员工侧(lock_employees_for_attach)按 recordcode 排序: employee_jobcode 可复用
  (BF-215 账本:11762 已记该坑),recordcode 才是 FK to_field 的稳定行键。

【锁形态】
PG → select_for_update(no_key=True) 弱锁 / 非 PG 回落普通锁(照
DepartmentSelector.lock_row_for_create_guard 与 contract_selector._lock_contract 先例)。
删除侧保持 FOR UPDATE 强锁(_lock_employee_for_delete),与写侧弱锁的冲突关系:
先挂后删 → 删方等写侧提交;先删后挂 → 写侧锁内复检 is_deleted=False 拒绝。
"""

from collections.abc import Sequence
from typing import Any

from django.db import connection
from django.db.models import Model, QuerySet

from apps.usermanagement.models import Department, Employee


def weak_lock_queryset[M: Model](model: type[M]) -> QuerySet[M]:
    """弱锁 queryset 构造单源(DR-1): PG → no_key 弱锁 / 非 PG → 普通锁。

    Args:
        model: 目标模型类(调用方传入,本函数不 import 具体模型语义)

    Returns:
        已施加 select_for_update 的 QuerySet(未过滤,由调用方补 filter)
    """
    # django-stubs 对 type[M] 不推断 all_objects(自定义 Manager 属性),精确码忽略
    if connection.vendor == "postgresql":
        return model.all_objects.select_for_update(no_key=True)  # type: ignore[attr-defined,no-any-return]
    return model.all_objects.select_for_update()  # type: ignore[attr-defined,no-any-return]


class DepartmentLockMixin:
    """部门域行锁方法单源(G2 搬移,BF-223/3-4 尾项附带 DR-1 收敛)。

    四方法自 selectors.py::DepartmentSelector 原样搬移(调用点形态保持
    DepartmentSelector.xxx(...) 不变,mixin 继承后属性解析仍生效 —
    monkeypatch/setattr 与 mock.patch 字符串路径双锚均不破,
    test_department_service.py:312/318 与 test_department_update_api.py:177)。

    【排序键差异 — 刻意设计】lock_rows_for_move 按 department_code 排序
    (部门编码唯一且不复用);员工侧 lock_employees_for_attach 按 recordcode
    (employee_jobcode 可复用,BF-215 账本:11762)。禁"统一"。
    """

    @staticmethod
    def lock_rows_for_move(department_code: str, target_parent_code: str | None) -> dict[str, Department]:
        """select_for_update 定序锁定移动双方行,返回 编码->部门 映射

        【M-27】move_department 专用:单查询按 department_code 升序取行,
        两行在同一定序下获取,避免「互换移动」双向持锁死锁。
        须在调用方 @transaction.atomic 内使用;移为根(None)或自身移动时只锁单行。
        """
        codes = {department_code}
        if target_parent_code is not None:
            codes.add(target_parent_code)
        rows = Department.objects.select_for_update().filter(department_code__in=codes).order_by("department_code")
        return {row.department_code: row for row in rows}

    @staticmethod
    def lock_row_for_delete(code: str) -> Department | None:
        """删除守卫专用: 行锁内读取未删除部门, 已软删/不存在返回 None。

        【BF-215】锁形态照 lock_rows_for_move(M-27 部门域先例裸 select_for_update):
        锁内复检语义, 无独立锁超时映射(同 M-27 口径)。SoftDeleteManager 自动排除软删行。
        须在调用方 @transaction.atomic 内使用。

        Args:
            code: 部门编码

        Returns:
            锁内部门实例或 None
        """
        return Department.objects.select_for_update().filter(department_code=code).first()

    @staticmethod
    def lock_row_for_create_guard(recordcode: str) -> Department | None:
        """【BF-216】写侧守卫专用: 按 recordcode 弱锁行内读取部门, 已软删/不存在返回 None。

        锁形态由 weak_lock_queryset 单源收敛(G2 DR-1): PG → no_key 弱锁 /
        非 PG 回落普通锁。锁键 = recordcode(防软删后 department_code 复用锁错行, BF-215 账本:11762)。
        用 all_objects(SoftDeleteManager 默认排除软删行则锁不到软删行)+ 显式 is_deleted=False 锁内复检。
        须在调用方 @transaction.atomic 内使用。

        Args:
            recordcode: 部门 recordcode(FK to_field)。Returns: 锁内未删除部门实例或 None。
        """
        return weak_lock_queryset(Department).filter(recordcode=recordcode, is_deleted=False).first()

    @staticmethod
    def lock_row_for_update(code: str) -> Department | None:
        """更新专用(M1): 行锁内读取未删除部门, 已软删/不存在返回 None。

        锁形态照 lock_row_for_delete(M-27 部门域先例裸 select_for_update):
        防并发丢更新, 无独立锁超时映射(同 M-27 口径)。SoftDeleteManager 自动排除软删行。
        须在调用方 @transaction.atomic 内使用。

        Args:
            code: 部门编码

        Returns:
            锁内部门实例或 None
        """
        return Department.objects.select_for_update().filter(department_code=code).first()


def lock_employees_for_attach(employees: Sequence[Any]) -> dict[str, Employee]:
    """员工 FK 挂接前批量锁内复检(G2 写侧守卫唯一对外锁入口)。

    去 None → 按 recordcode 去重 → **recordcode 升序**逐个加锁 →
    all_objects + is_deleted=False 锁内复检 → 返回 {recordcode: 存活实例}。
    缺失的 recordcode 即「已软删或不存在」,由调用方 wrapper 决定 400/404/降级。

    锁序按 recordcode 升序而非入参字段序: 防「两事务交换 applicant/manager
    员工身份」时以相反顺序获取同一批员工行造成交叉死锁(对齐
    lock_rows_for_move 按 department_code 定序的先例)。同一员工占两字段只锁一次。

    须在调用方 @transaction.atomic 内使用(锁作用域=调用方事务)。

    Args:
        employees: Employee 实例序列(可含 None;非实例元素按 recordcode 属性归一)

    Returns:
        dict[str, Employee]: {recordcode: 锁内存活实例};入参全空/全 None → {}
    """
    if not employees:
        return {}

    # 归一 + 去重: recordcode 为 None 的异常实例保留(锁内必检不到 → 调用方拒绝)
    keyed: dict[str, Any] = {}
    for emp in employees:
        if emp is None:
            continue
        recordcode = getattr(emp, "recordcode", None) or ""
        keyed.setdefault(recordcode, emp)

    if not keyed:
        return {}

    # recordcode 升序定序加锁(与入参顺序无关);单查询取行避免逐行往返
    qs = weak_lock_queryset(Employee).filter(recordcode__in=list(keyed), is_deleted=False).order_by("recordcode")
    return {row.recordcode: row for row in qs if row.recordcode}
