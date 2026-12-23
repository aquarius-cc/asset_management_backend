"""
部门管理服务层,封装部门的创建、移动、排序等核心业务逻辑

类:
  - DepartmentService: 部门服务(所有写操作 @transaction.atomic)

函数/方法:
  - create_department: 创建部门(含父部门解析、层级/路径计算)
  - move_department: 移动部门(含循环引用检测、层级约束验证、子孙路径批量更新)
  - batch_update_sort_order: 批量更新部门排序
  - batch_create_department: 批量创建部门(逐条执行,返回成功/失败详情)
  - delete_department: 删除部门(行锁内复检员工/子部门守卫+软删+审计,单条/批量共用)
  - batch_delete_department: 批量删除部门(共用 delete_department 实现,含员工/子部门前置校验)

调用链:
  本模块被 views/department_view.py 调用
  本模块依赖 selectors.DepartmentSelector、audit_adapter.DepartmentAuditAdapter
"""

import copy
import logging
from typing import Any

from django.db import IntegrityError, transaction

from apps.usermanagement.audit_adapter import DepartmentAuditAdapter
from apps.usermanagement.constants import DEPARTMENT_UPDATE_ALLOWED_FIELDS
from apps.usermanagement.models import MAX_DEPARTMENT_LEVEL, Department
from apps.usermanagement.selectors import DepartmentSelector, EmployeeSelector
from apps.usermanagement.utils.department_cache import (
    collect_ancestor_recordcodes,
    invalidate_ancestors_cache,
)
from core.batch_mixins import BatchOperationMixin, ensure_batch_size
from core.constants import MAX_BATCH_SIZE
from core.exceptions import (
    AppValidationError,
    BusinessLogicError,
    match_integrity_error_rules,
    re_raise_or_map_integrity_error,
)


logger = logging.getLogger(__name__)


class DepartmentService:
    """
    部门服务

    提供部门的业务逻辑处理,包括创建、移动、排序等操作。

    树形关联设计(方案 D):
    - 使用 parent FK 存储父子关系
    - 使用 path 字段存储物化路径,加速子孙查询
    """

    @staticmethod
    def _generate_path(parent_path: str, department_code: str) -> str:
        """
        生成部门的物化路径

        Args:
            parent_path: 父部门的 path(根部门为空字符串)
            department_code: 当前部门编码

        Returns:
            str: 完整路径,如 /ROOT/IT/DEV
        """
        return f"{parent_path}/{department_code}"

    @staticmethod
    def _resolve_parent(dept_data: dict[str, Any]) -> Department | None:
        """解析并从入参中移除父部门字段,返回父部门实例(None 表示根部门)。

        支持三种入参:parent_department_code(业务编码)、parent(recordcode 字符串)、
        parent(Department 实例,【BF-204】API 路径经 SlugRelatedField 后为此形态)。
        """
        parent_dept_code = dept_data.pop("parent_department_code", None)
        parent_rc = dept_data.pop("parent", None)

        if isinstance(parent_rc, Department):
            return parent_rc
        if parent_dept_code:
            parent = DepartmentSelector.get_department_by_code(parent_dept_code)
            if not parent:
                raise AppValidationError(
                    detail=f"上级部门 {parent_dept_code} 不存在", error_code="PARENT_DEPARTMENT_NOT_FOUND"
                )
            return parent
        if parent_rc:
            parent = Department.objects.filter(recordcode=parent_rc).first()
            if not parent:
                raise AppValidationError(detail="上级部门不存在", error_code="PARENT_DEPARTMENT_NOT_FOUND")
            return parent  # type: ignore[no-any-return]  # untyped manager .first() 返回 Any
        return None

    @staticmethod
    @transaction.atomic
    def create_department(dept_data: dict[str, Any]) -> Department:
        """
        创建部门

        Args:
            dept_data: 部门数据,支持 parent_department_code(业务编码)或 parent(recordcode)

        Returns:
            创建的部门实例

        Raises:
            ValidationError: 部门编码已存在或层级验证失败
        """
        # 【BF-139】预检查询收敛 Selector(DR-3), 默认管理器已排除软删行
        # 【P3-7】exists_by_code 走 Department.objects(SoftDeleteManager), 软删编码
        # 可复用, 与 unique_department_code_not_deleted 条件唯一约束口径一致。
        if DepartmentSelector.exists_by_code(dept_data["department_code"]):
            raise AppValidationError(
                detail=f"部门编码 {dept_data['department_code']} 已存在", error_code="DUPLICATE_DEPARTMENT_CODE"
            )

        # 解析父部门:支持 parent_department_code(业务编码)、parent(recordcode)或 parent(模型实例)
        # 【BF-204】API 路径经 SlugRelatedField 后 parent 为 Department 实例
        parent = DepartmentService._resolve_parent(dept_data)

        # 【BF-216】建子部门前按 parent recordcode 弱锁重取(防"先删父后建子"孤儿引用)。
        # _resolve_parent 三分支返回的实例均可能 stale(校验 SELECT 非锁);锁内复检 is_deleted,
        # 已软删/不存在 → DEPARTMENT_NOT_FOUND;用锁内新行参与后续 level/path 计算。
        # parent=None(根部门)不锁。
        if parent:
            # recordcode 类型 str|None(core/models.py:null=True);getattr 归一规避 mypy arg-type(BF-210 教训④)。
            locked_parent = DepartmentSelector.lock_row_for_create_guard(getattr(parent, "recordcode", None) or "")
            if locked_parent is None:
                raise AppValidationError(
                    detail=f"上级部门 {parent.department_code} 不存在或已删除", error_code="DEPARTMENT_NOT_FOUND"
                )
            parent = locked_parent

        # 计算层级和路径
        if parent:
            dept_data["parent"] = parent
            dept_data["level"] = parent.level + 1
            dept_data["path"] = DepartmentService._generate_path(parent.path, dept_data["department_code"])
        else:
            dept_data["parent"] = None
            dept_data["level"] = 0
            dept_data["path"] = f"/{dept_data['department_code']}"

        # 【BF-204】append 权威: 缺省序号排到目标组末尾; 显式传值仍尊重
        if dept_data.get("sort_order") is None:
            dept_data["sort_order"] = DepartmentSelector.next_sort_order(parent)

        if dept_data["level"] > MAX_DEPARTMENT_LEVEL:
            raise AppValidationError(
                detail=f"部门层级不能超过 {MAX_DEPARTMENT_LEVEL} 层", error_code="DEPARTMENT_LEVEL_EXCEEDED"
            )

        # 【BF-139 / M-26】并发重复建号兜底: department_code + department_name 双唯一约束,
        # 内层 atomic(savepoint) + 多规则映射(预检仅覆盖 code, name 由 DB 约束兜底)
        try:
            with transaction.atomic():
                department = Department.objects.create(**dept_data)
        except IntegrityError as exc:
            match_integrity_error_rules(
                exc,
                [
                    ("department_code", "DUPLICATE_DEPARTMENT_CODE", f"部门编码 {dept_data['department_code']} 已存在"),
                    (
                        "department_name",
                        "DUPLICATE_DEPARTMENT_NAME",
                        f"部门名称 {dept_data.get('department_name', '')} 已存在",
                    ),
                ],
            )
        DepartmentAuditAdapter.log_create(department, dept_data.get("operator_jobcode"), dept_data.get("operator_name"))
        return department  # type: ignore[no-any-return]

    # 【AGENTS 规范 - P2-10】get_all_departments 已删除,
    # 与 DepartmentSelector.get_all_departments 完全重复,调用方请改用 DepartmentSelector

    @staticmethod
    def _collect_ancestor_recordcodes(path: str) -> list[str]:
        """兼容既有调用点；唯一实现见 utils.department_cache.collect_ancestor_recordcodes。"""
        return collect_ancestor_recordcodes(path)

    @staticmethod
    @transaction.atomic
    def move_department(
        department_code: str,
        target_parent_code: str | None,
        *,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> Department:
        """
        移动部门到新的父部门下

        核心业务逻辑:
        1. 验证目标父部门存在性
        2. 检查循环引用
        3. 验证层级约束(不超过 6 层)
        4. 更新当前部门及所有子部门的层级和路径

        【M-27】并发安全:先经 Selector 单查询定序锁定移动双方行(防互换移动死锁),
        锁内读取即前态复检基线——存在性/循环/层级校验全部基于持锁状态执行。
        取舍:子孙/祖先链行不入锁面(其变更方各自持「移动双方」锁互斥),环检在持锁
        复检点完成;三节点互换环由两两共享锁点串行化后被锁内复检拦截。

        【M1】审计:仅两真实出口记录(_move_to_root 后/正常改父 save 后),
        两 no-op(根→根/同父)不记;operator 两关键字参向后兼容两参调用。

        Args:
            department_code: 被移动部门编码
            target_parent_code: 目标父部门编码(None 表示移为根部门)
            operator_jobcode: 操作人工号(审计透传,可 None)
            operator_name: 操作人姓名(审计透传,可 None)
        """
        # 获取要移动的部门(行锁内读取)
        locked = DepartmentSelector.lock_rows_for_move(department_code, target_parent_code)
        department = locked.get(department_code)
        if not department:
            raise AppValidationError(detail=f"部门 {department_code} 不存在", error_code="DEPARTMENT_NOT_FOUND")

        old_path = department.path
        old_level = department.level
        old_parent_code = department.parent.department_code if department.parent else None

        # 【BF-204】同父移动早退: parent 未变化(含 None→None)时为 no-op, 不改序号
        # [M-07/AUD-26] 移动前捕获旧祖先链 recordcode, 移动后逐一失效其 descendants 缓存
        # (save() 只清新路径祖先, 旧祖先链因子孙更新走 .update() 绕过 save 而不失效)
        old_ancestor_codes = DepartmentService._collect_ancestor_recordcodes(old_path)

        # 移动为根部门
        if target_parent_code is None:
            if department.parent_id is None:
                # 【BF-204】已是根部门(None→None): 同父 no-op, 不改序号
                return department
            result = DepartmentService._move_to_root(department, old_path, old_level)
            transaction.on_commit(lambda: DepartmentService._invalidate_ancestors_cache(old_ancestor_codes))
            DepartmentService._log_move_audit(
                department, old_parent_code, old_path, old_level, operator_jobcode, operator_name
            )
            return result

        target_parent = locked.get(target_parent_code)
        if not target_parent:
            raise AppValidationError(
                detail=f"目标父部门 {target_parent_code} 不存在", error_code="PARENT_DEPARTMENT_NOT_FOUND"
            )

        # 【BF-204】同父移动早退: parent 未变化且 path 已正确时为 no-op, 不改序号
        # (同父但 path 异常时仍执行,保留修复损坏路径的能力,见 test_move_department_empty_path_children)
        # parent FK to_field=recordcode, parent_id 存的是 recordcode(str), 不可与 int pk 比较
        expected_path = DepartmentService._generate_path(target_parent.path, department.department_code)
        if department.parent_id == target_parent.recordcode and department.path == expected_path:
            return department

        new_level = DepartmentService._validate_move_hierarchy(department_code, department, target_parent)

        # 更新部门信息
        department.parent = target_parent
        department.level = new_level
        department.path = DepartmentService._generate_path(target_parent.path, department.department_code)
        # 【BF-204】真实改父: append 权威,排到新父组末尾(持锁区间内调用)
        department.sort_order = DepartmentSelector.next_sort_order(target_parent)
        department.save(update_fields=["parent", "level", "path", "sort_order"])

        DepartmentService._log_move_audit(
            department, old_parent_code, old_path, old_level, operator_jobcode, operator_name
        )

        # 更新所有子孙的 path 和 level
        DepartmentService._update_children_paths_and_levels(department, old_path, old_level)

        # [M-07] 失效旧祖先链缓存
        transaction.on_commit(lambda: DepartmentService._invalidate_ancestors_cache(old_ancestor_codes))

        return department

    @staticmethod
    def _log_move_audit(
        department: Department,
        old_parent_code: str | None,
        old_path: str,
        old_level: int,
        operator_jobcode: str | None,
        operator_name: str | None,
    ) -> None:
        """【M1】移动审计:记录 old→new 的 parent/path/level。

        复用 DepartmentAuditAdapter.log_update(on_commit robust 语义,
        失败仅计数不回滚主事务,同 delete_department 口径)。仅两真实出口调用;
        两 no-op(根→根/同父)不得调用。
        """
        DepartmentAuditAdapter.log_update(
            department,
            {"parent": old_parent_code, "path": old_path, "level": old_level},
            {
                "parent": department.parent.department_code if department.parent else None,
                "path": department.path,
                "level": department.level,
            },
            operator_jobcode,
            operator_name,
        )

    @staticmethod
    def _invalidate_ancestors_cache(recordcodes: list[str]) -> None:
        """兼容既有调用点；唯一实现见 utils.department_cache.invalidate_ancestors_cache。"""
        invalidate_ancestors_cache(recordcodes)

    @staticmethod
    def _validate_move_hierarchy(department_code: str, department: Department, target_parent: Department) -> int:
        """验证移动层级合法性:无循环引用、深度不超限,返回新层级

        【M-27】入参 target_parent 为锁内读取实例(不存在性已在调用方锁内判过),
        本方法只做持锁状态下的前态复检,不再自行查询。
        """
        # 检查循环引用:不能移动到自己
        if target_parent.department_code == department_code:
            raise BusinessLogicError(detail="不能将部门移动到自己下面", error_code="CIRCULAR_REFERENCE")

        # 检查循环引用:不能移动到自己的子部门下
        # get_all_descendants() 返回 department_code 字符串列表
        descendants_codes = department.get_all_descendants()
        if target_parent.department_code in descendants_codes:
            raise BusinessLogicError(
                detail="不能将部门移动到自己的子部门下面,这会形成循环引用", error_code="CIRCULAR_REFERENCE"
            )

        # 计算新层级
        new_level = target_parent.level + 1

        # 计算当前部门的最大子树深度
        max_child_depth = DepartmentService._get_max_child_depth(department)
        total_depth = new_level + max_child_depth

        # 验证层级约束
        if total_depth > MAX_DEPARTMENT_LEVEL:
            raise AppValidationError(
                detail=f"移动后部门层级将超过 {MAX_DEPARTMENT_LEVEL} 层限制", error_code="DEPARTMENT_LEVEL_EXCEEDED"
            )

        return new_level

    @staticmethod
    def _move_to_root(department: Department, old_path: str, old_level: int) -> Department:
        """将部门移动为根部门:层级 0、父级 None、路径重置并级联更新子孙"""
        department.parent = None
        department.level = 0
        department.path = f"/{department.department_code}"
        # 【BF-204】移根同为真实改父: append 权威,排到根组末尾(持锁区间内调用)
        department.sort_order = DepartmentSelector.next_sort_order(None)
        department.save(update_fields=["parent", "level", "path", "sort_order"])

        # 更新所有子孙的 path 和 level
        DepartmentService._update_children_paths_and_levels(department, old_path, old_level)

        return department

    @staticmethod
    def _update_children_paths_and_levels(department: Department, old_parent_path: str, old_parent_level: int) -> None:
        """
        批量更新子部门的路径和层级

        当部门移动后,需要更新其所有子孙的 path 和 level。
        使用 path 前缀匹配一次性更新,避免递归。

        Args:
            department: 新的父部门实例
            old_parent_path: 移动前的父部门 path
            old_parent_level: 移动前的父部门 level
        """
        # 查找所有子孙(基于旧 path)
        if old_parent_path:
            descendants = Department.objects.filter(path__startswith=f"{old_parent_path}/")
        else:
            descendants = Department.objects.none()

        level_diff = department.level - old_parent_level

        for child in descendants:
            # 计算新的 path:替换旧前缀为新前缀
            new_child_path = department.path + child.path[len(old_parent_path) :]
            new_child_level = child.level + level_diff
            Department.objects.filter(pk=child.pk).update(path=new_child_path, level=new_child_level)

    @staticmethod
    def _get_max_child_depth(department: Department) -> int:
        """
        计算部门的最大子树深度(基于 path 查询)

        Args:
            department: 部门实例

        Returns:
            int: 最大子树深度(相对于当前部门)
        """
        if not department.path:
            return 0

        # 获取所有子孙,找出最大 level
        max_level = (
            Department.objects.filter(path__startswith=f"{department.path}/")
            .order_by("-level")
            .values_list("level", flat=True)
            .first()
        )

        if max_level is None:
            return 0

        return max_level - department.level  # type: ignore[no-any-return]

    @staticmethod
    @transaction.atomic
    def batch_update_sort_order(items: list[dict[str, Any]]) -> int:
        """
        批量更新部门排序

        Args:
            items: 排序项列表,每项包含 department_code 和 sort_order

        Returns:
            int: 更新的记录数

        Raises:
            ValidationError: 部门不存在或批量大小超限
        """
        ensure_batch_size(len(items), MAX_BATCH_SIZE, "批量排序")

        updated_count = 0

        for item in items:
            department_code = item["department_code"]
            sort_order = item["sort_order"]

            # 更新排序
            updated = Department.objects.filter(department_code=department_code).update(sort_order=sort_order)

            if updated:
                updated_count += 1

        return updated_count

    @staticmethod
    @transaction.atomic
    def update_department(
        department_code: str,
        update_data: dict[str, Any],
        *,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> Department:
        """更新部门基础信息(M1 下沉 Service,与 delete_department 同构)。

        【M1】仅白名单字段可写(DepartmentUpdateSerializer 补集同源,DR-1):
        department_name/department_information/sort_order;parent/path/level/
        department_code/recordcode 一律只读——改父必须走 move_department
        (环检测/层级/物化路径/审计统一在服务层)。

        流程: 白名单交集 → 空 PATCH 无锁早退 → 行锁内重取(NOT_FOUND)
        → before 快照 → 内层 atomic save(update_fields+updated_at)
        → 重名 IntegrityError 映射 → update 审计(on_commit robust 语义,
        失败仅计数不回滚主事务,同 delete_department 口径)。

        Args:
            department_code: 部门编码(业务标识)
            update_data: 序列化器白名单过滤后的更新数据
            operator_jobcode: 操作人工号(审计透传,可 None)
            operator_name: 操作人姓名(审计透传,可 None)

        Returns:
            Department: 更新后的部门实例

        Raises:
            AppValidationError: 部门不存在/已删除(NOT_FOUND)或名称重复(DUPLICATE_DEPARTMENT_NAME)
        """
        # 白名单交集(与 Serializer 只读补集共用同一常量,DR-1)
        present = [field for field in update_data if field in DEPARTMENT_UPDATE_ALLOWED_FIELDS]

        # 空 PATCH 早退: 无字段可写则不加锁不落审计(避免无意义行锁)
        if not present:
            locked = DepartmentSelector.get_department_by_code(department_code)
            if not locked:
                raise AppValidationError(
                    detail=f"部门 {department_code} 不存在或已删除",
                    error_code="NOT_FOUND",
                )
            return locked

        # 行锁内重取(防并发丢更新,M-27 裸锁口径无超时映射)
        locked = DepartmentSelector.lock_row_for_update(department_code)
        if not locked:
            raise AppValidationError(
                detail=f"部门 {department_code} 不存在或已删除",
                error_code="NOT_FOUND",
            )

        before_data = {field: getattr(locked, field) for field in present}

        for field in present:
            setattr(locked, field, update_data[field])

        try:
            with transaction.atomic():
                # updated_at 为 auto_now,显式 update_fields 时必须列入(core/models.py)
                locked.save(update_fields=[*present, "updated_at"])
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc,
                "department_name",
                "DUPLICATE_DEPARTMENT_NAME",
                f"部门名称 {update_data.get('department_name', '')} 已存在",
            )

        after_data = {field: getattr(locked, field) for field in present}
        DepartmentAuditAdapter.log_update(locked, before_data, after_data, operator_jobcode, operator_name)
        return locked

    @staticmethod
    def batch_create_department(dept_data_list: list[dict[str, Any]]) -> dict[str, Any]:
        """
        批量创建部门(逐条独立执行,返回详细结果)

        【P0-优化】错误码映射机制:
        - 单条创建方法(create_department)中的验证异常均携带 error_code 属性
        - 批量方法通过 e.error_code 直接读取,不再使用字符串匹配
        - 若单条方法未设置 error_code,则兜底使用 "VALIDATION_ERROR"

        复用 DepartmentService.create_department() 单条创建逻辑。
        使用 copy.deepcopy 避免原始数据被修改。
        """
        ensure_batch_size(len(dept_data_list), MAX_BATCH_SIZE, "批量创建")

        # 【DR-1 收敛】循环+异常分类框架复用 BatchOperationMixin.batch_execute
        # (前置 MAX_BATCH_SIZE 校验保留在上方, 保证原错误文案不变)

        def _create_item(idx: int, dept_data: dict[str, Any]) -> Department:
            return DepartmentService.create_department(dept_data=copy.deepcopy(dept_data))

        return BatchOperationMixin.batch_execute(dept_data_list, _create_item)

    @staticmethod
    @transaction.atomic
    # [HALT] 高危写操作: 行锁内复检, 防并发挂员工/建子部门穿过守卫
    def delete_department(
        department: Department,
        *,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> None:
        """删除部门(软删,单条/批量共用实现,【BF-215】S1 收口)。

        仅接受活跃实例;department_code 为删除唯一标识——软删后 code 可被活跃行
        复用(部分唯一约束),传入 stale 实例将锁到新行误删(现调用方 queryset 均经
        SoftDeleteManager 保证 active)。

        流程: 行锁内重取(已软删/不存在 → NOT_FOUND) → 双守卫(DEPT_HAS_EMPLOYEES /
        HAS_CHILD_DEPARTMENTS) → 软删(Department.save 钩子自动失效 descendants 缓存)
        → 审计(on_commit robust 语义,失败仅计数不回滚主事务,§3 约束 8)。
        锁形态同 M-27 lock_rows_for_move 口径(裸 select_for_update,无独立锁超时映射)。

        Args:
            department: 部门实例(仅取 department_code 供锁内重取)
            operator_jobcode: 操作人工号(审计透传,可 None)
            operator_name: 操作人姓名(审计透传,可 None)
        """
        locked = DepartmentSelector.lock_row_for_delete(department.department_code)
        if not locked:
            raise AppValidationError(
                detail=f"部门 {department.department_code} 不存在或已删除",
                error_code="NOT_FOUND",
            )
        # 检查下属员工(SoftDeleteManager 自动排除已删除)
        if EmployeeSelector.exists_by_department(locked):
            raise AppValidationError(
                detail="部门下存在员工,不允许删除",
                error_code="DEPT_HAS_EMPLOYEES",  # 4002
            )
        # 检查子部门(使用 parent FK)
        if DepartmentSelector.has_child_departments(locked):
            raise AppValidationError(detail="部门下存在子部门,不允许删除", error_code="HAS_CHILD_DEPARTMENTS")
        locked.delete()
        DepartmentAuditAdapter.log_delete(
            locked.department_code, locked.department_name, operator_jobcode, operator_name
        )

    @staticmethod
    def batch_delete_department(
        department_codes: list[str],
        *,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> dict[str, Any]:
        """
        批量删除部门(软删除,逐条独立执行)

        【BF-215】与 delete_department 共用单条实现(守卫/行锁/审计同源):
        逐条预检 NOT_FOUND → 锁内双守卫 → 软删 → 审计(operator 透传)。

        前置校验:
        - 部门必须存在
        - 部门下不存在员工
        - 部门下不存在子部门
        """
        ensure_batch_size(len(department_codes), MAX_BATCH_SIZE, "批量删除")

        # 【DR-1 收敛】逐条删除框架复用 BatchOperationMixin.batch_delete_execute
        # (前置 MAX_BATCH_SIZE 校验保留在上方, 保证原错误文案不变)

        def _delete_one(dept_code: str) -> None:
            department = DepartmentSelector.get_department_by_code(dept_code)
            if not department or department.is_deleted:
                raise AppValidationError(detail=f"部门 {dept_code} 不存在或已删除", error_code="NOT_FOUND")
            DepartmentService.delete_department(
                department, operator_jobcode=operator_jobcode, operator_name=operator_name
            )

        return BatchOperationMixin.batch_delete_execute(department_codes, _delete_one)
