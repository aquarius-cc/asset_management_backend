"""
员工查询端点 API 测试

【P1-6 回归屏障】覆盖依赖 EmployeeSelector.get_employee_by_jobcode 的两个端点:
- get_department_by_jobcode: 前置修复(soft-delete 重复不再 500)的回归锚点
- get_employee_permissions: 同上,含权限检查分支

【补漏批2/G3】DELETE 端点 view→Service 接线 + 审计 operator 回归锚(见 TestEmployeeDeleteApi)。
"""

import pytest
from django.test import TestCase as DjangoTestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Department, Employee, EmployeeRole, Permission
from apps.usermanagement.services import EmployeeService
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD
from utils.user_utils import resolve_operator


@pytest.fixture
def department(db):
    return Department.objects.create(
        department_code="DTEST",
        department_name="测试部门",
        department_information="测试信息员",
        parent=None,
        level=0,
        path="/DTEST",
    )


@pytest.fixture
def auth_user(db):
    return AuthUser.objects.create_user(auth_username="EMP001", password=TEST_PASSWORD)


@pytest.fixture
def api_client():
    return APIClient()


@pytest.mark.django_db
class TestGetDepartmentByJobcode:
    def test_success(self, api_client, auth_user, department):
        Employee.objects.create(employee_jobcode="EMP001", employee_name="员工", employee_department=department)
        api_client.force_authenticate(user=auth_user)

        url = reverse("employees-get-department-by-jobcode", kwargs={"employee_jobcode": "EMP001"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert response.data["data"]["department_code"] == "DTEST"

    def test_nonexistent_employee_returns_404(self, api_client, auth_user):
        api_client.force_authenticate(user=auth_user)

        url = reverse("employees-get-department-by-jobcode", kwargs={"employee_jobcode": "NO_SUCH"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_employee_without_department_returns_404(self, api_client, auth_user):
        Employee.objects.create(employee_jobcode="EMP001", employee_name="员工", employee_department=None)
        api_client.force_authenticate(user=auth_user)

        url = reverse("employees-get-department-by-jobcode", kwargs={"employee_jobcode": "EMP001"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_same_department_other_employee_returns_200(self, api_client, auth_user, department):
        """[P3-8] 行级范围内(本部门)员工可见: 200"""
        Employee.objects.create(
            employee_jobcode="EMP001",
            employee_name="本人",
            employee_department=department,
            role=EmployeeRole.REGULAR_USER,
            employee_phone="13800001001",
        )
        Employee.objects.create(
            employee_jobcode="EMP002",
            employee_name="同部门同事",
            employee_department=department,
            role=EmployeeRole.REGULAR_USER,
            employee_phone="13800001002",
        )
        api_client.force_authenticate(user=auth_user)

        url = reverse("employees-get-department-by-jobcode", kwargs={"employee_jobcode": "EMP002"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["data"]["department_code"] == "DTEST"

    def test_cross_department_employee_returns_404(self, api_client, auth_user, department):
        """[P3-8] 跨部门工号 404 锁定(改走 get_queryset 行级口径, 替代全局查询)"""
        other_department = Department.objects.create(
            department_code="DOTHER",
            department_name="他部门",
            department_information="他部门信息",
            parent=None,
            level=0,
            path="/DOTHER",
        )
        Employee.objects.create(
            employee_jobcode="EMP001",
            employee_name="本人",
            employee_department=department,
            role=EmployeeRole.REGULAR_USER,
            employee_phone="13800002001",
        )
        Employee.objects.create(
            employee_jobcode="EMP002",
            employee_name="跨部门同事",
            employee_department=other_department,
            role=EmployeeRole.REGULAR_USER,
            employee_phone="13800002002",
        )
        api_client.force_authenticate(user=auth_user)

        url = reverse("employees-get-department-by-jobcode", kwargs={"employee_jobcode": "EMP002"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
class TestGetEmployeePermissions:
    def test_self_returns_view_only_permissions(self, api_client, auth_user):
        """无部门员工:最严兜底,仅返回查看(read)权限(新裁决 2026-08-14)"""
        Employee.objects.create(employee_jobcode="EMP001", employee_name="员工")
        api_client.force_authenticate(user=auth_user)

        url = reverse("employees-get-employee-permissions", kwargs={"employee_jobcode": "EMP001"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        read_codes = set(
            Permission.objects.filter(action="read", is_deleted=False).values_list("permission_code", flat=True)
        )
        assert read_codes
        assert set(response.data["data"]["permissions"]) == read_codes

    def test_other_employee_forbidden_for_normal_user(self, api_client, auth_user):
        api_client.force_authenticate(user=auth_user)

        url = reverse("employees-get-employee-permissions", kwargs={"employee_jobcode": "OTHER"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_superuser_other_returns_200(self, api_client, db):
        superuser = AuthUser.objects.create_superuser(
            auth_username="ADMIN001", password=TEST_PASSWORD, auth_phone="13800138001"
        )
        Employee.objects.create(employee_jobcode="OTHER", employee_name="他人")
        api_client.force_authenticate(user=superuser)

        url = reverse("employees-get-employee-permissions", kwargs={"employee_jobcode": "OTHER"})
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0


# ==================== [补漏批2/G3+G4] DELETE 端点回归锚 ====================

_phone_seq = 0


def _next_phone() -> str:
    """手机号序列(规避 employee_phone/auth_phone 唯一约束冲突,同 test_department_delete 先例)。"""
    global _phone_seq
    _phone_seq += 1
    return f"137{_phone_seq:08d}"


def _make_sys_admin_client():
    """system_admin:(client, user) 元组。

    AuthUser.auth_username == Employee.employee_jobcode 且无 auth_user FK 绑定 →
    resolve_operator 命中第二级命名约定(与 test_department_delete._make_user_client 同构)。
    """
    username = "ADMIN001"
    user = AuthUser.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=_next_phone())
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}员工",
        employee_department=None,
        role=EmployeeRole.SYSTEM_ADMIN,
        employee_phone=_next_phone(),
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.fixture
def sys_admin_client(db):
    """[补漏批2/G3/G4] system_admin 客户端(user 供 operator 动态断言)。"""
    return _make_sys_admin_client()


@pytest.fixture
def deletable_employee(db, department):
    """[补漏批2/G3/G4] 可删除员工(无关联资产)。"""
    return Employee.objects.create(
        employee_jobcode="DEL001",
        employee_name="待删除员工",
        employee_department=department,
        employee_phone=_next_phone(),
    )


@pytest.mark.django_db
class TestEmployeeDeleteApi:
    """[补漏批2/G3+G4] DELETE 端点 view→Service 接线 + 审计 operator 透传回归锚。

    G3(单删):destroy 的 operator 取法 = (request.user.auth_username, str(request.user)
    (employee_view.py:270-271,不走 resolve_operator)——断言直接对齐该口径,避免
    「靠 resolve_operator 兜底巧合绿」。
    G4(批删):经 BatchDeleteViewMixin 透传 resolve_operator(request.user)——断言用
    resolve_operator(user);与单删口径的差异正是 G4 要暴露的不对称。
    """

    def test_delete_wired_to_service_with_operator(self, sys_admin_client, deletable_employee, monkeypatch):
        """[G3] DELETE 恰调用一次 EmployeeService.delete_employee,且携带 operator(对齐 destroy 口径)。"""
        client, user = sys_admin_client
        calls = []
        original = EmployeeService.delete_employee

        def spy(jobcode, **kwargs):
            calls.append((jobcode, kwargs))
            return original(jobcode, **kwargs)

        monkeypatch.setattr(EmployeeService, "delete_employee", spy)
        url = reverse("employees-detail", kwargs={"employee_jobcode": "DEL001"})
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.delete(url)

        assert resp.status_code == status.HTTP_200_OK
        assert len(calls) == 1
        assert calls[0][0] == "DEL001"
        # destroy 实际取法(employee_view.py:270-271),非 resolve_operator
        assert calls[0][1]["operator_jobcode"] == user.auth_username
        assert calls[0][1]["operator_name"] == str(user)

    def test_delete_success_200_envelope_soft_delete_and_audit(self, sys_admin_client, deletable_employee):
        """[G3] 成功 → 200 信封 + 软删 + AuditLog operator(对齐 destroy 口径)。"""
        client, user = sys_admin_client
        url = reverse("employees-detail", kwargs={"employee_jobcode": "DEL001"})
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.delete(url)

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["code"] == 0
        assert resp.data["message"] == "删除成功"
        assert Employee.objects.filter(employee_jobcode="DEL001").count() == 0
        assert Employee.all_objects.get(employee_jobcode="DEL001").is_deleted is True
        log = (
            AuditLog.objects.filter(app_label="employee", operation_type="delete", record_code="DEL001")
            .order_by("-id")
            .first()
        )
        assert log is not None
        # destroy 实际取法(employee_view.py:270-271),非 resolve_operator
        assert log.operator_jobcode == user.auth_username
        assert log.operator_name == str(user)

    def test_delete_regular_user_403(self, api_client, department):
        """[G3] 非系统管理员 → 403(IsSystemAdmin 门禁,employee_view.py:117-127)。"""
        user = AuthUser.objects.create_user(auth_username="EMP001", password=TEST_PASSWORD)
        api_client.force_authenticate(user=user)
        Employee.objects.create(
            employee_jobcode="EMP001",
            employee_name="员工",
            employee_department=department,
            employee_phone=_next_phone(),
        )
        url = reverse("employees-detail", kwargs={"employee_jobcode": "EMP001"})
        resp = api_client.delete(url)
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_delete_nonexistent_404(self, sys_admin_client):
        """[G3] 不存在工号 → 404。"""
        client, _user = sys_admin_client
        url = reverse("employees-detail", kwargs={"employee_jobcode": "NO_SUCH"})
        assert client.delete(url).status_code == status.HTTP_404_NOT_FOUND

    def test_batch_delete_writes_operator_to_audit(self, sys_admin_client, deletable_employee):
        """[G4] 批删经 Mixin 透传 operator,审计口径对齐单删(防 passes_operator 回潮)。"""
        client, user = sys_admin_client
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.post(reverse("employees-batch-delete"), {"ids": ["DEL001"]}, format="json")

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["code"] == 0
        assert resp.data["data"]["success_count"] == 1
        assert resp.data["data"]["fail_count"] == 0
        assert resp.data["data"]["success_ids"] == ["DEL001"]
        # 批删经 BatchDeleteViewMixin 透传 resolve_operator(request.user)(batch_mixins.py:414-415)
        expected = resolve_operator(user)
        log = (
            AuditLog.objects.filter(app_label="employee", operation_type="delete", record_code="DEL001")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.operator_jobcode == expected[0]
        assert log.operator_name == expected[1]
