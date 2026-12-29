"""
部门员工列表上限兜底回归（BF-260 6-7）+ 状态过滤下沉回归（BF-260 6-1）

【锁定的不变量】
- 6-7：部门员工数超过 MAX_DEPARTMENT_EMPLOYEES → 400 DEPARTMENT_EMPLOYEES_EXCEEDED
  （切断根部门聚合放大的无界查询 OOM 面）；未超限 → 200 且 employees_count 口径不变。
- 6-1：状态过滤下沉 EmployeeSelector.get_employees_by_department_instance(status=...)
  单源后，端点 ?status= 过滤语义与 400 白名单校验逐字不变（校验仍在视图边界）。
- 6-1 残余：get_employees_by_department_instance 预加载 employee_department——
  EmployeeSerializer 每行读部门三字段，缺预加载时逐人追加查询（N+1，上限 500 下
  最高 501 次）；补预加载后 count + 序列化恒定 2 条。

分页跨端改造（响应结构变更）另批登记 §1.3 待批残余——本文件仅锁定上限兜底与
过滤下沉的零行为变更面。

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
from apps.usermanagement.views.department_view import MAX_DEPARTMENT_EMPLOYEES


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
class TestDepartmentEmployeesLimit:
    """6-7 上限兜底：超限 400 / 未超限 200"""

    def test_exceeds_limit_returns_400(self, limit_dept):
        """员工数 > MAX_DEPARTMENT_EMPLOYEES → 400 DEPARTMENT_EMPLOYEES_EXCEEDED"""
        for index in range(MAX_DEPARTMENT_EMPLOYEES + 1):
            Employee.objects.create(
                employee_jobcode=f"LIM-{index:04d}",
                employee_name=f"员工{index}",
                employee_department=limit_dept,
                role=EmployeeRole.REGULAR_USER,
                employee_status=EmployeeStatus.ACTIVE,
                employee_phone=_phone(),
            )
        admin = _make_admin("lim_admin")
        url = reverse("departments-employees", kwargs={"department_code": "DEPT-LIMIT"})
        response = _get(admin, url)
        assert response.status_code == 400, response.status_code
        assert (
            response.data.get("error_code") == "DEPARTMENT_EMPLOYEES_EXCEEDED"
            or "超过上限" in str(response.data.get("message", ""))
            or "超过上限" in str(response.data)
        )

    def test_within_limit_returns_200_with_count(self, limit_dept):
        """未超限 → 200 且 employees_count 口径不变（零行为变更）"""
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
    department_name/level）；缺 select_related 时逐人追加查询（N+1，MAX_DEPARTMENT_
    EMPLOYEES=500 上限下最高 501 次）。补预加载后 count + 序列化恒定 2 条。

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
        queryset = EmployeeSelector.get_employees_by_department_instance(limit_dept)
        with django_assert_num_queries(2):
            assert queryset.count() == 2
            rows = EmployeeSerializer(queryset, many=True).data
        assert len(rows) == 2
        assert {row["employee_department_code"] for row in rows} == {"DEPT-LIMIT"}
