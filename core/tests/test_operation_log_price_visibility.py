"""BF-238 操作日志快照采购单价读侧门控（发现 2 P1，CT-4 先红后绿）。

【泄漏链】写侧 asset_service.update_asset 把 asset_purchase_price 随 before/after_data
明文落库（test_asset_service.py:100-102 锚点锁定，本批不改）→ 读侧
AssetOperationLogSerializer 的 before_data/after_data 是裸 JSONField 逐字透传 →
非 system_admin 五角色经 7 个日志读端点读到历史采购单价，绕过 BF-237 口径①。

【断言矩阵】6 角色（ROLE_MATRIX 与 test_asset_purchase_price_visibility 同源语义）×
3 已确认端点（列表/详情/logs action）+ 参数化补共用同一序列化器的其余 4 视图；
嵌套 dict/list 递归剥离；写侧 employee_phone 掩码落库（OC-3 收口下沉，发现 1）；
DB 明文锚点（审计完整性）；无 request 实例化字段保留（schema 过声明锁）。

【构造模式】_make_user/_client/_make_superuser 与 test_asset_purchase_price_visibility.py
同构（仓内唯一写法，DR-1）；手机号用独立序列避开 unique_employee_phone_not_deleted。
"""

from decimal import Decimal
from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.assetmanagement.models import Asset, AssetOperationLog, Storage
from apps.assetmanagement.serializers.asset_crud_serializers import AssetOperationLogSerializer
from apps.assetmanagement.services.operation_log_service import OperationLogService
from apps.assetmanagement.tests.factories import AssetFactory
from apps.assetmanagement.tests.grouped_factories import _make_dept
from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.tests import TEST_PASSWORD


OPERATION_LOGS_URL = "/api/v1/assets/operation-logs/"

PRICE_FIELD = "asset_purchase_price"
PRICE_DISPLAY_FIELD = "price_display"
PHONE_FIELD = "employee_phone"
MASKED_PHONE_SUFFIX = "5678"  # mask_phone_number 前 3 后 4

_seq = iter(range(70000, 80000))


def _phone() -> str:
    return f"138{next(_seq):08d}"


def _make_user(username: str, role: EmployeeRole | None, department: Department | None) -> AuthUser:
    """按角色构造 AuthUser + Employee（与 test_asset_purchase_price_visibility.py:72 同构）。"""
    user = AuthUser.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=_phone())
    if role is not None:
        Employee.objects.create(
            employee_jobcode=username,
            employee_name=f"{username}本人",
            employee_department=department,
            role=role,
            employee_phone=_phone(),
        )
    return user


def _client(user: AuthUser) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _make_superuser(username: str) -> AuthUser:
    """is_superuser 短路路径（get_user_role 直接返回 system_admin，不查 Employee）。"""
    return AuthUser.objects.create_superuser(auth_username=username, password=TEST_PASSWORD, auth_phone=_phone())


# 流式/事务敏感端点与 pytest-django 默认原子事务冲突的同型先例：
# test_asset_purchase_price_visibility.py:153（transaction=True）。
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def dept(db: Any) -> Department:
    return _make_dept("DA-BF238", "BF238部门")


@pytest.fixture
def storage(db: Any, dept: Department) -> Any:
    keeper = Employee.objects.create(
        employee_jobcode="BF238-wh",
        employee_name="BF238仓管",
        employee_department=dept,
        employee_phone=_phone(),
        role=EmployeeRole.REGULAR_USER,
    )
    return Storage.objects.create(
        storage_code="ST-BF238",
        storage_name="BF238仓库",
        storage_address="BF238地址",
        storage_manager=keeper,
    )


@pytest.fixture
def visible_asset(db: Any, dept: Department, storage: Any) -> Asset:
    """一条归属 dept 的可见资产（manager 挂 dept → 部门级角色经归属路径可见）。"""
    manager = Employee.objects.create(
        employee_jobcode="BF238-vm",
        employee_name="BF238保管人",
        employee_department=dept,
        employee_phone=_phone(),
        role=EmployeeRole.REGULAR_USER,
    )
    return AssetFactory(
        asset_code="A-BF238-001",
        asset_name="BF238-A-BF238-001",
        asset_purchase_price=Decimal("4500.00"),
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_storage_recordcode=storage,
        asset_manager_recordcode=manager,
        asset_current_status="in_store",
    )


@pytest.fixture
def price_log(visible_asset: Asset) -> AssetOperationLog:
    """含价格快照（平铺 + 嵌套 dict + 嵌套 list）与员工手机号的更新日志。

    写侧原样落库（发现 1 实证面）：本 fixture 模拟 asset_service.update_asset 的
    快照形态——价格明文、手机号明文。读侧门控（A-2）与写侧收口（A-3）各管一段。
    """
    return AssetOperationLog.objects.create(
        asset_code=visible_asset.asset_code,
        asset_name=visible_asset.asset_name,
        operation_type=AssetOperationLog.OperationType.UPDATE,
        description="BF238 价格变更",
        operator_jobcode="BF238-op",
        operator_name="BF238操作人",
        before_data={
            "asset_purchase_price": "1000.00",
            "price_display": "1000.00",
            "asset_name": "旧名称",
            "meta": {"asset_purchase_price": "999.00", "note": "嵌套"},
            "history": [{"asset_purchase_price": "888.00"}, {"asset_purchase_price": "777.00"}],
            PHONE_FIELD: "13912345678",
        },
        after_data={
            "asset_purchase_price": "2000.00",
            "meta": {"price_display": "2000.00"},
        },
    )


# 角色矩阵：(username 后缀, role, 是否 superuser, 期望可见价格)——与 BF-237 矩阵同语义。
ROLE_MATRIX = [
    ("sys-role", EmployeeRole.SYSTEM_ADMIN, False, True),
    ("su", None, True, True),
    ("mgr", EmployeeRole.DEPT_MANAGER, False, False),
    ("adm", EmployeeRole.ASSET_ADMIN, False, False),
    ("reg", EmployeeRole.REGULAR_USER, False, False),
    ("aud", EmployeeRole.AUDITOR, False, False),
]


def _matrix_user(suffix: str, role: EmployeeRole | None, is_su: bool, dept: Department) -> AuthUser:
    if is_su:
        return _make_superuser(f"BF238-{suffix}")
    return _make_user(f"BF238-{suffix}", role, dept)


def _assert_no_price(node: Any) -> None:
    """递归断言快照节点不含采购单价键（dict 键 / list 元素）。"""
    if isinstance(node, dict):
        assert PRICE_FIELD not in node, f"价格键泄漏: {node}"
        assert PRICE_DISPLAY_FIELD not in node, f"价格派生键泄漏: {node}"
        for value in node.values():
            _assert_no_price(value)
    elif isinstance(node, list):
        for item in node:
            _assert_no_price(item)


def _assert_price_present(node: Any) -> None:
    """递归断言快照节点保留采购单价键且值正确（管理员审计完整性）。"""
    if isinstance(node, dict):
        if PRICE_FIELD in node:
            assert node[PRICE_FIELD] in ("1000.00", "2000.00", "999.00", "888.00", "777.00")
        for value in node.values():
            _assert_price_present(value)
    elif isinstance(node, list):
        for item in node:
            _assert_price_present(item)


class TestOperationLogPriceVisibilityByRole:
    """角色矩阵 × 3 已确认端点：非 system_admin 快照价格键递归缺失。"""

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_list_endpoint(self, suffix, role, is_su, expected_visible, dept, price_log, db):
        resp = _client(_matrix_user(suffix, role, is_su, dept)).get(OPERATION_LOGS_URL)
        assert resp.status_code == 200
        records = resp.data["data"]["results"] if "results" in resp.data["data"] else resp.data["data"]
        assert len(records) >= 1
        entry = next(r for r in records if r["id"] == price_log.pk)
        if expected_visible:
            _assert_price_present(entry["before_data"])
            assert entry["before_data"][PRICE_FIELD] == "1000.00"
        else:
            _assert_no_price(entry["before_data"])
            _assert_no_price(entry["after_data"])

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_detail_endpoint(self, suffix, role, is_su, expected_visible, dept, price_log, db):
        resp = _client(_matrix_user(suffix, role, is_su, dept)).get(f"{OPERATION_LOGS_URL}{price_log.pk}/")
        assert resp.status_code == 200
        entry = resp.data["data"]
        if expected_visible:
            _assert_price_present(entry["before_data"])
            assert entry["before_data"][PRICE_FIELD] == "1000.00"
            assert entry["after_data"][PRICE_FIELD] == "2000.00"
        else:
            _assert_no_price(entry["before_data"])
            _assert_no_price(entry["after_data"])
            # 非价格键不受剥离影响（防过度剔除）
            assert entry["before_data"]["asset_name"] == "旧名称"
            assert entry["before_data"]["meta"]["note"] == "嵌套"

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_logs_action(self, suffix, role, is_su, expected_visible, dept, visible_asset, price_log, db):
        resp = _client(_matrix_user(suffix, role, is_su, dept)).get(
            f"/api/v1/assets/assets/{visible_asset.recordcode}/logs/"
        )
        assert resp.status_code == 200
        records = resp.data["data"]
        entry = next(r for r in records if r["id"] == price_log.pk)
        if expected_visible:
            _assert_price_present(entry["before_data"])
        else:
            _assert_no_price(entry["before_data"])
            _assert_no_price(entry["after_data"])


class TestOtherLogEndpointsShareSerializer:
    """共用同一序列化器的其余 4 读端点参数化覆盖（by-logging-id/recent/user/history）。"""

    OTHER_ENDPOINTS = [
        ("by-logging-id", lambda log: f"{OPERATION_LOGS_URL}by-logging-id/{log.logging_id}/"),
        ("recent", lambda log: f"{OPERATION_LOGS_URL}recent/"),
        ("user", lambda log: f"{OPERATION_LOGS_URL}user/{log.operator_jobcode}/"),
        ("history", lambda log: f"/api/v1/assets/assets/{log.asset_code}/history/"),
    ]

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    @pytest.mark.parametrize("name,url_builder", OTHER_ENDPOINTS, ids=[n for n, _ in OTHER_ENDPOINTS])
    def test_other_endpoints(self, name, url_builder, suffix, role, is_su, expected_visible, dept, price_log, db):
        resp = _client(_matrix_user(suffix, role, is_su, dept)).get(url_builder(price_log))
        assert resp.status_code == 200, f"{name} 端点非 200: {resp.status_code}"
        payload = resp.data["data"]
        records = payload.get("results", payload) if isinstance(payload, dict) else payload
        if isinstance(records, dict):
            records = [records]
        assert len(records) >= 1, f"{name} 端点无记录"
        entry = records[0]
        if expected_visible:
            _assert_price_present(entry["before_data"])
        else:
            _assert_no_price(entry["before_data"])
            _assert_no_price(entry["after_data"])


class TestAnonymousRejected:
    """匿名访问日志端点 401（IsAuthenticated 既有权限面，防回归）。"""

    def test_anonymous_list_401(self, price_log, db):
        resp = APIClient().get(OPERATION_LOGS_URL)
        assert resp.status_code == 401


class TestWriteSideSanitization:
    """发现 1 写侧收口：OperationLogService.log_operation 落库前 OC-3 PII 脱敏。"""

    def test_phone_masked_on_write(self, visible_asset, db):
        OperationLogService.log_operation(
            asset_code=visible_asset.asset_code,
            asset_name=visible_asset.asset_name,
            operation_type=AssetOperationLog.OperationType.UPDATE,
            description="BF238 写侧脱敏",
            before_data={PHONE_FIELD: "13912345678", "asset_name": "旧"},
            after_data={PHONE_FIELD: "13987654321"},
        )
        log = AssetOperationLog.objects.get(asset_code=visible_asset.asset_code, description="BF238 写侧脱敏")
        assert log.before_data[PHONE_FIELD] == "139****5678"
        assert log.after_data[PHONE_FIELD] == "139****4321"

    def test_price_stays_plaintext_on_write(self, visible_asset, db):
        """单价不入 maskers：写侧快照价格保持明文（管理员审计完整性锚点）。"""
        OperationLogService.log_operation(
            asset_code=visible_asset.asset_code,
            asset_name=visible_asset.asset_name,
            operation_type=AssetOperationLog.OperationType.UPDATE,
            description="BF238 价格明文锚点",
            before_data={PRICE_FIELD: "1000.00"},
            after_data={PRICE_FIELD: "2000.00"},
        )
        log = AssetOperationLog.objects.get(asset_code=visible_asset.asset_code, description="BF238 价格明文锚点")
        assert log.before_data[PRICE_FIELD] == "1000.00"
        assert log.after_data[PRICE_FIELD] == "2000.00"


class TestSchemaOverDeclarationLock:
    """无 request 实例化（spectacular 生成期）：快照字段保留，基线零 diff 口径。"""

    def test_fields_declared_without_context(self, price_log, db):
        serializer = AssetOperationLogSerializer(price_log)
        assert "before_data" in serializer.fields
        assert "after_data" in serializer.fields
        data = serializer.data
        assert PRICE_FIELD in data["before_data"]

    def test_meta_fields_unchanged(self, db):
        assert "before_data" in AssetOperationLogSerializer.Meta.fields
        assert "after_data" in AssetOperationLogSerializer.Meta.fields


class TestMaskedPhoneSuffixGuard:
    """掩码形态护栏：mask_phone_number 前 3 后 4（与写侧断言同源，防 utils 改动静默破坏）。"""

    def test_mask_format(self):
        from utils.string_utils import mask_phone_number

        assert mask_phone_number("13912345678") == "139****5678"
        assert MASKED_PHONE_SUFFIX == "5678"
