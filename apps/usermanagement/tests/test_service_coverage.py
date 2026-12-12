"""
员工/部门服务覆盖率补充测试

覆盖 EmployeeService 的 auth 账号绑定/解绑/替换、状态变更、批量创建/删除,
以及 DepartmentService 的边界与批量路径。
"""

from datetime import date

import pytest
from django.test import TestCase as DjangoTestCase

from apps.assetmanagement.models import Asset, AssetType, Storage
from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Employee
from apps.usermanagement.services import EmployeeService
from core.exceptions import AppValidationError, BusinessLogicError
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD


ValidationError = AppValidationError


@pytest.mark.django_db
class TestEmployeeAuthBinding:
    """员工认证账号绑定/解绑/替换"""

    @pytest.fixture
    def bind_employee(self, department):
        return Employee.objects.create(
            employee_jobcode="BIND001",
            employee_name="绑定员工",
            employee_department=department,
            employee_phone="13710000101",
        )

    @pytest.fixture
    def auth_user_a(self, db):
        return AuthUser.objects.create_user(auth_username="auth_a", password=TEST_PASSWORD, auth_phone="13710000201")

    @pytest.fixture
    def auth_user_b(self, db):
        return AuthUser.objects.create_user(auth_username="auth_b", password=TEST_PASSWORD, auth_phone="13710000202")

    def test_bind_auth_user_success(self, bind_employee, auth_user_a):
        employee = EmployeeService.bind_auth_user("BIND001", "auth_a")

        employee.refresh_from_db()
        assert employee.auth_user == auth_user_a

    def test_bind_auth_user_already_bound(self, bind_employee, auth_user_a):
        EmployeeService.bind_auth_user("BIND001", "auth_a")

        with pytest.raises(BusinessLogicError):
            EmployeeService.bind_auth_user("BIND001", "auth_a")

    def test_bind_auth_user_not_found(self, bind_employee):
        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.bind_auth_user("BIND001", "no_such_user")
        assert exc_info.value.error_code == "AUTH_USER_NOT_FOUND"

    # 【第4批·步骤5/M9 回归锚】员工不存在由裸 DoesNotExist(全局处理器未映射→500)
    # 收敛为 400+EMPLOYEE_NOT_FOUND(与 AUTH_USER_NOT_FOUND 先例同构)
    def test_bind_employee_not_found_maps_400(self):
        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.bind_auth_user("NO_SUCH_EMP_M9", "auth_a")
        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert "不存在" in str(exc_info.value.detail)

    def test_unbind_employee_not_found_maps_400(self):
        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.unbind_auth_user("NO_SUCH_EMP_M9")
        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"

    def test_replace_employee_not_found_maps_400(self):
        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.replace_auth_user("NO_SUCH_EMP_M9", "auth_a")
        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"

    def test_bind_auth_user_already_bound_elsewhere(self, department, bind_employee, auth_user_a):
        other = Employee.objects.create(
            employee_jobcode="BIND002",
            employee_name="另一员工",
            employee_department=department,
            employee_phone="13710000301",
            auth_user=auth_user_a,
        )

        with pytest.raises(BusinessLogicError) as exc_info:
            EmployeeService.bind_auth_user("BIND001", "auth_a")
        assert exc_info.value.error_code == "AUTH_USER_ALREADY_BOUND"
        assert other.auth_user == auth_user_a

    def test_unbind_auth_user_success(self, bind_employee, auth_user_a):
        EmployeeService.bind_auth_user("BIND001", "auth_a")

        employee = EmployeeService.unbind_auth_user("BIND001")

        employee.refresh_from_db()
        assert employee.auth_user is None

    def test_unbind_auth_user_not_bound(self, bind_employee):
        with pytest.raises(BusinessLogicError) as exc_info:
            EmployeeService.unbind_auth_user("BIND001")
        assert exc_info.value.error_code == "EMPLOYEE_NOT_BOUND"

    def test_replace_auth_user_success(self, bind_employee, auth_user_a, auth_user_b):
        EmployeeService.bind_auth_user("BIND001", "auth_a")

        employee = EmployeeService.replace_auth_user("BIND001", "auth_b")

        employee.refresh_from_db()
        assert employee.auth_user == auth_user_b

    def test_replace_auth_user_same(self, bind_employee, auth_user_a):
        EmployeeService.bind_auth_user("BIND001", "auth_a")

        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.replace_auth_user("BIND001", "auth_a")
        assert exc_info.value.error_code == "AUTH_USER_SAME"

    def test_replace_auth_user_not_found(self, bind_employee, auth_user_a):
        EmployeeService.bind_auth_user("BIND001", "auth_a")

        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.replace_auth_user("BIND001", "no_such_user")
        assert exc_info.value.error_code == "AUTH_USER_NOT_FOUND"

    def test_replace_auth_user_already_bound_elsewhere(self, department, bind_employee, auth_user_a, auth_user_b):
        EmployeeService.bind_auth_user("BIND001", "auth_a")
        Employee.objects.create(
            employee_jobcode="BIND003",
            employee_name="第三人",
            employee_department=department,
            employee_phone="13710000401",
            auth_user=auth_user_b,
        )

        with pytest.raises(BusinessLogicError) as exc_info:
            EmployeeService.replace_auth_user("BIND001", "auth_b")
        assert exc_info.value.error_code == "AUTH_USER_ALREADY_BOUND"

    def test_bind_audit_log_emitted(self, bind_employee, auth_user_a):
        """BR-4 B2 锚:绑定落审计日志,操作人显式透传"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            EmployeeService.bind_auth_user("BIND001", "auth_a", operator_jobcode="OP001", operator_name="操作员甲")

        log = (
            AuditLog.objects.filter(app_label="employee", record_code="BIND001", operation_type="bind_auth_user")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.after_data == {"auth_username": "auth_a"}
        assert log.operator_jobcode == "OP001"
        assert log.operator_name == "操作员甲"

    def test_unbind_audit_log_before_data(self, bind_employee, auth_user_a):
        """BR-4 B2 锚:解绑审计记录旧账号"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            EmployeeService.bind_auth_user("BIND001", "auth_a")
            EmployeeService.unbind_auth_user("BIND001", operator_jobcode="OP003")

        log = (
            AuditLog.objects.filter(app_label="employee", record_code="BIND001", operation_type="unbind_auth_user")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.before_data == {"auth_username": "auth_a"}
        assert log.operator_jobcode == "OP003"

    def test_replace_auth_user_audit_old_and_new(self, bind_employee, auth_user_a, auth_user_b):
        """BR-4 B2 锚:替换审计 before=旧账号 / after=新账号"""
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            EmployeeService.bind_auth_user("BIND001", "auth_a")
            EmployeeService.replace_auth_user("BIND001", "auth_b", operator_jobcode="OP002", operator_name="操作员乙")

        log = (
            AuditLog.objects.filter(app_label="employee", record_code="BIND001", operation_type="replace_auth_user")
            .order_by("-id")
            .first()
        )
        assert log is not None
        assert log.before_data == {"auth_username": "auth_a"}
        assert log.after_data == {"auth_username": "auth_b"}
        assert log.operator_jobcode == "OP002"
        assert log.operator_name == "操作员乙"


@pytest.mark.django_db
class TestEmployeeStatusAndBatch:
    """员工状态变更与批量操作"""

    def test_change_employee_status_success(self, test_employee):
        employee = EmployeeService.change_employee_status(test_employee, "left")

        assert employee.employee_status == "left"

    def test_change_employee_status_invalid(self, test_employee):
        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.change_employee_status(test_employee, "invalid_status")
        assert exc_info.value.error_code == "INVALID_EMPLOYEE_STATUS"

    def test_batch_create_employee_success(self, department):
        result = EmployeeService.batch_create_employee(
            [
                {
                    "employee_jobcode": "BC001",
                    "employee_name": "批量一",
                    "employee_department": department,
                    "employee_phone": "13710001001",
                },
                {
                    "employee_jobcode": "BC002",
                    "employee_name": "批量二",
                    "employee_department": department,
                    "employee_phone": "13710001002",
                },
            ]
        )

        assert result["total"] == 2
        assert result["success_count"] == 2
        assert result["fail_count"] == 0

    def test_batch_create_employee_exceed_size(self, department):
        items = [
            {"employee_jobcode": f"BC{i:03d}", "employee_name": f"员工{i}", "employee_phone": f"1371000{i:04d}"}
            for i in range(101)
        ]

        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.batch_create_employee(items)
        assert exc_info.value.error_code == "BATCH_SIZE_EXCEEDED"

    def test_batch_create_employee_mixed(self, department):
        result = EmployeeService.batch_create_employee(
            [
                {
                    "employee_jobcode": "BC011",
                    "employee_name": "有效",
                    "employee_department": department,
                    "employee_phone": "13710001101",
                },
                {
                    "employee_jobcode": "BC011",
                    "employee_name": "重复",
                    "employee_department": department,
                    "employee_phone": "13710001102",
                },
            ]
        )

        assert result["total"] == 2
        assert result["success_count"] == 1
        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "DUPLICATE_EMPLOYEE_JOBCODE"

    def test_batch_create_employee_internal_error(self, department):
        result = EmployeeService.batch_create_employee(
            [
                {
                    "employee_jobcode": "BC021",
                    "employee_name": "异常",
                    "employee_department": department,
                    "employee_phone": "13710001201",
                    "invalid_field": "boom",
                }
            ]
        )

        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "INTERNAL_ERROR"

    def test_batch_delete_employee_success(self, department):
        Employee.objects.create(
            employee_jobcode="BD001",
            employee_name="待删员工",
            employee_department=department,
            employee_phone="13710001301",
        )

        result = EmployeeService.batch_delete_employee(["BD001"])

        assert result["success_count"] == 1
        employee = Employee.all_objects.get(employee_jobcode="BD001")
        assert employee.is_deleted is True

    def test_batch_delete_employee_exceed_size(self):
        with pytest.raises(ValidationError) as exc_info:
            EmployeeService.batch_delete_employee([f"BD{i:03d}" for i in range(101)])
        assert exc_info.value.error_code == "BATCH_SIZE_EXCEEDED"

    def test_batch_delete_employee_not_found(self):
        result = EmployeeService.batch_delete_employee(["NO_SUCH_EMP"])

        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "NOT_FOUND"

    def test_batch_delete_employee_has_related_assets(self, department):
        employee = Employee.objects.create(
            employee_jobcode="BD011",
            employee_name="有资产员工",
            employee_department=department,
            employee_phone="13710001401",
        )
        storage = Storage.objects.create(
            storage_code="BD-S001",
            storage_name="批量删除仓库",
            storage_address="测试地址",
            storage_location="测试位置",
            storage_capacity=100,
        )
        asset_type = AssetType.objects.create(type_code="BD-AT01", type_name="测试类型")
        Asset.objects.create(
            asset_code="BD-A001",
            asset_name="关联资产",
            asset_purchase_price=1000,
            asset_purchase_date=date(2024, 1, 1),
            asset_entry_date=date(2024, 1, 15),
            asset_type_recordcode=asset_type,
            asset_storage_recordcode=storage,
            asset_applicant_recordcode=employee,
        )

        result = EmployeeService.batch_delete_employee(["BD011"])

        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "HAS_RELATED_ASSETS"

    def test_batch_delete_employee_has_related_assets_as_manager(self, department):
        employee = Employee.objects.create(
            employee_jobcode="BD012",
            employee_name="保管资产员工",
            employee_department=department,
            employee_phone="13710001402",
        )
        storage = Storage.objects.create(
            storage_code="BD-S002",
            storage_name="批量删除仓库二",
            storage_address="测试地址",
            storage_location="测试位置",
            storage_capacity=100,
        )
        asset_type = AssetType.objects.create(type_code="BD-AT02", type_name="测试类型二")
        Asset.objects.create(
            asset_code="BD-A002",
            asset_name="保管关联资产",
            asset_purchase_price=1000,
            asset_purchase_date=date(2024, 1, 1),
            asset_entry_date=date(2024, 1, 15),
            asset_type_recordcode=asset_type,
            asset_storage_recordcode=storage,
            asset_manager_recordcode=employee,
        )

        result = EmployeeService.batch_delete_employee(["BD012"])

        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "HAS_RELATED_ASSETS"

    def test_batch_delete_employee_has_related_assets_as_entry_person(self, department):
        employee = Employee.objects.create(
            employee_jobcode="BD013",
            employee_name="入库资产员工",
            employee_department=department,
            employee_phone="13710001403",
        )
        storage = Storage.objects.create(
            storage_code="BD-S003",
            storage_name="批量删除仓库三",
            storage_address="测试地址",
            storage_location="测试位置",
            storage_capacity=100,
        )
        asset_type = AssetType.objects.create(type_code="BD-AT03", type_name="测试类型三")
        Asset.objects.create(
            asset_code="BD-A003",
            asset_name="入库关联资产",
            asset_purchase_price=1000,
            asset_purchase_date=date(2024, 1, 1),
            asset_entry_date=date(2024, 1, 15),
            asset_type_recordcode=asset_type,
            asset_storage_recordcode=storage,
            asset_entry_person_recordcode=employee,
        )

        result = EmployeeService.batch_delete_employee(["BD013"])

        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "HAS_RELATED_ASSETS"

    def test_batch_delete_employee_internal_error(self, department, monkeypatch):
        Employee.objects.create(
            employee_jobcode="BD021",
            employee_name="异常删除",
            employee_department=department,
            employee_phone="13710001501",
        )
        original_delete = Employee.delete

        def raising_delete(self, *args, **kwargs):
            if self.employee_jobcode == "BD021":
                raise RuntimeError("boom")
            return original_delete(self, *args, **kwargs)

        monkeypatch.setattr(Employee, "delete", raising_delete)

        result = EmployeeService.batch_delete_employee(["BD021"])

        assert result["fail_count"] == 1
        assert result["fail_items"][0]["error_code"] == "INTERNAL_ERROR"


@pytest.mark.django_db
class TestDeleteEmployeeService:
    """[批次2/M2] 单员工删除对齐批量守卫——delete_employee 单源含关联资产拦截。

    旧行为：view destroy 直走 perform_destroy 软删、无 HAS_RELATED_ASSETS 守卫（批量有）；
    资产 asset_manager_recordcode/asset_applicant_recordcode 被 SET_NULL 静默清空、责任人
    追溯丢失。本批单删下沉 Service 单源 + 守卫拦截（v2.5 §4.1，锁定决策 M2-B 保留快照、
    不改 on_delete，由守卫拦截 + 快照留痕双保险）。
    """

    def test_single_delete_blocked_as_applicant(self, department):
        employee = Employee.objects.create(
            employee_jobcode="SD001",
            employee_name="单删申请人",
            employee_department=department,
            employee_phone="13720001001",
        )
        storage = Storage.objects.create(
            storage_code="SD-S001",
            storage_name="单删仓库",
            storage_address="测试地址",
            storage_location="测试位置",
            storage_capacity=100,
        )
        asset_type = AssetType.objects.create(type_code="SD-AT01", type_name="单删类型")
        Asset.objects.create(
            asset_code="SD-A001",
            asset_name="单删关联资产",
            asset_purchase_price=1000,
            asset_purchase_date=date(2024, 1, 1),
            asset_entry_date=date(2024, 1, 15),
            asset_type_recordcode=asset_type,
            asset_storage_recordcode=storage,
            asset_applicant_recordcode=employee,
        )

        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.delete_employee("SD001")

        assert exc_info.value.error_code == "HAS_RELATED_ASSETS"
        # 守卫拦截后员工未被软删
        assert Employee.objects.get(employee_jobcode="SD001").is_deleted is False

    def test_single_delete_blocked_as_manager(self, department):
        employee = Employee.objects.create(
            employee_jobcode="SD002",
            employee_name="单删保管人",
            employee_department=department,
            employee_phone="13720001002",
        )
        storage = Storage.objects.create(
            storage_code="SD-S002",
            storage_name="单删仓库二",
            storage_address="测试地址",
            storage_location="测试位置",
            storage_capacity=100,
        )
        asset_type = AssetType.objects.create(type_code="SD-AT02", type_name="单删类型二")
        Asset.objects.create(
            asset_code="SD-A002",
            asset_name="单删保管资产",
            asset_purchase_price=1000,
            asset_purchase_date=date(2024, 1, 1),
            asset_entry_date=date(2024, 1, 15),
            asset_type_recordcode=asset_type,
            asset_storage_recordcode=storage,
            asset_manager_recordcode=employee,
        )

        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.delete_employee("SD002")

        assert exc_info.value.error_code == "HAS_RELATED_ASSETS"
        assert Employee.objects.get(employee_jobcode="SD002").is_deleted is False

    def test_single_delete_blocked_as_entry_person(self, department):
        employee = Employee.objects.create(
            employee_jobcode="SD004",
            employee_name="单删入库人",
            employee_department=department,
            employee_phone="13720001004",
        )
        storage = Storage.objects.create(
            storage_code="SD-S004",
            storage_name="单删仓库四",
            storage_address="测试地址",
            storage_location="测试位置",
            storage_capacity=100,
        )
        asset_type = AssetType.objects.create(type_code="SD-AT04", type_name="单删类型四")
        Asset.objects.create(
            asset_code="SD-A004",
            asset_name="单删入库资产",
            asset_purchase_price=1000,
            asset_purchase_date=date(2024, 1, 1),
            asset_entry_date=date(2024, 1, 15),
            asset_type_recordcode=asset_type,
            asset_storage_recordcode=storage,
            asset_entry_person_recordcode=employee,
        )

        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.delete_employee("SD004")

        assert exc_info.value.error_code == "HAS_RELATED_ASSETS"
        assert Employee.objects.get(employee_jobcode="SD004").is_deleted is False

    def test_single_delete_success_without_assets(self, department):
        Employee.objects.create(
            employee_jobcode="SD003",
            employee_name="单删无资产",
            employee_department=department,
            employee_phone="13720001003",
        )

        # 审计写入经 transaction.on_commit 延迟（M-13）——套 captureOnCommitCallbacks
        # 强制立即执行（对齐 test_asset_type_service/test_contract_view_api 既有审计测试模式）
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            EmployeeService.delete_employee("SD003", operator_jobcode="OP001", operator_name="操作人")

        employee = Employee.all_objects.get(employee_jobcode="SD003")
        assert employee.is_deleted is True
        # 审计留痕（log_delete 写 record_code=工号 / app_label=employee / operation_type=delete）
        audit = (
            AuditLog.objects.filter(record_code="SD003", app_label="employee", operation_type="delete")
            .order_by("-id")
            .first()
        )
        assert audit is not None
        assert audit.operator_jobcode == "OP001"

    def test_single_delete_not_found_raises(self):
        with pytest.raises(AppValidationError) as exc_info:
            EmployeeService.delete_employee("NO_SUCH_EMP_SD")
        assert exc_info.value.error_code == "NOT_FOUND"


@pytest.mark.django_db
class TestBatchDeleteEmployeeService:
    """[补漏批2/G4] 批删 Service 单独持有 operator 透传契约,不依赖视图路径。"""

    def test_batch_delete_preserves_operator_in_audit(self, department):
        """批删成功 → 软删 + AuditLog operator=传入值(防 Service 签名回退丢 operator)。"""
        Employee.objects.create(
            employee_jobcode="BD-G4",
            employee_name="批删审计员工",
            employee_department=department,
            employee_phone="13720001004",
        )
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            result = EmployeeService.batch_delete_employee(
                ["BD-G4"], operator_jobcode="OP-G4", operator_name="操作人G4"
            )
        assert result["success_count"] == 1
        assert result["fail_count"] == 0
        audit = (
            AuditLog.objects.filter(record_code="BD-G4", app_label="employee", operation_type="delete")
            .order_by("-id")
            .first()
        )
        assert audit is not None
        assert audit.operator_jobcode == "OP-G4"
        assert audit.operator_name == "操作人G4"
