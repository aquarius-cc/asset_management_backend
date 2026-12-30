"""
用户管理查询层
"""

from typing import Any, cast

from django.db.models import Count, Max, Q, QuerySet

from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Department, Employee, EmployeeStatus, Role, UserRole
from apps.usermanagement.selector_locks import DepartmentLockMixin
from core.department_scope import get_employee_scoped_queryset_for_user


# 与 Department.get_employee_count() 同语义（仅未删），DR-1 单源。
# 注意：过滤的是 is_deleted（软删），与 EmployeeStatus.ACTIVE（在职）无关。
_NOT_DELETED_EMPLOYEE_Q = Q(employee__is_deleted=False)


#: ``EmployeeSelector.search_employees`` 匹配的文本字段。
#: **同时是 OpenAPI ``?keyword=`` 参数说明的权威源**（DR-1）：文档字段清单必须由
#: 本常量派生,不得在视图/Schema/文档里各写一份——各写一份就会随实现改动而失真
#: （这正是 A-44 遗留③ 要修的病）。
SEARCH_TEXT_FIELDS: tuple[str, ...] = (
    "employee_name",
    "employee_jobcode",
    "employee_phone",
    "employee_description",
)

#: 部门名称经关联对象参与匹配,故单列常量（Employee 上无 department_name 字段）
SEARCH_DEPARTMENT_FIELD = "employee_department__department_name"

#: ``?search=``（DRF ``SearchFilter``）匹配的字段——**窄口径**。
#: 权威源放在本模块而非视图：文案侧（``employee_search``）与运行时侧
#: （``EmployeeViewSet.search_fields``）都要引用它，而文案模块位于 Selector 层，
#: 反向 import View 会违反五层架构（§1.2 禁止跨层反向依赖）。
SEARCH_NARROW_FIELDS: tuple[str, ...] = (
    "employee_name",
    "employee_jobcode",
    "employee_phone",
)

#: 宽口径相对窄口径**多出**的文本字段。由两个常量求差得出而非手写，
#: 这样任一侧增删字段时「差异说明」自动跟随,不会分叉。
SEARCH_WIDE_ONLY_TEXT_FIELDS: tuple[str, ...] = tuple(
    field for field in SEARCH_TEXT_FIELDS if field not in SEARCH_NARROW_FIELDS
)

#: 中文状态别名 -> 状态码。**OpenAPI 说明同样引用此映射**,避免文档与实现分叉。
SEARCH_STATUS_ALIASES: dict[str, tuple[str, ...]] = {
    "active": ("在职", "活动", "激活", "活跃", "在职员工"),
    "left": ("离职", "离开", "已离职"),
    "retirement": ("退休", "已退休"),
}


class EmployeeSelector:
    """
    员工查询选择器
    """

    @staticmethod
    def get_employee_by_jobcode(jobcode: str) -> Employee | None:
        """
        通过工号获取员工

        【P1-6 修复】使用 filter().first() 替代 get():
        - 消除软删除重复工号场景下 get() 抛 MultipleObjectsReturned → 500 的风险
        - 统一预加载 employee_department,供权限等场景直接访问
        - jobcode 为 None 时 filter 不匹配,返回 None(与原 get() 捕获 DoesNotExist 等价)

        Args:
            jobcode: 工号

        Returns:
            员工实例或None
        """
        employee = Employee.objects.filter(employee_jobcode=jobcode).select_related("employee_department").first()
        return cast("Employee | None", employee)

    @staticmethod
    def get_employees_by_department(department_code: str) -> QuerySet[Employee]:
        """
        获取部门下的所有员工

        Args:
            department_code: 部门编码

        Returns:
            员工查询集
        """
        # 【P0-26 修复】跨表 JOIN 过滤关联表 is_deleted=False,防止返回已删除部门下的员工
        return Employee.objects.filter(
            employee_department__department_code=department_code, employee_department__is_deleted=False
        )

    @staticmethod
    def search_employees(
        keyword: str | None = None,
        base: QuerySet[Employee] | None = None,
    ) -> QuerySet[Employee]:
        """
        搜索员工(支持文本字段模糊匹配 + 状态别名映射)

        【AGENTS 规范 - P3-29】将视图层 global_search 中的搜索逻辑
        (含状态别名映射)合并到 Selector 层,避免视图层手写 Q 条件。

        状态别名映射说明:
        - 输入 "在职"、"活动"、"激活" 等中文关键词可匹配 employee_status='active'
        - 输入 "离职"、"离开" 等可匹配 employee_status='left'
        - 输入 "退休" 等可匹配 employee_status='retirement'

        Args:
            keyword: 搜索关键词
            base: 行级基准 queryset(通常为列表 queryset)。传入时在其上叠加
                搜索条件,使调用方的行基准与 select_related 集合得以保持唯一
                (DR-1/DR-3);为 None 时回落到本 Selector 自带基准。

        Returns:
            员工查询集(已 select_related employee_department,已 distinct)
        """
        queryset = base if base is not None else Employee.objects.select_related("employee_department")

        if keyword:
            search_conditions = Q()

            # 文本字段模糊匹配（字段清单取权威常量，DR-1）
            for field in SEARCH_TEXT_FIELDS:
                search_conditions |= Q(**{f"{field}__icontains": keyword})

            # 关联部门名称模糊匹配
            search_conditions |= Q(**{f"{SEARCH_DEPARTMENT_FIELD}__icontains": keyword})

            # 【AGENTS 规范 - P3-29】状态别名映射:将中文状态关键词映射为英文状态码
            matched_codes = {
                code for code, aliases in SEARCH_STATUS_ALIASES.items() if any(alias in keyword for alias in aliases)
            }
            if matched_codes:
                search_conditions |= Q(employee_status__in=list(matched_codes))

            queryset = queryset.filter(search_conditions).distinct()

        return queryset

    # 【AGENTS 规范 - P1-10/P1-11】以下方法为视图层直接 ORM 调用重构而添加

    @staticmethod
    def get_queryset_with_bind_status() -> QuerySet[Employee]:
        """
        获取带认证账号绑定状态的员工查询集

        【EmployeeViewSet】queryset 使用,预加载 auth_user 与部门,避免 N+1。
        【订正 2026-09-26】原 docstring 称"供列表接口展示绑定状态"不准确:
        列表序列化器 EmployeeSerializer 无 auth_user 字段(见
        employee_serializers.py fields),绑定关系实际由
        EmployeeDetailSerializer(19 字段显式白名单,BF-250 起) 的详情/retrieve 路径消费。

        Returns:
            员工查询集(已 select_related employee_department、auth_user)
        """
        return Employee.objects.select_related("employee_department", "auth_user")

    @staticmethod
    def get_queryset_for_user(user: Any) -> QuerySet[Employee]:
        """员工域行级隔离(BF-048):按调用者部门范围收窄,供 EmployeeViewSet.get_queryset 统一入口。

        【与 UnregisteredAssetSelector.get_queryset_for_user 同型】View 层只调本方法,
        范围规则集中于 core.department_scope(DR-1),故 list / retrieve / search /
        statistics / export 五条路径自动同口径,任一路径单独实现即构成分叉。

        Args:
            user: 请求用户(AuthUser)

        Returns:
            带绑定状态的员工查询集 + 行级部门收窄(None 不限 / [] 空集 / 非空按部门)
        """
        return get_employee_scoped_queryset_for_user(user, EmployeeSelector.get_queryset_with_bind_status())

    @staticmethod
    def get_employees_by_department_instance(
        department: Department,
        status: str | None = None,
        *,
        user: Any,
        include_descendants: bool = False,
    ) -> QuerySet[Employee]:
        """
        根据部门实例获取该部门下的所有员工（可选子树聚合 + 行级隔离）

        【AGENTS 规范 - P1-11】供 DepartmentViewSet.employees 使用,
        避免视图层直接调用 Employee.objects.filter()

        【BF-260 6-1】status 过滤下沉单源（原视图层内联 filter）；status 为 None
        不过滤（口径不变），合法值校验仍由视图层负责（400 语义保留在边界）。

        【BF-265 ③(a)/B-47】三项扩展：
        - user kw-only 必填（B15/G-12：无默认值、禁 if user 包裹），行级隔离经
          get_employee_scoped_queryset_for_user 无条件施加——「可见子树」fail-closed
        - include_descendants：子树聚合单查询（path__startswith 范式），替代前端
          N 次逐子部门请求；空 path 仅自身（防 startswith("/") 全域命中）
        - 确定性排序 sort_order + employee_jobcode（sort_order 非空 IntegerField，
          分页跨页稳定不重不漏的前提）

        Args:
            department: 部门模型实例
            status: 员工状态筛选（可选）；None 不过滤
            user: 请求用户（kw-only 必填，行级隔离单源）
            include_descendants: True 时聚合子树员工（本部门 + 全部后代部门）

        Returns:
            员工查询集（行级隔离 + 确定性排序）
        """
        # 行级隔离基集（B15：无条件调用作用域单源，禁 if user 守卫）
        queryset = get_employee_scoped_queryset_for_user(user, Employee.objects.all()).select_related(
            "employee_department"
        )
        if include_descendants and department.path:
            # 子树聚合：本部门 + 后代部门（path 物化路径单查询，替代前端逐子部门 N 次请求）
            department_q = Q(employee_department=department) | Q(
                employee_department__path__startswith=f"{department.path}/"
            )
        else:
            # 空 path 仅自身（防 startswith("/") 全域命中）；非子树模式单部门
            department_q = Q(employee_department=department)
        queryset = queryset.filter(department_q)
        if status:
            queryset = queryset.filter(employee_status=status)
        return queryset.order_by("sort_order", "employee_jobcode")

    @staticmethod
    def get_by_auth_user_id_in(base: QuerySet[Employee], auth_user_id: int) -> Employee | None:
        """【BF-260 6-1 残余】base 上按 auth_user_id 取首条（行级隔离由调用方保证）"""
        return base.filter(auth_user_id=auth_user_id).first()

    @staticmethod
    def get_by_jobcode_in(base: QuerySet[Employee], jobcode: str) -> Employee | None:
        """【BF-260 6-1 残余】base 上按工号取首条（行级隔离由调用方保证）"""
        return base.filter(employee_jobcode=jobcode).first()

    @staticmethod
    def get_active_employees() -> QuerySet[Employee]:
        """
        获取所有在职员工

        【AGENTS 规范 - P1-10】供 EmployeeViewSet.active_employees 使用,
        避免视图层直接调用 self.queryset.filter(employee_status='active')

        Returns:
            在职员工查询集
        """
        return Employee.objects.filter(employee_status=EmployeeStatus.ACTIVE).select_related("employee_department")

    @staticmethod
    def get_employee_statistics(queryset: QuerySet[Employee] | None = None) -> dict[str, Any]:
        """
        获取员工统计信息

        【AGENTS 规范 - P1-10】供 EmployeeViewSet.statistics 使用,
        将统计查询逻辑从视图层迁移到 Selector 层,避免视图层直接 ORM 调用

        【性能优化】使用 aggregate + annotate 替代循环逐条查询,避免 N+1 问题

        【语义】统计 = **列表当前可见范围的聚合**。传入 queryset 时在其上
        聚合,使统计与列表/搜索/导出四条路径口径一致(DR-1/DR-3);为 None
        时统计全量,与历史行为等价。

        【Django 行为前提】(1) ``aggregate()`` 在非 distinct 查询上会清除
        继承的 order_by,故调用方注入的排序不影响聚合值;(2) 两处
        ``values().annotate()`` 的显式 ``order_by()`` 替换继承序且目标字段
        均在 values() 内,不会把额外字段拉进 GROUP BY。**若调用方的
        ordering 增列多值关系字段(reverse FK/M2M),上述前提失效,需重新验证。**

        Args:
            queryset: 行级基准查询集(通常为已筛选的列表 queryset)

        Returns:
            dict: 包含以下键:
                - total_employees: 员工总数
                - active_employees: 在职员工数
                - by_status: 按状态分组的统计 {status_code: {'name': status_name, 'count': count}}
                - by_department: 按部门分组的统计 {department_name: count}
        """
        base = queryset if queryset is not None else Employee.objects.all()

        # 使用 aggregate 一次查询获取总数和在职数
        stats = base.aggregate(total=Count("id"), active=Count("id", filter=Q(employee_status=EmployeeStatus.ACTIVE)))

        # 使用 annotate 按状态分组,一次查询完成
        status_stats = {}
        status_counts = base.values("employee_status").annotate(count=Count("id")).order_by("employee_status")
        status_name_map = dict(Employee.EMPLOYEE_STATUS_CHOICES)
        for item in status_counts:
            code = item["employee_status"]
            status_stats[code] = {"name": status_name_map.get(code, code), "count": item["count"]}

        # 使用 annotate 按部门分组,一次查询完成
        department_stats = {}
        dept_counts = (
            base.filter(employee_department__isnull=False)
            .values("employee_department__department_name")
            .annotate(count=Count("id"))
            .order_by("employee_department__department_name")
        )
        for item in dept_counts:
            dept_name = item["employee_department__department_name"]
            department_stats[dept_name] = item["count"]

        return {
            "total_employees": stats["total"],
            "active_employees": stats["active"],
            "by_status": status_stats,
            "by_department": department_stats,
        }

    @staticmethod
    def get_employees_by_jobcodes(jobcodes: list[str]) -> dict[str, Employee]:
        """按工号集合一次取回员工,返回 工号->员工 映射

        【M-35/DR-3】批量排序的读查询收敛至 Selector;写(bulk_update)在 Service 层,
        Selector 不得含 atomic/bulk_update 等写操作(五层铁律)。
        """
        return {emp.employee_jobcode: emp for emp in Employee.objects.filter(employee_jobcode__in=jobcodes)}

    @staticmethod
    def get_employees_ordered_by_sort(jobcodes: list[str]) -> QuerySet[Employee]:
        """按工号集合取员工并按 sort_order 升序(批量排序完成后的回读)"""
        return Employee.objects.filter(employee_jobcode__in=jobcodes).order_by("sort_order")

    @staticmethod
    def exists_by_jobcode(jobcode: str) -> bool:
        """【M-50/DR-3】工号唯一性预检(原 Service 裸 filter().exists() 下沉,行为零变更)"""
        return Employee.objects.filter(employee_jobcode=jobcode).exists()

    @staticmethod
    def exists_by_phone(phone: str) -> bool:
        """【DR-3】手机号唯一性预检(原 EmployeeCreateSerializer 裸 filter().exists() 下沉,行为零变更)"""
        return Employee.objects.filter(employee_phone=phone).exists()

    @staticmethod
    def get_employee_by_auth_user(auth_user: AuthUser, exclude_jobcode: str) -> Employee | None:
        """【M-50/DR-3】取认证账号绑定的员工(排除指定工号,bind/replace 冲突检查整链下沉)"""
        employee = (
            Employee.objects.filter(auth_user=auth_user, is_deleted=False)
            .exclude(employee_jobcode=exclude_jobcode)
            .first()
        )
        return cast("Employee | None", employee)

    @staticmethod
    def exists_by_department(department: Department) -> bool:
        """【M-50/DR-3】部门下是否仍有员工(删除守卫;SoftDeleteManager 排除已删除,与原查询一致)"""
        return Employee.objects.filter(employee_department=department).exists()


class DepartmentSelector(DepartmentLockMixin):
    """
    部门查询选择器

    提供部门数据的查询方法,支持树形结构查询。

    树形关联设计(方案 D):
    - 使用 parent FK 查询父子关系
    - 使用 path 字段加速子孙查询和面包屑导航

    【G2 搬移】四行锁方法(lock_rows_for_move / lock_row_for_delete /
    lock_row_for_create_guard / lock_row_for_update)已移入
    selector_locks.py::DepartmentLockMixin 单源(DR-1 + DR-5 行数护栏余量),
    本类继承获得;调用点形态 DepartmentSelector.xxx(...) 不变,
    monkeypatch/mock.patch 双锚均不破。
    """

    @staticmethod
    def get_department_by_code(code: str) -> Department | None:
        """
        通过编码获取部门

        Args:
            code: 部门编码

        Returns:
            部门实例或None
        """
        try:
            return Department.objects.get(department_code=code)  # type: ignore[no-any-return]
        except Department.DoesNotExist:
            return None

    @staticmethod
    def exists_by_code(code: str) -> bool:
        """部门编码是否已存在(默认管理器已排除软删行; 软删编码可复用, 与条件唯一约束口径一致)

        【DR-3】Service 层预检查询收敛至 Selector, 禁止裸 Model.objects.filter。
        """
        return Department.objects.filter(department_code=code).exists()

    @staticmethod
    def get_existing_codes(codes: list[str]) -> set[str]:
        """按部门业务编码集合一次取回存在的编码(DR-3: 批量排序预检下沉, 行为零变更)"""
        return set(Department.objects.filter(department_code__in=codes).values_list("department_code", flat=True))

    @staticmethod
    def next_sort_order(parent: Department | None) -> int:
        """取指定父部门下子部门的下一个排序号(组内 max+1, 空组返回 0)。

        【BF-204】append 权威策略: 新增/换父的部门排到目标组末尾。
        调用方需在事务内调用; move 路径应处于 lock_rows_for_move 持锁区间内,
        create 路径无行锁属已知取舍(见 BF-204 账本)。

        Args:
            parent: 父部门实例(None 表示根组)

        Returns:
            int: 组内下一个 sort_order
        """
        agg = Department.objects.filter(parent=parent).aggregate(max_order=Max("sort_order"))
        max_order = agg["max_order"]
        # 空组返回 0(组内首个); 非空组返回 max+1
        return 0 if max_order is None else max_order + 1

    @staticmethod
    def has_child_departments(department: Department) -> bool:
        """是否存在未删除的直接子部门(SoftDeleteManager 自动排除已软删行)。

        【BF-215】删除守卫专用: 删除路径的裸 Model.objects.filter 预检收敛至
        Selector(DR-3), 语义与既有批量删除预检逐字一致。

        Args:
            department: 父部门实例

        Returns:
            是否存在未删除的直接子部门
        """
        return Department.objects.filter(parent=department).exists()

    @staticmethod
    def get_all_departments() -> list[Department]:
        """
        获取所有部门(按排序字段排序)

        Returns:
            部门列表
        """
        return list(Department.objects.all())

    @staticmethod
    def get_departments_ordered() -> QuerySet[Department]:
        """
        获取按排序字段排序的部门列表

        【AGENTS规范】支持前端按sort_order字段自定义显示顺序

        Returns:
            按sort_order排序的部门查询集
        """
        return Department.objects.order_by("sort_order", "department_code")

    @staticmethod
    def get_root_departments() -> QuerySet[Department]:
        """
        获取所有根部门(parent FK 为 null 的部门)

        Returns:
            根部门查询集
        """
        return Department.objects.filter(parent__isnull=True).order_by("sort_order", "department_code")

    @staticmethod
    def get_children(department_code: str) -> QuerySet[Department]:
        """
        获取指定部门的直接子部门

        Args:
            department_code: 部门编码

        Returns:
            子部门查询集
        """
        parent = DepartmentSelector.get_department_by_code(department_code)
        if not parent:
            return Department.objects.none()
        qs: QuerySet[Department, Department] = Department.objects.filter(parent=parent).select_related("parent")
        return cast(
            "QuerySet[Department, Department]",
            qs.annotate(employee_count=Count("employee", filter=_NOT_DELETED_EMPLOYEE_Q)).order_by(
                "sort_order", "department_code"
            ),
        )

    @staticmethod
    def get_departments_by_level(level: int) -> QuerySet[Department]:
        """
        获取指定层级的所有部门

        Args:
            level: 部门层级(0=根部门)

        Returns:
            该层级的部门查询集
        """
        return Department.objects.filter(level=level).order_by("sort_order", "department_code")

    @staticmethod
    def build_department_tree() -> list[dict[str, Any]]:
        """构建完整的部门树形结构（M-PERF-01：3N→1）。

        一次查询取全部未删部门 + select_related 预加载父级 + 条件聚合员工数，
        内存组树；返回结构与原递归实现逐字段一致。
        """
        departments = (
            Department.objects.select_related("parent")
            .annotate(employee_count=Count("employee", filter=_NOT_DELETED_EMPLOYEE_Q))
            .order_by("sort_order", "department_code")
        )
        roots: list[Department] = []
        children_map: dict[str, list[Department]] = {}  # key 仅非 None 的 parent_id
        for dept in departments:
            if dept.parent_id is None:
                roots.append(dept)  # 根桶独立，None 永不入 map
            else:
                children_map.setdefault(dept.parent_id, []).append(dept)
        return [DepartmentSelector._build_tree_node(dept, children_map) for dept in roots]

    @staticmethod
    def _build_tree_node(
        department: Department,
        children_map: dict[str, list[Department]],
    ) -> dict[str, Any]:
        """从内存 children_map 组装节点（零查询）。"""
        code = department.recordcode  # str | None
        children = children_map.get(code, []) if code is not None else []  # 仅排除 None
        return {
            "recordcode": department.recordcode,
            "department_code": department.department_code,
            "department_name": department.department_name,
            "department_information": department.department_information,
            "parent": department.parent_id,
            "parent_department_code": department.parent.department_code if department.parent else None,
            "path": department.path,
            "level": department.level,
            "sort_order": department.sort_order,
            "children": [DepartmentSelector._build_tree_node(child, children_map) for child in children],
            "employee_count": department.employee_count,  # type: ignore[attr-defined]
        }

    @staticmethod
    def get_department_path(department_code: str) -> list[Department]:
        """
        获取从根部门到指定部门的路径(用于面包屑导航)

        【性能优化】使用 path 字段一次性查询所有祖先,避免递归 N+1 问题。

        Args:
            department_code: 部门编码

        Returns:
            list: 部门路径列表,从根部门开始
        """
        dept = DepartmentSelector.get_department_by_code(department_code)
        if not dept or not dept.path:
            return []

        # 从 path 中提取所有祖先的 department_code
        # path 格式: /ROOT/IT/DEV,拆分后取非空部分
        codes = [c for c in dept.path.split("/") if c]

        # 一次查询获取所有路径上的部门
        departments = {
            d.department_code: d for d in Department.objects.filter(department_code__in=codes, is_deleted=False)
        }

        # 按 path 顺序组装结果
        path = []
        for code in codes:
            if code in departments:
                path.append(departments[code])

        return path

    @staticmethod
    def get_all_descendants(department_code: str) -> list[Department]:
        """
        获取指定部门的所有后代部门

        【性能优化】使用 path 字段一次性查询,替代递归。

        Args:
            department_code: 部门编码

        Returns:
            list: 所有后代部门列表
        """
        dept = DepartmentSelector.get_department_by_code(department_code)
        if not dept or not dept.path:
            return []

        return list(
            Department.objects.filter(path__startswith=f"{dept.path}/")
            .select_related("parent")
            .annotate(employee_count=Count("employee", filter=_NOT_DELETED_EMPLOYEE_Q))
            .order_by("level", "sort_order", "department_code")
        )

    @staticmethod
    def count_employees_in_department(department_code: str) -> int:
        """
        统计指定部门的员工数量(仅直接关联)

        Args:
            department_code: 部门编码

        Returns:
            int: 员工数量
        """
        return Employee.objects.filter(
            employee_department__department_code=department_code, employee_department__is_deleted=False
        ).count()


class RoleSelector:
    """角色查询选择器(M-41 收编:role_view 直查 ORM 下沉单源)"""

    @staticmethod
    def get_active_user_roles(user_id: int | None, current_user: Any) -> QuerySet[UserRole]:
        """
        UserRoleViewSet.get_queryset 单源。

        user_id 非空 → 该用户的活跃角色分配;
        user_id 为空 → 仅当前用户的角色分配(防信息泄露)。
        软删分配不可见(is_deleted=False)。
        """
        if user_id:
            return UserRole.objects.filter(auth_user_id=user_id, is_deleted=False)
        return UserRole.objects.filter(auth_user=current_user, is_deleted=False)

    @staticmethod
    def get_active_permission_codes(role: Role) -> list[str]:
        """角色活跃权限码单源(仅 is_deleted=False 的 RolePermission)。"""
        return list(
            role.role_permissions.filter(is_deleted=False).values_list("permission__permission_code", flat=True)
        )

    @staticmethod
    def list_roles(search: str | None = None) -> QuerySet[Role]:
        """
        角色列表查询单源（[批次1/S3 search 启用]）。

        RoleViewSet.get_queryset 的 list 路径经此收敛（DR-3；search 门面参数此前
        由 baseline 声明而无 search_fields，SearchFilter 天然空转——由声明变真实）。
        icontains 跨字段 OR（role_code/role_name，对齐前端搜索框语义）；
        空白/缺失 = 不过滤（strip 归一）；is_deleted=False 口径与既往类属性 queryset 逐字一致。
        """
        queryset = Role.objects.filter(is_deleted=False)
        keyword = search.strip() if search else ""
        if keyword:
            queryset = queryset.filter(Q(role_code__icontains=keyword) | Q(role_name__icontains=keyword))
        return queryset
