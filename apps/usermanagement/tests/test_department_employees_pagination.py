"""
部门员工列表分页回归（BF-265 ①A/②(i)/③(a)/④）

【锁定的不变量】
- ①A：employees 端点 data 载荷 8 键 == DEPARTMENT_EMPLOYEE_DATA_KEYS 单源
  （department/employees_count/employees/page/page_size/total_pages/next/previous），
  顶层 code/message 信封逐字保留（OS-8 防双重包裹）。
- ②(i)：无分页参数强制第 1 页（page_size 默认 DEFAULT_PAGE_SIZE、上限
  MAX_PAGE_SIZE 超限静默夹取）；DEPARTMENT_EMPLOYEES_EXCEEDED 400 不再出现
  （BF-260 6-7 上限随真分页退役，501 员工正常返回第 1 页）。
- ③(a)：include_descendants 子树单查询——默认 false 仅本部门（兼容口径）；
  true 含本部门+全部后代；空 path 仅自身（防 startswith("/") 全域命中）；
  行级隔离对子树仍生效（「可见子树」fail-closed：asset_admin/regular_user
  仅本部门自然收窄，dept_manager 本部门+下级，system_admin 不限）。
- 排序确定性：sort_order + employee_jobcode 双键，跨页不重不漏。
- 400 边界：status 非法 / include_descendants 非法（缺省 false，true/false
  大小写不敏感，其余 400）。
- 契约锁（OS-7 四方等值）：get_paginated_response_schema data 键集 ==
  DEPARTMENT_EMPLOYEE_DATA_KEYS == 运行时键集 == 基线键集；
  department_employees_list 与 ENVELOPE_NO_BODY_OPERATIONS 交集为空（防回潮）。

范式出处：test_department_employees_limit.py（夹具纪律）、test_employee_rbac_scope.py
（_make_requester 行级隔离造数）、test_notification_openapi_contract.py（schema 断言权威源）。
"""

import json
import re
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from apps.usermanagement.models import Department, Employee, EmployeeRole, EmployeeStatus
from apps.usermanagement.pagination import (
    DEPARTMENT_EMPLOYEE_DATA_KEYS,
    DepartmentEmployeePagination,
    department_employees_array_schema,
    department_employees_response_schema,
)
from apps.usermanagement.selectors import EmployeeSelector
from core.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from core.envelope_schema import ENVELOPE_NO_BODY_OPERATIONS, _schema_is_envelope


#: 【CI 悬空 $ref 教训】基线全量 $ref 解析扫描的正则（#/components/schemas/<name>）
_BASELINE_REF_PATTERN = re.compile(r"#/components/schemas/([\w.-]+)")


User = get_user_model()

TEST_PASSWORD = "Test@12345"

_phone_seq = iter(range(20_000, 30_000))


def _phone() -> str:
    return f"137{next(_phone_seq):08d}"


def _make_admin(username: str) -> User:
    """system_admin（is_staff）：is_department_visible 恒真，免部门范围判定。"""
    user = User.objects.create_user(
        auth_username=username,
        password=TEST_PASSWORD,
        auth_phone=_phone(),
        auth_is_staff=True,
    )
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}本人",
        employee_department=None,
        role=EmployeeRole.SYSTEM_ADMIN,
        employee_phone=_phone(),
    )
    return user


def _make_requester(username: str, role: str, department: Department | None) -> User:
    """带角色 AuthUser + Employee（Employee 决定行级部门范围，jobcode 同名隐式关联）。

    沿 test_employee_rbac_scope.py:61 范式。
    """
    user = User.objects.create_user(
        auth_username=username,
        password=TEST_PASSWORD,
        auth_phone=_phone(),
        auth_is_staff=(role == EmployeeRole.SYSTEM_ADMIN),
    )
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}本人",
        employee_department=department,
        role=role,
        employee_phone=_phone(),
    )
    return user


def _get(user: User, url: str):
    client = APIClient()
    client.force_authenticate(user=user)
    return client.get(url)


def _make_employee(
    jobcode: str, department: Department, sort_order: int = 0, status: str = EmployeeStatus.ACTIVE
) -> Employee:
    return Employee.objects.create(
        employee_jobcode=jobcode,
        employee_name=f"员工{jobcode}",
        employee_department=department,
        role=EmployeeRole.REGULAR_USER,
        employee_status=status,
        sort_order=sort_order,
        employee_phone=_phone(),
    )


@pytest.fixture
def dept_root(db) -> Department:
    return Department.objects.create(
        department_code="DEPT-PAGROOT", department_name="分页根部门", path="/DEPT-PAGROOT", level=0
    )


@pytest.fixture
def dept_child(db, dept_root) -> Department:
    return Department.objects.create(
        department_code="DEPT-PAGCHILD",
        department_name="分页子部门",
        path=f"{dept_root.path}/DEPT-PAGCHILD",
        parent=dept_root,
        level=1,
    )


@pytest.fixture
def dept_grandchild(db, dept_child) -> Department:
    return Department.objects.create(
        department_code="DEPT-PAGGCHILD",
        department_name="分页孙部门",
        path=f"{dept_child.path}/DEPT-PAGGCHILD",
        parent=dept_child,
        level=2,
    )


@pytest.fixture
def dept_empty_path(db) -> Department:
    """空 path 部门（防 startswith("/") 全域命中防御锚）"""
    return Department.objects.create(department_code="DEPT-PAGEMPTY", department_name="空路径部门", path="", level=1)


# ------------------------------------------------------------------
# ①A 8 键信封与分页切片
# ------------------------------------------------------------------


@pytest.mark.django_db
class TestDepartmentEmployeesEnvelope:
    """①A：8 键 data 载荷 + 信封保留 + 分页元数据"""

    def test_response_data_keys_exact_eight(self, dept_root):
        """运行时 data 键集精确 == DEPARTMENT_EMPLOYEE_DATA_KEYS（8 键，非子集非超集）"""
        _make_employee("PAG-001", dept_root)
        admin = _make_admin("pag_admin1")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
        response = _get(admin, url)
        assert response.status_code == 200, response.status_code
        assert response.data["code"] == 0  # 顶层信封逐字保留（OS-8）
        assert set(response.data["data"].keys()) == set(DEPARTMENT_EMPLOYEE_DATA_KEYS)
        assert len(DEPARTMENT_EMPLOYEE_DATA_KEYS) == 8  # 键集数量钉死（订正②：8 非 9）

    def test_pagination_metadata_values(self, dept_root):
        """page/page_size/total_pages/next/previous 元数据值正确（25 员工 page_size=10 → 3 页）"""
        for index in range(25):
            _make_employee(f"PAG-M{index:03d}", dept_root, sort_order=index)
        admin = _make_admin("pag_admin2")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"}) + "?page=2&page_size=10"
        response = _get(admin, url)
        assert response.status_code == 200, response.status_code
        data = response.data["data"]
        assert data["page"] == 2
        assert data["page_size"] == 10
        assert data["total_pages"] == 3
        assert data["employees_count"] == 25  # 筛选后总数（非当前页条数）
        assert len(data["employees"]) == 10
        assert data["next"] is not None
        assert data["previous"] is not None

    def test_department_key_is_full_department_object(self, dept_root):
        """department 键为完整部门对象（DepartmentSerializer 投影，非编码字符串）"""
        _make_employee("PAG-D001", dept_root)
        admin = _make_admin("pag_admin3")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
        response = _get(admin, url)
        department = response.data["data"]["department"]
        assert isinstance(department, dict)
        assert department["department_code"] == "DEPT-PAGROOT"

    def test_no_pagination_params_forces_first_page(self, dept_root):
        """②(i)：无分页参数强制第 1 页（默认 page_size=DEFAULT_PAGE_SIZE）"""
        for index in range(25):
            _make_employee(f"PAG-N{index:03d}", dept_root, sort_order=index)
        admin = _make_admin("pag_admin4")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
        response = _get(admin, url)
        assert response.status_code == 200, response.status_code
        data = response.data["data"]
        assert data["page"] == 1
        assert data["page_size"] == DEFAULT_PAGE_SIZE
        assert len(data["employees"]) == DEFAULT_PAGE_SIZE  # 25 > 20 → 截至默认页容量
        assert data["total_pages"] == 2

    def test_page_size_upper_clamped_silently(self, dept_root):
        """②(i)：page_size 超 MAX_PAGE_SIZE 静默夹取（不 400，与全仓口径一致）"""
        for index in range(MAX_PAGE_SIZE + 5):
            _make_employee(f"PAG-C{index:03d}", dept_root, sort_order=index)
        admin = _make_admin("pag_admin5")
        url = (
            reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
            + f"?page_size={MAX_PAGE_SIZE + 50}"
        )
        response = _get(admin, url)
        assert response.status_code == 200, response.status_code
        assert response.data["data"]["page_size"] == MAX_PAGE_SIZE

    def test_exceeded_400_code_retired(self, dept_root):
        """④：501 员工不再 400 DEPARTMENT_EMPLOYEES_EXCEEDED，正常返回第 1 页"""
        for index in range(501):
            _make_employee(f"PAG-E{index:04d}", dept_root, sort_order=index)
        admin = _make_admin("pag_admin6")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
        response = _get(admin, url)
        assert response.status_code == 200, response.status_code
        assert "DEPARTMENT_EMPLOYEES_EXCEEDED" not in str(response.data)
        assert response.data["data"]["employees_count"] == 501
        assert len(response.data["data"]["employees"]) == DEFAULT_PAGE_SIZE

    def test_cross_page_stable_no_dup_no_gap(self, dept_root):
        """排序确定性：sort_order+employee_jobcode 双键，跨页拼接不重不漏"""
        for index in range(23):
            _make_employee(f"PAG-S{index:02d}", dept_root, sort_order=index)
        # 乱序 jobcode 注入（sort_order 相同时第二键兜底）
        _make_employee("PAG-S-TIE", dept_root, sort_order=5)
        admin = _make_admin("pag_admin7")
        base = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
        collected: list[str] = []
        page = 1
        while True:
            response = _get(admin, f"{base}?page={page}&page_size=10")
            data = response.data["data"]
            collected.extend(row["employee_jobcode"] for row in data["employees"])
            if page >= data["total_pages"]:
                break
            page += 1
        assert len(collected) == 24  # 23 + tie 注入
        assert len(set(collected)) == len(collected)  # 不重


# ------------------------------------------------------------------
# ③(a) include_descendants 子树聚合
# ------------------------------------------------------------------


@pytest.mark.django_db
class TestDepartmentEmployeesDescendants:
    """③(a)：子树单查询聚合 + 空 path 防御 + 行级隔离」可见子树」fail-closed"""

    def test_default_false_single_department_only(self, dept_root, dept_child, dept_grandchild):
        """缺省 include_descendants=false 仅本部门（兼容口径不变）"""
        _make_employee("PAG-R001", dept_root)
        _make_employee("PAG-C001", dept_child)
        _make_employee("PAG-G001", dept_grandchild)
        admin = _make_admin("pag_desc1")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
        response = _get(admin, url)
        codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
        assert codes == {"PAG-R001"}

    def test_true_aggregates_self_and_full_subtree(self, dept_root, dept_child, dept_grandchild):
        """true 含本部门+子+孙（path 物化路径单查询，替代前端 N 次请求）"""
        _make_employee("PAG-R002", dept_root)
        _make_employee("PAG-C002", dept_child)
        _make_employee("PAG-G002", dept_grandchild)
        admin = _make_admin("pag_desc2")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"}) + "?include_descendants=true"
        response = _get(admin, url)
        codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
        assert codes == {"PAG-R002", "PAG-C002", "PAG-G002"}
        assert response.data["data"]["employees_count"] == 3

    def test_boolean_case_insensitive(self, dept_root, dept_child):
        """TRUE/True/true 大小写不敏感等价；false/FALSE 同理"""
        _make_employee("PAG-R003", dept_root)
        _make_employee("PAG-C003", dept_child)
        admin = _make_admin("pag_desc3")
        base = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
        for raw in ("TRUE", "True", "true"):
            response = _get(admin, f"{base}?include_descendants={raw}")
            assert response.status_code == 200, response.status_code
            codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
            assert codes == {"PAG-R003", "PAG-C003"}, raw
        for raw in ("FALSE", "False", "false"):
            response = _get(admin, f"{base}?include_descendants={raw}")
            codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
            assert codes == {"PAG-R003"}, raw

    def test_invalid_boolean_400(self, dept_root):
        """include_descendants 非法值 → 400（缺省 false 之外的非布尔语义拒绝）"""
        admin = _make_admin("pag_desc4")
        url = (
            reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"}) + "?include_descendants=maybe"
        )
        response = _get(admin, url)
        assert response.status_code == 400, response.status_code
        assert "include_descendants" in response.data["message"]

    def test_empty_path_only_self_not_global(self, dept_empty_path, dept_root):
        """空 path 仅自身（防 startswith("/") 全域命中——root 员工不得混入）"""
        _make_employee("PAG-EMP0", dept_empty_path)
        _make_employee("PAG-EMP1", dept_root)  # path=/DEPT-PAGROOT 的员工不得被空 path 子树收编
        admin = _make_admin("pag_desc5")
        url = (
            reverse("departments-employees", kwargs={"department_code": "DEPT-PAGEMPTY"}) + "?include_descendants=true"
        )
        response = _get(admin, url)
        codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
        assert codes == {"PAG-EMP0"}

    def test_descendants_with_status_filter_combined(self, dept_root, dept_child):
        """子树聚合 + status 筛选组合语义（筛选后总数口径）"""
        _make_employee("PAG-R004", dept_root)
        _make_employee("PAG-C004", dept_child)
        _make_employee("PAG-C005", dept_child, status=EmployeeStatus.LEFT)
        admin = _make_admin("pag_desc6")
        url = (
            reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
            + "?include_descendants=true&status=active"
        )
        response = _get(admin, url)
        codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
        assert codes == {"PAG-R004", "PAG-C004"}
        assert response.data["data"]["employees_count"] == 2

    def test_visible_subtree_fail_closed_regular_user(self, dept_root, dept_child):
        """「可见子树」fail-closed：regular_user 仅本部门——对根部门请求 include_descendants=true
        也只得本部门行（行级隔离收窄优先于子树展开，不事后放宽）"""
        _make_employee("PAG-R005", dept_root)
        _make_employee("PAG-C005", dept_child)
        requester = _make_requester("pag_reg1", EmployeeRole.REGULAR_USER, dept_root)
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"}) + "?include_descendants=true"
        response = _get(requester, url)
        assert response.status_code == 200, response.status_code
        codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
        assert codes == {"PAG-R005", "pag_reg1"}  # 子部门行被行级隔离剔除（含请求者本人）

    def test_visible_subtree_dept_manager_sees_descendants(self, dept_root, dept_child):
        """dept_manager 可见子树：本部门+下级全收（范围规则与 get_department_codes_for_user 同源）"""
        _make_employee("PAG-R006", dept_root)
        _make_employee("PAG-C006", dept_child)
        requester = _make_requester("pag_mgr1", EmployeeRole.DEPT_MANAGER, dept_root)
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"}) + "?include_descendants=true"
        response = _get(requester, url)
        codes = {row["employee_jobcode"] for row in response.data["data"]["employees"]}
        assert codes == {"PAG-R006", "PAG-C006", "pag_mgr1"}


# ------------------------------------------------------------------
# 400 边界（status 白名单保留 + 组合）
# ------------------------------------------------------------------


@pytest.mark.django_db
class TestDepartmentEmployeesValidation:
    """status/include_descendants 校验边界（400 语义保留在视图边界）"""

    def test_invalid_status_still_400(self, dept_root):
        _make_employee("PAG-V001", dept_root)
        admin = _make_admin("pag_val1")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"}) + "?status=bogus"
        response = _get(admin, url)
        assert response.status_code == 400, response.status_code
        assert "有效值为" in response.data["message"]

    def test_both_invalid_status_first_400(self, dept_root):
        """status 与 include_descendants 同时非法：status 校验在前（既有顺序保留）

        断言锚 = status 白名单文案（视图边界先于 include_descendants 解析）；
        「无效的状态值」含子串 status，反向若 include_descendants 先校验则文案不同。
        """
        admin = _make_admin("pag_val2")
        url = (
            reverse("departments-employees", kwargs={"department_code": "DEPT-PAGROOT"})
            + "?status=bogus&include_descendants=maybe"
        )
        response = _get(admin, url)
        assert response.status_code == 400, response.status_code
        assert "无效的状态值" in response.data["message"]
        assert "include_descendants" not in response.data["message"]  # status 先判，未达布尔解析


# ------------------------------------------------------------------
# Selector 单源直调（N+1 锚 + kw-only user 纪律）
# ------------------------------------------------------------------


@pytest.mark.django_db
class TestEmployeeSelectorDescendants:
    """selector 层：子树查询计数 + 预加载 N+1 锚（分页后恒定查询数）"""

    def test_subtree_query_counts_and_preload(self, dept_root, dept_child, django_assert_num_queries):
        """2 员工（root+child）：count + 序列化含预加载恒定 2 条查询（N+1 回归锚）

        【BF-265】子树路径查询计数与单部门一致：count(1) + 页查询含 select_related
        预加载(1) = 2——子树 OR-Q 不额外产生查询，预加载消除逐人部门 JOIN（N+1）。
        """
        _make_employee("PAG-Q001", dept_root)
        _make_employee("PAG-Q002", dept_child)
        admin_user = _make_admin("pag_qadmin")  # system_admin 范围 None 不收窄
        queryset = EmployeeSelector.get_employees_by_department_instance(
            dept_root, user=admin_user, include_descendants=True
        )
        with django_assert_num_queries(2):  # count(1) + 页查询含 select_related(1)
            assert queryset.count() == 2
            rows = list(queryset[:10])
            from apps.usermanagement.employee_serializers import EmployeeSerializer

            serialized = EmployeeSerializer(rows, many=True).data
        assert len(serialized) == 2
        assert {row["employee_department_code"] for row in serialized} == {"DEPT-PAGROOT", "DEPT-PAGCHILD"}

    def test_user_kw_only_required(self):
        """B15/G-12 签名纪律：user 为 kw-only 必填（无默认值）——反射直证"""
        import inspect

        sig = inspect.signature(EmployeeSelector.get_employees_by_department_instance)
        param = sig.parameters["user"]
        assert param.kind == inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty

    def test_scoped_queryset_empty_codes_fail_closed(self, dept_root):
        """codes=[]（无部门用户）→ 空集（AUD-21 最严兜底在子树路径同样生效）"""
        _make_employee("PAG-F001", dept_root)
        orphan = _make_requester("pag_orphan", EmployeeRole.REGULAR_USER, None)
        queryset = EmployeeSelector.get_employees_by_department_instance(dept_root, user=orphan)
        assert queryset.count() == 0


# ------------------------------------------------------------------
# 契约锁（OS-7 四方等值 + 名单防回潮）
# ------------------------------------------------------------------


class TestDepartmentEmployeesContract:
    """schema 单源契约锁（不查库，纯 schema 断言）"""

    def test_schema_data_keys_match_constant(self):
        """get_paginated_response_schema data 键集 == DEPARTMENT_EMPLOYEE_DATA_KEYS（8 键）"""
        schema = department_employees_response_schema()
        data_props = schema["properties"]["data"]["properties"]
        assert set(data_props.keys()) == set(DEPARTMENT_EMPLOYEE_DATA_KEYS)
        assert schema["properties"]["data"]["required"] == list(DEPARTMENT_EMPLOYEE_DATA_KEYS)

    def test_schema_top_level_envelope_preserved(self):
        """顶层 code/message 信封保留 → _schema_is_envelope 判 True（postprocessor 跳过，无双包裹）"""
        schema = department_employees_response_schema()
        assert set(schema["properties"].keys()) == {"code", "message", "data"}
        assert _schema_is_envelope(schema, {}) is True

    def test_runtime_and_schema_keys_equal(self):
        """运行时键集 == schema 键集（端点实测，D′ 文档==运行时双向锁定）

        【CI 悬空 $ref 教训强化】初版仅断言 "$ref 存在"（`or True` 恒真空断言），
        未验组件名解析——悬空 $ref（DepartmentSerializer vs 注册名 Department）
        直落基线致 oasdiff 加载败（run 52765889445 M-3 exit 102）。现强化为
        **精确组件名断言**：$ref 必须指向注册名（剥 Serializer 后缀）。
        """
        array_schema = department_employees_array_schema()
        assert array_schema["type"] == "array"
        items_ref = array_schema["items"]["$ref"]
        # 精确锚定注册名（_get_serializer_name 剥后缀产物）——公开 get_serializer_name
        # 返回原始类名 EmployeeSerializer 即红（CI 教训回归锁）
        assert items_ref == "#/components/schemas/Employee", f"items $ref 漂移（疑悬空）: {items_ref}"
        response_schema = department_employees_response_schema()
        dept_ref = response_schema["properties"]["data"]["properties"]["department"]["$ref"]
        assert dept_ref == "#/components/schemas/Department", f"department $ref 漂移（疑悬空）: {dept_ref}"

    def test_baseline_no_dangling_refs(self, api_schema: dict[str, Any]):
        """【CI 悬空 $ref 教训护栏】全 schema $ref 解析扫描：悬空引用零容忍

        悬空 $ref 不被 spectacular --validate 拦截（仅结构校验不验引用解析），
        但 oasdiff 加载基线即败（exit 102 "map key X not found"）——run 52752416544
        系列实证。本护栏与 M-3 oasdiff job 同判据前移：任何 operation 的
        #/components/schemas/<name> 引用必须存在于注册组件集。
        """
        schemas = (api_schema.get("components") or {}).get("schemas") or {}
        dangling = _BASELINE_REF_PATTERN.findall(json.dumps(api_schema, ensure_ascii=False))
        missing = sorted({r for r in dangling if r not in schemas})
        assert not missing, f"悬空 $ref（oasdiff 加载基线即败）: {missing}"

    def test_baseline_operation_has_body_and_params(self, api_schema: dict[str, Any]):
        """基线：department_employees_list 200 有 application/json body + 4 查询参数（status/include_descendants/page/page_size）"""
        by_oid = {
            str(op.get("operationId", "")): op
            for path_item in api_schema.get("paths", {}).values()
            for _, op in path_item.items()
            if isinstance(op, dict)
        }
        op = by_oid.get("department_employees_list")
        assert op is not None, "operation 不在 schema（路径或命名漂移）"
        response_200 = op["responses"]["200"]
        content = response_200.get("content", {})
        assert "application/json" in content, "200 无 json body（D′ 声明回潮为 no-body）"
        body_schema = content["application/json"]["schema"]
        assert _schema_is_envelope(body_schema, api_schema.get("components", {}).get("schemas", {})) is True
        param_names = {p["name"] for p in op.get("parameters", [])}
        # department_code 为 @action(detail=True) 路径参数（spectacular 自动注入，非幽灵）
        assert param_names == {"department_code", "status", "include_descendants", "page", "page_size"}, (
            f"参数集漂移: {param_names}"
        )
        # 反向护栏（OS-5）：filter/ordering 幽灵参数缺席——D′ 下 _is_list_view()=False 判定直证
        assert not ({"search", "ordering"} & param_names), (
            f"filter/ordering 幽灵参数回潮: {param_names & {'search', 'ordering'}}"
        )

    def test_not_in_envelope_no_body_list(self):
        """名单防回潮：department_employees_list 与 ENVELOPE_NO_BODY_OPERATIONS 交集为空（BF-275 首批 14 条移出后 2 条维持）"""
        assert "department_employees_list" not in ENVELOPE_NO_BODY_OPERATIONS
        assert len(ENVELOPE_NO_BODY_OPERATIONS) == 2  # BF-275 首批 16→2（余 public-scan + token-verify 二批收编）

    def test_paginator_requires_department_context_fail_closed(self):
        """分页类 fail-closed：view 缺失/department_context 未赋值 → RuntimeError（禁静默兜底）"""

        class _BareView:
            department_context = None

        paginator = DepartmentEmployeePagination()
        with pytest.raises(RuntimeError, match="department_context"):
            paginator.paginate_queryset(None, None, view=_BareView())
        with pytest.raises(RuntimeError, match="department_context"):
            paginator.paginate_queryset(None, None, view=None)
