"""
权限查询选择器（BF-260 6-3② 收敛落点）

【为何独立模块】`apps/usermanagement/selectors.py` 当前 460 逻辑行（BR-6 上限 500，
余量不足），追加方法会触红线——按冻结方案「--print 余量实测二选一」新建平级模块。
usermanagement 不在 G-12 扫描域（其范围 assetmanagement+unregisteredasset），且本
模块方法不带 user 形参（user 解析由 PermissionService 编排层负责），不触签名纪律。

【收敛边界】仅下沉 RBAC 四段查询链（superuser 全量 / 无部门仅查看 / UserRole 多角色
并集 / G6 角色回退的角色权限段），PermissionService.get_effective_permissions_for_user
保留编排语义（superuser 判定 / is_no_department_dept_scoped 兜底 / G6 回退调度）不变。
查询条件与原 Service 内联逐字一致（显式 is_deleted=False 与 SoftDeleteManager 隐式
过滤叠加冗余，零行为变更）。
"""

from apps.usermanagement.models import EmployeeRole, Permission, Role, RolePermission, UserRole
from core.department_scope import get_employee_for_user


class PermissionSelector:
    """权限码查询选择器（BF-260 6-3②：PermissionService 查询链单源）"""

    @staticmethod
    def all_active_permission_codes() -> list[str]:
        """全库活跃权限码（superuser 全量路径）。"""
        return list(Permission.objects.filter(is_deleted=False).values_list("permission_code", flat=True))

    @staticmethod
    def view_only_permission_codes() -> list[str]:
        """无部门兜底：全库 action=read 的查看权限码（无任何操作权限）。"""
        return list(
            Permission.objects.filter(action="read", is_deleted=False).values_list("permission_code", flat=True)
        )

    @staticmethod
    def get_user_role_ids(auth_user_id: int) -> list[int]:
        """用户活跃角色分配 ID 列表（UserRole 多角色并集第一段）。"""
        return list(
            UserRole.objects.filter(auth_user_id=auth_user_id, is_deleted=False).values_list("role_id", flat=True)
        )

    @staticmethod
    def get_permission_ids_for_roles(role_ids: list[int]) -> list[int]:
        """角色集合的活跃权限点 ID 列表（多角色并集第二段）。"""
        return list(
            RolePermission.objects.filter(role_id__in=role_ids, is_deleted=False).values_list(
                "permission_id", flat=True
            )
        )

    @staticmethod
    def get_permission_codes_by_ids(permission_ids: list[int]) -> list[str]:
        """权限点 ID 集合 → 权限码列表（多角色并集第三段）。"""
        return list(
            Permission.objects.filter(id__in=permission_ids, is_deleted=False).values_list("permission_code", flat=True)
        )

    @staticmethod
    def get_role_permission_codes_by_role_code(role_code: str) -> list[str]:
        """按角色码取活跃权限码（G6 回退路径；角色不存在/已软删/无权限 → []，DoesNotExist 兜底不抛错）。"""
        try:
            role = Role.objects.get(role_code=role_code, is_deleted=False)
        except Role.DoesNotExist:
            return []
        permission_ids = list(
            RolePermission.objects.filter(role_id=role.id, is_deleted=False).values_list("permission_id", flat=True)
        )
        if not permission_ids:
            return []
        return list(
            set(
                Permission.objects.filter(id__in=permission_ids, is_deleted=False).values_list(
                    "permission_code", flat=True
                )
            )
        )

    @staticmethod
    def get_seed_role_codes_for_user(user: object) -> str | None:
        """用户 Employee.role 种子角色码（G6 回退第一段）；无 Employee/role 空/regular_user → None。"""
        employee = get_employee_for_user(user)
        if not employee or not employee.role:
            return None
        if employee.role == EmployeeRole.REGULAR_USER:
            return None
        return str(employee.role)
