"""
员工管理服务层,封装员工的 CRUD、认证账号绑定/解绑等核心业务逻辑

类:
  - EmployeeService: 员工服务(所有写操作 @transaction.atomic)

函数/方法:
  - bind_auth_user: 绑定认证账号到员工(含冲突检测)
  - unbind_auth_user: 解绑员工的认证账号
  - replace_auth_user: 原子替换员工的认证账号
  - create_employee: 创建员工(含工号唯一性校验)
  - change_employee_status: 更改员工状态
  - batch_create_employee: 批量创建员工(逐条执行,返回详情)
  - batch_delete_employee: 批量删除员工(含关联资产预检查)
  - batch_update_sort: 批量更新员工排序(写在 Service,读经 Selector)

调用链:
  本模块被 views/employee_view.py 调用
  本模块依赖 models.Employee、employee_audit_adapter.EmployeeAuditAdapter、selectors.EmployeeSelector
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any, NamedTuple

from django.db import IntegrityError, transaction
from django.db.models import QuerySet

from apps.usermanagement.constants import EMPLOYEE_UPDATE_ALLOWED_FIELDS
from apps.usermanagement.employee_audit_adapter import EmployeeAuditAdapter
from apps.usermanagement.models import Employee
from apps.usermanagement.selectors import DepartmentSelector, EmployeeSelector
from core.batch_mixins import BatchOperationMixin, ensure_batch_size
from core.constants import MAX_BATCH_SIZE
from core.exceptions import (
    AppValidationError,
    BusinessLogicError,
    match_integrity_error_rules,
    re_raise_or_map_integrity_error,
)


if TYPE_CHECKING:
    from apps.authusermanagement.models import AuthUser


def _ensure_department_not_deleted(department: Any) -> None:
    """【BF-216】写员工部门 FK 前的锁内守卫(BF-210 修复⑤范式同型)。

    department 为 validated_data 中已解析的 Department 实例;None 直接放行(required=False 缺省不误拦)。
    持锁读使删部门的 FOR UPDATE 与本事务严格互斥:
      先删后挂 → 读到 is_deleted=True(锁内复检) → DEPARTMENT_NOT_FOUND;
      先挂后删 → 对方等本事务提交,届时 exists_by_department 可见新员工。
    弱锁形态(PG no_key)由 DepartmentSelector.lock_row_for_create_guard 收敛(DR-1)。
    """
    if department is None:
        return
    # recordcode 类型 str|None(core/models.py:null=True);getattr 归一规避 mypy arg-type(BF-210 教训④)。
    # 正常路径 FK to_field=recordcode 的实例 recordcode 必非空;None 属异常数据,锁内复检兜底拒绝。
    locked = DepartmentSelector.lock_row_for_create_guard(getattr(department, "recordcode", None) or "")
    if locked is None:
        code = getattr(department, "department_code", str(department))
        raise AppValidationError(detail=f"部门 {code} 不存在或已删除", error_code="DEPARTMENT_NOT_FOUND") from None


class EmployeeUpdateResult(NamedTuple):
    """员工更新结果(P3-14): 更新后实例 + 变更字段 before/after 快照。

    快照由 Service 在行锁内捕获(仅变更字段), 审计落库仍在 View
    (employee_view.py update)——审计载荷口径与部门/资产类型同构(DR-1)。
    employee_department 为模型实例, 快照侧映射为 employee_department_code
    (避免 JSONField 序列化模型实例失败)。
    """

    employee: Employee
    before_data: dict[str, Any]
    after_data: dict[str, Any]


class EmployeeService:
    """
    员工服务
    """

    @staticmethod
    def _lock_employee_for_write(employee_jobcode: str) -> Employee:
        """行级锁锁定员工(绑定/解绑/替换/更新共用)。

        【第4批·步骤5/M9】员工不存在/已软删由裸 DoesNotExist(全局处理器未映射→500)
        收敛为 AppValidationError(400+EMPLOYEE_NOT_FOUND),与 _resolve_auth_user_target
        的 AUTH_USER_NOT_FOUND 先例同构(同端点组单错误口径,schema/前端零改动)。

        【P3-14】由 _lock_employee_for_binding 泛化而来(绑定三方法 + update_employee
        共用;锁形态 select_for_update 不变,仅命名与 docstring 扩展)。
        """
        try:
            return Employee.objects.select_for_update().get(  # type: ignore[no-any-return]
                employee_jobcode=employee_jobcode, is_deleted=False
            )
        except Employee.DoesNotExist:
            raise AppValidationError(
                detail=f"员工 {employee_jobcode} 不存在",
                error_code="EMPLOYEE_NOT_FOUND",
            ) from None

    @staticmethod
    def _resolve_auth_user_target(auth_username: str, current_jobcode: str) -> AuthUser:
        """获取目标认证账号并校验未被其他员工占用(bind/replace 共用)"""
        from apps.authusermanagement.models import AuthUser

        try:
            auth_user = AuthUser.objects.select_for_update().get(
                auth_username=auth_username,
            )
        except AuthUser.DoesNotExist:
            raise AppValidationError(
                detail=f"认证账号 {auth_username} 不存在",
                error_code="AUTH_USER_NOT_FOUND",
            )

        existing_binding = EmployeeSelector.get_employee_by_auth_user(auth_user, current_jobcode)
        if existing_binding:
            raise BusinessLogicError(
                detail=f"认证账号 {auth_username} 已绑定到员工 {existing_binding.employee_jobcode}",
                error_code="AUTH_USER_ALREADY_BOUND",
            )
        return auth_user

    @staticmethod
    @transaction.atomic
    def bind_auth_user(
        employee_jobcode: str,
        auth_username: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> Employee:
        """
        绑定认证账号到员工

        前置校验:
        - 员工必须存在且未删除
        - 员工当前未绑定 auth_user
        - 目标 auth_user 存在且未删除
        - 目标 auth_user 未绑定到其他员工

        Args:
            employee_jobcode: 员工工号
            auth_username: 认证账号用户名
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Returns:
            绑定后的员工实例

        Raises:
            AppValidationError: 员工或认证账号不存在
            BusinessLogicError: 绑定冲突
        """
        # 锁定目标员工
        employee = EmployeeService._lock_employee_for_write(employee_jobcode)

        if employee.auth_user_id is not None:
            raise BusinessLogicError(
                detail="该员工已绑定认证账号,请先解绑",
                error_code="EMPLOYEE_ALREADY_BOUND",
            )

        # 获取目标认证账号并校验占用
        auth_user = EmployeeService._resolve_auth_user_target(auth_username, employee_jobcode)

        # 执行绑定
        employee.auth_user = auth_user
        employee.save(update_fields=["auth_user", "updated_at"])

        EmployeeAuditAdapter.log_bind_auth_user(employee, auth_username, operator_jobcode, operator_name)

        return employee

    @staticmethod
    @transaction.atomic
    def unbind_auth_user(
        employee_jobcode: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> Employee:
        """
        解绑员工的认证账号

        前置校验:
        - 员工必须存在且未删除
        - 员工当前已绑定 auth_user

        注意:解绑后 AuthUser 权限保留(auth_user 可能是 API 账号)。

        Args:
            employee_jobcode: 员工工号
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Returns:
            解绑后的员工实例

        Raises:
            AppValidationError: 员工不存在
            BusinessLogicError: 员工未绑定认证账号
        """
        employee = EmployeeService._lock_employee_for_write(employee_jobcode)

        if employee.auth_user_id is None:
            raise BusinessLogicError(
                detail="该员工未绑定认证账号",
                error_code="EMPLOYEE_NOT_BOUND",
            )
        # 前面已校验 auth_user_id 非空,此处仅作类型收窄
        assert employee.auth_user is not None
        old_auth_username = employee.auth_user.auth_username

        # 执行解绑(AuthUser 权限保留)
        employee.auth_user = None
        employee.save(update_fields=["auth_user", "updated_at"])

        EmployeeAuditAdapter.log_unbind_auth_user(employee, old_auth_username, operator_jobcode, operator_name)

        return employee

    @staticmethod
    @transaction.atomic
    def replace_auth_user(
        employee_jobcode: str,
        new_auth_username: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> Employee:
        """
        替换员工的认证账号(原子操作:解绑旧 + 绑定新)

        前置校验:
        - 员工必须存在且未删除
        - 新 auth_user 存在且未删除
        - 新 auth_user 未绑定到其他员工

        Args:
            employee_jobcode: 员工工号
            new_auth_username: 新认证账号用户名
            operator_jobcode: 操作人工号
            operator_name: 操作人姓名

        Returns:
            替换后的员工实例

        Raises:
            AppValidationError: 员工或认证账号不存在
            BusinessLogicError: 替换冲突
        """
        # 锁定目标员工
        employee = EmployeeService._lock_employee_for_write(employee_jobcode)

        old_auth_username = employee.auth_user.auth_username if employee.auth_user else None

        # H3 修复:检查新账号是否与当前绑定相同
        if employee.auth_user and employee.auth_user.auth_username == new_auth_username:
            raise AppValidationError(
                detail="新认证账号与当前绑定相同",
                error_code="AUTH_USER_SAME",
            )

        # 获取新认证账号并校验占用
        new_auth_user = EmployeeService._resolve_auth_user_target(new_auth_username, employee_jobcode)

        # 执行替换(原子操作)
        employee.auth_user = new_auth_user
        employee.save(update_fields=["auth_user", "updated_at"])

        EmployeeAuditAdapter.log_replace_auth_user(
            employee,
            old_auth_username,
            new_auth_username,
            operator_jobcode,
            operator_name,
        )

        return employee

    @staticmethod
    @transaction.atomic
    def create_employee(employee_data: dict[str, Any]) -> Employee:
        """
        创建员工

        Args:
            employee_data: 员工数据

        Returns:
            创建的员工实例
        """
        if EmployeeSelector.exists_by_jobcode(employee_data["employee_jobcode"]):
            raise AppValidationError(
                detail=f"工号 {employee_data['employee_jobcode']} 已存在", error_code="DUPLICATE_EMPLOYEE_JOBCODE"
            )

        # 【BF-216】写员工部门 FK 前锁内守卫(防"先删后挂"孤儿引用,BF-210 修复⑤范式同型)。
        # employee_department 为 validated_data 中已解析的 Department 实例(SlugRelatedField);
        # None(未挂部门)直接放行(required=False 缺省不误拦)。
        _ensure_department_not_deleted(employee_data.get("employee_department"))

        # 【BF-139 / M-26】并发重复建号兜底: 内层 atomic(savepoint) + 约束冲突映射业务错误码
        try:
            with transaction.atomic():
                employee = Employee.objects.create(**employee_data)
        except IntegrityError as exc:
            # (正常路径已被 DRF 序列化器 PK 校验挡住;matcher 加 unique-constraint 前提单列后续项)
            match_integrity_error_rules(
                exc,
                [
                    (
                        "employee_jobcode",
                        "DUPLICATE_EMPLOYEE_JOBCODE",
                        f"工号 {employee_data['employee_jobcode']} 已存在",
                    ),
                    (
                        "employee_phone",
                        "DUPLICATE_EMPLOYEE_PHONE",
                        f"手机号 {employee_data.get('employee_phone', '')} 已存在",
                    ),
                    (
                        "auth_user",
                        "DUPLICATE_EMPLOYEE_AUTH_USER",
                        "该认证账号已绑定到其他员工",
                    ),
                ],
            )
        EmployeeAuditAdapter.log_create(
            employee, employee_data.get("operator_jobcode"), employee_data.get("operator_name")
        )
        return employee  # type: ignore[no-any-return]

    # 【AGENTS 规范 - P2-09】get_employee_by_jobcode 已删除,
    # 与 EmployeeSelector.get_employee_by_jobcode 完全重复,调用方请改用 EmployeeSelector

    @staticmethod
    @transaction.atomic
    def change_employee_status(employee: Employee, new_status: str) -> Employee:
        """
        更改员工状态

        【AGENTS 规范 - P1-10】供 EmployeeViewSet.change_status 使用,
        将状态变更逻辑从视图层迁移到 Service 层,确保业务逻辑内聚

        Args:
            employee: 员工实例
            new_status: 新状态值,必须是 Employee.EMPLOYEE_STATUS_CHOICES 中的有效值

        Returns:
            更新后的员工实例

        Raises:
            ValidationError: 当 new_status 不是合法状态值时
        """
        valid_statuses = dict(Employee.EMPLOYEE_STATUS_CHOICES)
        if new_status not in valid_statuses:
            raise AppValidationError(
                detail=f"无效的员工状态: {new_status},有效值为 {list(valid_statuses.keys())}",
                error_code="INVALID_EMPLOYEE_STATUS",
            )

        # C1 修复:先记录旧状态,再赋新值
        old_status = employee.employee_status
        employee.employee_status = new_status
        employee.save(update_fields=["employee_status"])
        EmployeeAuditAdapter.log_state_change(employee, old_status, new_status)
        return employee

    @staticmethod
    def batch_create_employee(employee_data_list: list[dict[str, Any]]) -> dict[str, Any]:
        """
        批量创建员工(逐条独立执行,返回详细结果)

        【P0-优化】错误码映射机制:
        - 单条创建方法(create_employee)中的验证异常均携带 error_code 属性
        - 批量方法通过 e.error_code 直接读取,不再使用字符串匹配
        - 若单条方法未设置 error_code,则兜底使用 "VALIDATION_ERROR"

        复用 EmployeeService.create_employee() 单条创建逻辑。
        使用 copy.deepcopy 避免原始数据被修改。
        """
        ensure_batch_size(len(employee_data_list), MAX_BATCH_SIZE, "批量创建")

        # 【DR-1 收敛】循环+异常分类框架复用 BatchOperationMixin.batch_execute
        # (前置 MAX_BATCH_SIZE 校验保留在上方, 保证原错误文案不变)

        def _create_item(idx: int, employee_data: dict[str, Any]) -> Employee:
            return EmployeeService.create_employee(employee_data=copy.deepcopy(employee_data))

        return BatchOperationMixin.batch_execute(employee_data_list, _create_item)

    @staticmethod
    def _ensure_no_related_assets(recordcodes: list[str]) -> None:
        """员工作为入库人/申请人/保管人被资产引用、或作为发现人被未登记资产引用时禁止删除。

        [批次2/M2] 单删对齐批量守卫——旧单删（view destroy 直走 perform_destroy）无此拦截，
        资产 asset_manager/applicant_recordcode 被 SET_NULL 静默清空、责任人追溯丢失。

        [BF-230] 守卫扩围两域并集：Asset 三 FK（入库人/申请人/保管人）∪ 未登记资产
        discovery_person（发现人，DO_NOTHING + 必填）。两域各自 Selector 单源
        （asset_selector.py:381-405 / unregisteredasset selectors referenced_employee_recordcodes），
        跨包 import 延迟到函数体内（仿既有 AssetSelector 调用，防 usermanagement ↔
        unregisteredasset 模块加载环）。approver 为 SET_NULL 语义（删除后静默清空），
        不属本守卫（账本明令禁与 discovery_person 合并，BF-230）。

        [BF-230/D3] 移除死形参 related——两处调用方（单删 :454 / 批删 :496）均不传，
        旧 docstring「批量注入预计算结果」已被 BF-223/3-4 的锁内现查取代（批删预计算
        existing_employees 仅作 NOT_FOUND 快判，不作守卫依据）。锁内现查由调用方
        _lock_employee_for_delete 取 FOR UPDATE 强锁后保证（单删/批删双路径同型）。
        """
        from apps.assetmanagement.selectors import AssetSelector
        from apps.unregisteredasset.selectors import UnregisteredAssetSelector

        codes = [rc for rc in recordcodes if rc]
        if not codes:
            return
        related = AssetSelector.referenced_employee_recordcodes(
            codes
        ) | UnregisteredAssetSelector.referenced_employee_recordcodes(codes)
        if set(codes) & related:
            raise AppValidationError(
                detail="员工存在关联资产或未登记资产记录,不允许删除", error_code="HAS_RELATED_ASSETS"
            )

    @staticmethod
    def _lock_employee_for_delete(employee_jobcode: str) -> Employee:
        """行级锁锁定待删员工(单删/批删守卫复检共用,BF-223/3-4)。

        强锁 select_for_update(FOR UPDATE):与资产 FK INSERT 的 FOR KEY SHARE 冲突,
        使「先挂后删」被串行化——挂接方持弱锁先提交时,本侧 FOR UPDATE 阻塞至其提交,
        随后 _ensure_no_related_assets 锁内现查可见新引用 → HAS_RELATED_ASSETS。

        错误口径对齐删除域既有 NOT_FOUND(test_service_coverage 单删/批删缺失断言),
        不复用 _lock_employee_for_write 的 EMPLOYEE_NOT_FOUND(两类端点口径不同)。
        锁作用域 = 调用方事务(单删 @transaction.atomic / 批删框架逐条 atomic),
        须由调用方包裹事务后调用,否则锁即释。
        """
        try:
            return Employee.objects.select_for_update().get(  # type: ignore[no-any-return]
                employee_jobcode=employee_jobcode, is_deleted=False
            )
        except Employee.DoesNotExist:
            raise AppValidationError(detail=f"员工 {employee_jobcode} 不存在或已删除", error_code="NOT_FOUND") from None

    @staticmethod
    @transaction.atomic
    def delete_employee(
        employee_jobcode: str,
        *,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> None:
        """单员工软删除（[批次2/M2] 单源：守卫下沉 + 审计，对齐批量 batch_delete_employee）。

        前置校验：员工存在（未软删）→ 无关联资产（HAS_RELATED_ASSETS 拦截）→ 软删 → 审计。

        [BF-223/3-4] 行锁闭合竞态：_lock_employee_for_delete 取 FOR UPDATE 强锁后
        守卫锁内现查（related=None），锁覆盖「检查→删除」全程——「先挂后删」被串行化，
        挂接方持弱锁先提交时本侧阻塞至其提交，届时守卫可见新引用 → HAS_RELATED_ASSETS。
        锁原语已保证员工存在且未软删，故无 NOT_FOUND 死分支（缺失由锁原语抛 NOT_FOUND）。
        """
        employee = EmployeeService._lock_employee_for_delete(employee_jobcode)
        EmployeeService._ensure_no_related_assets([employee.recordcode] if employee.recordcode else [])
        employee.delete()
        EmployeeAuditAdapter.log_delete(
            employee.employee_jobcode, employee.employee_name, operator_jobcode, operator_name
        )

    @staticmethod
    def batch_delete_employee(
        employee_jobcodes: list[str],
        *,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> dict[str, Any]:
        """
        批量删除员工(软删除,逐条独立执行)

        [补漏批2/G4] operator 经 BatchDeleteViewMixin 透传,审计口径对齐单删 delete_employee。

        [BF-223/3-4] B 方案行锁闭合竞态:框架 batch_mixins 逐条 atomic,每条 process_fn 内
        _lock_employee_for_delete 取 FOR UPDATE 强锁 → 守卫锁内现查(related=None) → 删除,
        锁作用域=该 per-item 事务。预计算 existing_employees 仅作 NOT_FOUND 快判(不取锁),
        不作守卫依据——「预计算后、取锁前」提交的资产由锁内现查兜底,否则行锁假闭合。

        前置校验:
        - 员工必须存在
        - 员工不存在关联资产记录(作为入库人/申请人/保管人)
        """
        ensure_batch_size(len(employee_jobcodes), MAX_BATCH_SIZE, "批量删除")

        # 批量预检查:一次查询所有员工,仅作 NOT_FOUND 快判(【BF-223/3-4】不作守卫依据)
        existing_employees = EmployeeSelector.get_employees_by_jobcodes(employee_jobcodes)

        # 【DR-1 收敛】逐条删除框架复用 BatchOperationMixin.batch_delete_execute
        # 框架对每条 process_fn 包 transaction.atomic(batch_mixins.py),锁作用域=该 per-item 事务

        def _delete_one(jobcode: str) -> None:
            # NOT_FOUND 快判:预计算未命中(不存在/软删)直接拒,不取锁
            if jobcode not in existing_employees:
                raise AppValidationError(detail=f"员工 {jobcode} 不存在或已删除", error_code="NOT_FOUND")
            # [BF-223/3-4] 锁内重取 + 守卫锁内现查(related=None):T2 可能在预检后才挂上资产,
            # 预计算集合看不到 → 必须锁内现查兜底,否则行锁假闭合
            employee = EmployeeService._lock_employee_for_delete(jobcode)
            EmployeeService._ensure_no_related_assets([employee.recordcode] if employee.recordcode else [])
            employee.delete()
            # [补漏批2/G4] operator 透传,对齐单删 delete_employee 四参形态
            EmployeeAuditAdapter.log_delete(
                employee.employee_jobcode, employee.employee_name, operator_jobcode, operator_name
            )

        return BatchOperationMixin.batch_delete_execute(employee_jobcodes, _delete_one)

    @staticmethod
    @transaction.atomic
    def batch_update_sort(sort_data_list: list[dict[str, Any]]) -> QuerySet[Employee]:
        """
        批量更新员工排序字段

        【M-35】写操作自 EmployeeSelector 下沉至 Service(五层铁律:Selector 只读),
        读查询经 Selector 收敛(DR-3);行为与原实现一致。

        Args:
            sort_data_list: 排序项列表 [{"employee_jobcode": "J001", "sort_order": 1}, ...]

        Returns:
            更新后的员工查询集(按 sort_order 升序)

        说明:不存在的工号忽略(不抛错,与原实现语义一致)。
        """
        jobcode_list = [item["employee_jobcode"] for item in sort_data_list]
        existing_employees = EmployeeSelector.get_employees_by_jobcodes(jobcode_list)

        employees_to_update = []
        for item in sort_data_list:
            emp = existing_employees.get(item["employee_jobcode"])
            if emp:
                emp.sort_order = item["sort_order"]
                employees_to_update.append(emp)

        # [HALT] 批量更新: 仅写 sort_order 字段
        Employee.objects.bulk_update(employees_to_update, ["sort_order"])

        return EmployeeSelector.get_employees_ordered_by_sort(jobcode_list)

    @staticmethod
    @transaction.atomic
    def update_employee(employee_jobcode: str, update_data: dict[str, Any]) -> EmployeeUpdateResult:
        """更新员工基础信息(P3-14,与 update_department 同构;BF-222 闭合)。

        【BF-222】employee_view.py 旧实现直走 perform_update 绕过 Service——
        改挂部门无 _ensure_department_not_deleted 守卫(先删后挂孤儿引用),
        且并发更新无行锁(丢更新)。本方法将写侧收敛入 Service:
        白名单交集 → 空 PATCH 无锁早退 → 行锁内重取(NOT_FOUND)
        → 锁内部门守卫 → before 快照(仅变更字段)→ 内层 atomic save
        → 手机号冲突映射 → after 快照。

        审计仍在 View(employee_view.py update): 快照由本方法锁内捕获并经
        EmployeeUpdateResult 返回,视图调 EmployeeAuditAdapter.log_update
        (审计载荷口径与部门/资产类型同构,DR-1)。
        employee_department 为模型实例,快照侧映射为 employee_department_code
        (避免 JSONField 序列化模型实例失败;BF-222 拍板:变更字段快照)。

        Args:
            employee_jobcode: 员工工号(业务标识)
            update_data: 序列化器 validated_data(employee_department_code 已解析为
                Department 实例,键名 employee_department)

        Returns:
            EmployeeUpdateResult: 更新后实例 + 变更字段 before/after 快照

        Raises:
            AppValidationError: 员工不存在/已软删(EMPLOYEE_NOT_FOUND)、
                部门已删(DEPARTMENT_NOT_FOUND)、手机号重复(DUPLICATE_EMPLOYEE_PHONE)
        """
        # 白名单交集(与 EmployeeUpdateSerializer 可写字段同源,DR-1)
        present = [field for field in update_data if field in EMPLOYEE_UPDATE_ALLOWED_FIELDS]

        # 空 PATCH 早退: 无字段可写则不加锁不落审计(避免无意义行锁)。
        # Selector 走默认 manager(SoftDeleteManager 过滤软删): 软删员工 → None → 400。
        if not present:
            existing = EmployeeSelector.get_employee_by_jobcode(employee_jobcode)
            if existing is None:
                raise AppValidationError(
                    detail=f"员工 {employee_jobcode} 不存在",
                    error_code="EMPLOYEE_NOT_FOUND",
                )
            return EmployeeUpdateResult(existing, {}, {})

        # 行锁内重取(防并发丢更新;绑定三方法同锁形态,_lock_employee_for_write 共用)
        locked = EmployeeService._lock_employee_for_write(employee_jobcode)

        # 【BF-216 同型】写部门 FK 前锁内守卫(先删后挂孤儿引用拦截);
        # 仅当更新集含 employee_department 时调用(与 create_employee 口径一致)。
        if "employee_department" in present:
            _ensure_department_not_deleted(update_data.get("employee_department"))

        # before 快照(仅变更字段,锁内捕获防审计时序失真;部门映射为编码避免模型实例入 JSON)
        before_data = {
            field: (
                getattr(locked, field).department_code if field == "employee_department" else getattr(locked, field)
            )
            for field in present
        }

        for field in present:
            setattr(locked, field, update_data[field])

        try:
            with transaction.atomic():
                # updated_at 为 auto_now,显式 update_fields 时必须列入(core/models.py)
                locked.save(update_fields=[*present, "updated_at"])
        except IntegrityError as exc:
            re_raise_or_map_integrity_error(
                exc,
                "employee_phone",
                "DUPLICATE_EMPLOYEE_PHONE",
                f"手机号 {update_data.get('employee_phone', '')} 已存在",
            )

        after_data = {
            field: (
                getattr(locked, field).department_code if field == "employee_department" else getattr(locked, field)
            )
            for field in present
        }
        return EmployeeUpdateResult(locked, before_data, after_data)
