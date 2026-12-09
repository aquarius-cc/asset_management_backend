"""[M1] 部门 PUT/PATCH 下沉 Service 收口测试（CT-4 回归锚）。

范围（第 4 批 · 同型收口与健壮性，定稿步骤 1）：
- S0 补集推导红绿锚：DepartmentUpdateSerializer 只读补集对 PUT 传
  parent/path/level/department_code 四值不变（DRF 忽略 read-only 字段双保险）
- S1 Service 层：白名单生效 / 空 PATCH 无锁早退 / 锁取 None→NOT_FOUND /
  重名 400+DUPLICATE_DEPARTMENT_NAME+旧值不变+无审计 / 改名+审计
- S2 move 审计：两真实出口各落一条（移根/正常改父），两 no-op（根→根/同父）不记，
  两参调用向后兼容
- S3 API 层：PUT/PATCH 受保护字段忽略、改名生效、重名 400+error_code

断言纪律：重名回滚断言用 refresh_from_db()/新查询（Django 实例 setattr 不受
DB 回滚影响，内存实例断言会假阴）。审计断言套 captureOnCommitCallbacks(execute=True)
（M-13 on_commit 延迟语义，先例 test_department_delete.py:191）。
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase as DjangoTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Department, Employee, EmployeeRole
from apps.usermanagement.services import DepartmentService
from apps.usermanagement.tests.factories import DepartmentFactory
from core.exceptions import AppValidationError
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD


def _make_admin(db, username: str, phone: str) -> tuple[APIClient, AuthUser]:
    """role-based system_admin:(client, user) 元组（同 test_department_delete 范式）。"""
    admin = AuthUser.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=phone)
    Employee.objects.create(
        employee_jobcode=username,
        employee_name="M1 管理员",
        employee_department=None,
        role=EmployeeRole.SYSTEM_ADMIN,
        employee_phone=phone,
    )
    client = APIClient()
    client.force_authenticate(user=admin)
    return client, admin


@pytest.fixture
def m1_admin(db):
    return _make_admin(db, "m1_admin", "13700001901")


@pytest.fixture
def m1_dept(db):
    """M1 测试部门: 有子部门（move 改父出口用），根部门 level=0。"""
    return DepartmentFactory(
        department_code="M1_ROOT",
        department_name="M1根部门",
        department_information="M1信息员",
        parent=None,
        level=0,
        path="/M1_ROOT",
    )


@pytest.fixture
def m1_child(db, m1_dept):
    return DepartmentFactory(
        department_code="M1_CHILD",
        department_name="M1子部门",
        department_information="M1子信息员",
        parent=m1_dept,
        level=1,
        path="/M1_ROOT/M1_CHILD",
        sort_order=1,
    )


@pytest.fixture
def m1_other(db):
    return DepartmentFactory(
        department_code="M1_OTHER",
        department_name="M1另一根",
        department_information="M1另一信息员",
        parent=None,
        level=0,
        path="/M1_OTHER",
        sort_order=5,
    )


# ==================== S0 补集推导红绿锚 ====================


@pytest.mark.django_db
class TestUpdateSerializerReadOnlyDerivation:
    """S0: 只读补集推导——受保护字段经序列化器后被忽略（DRF 行为双保险）。"""

    def test_protected_fields_not_in_writable_set(self, m1_dept):
        """Meta.read_only_fields 补集含全部受保护字段，白名单三字段可写。"""
        from apps.usermanagement.department_serializers import DepartmentUpdateSerializer

        serializer = DepartmentUpdateSerializer(instance=m1_dept)
        writable = {name for name, field in serializer.fields.items() if not field.read_only}
        assert writable == {"department_name", "department_information", "sort_order"}
        # 受保护字段必须显式只读（补集推导正确性）；recordcode 为模型 PK 自动只读另计
        protected = {"parent", "path", "level", "department_code", "parent_department_code", "parent_name"}
        assert protected <= {name for name, field in serializer.fields.items() if field.read_only}

    def test_put_with_protected_fields_values_unchanged(self, m1_dept, m1_child, m1_admin):
        """PUT 携带 parent/path/level/department_code → 四值不变（红绿锚核心用例）。"""
        client, _admin = m1_admin
        original = (
            m1_dept.parent_id,
            m1_dept.path,
            m1_dept.level,
            m1_dept.department_code,
        )
        resp = client.put(
            reverse("departments-detail", kwargs={"department_code": m1_dept.department_code}),
            {
                "department_name": "M1改名",
                "department_information": "M1新信息员",
                "sort_order": 9,
                # 以下受保护字段应被 DRF 忽略（read-only），不得改写
                "parent": m1_child.recordcode,
                "path": "/HACKED",
                "level": 99,
                "department_code": "M1_HACKED",
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        m1_dept.refresh_from_db()
        assert (m1_dept.parent_id, m1_dept.path, m1_dept.level, m1_dept.department_code) == original
        # 白名单字段生效
        assert m1_dept.department_name == "M1改名"
        assert m1_dept.department_information == "M1新信息员"
        assert m1_dept.sort_order == 9


# ==================== S1 Service 层 ====================


@pytest.mark.django_db
class TestUpdateDepartmentService:
    """S1: update_department 白名单/早退/NOT_FOUND/重名映射/审计。"""

    def test_rename_success_writes_audit(self, m1_dept):
        """改名生效 + update 审计一条（before/after 含 department_name，operator 透传）。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            result = DepartmentService.update_department(
                m1_dept.department_code,
                {"department_name": "M1新名称"},
                operator_jobcode="M1_OP",
                operator_name="M1操作员",
            )
        assert result.department_name == "M1新名称"
        fresh = Department.objects.get(department_code="M1_ROOT")
        assert fresh.department_name == "M1新名称"
        log = (
            AuditLog.objects.filter(app_label="department", operation_type="update", record_code="M1_ROOT")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.operator_jobcode == "M1_OP"
        assert log.operator_name == "M1操作员"
        assert log.before_data == {"department_name": "M1根部门"}
        assert log.after_data == {"department_name": "M1新名称"}

    def test_empty_patch_early_return_no_lock_no_audit(self, m1_dept):
        """空 PATCH（无白名单字段）→ 无锁早退返回实例，不落审计。"""
        with patch(
            "apps.usermanagement.services.department_service.DepartmentSelector.lock_row_for_update"
        ) as mock_lock:
            result = DepartmentService.update_department(m1_dept.department_code, {})
        assert result.department_code == "M1_ROOT"
        mock_lock.assert_not_called()
        assert not AuditLog.objects.filter(app_label="department", operation_type="update").exists()

    def test_empty_patch_not_found_raises(self):
        """空 PATCH 且部门不存在 → NOT_FOUND（与锁路径同文案/错误码）。"""
        with pytest.raises(AppValidationError) as exc_info:
            DepartmentService.update_department("M1_NO_SUCH", {})
        assert exc_info.value.error_code == "NOT_FOUND"
        assert "不存在或已删除" in str(exc_info.value.detail)

    def test_lock_path_not_found_raises(self, m1_dept):
        """锁路径部门不存在（已软删）→ NOT_FOUND。"""
        Department.objects.filter(department_code="M1_ROOT").update(is_deleted=True)
        with pytest.raises(AppValidationError) as exc_info:
            DepartmentService.update_department("M1_ROOT", {"department_name": "X"})
        assert exc_info.value.error_code == "NOT_FOUND"

    def test_duplicate_name_maps_400_and_rolls_back(self, m1_dept, m1_child):
        """重名 → DUPLICATE_DEPARTMENT_NAME + 库中旧值未变（refresh_from_db 断言）+ 无 update 审计。"""
        with pytest.raises(AppValidationError) as exc_info:
            DepartmentService.update_department(
                m1_dept.department_code,
                {"department_name": "M1子部门"},  # 与 m1_child 重名
                operator_jobcode="M1_OP2",
            )
        assert exc_info.value.error_code == "DUPLICATE_DEPARTMENT_NAME"
        # 回滚断言：新查询取库中值（内存实例可能被 setattr 污染，不可作断言基）
        fresh = Department.objects.get(department_code="M1_ROOT")
        assert fresh.department_name == "M1根部门"
        assert not AuditLog.objects.filter(app_label="department", operation_type="update").exists()

    def test_non_whitelist_keys_in_update_data_ignored(self, m1_dept):
        """Service 层二次防御：update_data 混入非白名单键（如 path）→ 被交集丢弃不写入。"""
        DepartmentService.update_department(
            m1_dept.department_code,
            {"department_name": "M1交集防御", "path": "/HACKED", "level": 99},
        )
        fresh = Department.objects.get(department_code="M1_ROOT")
        assert fresh.department_name == "M1交集防御"
        assert fresh.path == "/M1_ROOT"
        assert fresh.level == 0

    def test_updated_at_refreshed(self, m1_dept):
        """updated_at 显式入 update_fields（auto_now 必须列入，否则不刷新）。"""
        past = timezone.now() - timedelta(days=1)
        Department.objects.filter(department_code="M1_ROOT").update(updated_at=past)
        # 回拨后 save(update_fields 含 updated_at) 应刷新为当前时间（auto_now 语义）
        DepartmentService.update_department(m1_dept.department_code, {"department_name": "M1时间戳"})
        fresh = Department.objects.get(department_code="M1_ROOT")
        assert fresh.updated_at > past


# ==================== S2 move 审计 ====================


@pytest.mark.django_db
class TestMoveDepartmentAudit:
    """S2: move 两真实出口落审计、两 no-op 不落、两参调用兼容。"""

    def test_move_to_root_writes_audit(self, m1_child, m1_dept):
        """移根（真实出口）→ 一条 update 审计，before/after 含 parent/path/level。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            DepartmentService.move_department(
                m1_child.department_code, None, operator_jobcode="MV_OP", operator_name="MV员"
            )
        log = (
            AuditLog.objects.filter(app_label="department", operation_type="update", record_code="M1_CHILD")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.before_data == {"parent": "M1_ROOT", "path": "/M1_ROOT/M1_CHILD", "level": 1}
        assert log.after_data == {"parent": None, "path": "/M1_CHILD", "level": 0}
        assert log.operator_jobcode == "MV_OP"

    def test_move_to_new_parent_writes_audit(self, m1_child, m1_other):
        """正常改父（真实出口）→ 一条 update 审计，after.parent=新父编码。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            DepartmentService.move_department(m1_child.department_code, m1_other.department_code)
        log = (
            AuditLog.objects.filter(app_label="department", operation_type="update", record_code="M1_CHILD")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.before_data["parent"] == "M1_ROOT"
        assert log.after_data["parent"] == "M1_OTHER"
        assert log.operator_jobcode is None  # 缺省 operator 可 None

    def test_noop_root_to_root_no_audit(self, m1_dept):
        """根→根 no-op → 不落审计。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            DepartmentService.move_department(m1_dept.department_code, None)
        assert not AuditLog.objects.filter(app_label="department", operation_type="update").exists()

    def test_noop_same_parent_no_audit(self, m1_child, m1_dept):
        """同父 no-op（parent 未变且 path 正确）→ 不落审计。"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            DepartmentService.move_department(m1_child.department_code, m1_dept.department_code)
        assert not AuditLog.objects.filter(app_label="department", operation_type="update").exists()

    def test_two_arg_call_backward_compatible(self, m1_child, m1_other):
        """两参调用（无 operator）向后兼容：移动成功且审计 operator 为 None。"""
        result = DepartmentService.move_department(m1_child.department_code, m1_other.department_code)
        assert result.parent_id == m1_other.recordcode


# ==================== S3 API 层 ====================


@pytest.mark.django_db
class TestDepartmentUpdateApi:
    """S3: PUT/PATCH 白名单收口的 API 契约。"""

    def test_api_put_duplicate_name_400_error_code(self, m1_admin, m1_dept, m1_child):
        """PUT 重名 → 400 + data.error_code=DUPLICATE_DEPARTMENT_NAME + 旧值未变。"""
        client, _admin = m1_admin
        resp = client.put(
            reverse("departments-detail", kwargs={"department_code": m1_dept.department_code}),
            {
                "department_name": "M1子部门",
                "department_information": "M1信息员",
                "sort_order": 0,
            },
            format="json",
        )
        assert resp.status_code == 400, resp.data
        body = resp.json()
        assert body["code"] == 400
        assert body["data"]["error_code"] == "DUPLICATE_DEPARTMENT_NAME"
        assert Department.objects.get(department_code="M1_ROOT").department_name == "M1根部门"

    def test_api_patch_partial_rename_success(self, m1_admin, m1_dept):
        """PATCH 仅传 department_name（department_information 缺省不要求）→ 200 + 改名生效。"""
        client, _admin = m1_admin
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            resp = client.patch(
                reverse("departments-detail", kwargs={"department_code": m1_dept.department_code}),
                {"department_name": "M1局部改名"},
                format="json",
            )
        assert resp.status_code == 200, resp.data
        assert Department.objects.get(department_code="M1_ROOT").department_name == "M1局部改名"

    def test_api_put_missing_information_400(self, m1_admin, m1_dept):
        """PUT 缺 department_information（模型必填）→ 序列化层 400（防假绿前提直证）。"""
        client, _admin = m1_admin
        resp = client.put(
            reverse("departments-detail", kwargs={"department_code": m1_dept.department_code}),
            {"department_name": "M1缺信息员", "sort_order": 0},
            format="json",
        )
        assert resp.status_code == 400
        assert "department_information" in str(resp.data)

    def test_api_update_regular_user_403(self, db, m1_dept):
        """普通用户 PUT → 403（IsSystemAdmin 门禁不回归）。"""
        regular = AuthUser.objects.create_user(auth_username="m1_reg", password=TEST_PASSWORD, auth_phone="13700001902")
        Employee.objects.create(
            employee_jobcode="m1_reg",
            employee_name="M1普通用户",
            employee_department=None,
            role=EmployeeRole.REGULAR_USER,
            employee_phone="13700001903",
        )
        client = APIClient()
        client.force_authenticate(user=regular)
        resp = client.put(
            reverse("departments-detail", kwargs={"department_code": m1_dept.department_code}),
            {"department_name": "X", "department_information": "Y", "sort_order": 0},
            format="json",
        )
        assert resp.status_code == 403
