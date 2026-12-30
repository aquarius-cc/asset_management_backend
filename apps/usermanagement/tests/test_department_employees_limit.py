"""
部门员工列表状态过滤下沉回归（BF-260 6-1）+ N+1 预加载锚

【BF-265 范围订正】6-7 上限兜底（MAX_DEPARTMENT_EMPLOYEES / DEPARTMENT_EMPLOYEES_EXCEEDED
400）已随真分页退役——501 员工正常返回第 1 页的锚移至
test_department_employees_pagination.py::TestDepartmentEmployeesEnvelope。
本文件保留 6-1 状态过滤下沉与 N+1 预加载两个零行为变更面（签名随 BF-265
扩展 kw-only user，直调点同步补传）。

【锁定的不变量】
- 6-1：状态过滤下沉 EmployeeSelector.get_employees_by_department_instance(status=...)
  单源后，端点 ?status= 过滤语义与 400 白名单校验逐字不变（校验仍在视图边界）。
- 6-1 残余：get_employees_by_department_instance 预加载 employee_department——
  EmployeeSerializer 每行读部门三字段，缺预加载时逐人追加查询（N+1）；
  补预加载后 count + 序列化恒定 2 条。

夹具纪律：沿用 test_employee_rbac_scope.py 范式（_make_requester/_get/Department
直建），sys_admin（is_staff）免部门范围判定。
"""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from apps.usermanagement.employee_serializers import EmployeeSerializer
from apps.usermanagement.models import Department, Employee, EmployeeRole, EmployeeStatus
from apps.usermanagement.selectors import EmployeeSelector


User = get_user_model()

TEST_PASSWORD = "Test@12345"

_phone_seq = iter(range(50_000, 60_000))


def _phone() -> str:
    return f"139{next(_phone_seq):08d}"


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


def _get(user: User, url: str):
    client = APIClient()
    client.force_authenticate(user=user)
    return client.get(url)


@pytest.fixture
def limit_dept():
    return Department.objects.create(department_code="DEPT-LIMIT", department_name="上限测试部门", path="/DEPT-LIMIT")


@pytest.mark.django_db
class TestDepartmentEmployeesCountBaseline:
    """employees_count 基线口径（BF-265 后仍为筛选后总数，①A 语义不变）

    【BF-265 订正】原 6-7 上限用例（test_exceeds_limit_returns_400）随
    MAX_DEPARTMENT_EMPLOYEES 退役删除——501 员工正常返回第 1 页的锚见
    test_department_employees_pagination.py::test_exceeded_400_code_retired。
    本类保留 employees_count 单部门计数基线（分页信封下口径不变）。
    """

    def test_within_count_returns_200_with_count(self, limit_dept):
        """单员工 → 200 且 employees_count == 1（①A 分页信封下口径不变）"""
        Employee.objects.create(
            employee_jobcode="LIM-OK1",
            employee_name="员工甲",
            employee_department=limit_dept,
            role=EmployeeRole.REGULAR_USER,
            employee_status=EmployeeStatus.ACTIVE,
            employee_phone=_phone(),
        )
        admin = _make_admin("lim_admin2")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-LIMIT"})
        response = _get(admin, url)
        assert response.status_code == 200, response.status_code
        assert response.data["data"]["employees_count"] == 1


@pytest.mark.django_db
class TestDepartmentEmployeesStatusFilter:
    """6-1 状态过滤下沉：?status= 语义与 400 白名单校验逐字不变"""

    def test_status_filter_applies(self, limit_dept):
        """?status=active 仅返回在职员工（下沉后语义不变）"""
        Employee.objects.create(
            employee_jobcode="LIM-ACT",
            employee_name="在职员工",
            employee_department=limit_dept,
            role=EmployeeRole.REGULAR_USER,
            employee_status=EmployeeStatus.ACTIVE,
            employee_phone=_phone(),
        )
        Employee.objects.create(
            employee_jobcode="LIM-LEF",
            employee_name="离职员工",
            employee_department=limit_dept,
            role=EmployeeRole.REGULAR_USER,
            employee_status=EmployeeStatus.LEFT,
            employee_phone=_phone(),
        )
        admin = _make_admin("lim_admin3")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-LIMIT"}) + "?status=active"
        response = _get(admin, url)
        assert response.status_code == 200, response.status_code
        rows = response.data["data"]["employees"]
        assert {row["employee_jobcode"] for row in rows} == {"LIM-ACT"}
        assert response.data["data"]["employees_count"] == 1

    def test_invalid_status_still_400(self, limit_dept):
        """?status=bogus → 400 且文案含完整白名单（校验仍在视图边界，下沉不弱化）"""
        admin = _make_admin("lim_admin4")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-LIMIT"})
        response = _get(admin, url + "?status=bogus")
        assert response.status_code == 400, response.status_code
        assert "有效值为" in response.data["message"]


@pytest.mark.django_db
class TestDepartmentEmployeesNoNPlusOne:
    """6-1 残余：get_employees_by_department_instance 预加载 employee_department（N+1 回归锚）

    EmployeeSerializer:25-31 每行读 employee_department 三字段（department_code/
    department_name/level）；缺 select_related 时逐人追加查询（N+1）。补预加载后
    count + 序列化恒定 2 条。【BF-265】selector 签名扩展 kw-only user（B15/G-12），
    直调点补传 system_admin（范围 None 不收窄，查询计数锚不受行级过滤干扰）。

    范式出处（仓内 django_assert_num_queries 四先例）：test_asset_grouped_view.py:258、
    test_check_data_consistency.py:46、test_perf_select_related.py:50、
    test_department_tree_perf.py:38-68。selector 级断言避开端点 auth/session 噪声。
    """

    def test_count_plus_serialize_constant_two_queries(self, limit_dept, django_assert_num_queries):
        """2 员工：qs.count() + EmployeeSerializer(many=True).data 恒 2 条查询（补预加载前 2+N 红）"""
        for index in range(2):
            Employee.objects.create(
                employee_jobcode=f"NPO-{index:04d}",
                employee_name=f"员工{index}",
                employee_department=limit_dept,
                role=EmployeeRole.REGULAR_USER,
                employee_status=EmployeeStatus.ACTIVE,
                employee_phone=_phone(),
            )
        admin_user = _make_admin("npo_admin")  # 【BF-265】kw-only user 必填（system_admin 不收窄）
        queryset = EmployeeSelector.get_employees_by_department_instance(limit_dept, user=admin_user)
        with django_assert_num_queries(2):
            assert queryset.count() == 2
            rows = EmployeeSerializer(queryset, many=True).data
        assert len(rows) == 2
        assert {row["employee_department_code"] for row in rows} == {"DEPT-LIMIT"}
