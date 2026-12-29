"""
权限查询服务层(只读,无写操作),提供用户有效权限码查询

类:
  - PermissionService: 权限查询服务(所有方法均为静态方法)

函数/方法:
  - get_effective_permissions_for_user: 获取用户有效权限码(部门级角色无部门最严兜底 + 多角色并集 + G6 回退 + superuser 全量)
  - _fallback_role_permissions: 无 UserRole 权限时按 Employee.role 回退种子角色权限(G6)

调用链:
  本模块被 authusermanagement/views.py(MyPermissionsAPIView)与
  views/employee_view.py(get_employee_permissions)调用
  本模块依赖 models(UserRole, RolePermission, Role, Permission, EmployeeRole)与
  core.department_scope.get_employee_for_user

废弃记录(2026-08-14): get_user_permissions / get_merged_data_scope / _merge_data_scopes /
user_has_permission 因 G1-B 收敛已删除,查询路径统一走 get_effective_permissions_for_user。
"""

from typing import Any

from apps.authusermanagement.models import AuthUser
from apps.authusermanagement.selectors import AuthUserSelector
from apps.usermanagement.permission_selector import PermissionSelector
from core.department_scope import is_no_department_dept_scoped


class PermissionService:
    """
    权限查询服务(只读,无写操作)

    提供用户有效权限码查询。所有方法均为静态方法,无需实例化。
    """

    @staticmethod
    def get_effective_permissions_for_user(user: Any) -> list[str]:
        """
        获取用户有效权限码列表。

        优先级:
        1. superuser → 全量权限码(后端 IsSystemAdmin 同语义)
        2. 部门级角色(asset_admin/dept_manager/regular_user)但无部门 → 最严兜底,仅保留查看(read)权限
        3. UserRole → RolePermission → Permission 多角色并集
        4. 并集为空时 → Employee.role 回退种子角色权限(G6,兼容遗留数据)

        Args:
            user: AuthUser 实例(request.user)

        Returns:
            权限码列表,如 ["asset:read", "asset:create", ...]
        """
        # 1. superuser:全量权限码【BF-260 6-3②】查询链下沉 PermissionSelector 单源，编排语义不变
        if getattr(user, "is_superuser", False):
            return PermissionSelector.all_active_permission_codes()

        # 2. 部门级角色无部门:最严兜底,仅保留查看(read)权限(全局角色不触发)
        if is_no_department_dept_scoped(user):
            return PermissionSelector.view_only_permission_codes()

        # 3. UserRole 多角色并集【BF-260 6-3②】三段查询链下沉 PermissionSelector
        role_ids = PermissionSelector.get_user_role_ids(user.auth_id)

        if role_ids:
            permission_ids = PermissionSelector.get_permission_ids_for_roles(role_ids)
            if permission_ids:
                perm_codes = PermissionSelector.get_permission_codes_by_ids(permission_ids)
                if perm_codes:
                    return list(set(perm_codes))

        # 4. G6 回退:无 UserRole 权限时按 Employee.role 回退种子角色权限
        return PermissionService._fallback_role_permissions(user)

    @staticmethod
    def get_auth_user_by_username(auth_username: str) -> AuthUser | None:
        """
        按工号取 AuthUser。

        AuthUser 无 is_deleted 字段(P1-6),不存在时返回 None 而非抛异常,
        供调用方按"无认证账号 → 空权限"语义处理。

        【BF-260 6-3 残余】改调 AuthUserSelector.get_by_username_including_inactive 单源。
        """
        return AuthUserSelector.get_by_username_including_inactive(auth_username)

    @staticmethod
    def _fallback_role_permissions(user: Any) -> list[str]:
        """
        按 Employee.role 回退到种子角色权限(G6)。

        覆盖场景:遗留数据中 Employee.role 已设置但无 UserRole 记录(或角色无权限),
        此时按角色码查 Role → RolePermission → Permission,避免 my-permissions 误报空权限。

        回退规则:
        - 无 Employee 或 role 为空 → []
        - role == regular_user → [](普通用户无种子权限)
        - 角色不存在或已软删除 → [](DoesNotExist 兜底,不抛错)

        【BF-260 6-3②】查询链下沉 PermissionSelector 单源(get_seed_role_codes_for_user
        + get_role_permission_codes_by_role_code),回退调度语义逐字不变。

        Args:
            user: AuthUser 实例

        Returns:
            权限码列表(可为空)
        """
        role_code = PermissionSelector.get_seed_role_codes_for_user(user)
        if not role_code:
            return []
        return PermissionSelector.get_role_permission_codes_by_role_code(role_code)
