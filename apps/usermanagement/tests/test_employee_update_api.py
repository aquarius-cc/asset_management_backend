"""[P3-14/BF-222] 员工 PUT/PATCH 下沉 Service 收口测试（CT-4 回归锚）。

范围（阶段 3 批次 1，定稿方案第 3 节）：
- S0 序列化器契约：EmployeeUpdateSerializer 可写字段恰为 7 个（与
  EMPLOYEE_UPDATE_ALLOWED_FIELDS 同源）；employee_department_code 的
  source 正确解析为 employee_department（DR-1 白名单对齐锚）
- S1 Service 层：改名+变更字段快照审计 / 空 PATCH 活跃员工无锁无审计 /
  空 PATCH 软删员工 400 / 不存在 400 EMPLOYEE_NOT_FOUND / 手机号重复 400
  +旧值未变+无审计 / 非白名单键忽略 / updated_at 刷新 / 软删部门守卫
  DEPARTMENT_NOT_FOUND / 守卫按字段条件调用
- S2 API 层：PATCH 改名 200 / PUT 受保护字段忽略 / 重复手机号 400 /
  普通用户 403（IsSystemAdmin 门禁不回归）

断言纪律：回滚断言用 refresh_from_db()/新查询（Django 实例 setattr 不受
DB 回滚影响，内存实例断言会假阴）。审计断言套 captureOnCommitCallbacks
（on_commit 延迟语义，先例 test_department_update_api.py:153）。
审计载荷为变更字段快照（employee_department 映射为 employee_department_code，
避免 JSONField 序列化模型实例失败），与部门/资产类型同口径。
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase as DjangoTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authusermanagement.models import AuthUser
from apps.usermanagement.constants import EMPLOYEE_UPDATE_ALLOWED_FIELDS
from apps.usermanagement.employee_serializers import EmployeeUpdateSerializer
from apps.usermanagement.models import Department, Employee, EmployeeRole, EmployeeStatus
from apps.usermanagement.services import EmployeeService
from apps.usermanagement.tests.factories import DepartmentFactory, EmployeeFactory
from core.exceptions import AppValidationError
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD


def _make_admin(db, username: str, phone: str) -> tuple[APIClient, AuthUser]:
    """role-based system_admin:(client, user) 元组（同 test_department_update_api 范式）。"""
    admin = AuthUser.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=phone)
    Employee.objects.create(
        employee_jobcode=username,
        employee_name="P314 管理员",
        employee_department=None,
        role=EmployeeRole.SYSTEM_ADMIN,
        employee_phone=phone,
    )
    client = APIClient()
    client.force_authenticate(user=admin)
    return client, admin


@pytest.fixture
def p314_admin(db):
    return _make_admin(db, "p314_admin", "13700003101")


@pytest.fixture
def p314_dept(db):
    """P3-14 测试部门: 活跃根部门（软删守卫用）。"""
    return DepartmentFactory(
        department_code="P314_ROOT",
        department_name="P314根部门",
        department_information="P314信息员",
        parent=None,
        level=0,
        path="/P314_ROOT",
    )


@pytest.fixture
def p314_emp(db, p314_dept):
    """P3-14 测试员工: 挂活跃部门、手机号唯一。"""
    return EmployeeFactory(
        employee_jobcode="P314_EMP",
        employee_name="P314员工",
        employee_department=p314_dept,
        employee_phone="13700003110",
    )


@pytest.fixture
def p314_other_emp(db, p314_dept):
    """占位员工: 手机号唯一（重复手机号冲突源）。"""
    return EmployeeFactory(
        employee_jobcode="P314_OTHER",
        employee_name="P314占位员工",
        employee_department=p314_dept,
        employee_phone="13700003111",
    )


def _update_url(employee_jobcode: str) -> str:
    return reverse("employees-detail", kwargs={"employee_jobcode": employee_jobcode})


# ==================== S0 序列化器契约 ====================


@pytest.mark.django_db
class TestUpdateSerializerContract:
    """S0: EmployeeUpdateSerializer 可写字段与 EMPLOYEE_UPDATE_ALLOWED_FIELDS 对齐。"""

    def test_writable_fields_match_allowed_fields(self, p314_emp):
        """可写字段恰为 7 个且与白名单常量同源（DR-1 单一实现锚）。"""
        serializer = EmployeeUpdateSerializer(instance=p314_emp)
        writable = {name for name, field in serializer.fields.items() if not field.read_only}
        # 白名单含 employee_department（模型字段名）；序列化器暴露 employee_department_code
        # （SlugRelatedField source=employee_department），两者语义等价、命名不同。
        assert writable == {
            "employee_name",
            "employee_status",
            "employee_department_code",
            "employee_phone",
            "employee_location",
            "employee_description",
            "sort_order",
        }
        assert sorted(EMPLOYEE_UPDATE_ALLOWED_FIELDS) == sorted(
            [
                "employee_name",
                "employee_status",
                "employee_department",
                "employee_phone",
                "employee_location",
                "employee_description",
                "sort_order",
            ]
        )

    def test_department_code_source_is_department_instance(self, p314_emp):
        """employee_department_code 的 source 解析为 employee_department（模型实例）。"""
        serializer = EmployeeUpdateSerializer(instance=p314_emp)
        field = serializer.fields["employee_department_code"]
        assert field.source == "employee_department"
        # 受保护字段不暴露为可写字段（Meta.fields 白名单外 → 序列化器无此字段）
        declared = set(serializer.fields)
        assert "role" not in declared
        assert "auth_user" not in declared
        assert "employee_jobcode" not in declared
        assert "recordcode" not in declared


# ==================== S1 Service 层 ====================


@pytest.mark.django_db
class TestUpdateEmployeeService:
    """S1: update_employee 白名单/早退/NOT_FOUND/守卫/手机号映射/快照审计。"""

    def test_rename_success_snapshot_and_no_service_audit(self, p314_emp):
        """改名成功 + 变更字段快照（before/after 仅含变更字段）；Service 层不写审计（审计在 View）。"""
        with patch("apps.usermanagement.employee_audit_adapter.EmployeeAuditAdapter.log_update") as mock_audit:
            result = EmployeeService.update_employee(
                "P314_EMP",
                {"employee_name": "P314新名称"},
            )
        assert result.employee.employee_name == "P314新名称"
        assert result.before_data == {"employee_name": "P314员工"}
        assert result.after_data == {"employee_name": "P314新名称"}
        fresh = Employee.objects.get(employee_jobcode="P314_EMP")
        assert fresh.employee_name == "P314新名称"
        # 【P3-14 拍板】审计仍在 View：Service 只返回快照，不触发 log_update
        mock_audit.assert_not_called()
        assert not AuditLog.objects.filter(app_label="employee", operation_type="update").exists()

    def test_department_change_maps_to_code_in_snapshot(self, p314_emp, p314_dept):
        """employee_department 变更 → 快照映射为 employee_department_code（避免模型实例入 JSON）。"""
        new_dept = DepartmentFactory(
            department_code="P314_NEW",
            department_name="P314新部门",
            department_information="P314新信息员",
            parent=None,
            level=0,
            path="/P314_NEW",
        )
        result = EmployeeService.update_employee(
            "P314_EMP",
            {"employee_department": new_dept},
        )
        assert result.before_data == {"employee_department": "P314_ROOT"}
        assert result.after_data == {"employee_department": "P314_NEW"}
        fresh = Employee.objects.get(employee_jobcode="P314_EMP")
        # FK to_field=recordcode：employee_department_id 存父部门 recordcode（非 department_code）
        assert fresh.employee_department_id == new_dept.recordcode

    def test_empty_patch_active_employee_no_lock_no_audit(self, p314_emp):
        """空 PATCH 活跃员工 → 无锁早退返回实例，不落审计。"""
        with patch(
            "apps.usermanagement.services.employee_service.EmployeeService._lock_employee_for_write"
        ) as mock_lock:
            result = EmployeeService.update_employee("P314_EMP", {})
        assert result.employee.employee_jobcode == "P314_EMP"
        assert result.before_data == {}
        assert result.after_data == {}
        mock_lock.assert_not_called()
        assert not AuditLog.objects.filter(app_label="employee", operation_type="update").exists()

    def test_empty_patch_soft_deleted_employee_400(self, p314_emp):
        """空 PATCH 软删员工 → 400 EMPLOYEE_NOT_FOUND（Selector 默认 manager 过滤软删）。"""
        Employee.objects.filter(employee_jobcode="P314_EMP").update(is_deleted=True)
        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.update_employee("P314_EMP", {})
        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert "不存在" in str(exc_info.value.detail)

    def test_nonexistent_employee_400(self):
        """不存在工号 → 400 EMPLOYEE_NOT_FOUND（锁路径同文案/错误码）。"""
        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.update_employee("P314_NO_SUCH", {"employee_name": "X"})
        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert "不存在" in str(exc_info.value.detail)

    def test_duplicate_phone_maps_400_and_rolls_back(self, p314_emp, p314_other_emp):
        """手机号重复 → DUPLICATE_EMPLOYEE_PHONE + 库中旧值未变 + 无 update 审计。"""
        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.update_employee(
                "P314_EMP",
                {"employee_phone": "13700003111"},  # 与 p314_other_emp 重号
            )
        assert exc_info.value.error_code == "DUPLICATE_EMPLOYEE_PHONE"
        # 回滚断言：新查询取库中值（内存实例可能被 setattr 污染，不可作断言基）
        fresh = Employee.objects.get(employee_jobcode="P314_EMP")
        assert fresh.employee_phone == "13700003110"
        assert not AuditLog.objects.filter(app_label="employee", operation_type="update").exists()

    def test_non_whitelist_keys_ignored(self, p314_emp):
        """Service 层二次防御：update_data 混入非白名单键（role/auth_user/employee_jobcode）→ 被交集丢弃。"""
        EmployeeService.update_employee(
            "P314_EMP",
            {"employee_name": "P314交集防御", "role": EmployeeRole.SYSTEM_ADMIN, "employee_jobcode": "HACKED"},
        )
        fresh = Employee.objects.get(employee_jobcode="P314_EMP")
        assert fresh.employee_name == "P314交集防御"
        assert fresh.role == EmployeeRole.REGULAR_USER
        assert fresh.employee_jobcode == "P314_EMP"

    def test_updated_at_refreshed(self, p314_emp):
        """updated_at 显式入 update_fields（auto_now 必须列入，否则不刷新）。"""
        past = timezone.now() - timedelta(days=1)
        Employee.objects.filter(employee_jobcode="P314_EMP").update(updated_at=past)
        EmployeeService.update_employee("P314_EMP", {"employee_name": "P314时间戳"})
        fresh = Employee.objects.get(employee_jobcode="P314_EMP")
        assert fresh.updated_at > past

    def test_soft_deleted_department_guard_400(self, p314_emp, p314_dept):
        """软删部门 → 400 DEPARTMENT_NOT_FOUND（BF-222 闭合锚：锁内守卫拦截先删后挂）。"""
        Department.objects.filter(department_code="P314_ROOT").update(is_deleted=True)
        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.update_employee("P314_EMP", {"employee_department": p314_dept})
        assert exc_info.value.error_code == "DEPARTMENT_NOT_FOUND"
        assert "不存在或已删除" in str(exc_info.value.detail)

    def test_department_guard_called_only_when_field_present(self, p314_emp):
        """有 employee_department 时守卫被调用；无该字段时不调用（条件守卫锚）。"""
        with patch("apps.usermanagement.services.employee_service._ensure_department_not_deleted") as mock_guard:
            EmployeeService.update_employee("P314_EMP", {"employee_name": "X"})
        mock_guard.assert_not_called()
        with patch("apps.usermanagement.services.employee_service._ensure_department_not_deleted") as mock_guard:
            EmployeeService.update_employee("P314_EMP", {"employee_department": p314_emp.employee_department})
        mock_guard.assert_called_once()


# ==================== S2 API 层 ====================


@pytest.mark.django_db
class TestUpdateEmployeeApi:
    """S2: PUT/PATCH 白名单收口的 API 契约。"""

    def test_api_patch_rename_success(self, p314_admin, p314_emp):
        """PATCH 仅传 employee_name → 200 + 改名生效 + 审计一条（View 路径，变更字段快照）。"""
        client, _admin = p314_admin
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.patch(
                _update_url("P314_EMP"),
                {"employee_name": "P314局部改名"},
                format="json",
            )
        assert resp.status_code == 200, resp.data
        assert Employee.objects.get(employee_jobcode="P314_EMP").employee_name == "P314局部改名"
        # 【P3-14 审计载荷直证】View 路径落库审计：before/after 仅含变更字段（非全量快照）
        log = (
            AuditLog.objects.filter(app_label="employee", operation_type="update", record_code="P314_EMP")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.before_data == {"employee_name": "P314员工"}
        assert log.after_data == {"employee_name": "P314局部改名"}

    def test_api_put_protected_fields_ignored(self, p314_admin, p314_emp):
        """PUT 携带 role/auth_user/employee_jobcode → 值不变（DRF 忽略只读字段双保险）。"""
        client, _admin = p314_admin
        original_role = p314_emp.role
        original_jobcode = p314_emp.employee_jobcode
        resp = client.put(
            _update_url("P314_EMP"),
            {
                "employee_name": "P314改名",
                "employee_status": EmployeeStatus.ACTIVE,
                "employee_phone": "13700003112",
                "employee_location": "P314位置",
                "employee_description": "",
                "sort_order": 0,
                # 以下受保护字段应被 DRF 忽略（read-only），不得改写
                "role": EmployeeRole.SYSTEM_ADMIN,
                "employee_jobcode": "P314_HACKED",
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        p314_emp.refresh_from_db()
        assert p314_emp.role == original_role
        assert p314_emp.employee_jobcode == original_jobcode
        assert p314_emp.employee_name == "P314改名"

    def test_api_put_duplicate_phone_400_error_code(self, p314_admin, p314_emp, p314_other_emp):
        """PUT 重复手机号 → 400 + data.error_code=DUPLICATE_EMPLOYEE_PHONE + 旧值未变。"""
        client, _admin = p314_admin
        resp = client.put(
            _update_url("P314_EMP"),
            {
                "employee_name": "P314重号",
                "employee_status": EmployeeStatus.ACTIVE,
                "employee_phone": "13700003111",  # 与 p314_other_emp 重号
                "employee_location": "P314位置",
                "employee_description": "",
                "sort_order": 0,
            },
            format="json",
        )
        assert resp.status_code == 400, resp.data
        body = resp.json()
        assert body["code"] == 400
        assert body["data"]["error_code"] == "DUPLICATE_EMPLOYEE_PHONE"
        assert Employee.objects.get(employee_jobcode="P314_EMP").employee_phone == "13700003110"

    def test_api_update_regular_user_403(self, db, p314_emp):
        """普通用户 PATCH → 403（IsSystemAdmin 门禁不回归）。"""
        regular = AuthUser.objects.create_user(
            auth_username="p314_reg", password=TEST_PASSWORD, auth_phone="13700003120"
        )
        Employee.objects.create(
            employee_jobcode="p314_reg",
            employee_name="P314普通用户",
            employee_department=None,
            role=EmployeeRole.REGULAR_USER,
            employee_phone="13700003121",
        )
        client = APIClient()
        client.force_authenticate(user=regular)
        resp = client.patch(
            _update_url("P314_EMP"),
            {"employee_name": "X"},
            format="json",
        )
        assert resp.status_code == 403
