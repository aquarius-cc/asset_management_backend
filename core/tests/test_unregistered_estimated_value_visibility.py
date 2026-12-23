"""[BF-251 口径①扩展] 未登记资产 estimated_value 字段级可见性契约（CT-4 双断言护栏）。

拍板（2026-12-23）：estimated_value 为 asset_purchase_price 审批前同义字段
（unregisteredasset/handlers.py:83 S1 审批直接写入），随 BF-237 口径①扩入剔除面
PURCHASE_PRICE_FIELDS——仅 system_admin 可见（含 is_superuser）；auditor /
dept_manager / asset_admin / regular_user 在全部读写响应、审计快照一律不可见。

为何置于 core/tests：契约横跨 unregisteredasset 序列化器/视图 + core 剔除 helper +
core 操作日志快照三层（DR-4 先例 test_asset_purchase_price_visibility.py）。角色判定
单源 = core.permissions.can_view_asset_purchase_price（DR-1）。

本文件锁定的不变量（冻结版测试矩阵）：
- retrieve：3 可访问角色（system_admin 有值锚点 / dept_manager、asset_admin 无键）
  + regular_user、auditor 403（§4.5 查看矩阵 ❌）
- create / update / batch-create：system_admin 有值、asset_admin 无键，其余 403
- 操作日志快照：auditor 客户端 before_data/after_data 无 estimated_value 键
- 序列化器直测：无 context 保留字段（过声明锁）、写侧输入仍接受、实例隔离双断言
- schema 唯一删除：UnregisteredAssetDetail 组件 estimated_value 移除，
  Create/Update 请求组件保留（BF-251 拍板「仅 Detail 收缩」）

CT-4 先红后绿：stash 本批源文件（field_visibility 常量 / DetailSerializer __init__ /
batch_create context）→ 非管理员断言全红 → pop → 全绿。
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from rest_framework.test import APIClient

from apps.assetmanagement.models import AssetOperationLog
from apps.assetmanagement.serializers.asset_crud_serializers import AssetOperationLogSerializer
from apps.assetmanagement.tests.factories import AssetTypeFactory, StorageFactory
from apps.unregisteredasset.models import UnregisteredAsset
from apps.unregisteredasset.serializers import UnregisteredAssetDetailSerializer
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.tests import TEST_PASSWORD


# 信封响应 data 键 + 各端点 URL（与 test_matrix_permissions.py 同口径）
DATA_KEY = "data"
ESTIMATED_FIELD = "estimated_value"

LIST_URL = "/api/v1/unregisteredassets/unregistered-assets/"
DETAIL_URL_TMPL = "/api/v1/unregisteredassets/unregistered-assets/{code}/"
BATCH_CREATE_URL = "/api/v1/unregisteredassets/unregistered-assets/batch-create/"
OPERATION_LOGS_URL = "/api/v1/assets/operation-logs/"

_seq = iter(range(81000, 89000))


def _phone() -> str:
    return f"138{next(_seq):08d}"


def _make_user(username: str, role: EmployeeRole | None, department: Department | None) -> Any:
    """按角色构造 AuthUser + Employee（BF-237 套件同构，DR-1 角色构造模式）。"""
    from apps.authusermanagement.models import AuthUser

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


def _make_superuser(username: str) -> Any:
    """is_superuser 短路路径（get_user_role:80 直接返回 system_admin）。"""
    from apps.authusermanagement.models import AuthUser

    return AuthUser.objects.create_superuser(auth_username=username, password=TEST_PASSWORD, auth_phone=_phone())


def _client(user: Any) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _make_dept(code: str) -> Department:
    return Department.objects.create(
        department_code=code,
        department_name=code,
        department_information=f"info-{code}",
        path=f"/{code}",
        level=0,
    )


def _make_record(dept: Department, storage: Any, asset_type: Any, name: str) -> UnregisteredAsset:
    """未登记资产记录（发现人挂 dept，estimated_value 有值，待审批）。"""
    # employee_jobcode 列限长 20（am_employee），jobcode 用短序列避免截断
    discovery = Employee.objects.create(
        employee_jobcode=f"E{next(_seq):06d}",
        employee_name=f"发现人-{name}"[:30],
        employee_department=dept,
        employee_phone=_phone(),
        employee_location="测试地点",
        role=EmployeeRole.REGULAR_USER,
    )
    return UnregisteredAsset.objects.create(
        scenario_type="s1_no_record",
        discovery_date=date(2024, 6, 1),
        discovery_location="会议室A",
        discovery_person=discovery,
        asset_name=name,
        unregistered_asset_type=asset_type,
        estimated_value=Decimal("5000.00"),
        unregistered_asset_storage=storage,
        approval_status="pending",
    )


def _create_body(name: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "scenario_type": "s1_no_record",
        "discovery_date": "2024-06-01",
        "discovery_location": "会议室A",
        "asset_name": name,
    }
    body.update(extra)
    return body


# 流式/事务敏感端点与 pytest-django 默认原子事务的既有冲突（BF-237 套件同款口径）
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def dept(db: Any) -> Department:
    return _make_dept("BF251-DEPT")


@pytest.fixture
def storage(db: Any) -> Any:
    return StorageFactory(storage_code="STOR-BF251", storage_name="BF251仓库", storage_address="测试地点")


@pytest.fixture
def asset_type(db: Any) -> Any:
    return AssetTypeFactory(type_code="TYPE-BF251", type_name="BF251类型")


@pytest.fixture
def sys_user(db: Any) -> Any:
    return _make_user("bf251-sys", EmployeeRole.SYSTEM_ADMIN, None)


@pytest.fixture
def dm_user(db: Any, dept: Department) -> Any:
    return _make_user("bf251-dm", EmployeeRole.DEPT_MANAGER, dept)


@pytest.fixture
def aa_user(db: Any, dept: Department) -> Any:
    return _make_user("bf251-aa", EmployeeRole.ASSET_ADMIN, dept)


@pytest.fixture
def ru_user(db: Any, dept: Department) -> Any:
    return _make_user("bf251-ru", EmployeeRole.REGULAR_USER, dept)


@pytest.fixture
def au_user(db: Any, dept: Department) -> Any:
    return _make_user("bf251-au", EmployeeRole.AUDITOR, dept)


@pytest.fixture
def record(db: Any, dept: Department, storage: Any, asset_type: Any) -> UnregisteredAsset:
    return _make_record(dept, storage, asset_type, "bf251-rec")


class _CtxRequest:
    """最小 request 替身：仅承载 user（剔除判定只读 request.user）。"""

    def __init__(self, user: Any) -> None:
        self.user = user


class TestRetrieveVisibility:
    """retrieve：3 可访问角色键集 + 2 不可访问角色 403（§4.5 查看矩阵）。"""

    def test_retrieve_system_admin_has_value(self, sys_user, record, db):
        resp = _client(sys_user).get(DETAIL_URL_TMPL.format(code=record.unregistered_code))
        assert resp.status_code == 200
        assert resp.json()[DATA_KEY][ESTIMATED_FIELD] is not None

    def test_retrieve_dept_manager_key_absent(self, dm_user, record, db):
        resp = _client(dm_user).get(DETAIL_URL_TMPL.format(code=record.unregistered_code))
        assert resp.status_code == 200
        assert ESTIMATED_FIELD not in resp.json()[DATA_KEY]

    def test_retrieve_asset_admin_key_absent(self, aa_user, record, db):
        resp = _client(aa_user).get(DETAIL_URL_TMPL.format(code=record.unregistered_code))
        assert resp.status_code == 200
        assert ESTIMATED_FIELD not in resp.json()[DATA_KEY]

    def test_retrieve_regular_user_403(self, ru_user, record, db):
        resp = _client(ru_user).get(DETAIL_URL_TMPL.format(code=record.unregistered_code))
        assert resp.status_code == 403

    def test_retrieve_auditor_403(self, au_user, record, db):
        resp = _client(au_user).get(DETAIL_URL_TMPL.format(code=record.unregistered_code))
        assert resp.status_code == 403


class TestCreateVisibility:
    """create 响应：sys 有值、aa 无键、dm/ru/au 403。"""

    def test_create_system_admin_has_value(self, sys_user, storage, asset_type, db):
        # FK to_field="recordcode"（BaseModel 自动生成），SlugRelatedField 按 recordcode 查找
        body = _create_body(
            "bf251-c-sys",
            estimated_value="3000.00",
            unregistered_asset_storage=storage.recordcode,
            unregistered_asset_type=asset_type.recordcode,
        )
        resp = _client(sys_user).post(LIST_URL, body, format="json")
        # 信封包装 create 返回 HTTP 200（业务 code=0），非裸 DRF 201
        assert resp.status_code == 200, resp.json()
        assert resp.json()[DATA_KEY][ESTIMATED_FIELD] is not None

    def test_create_asset_admin_key_absent(self, aa_user, storage, asset_type, db):
        body = _create_body(
            "bf251-c-aa",
            estimated_value="3000.00",
            unregistered_asset_storage=storage.recordcode,
            unregistered_asset_type=asset_type.recordcode,
        )
        resp = _client(aa_user).post(LIST_URL, body, format="json")
        assert resp.status_code == 200, resp.json()
        assert ESTIMATED_FIELD not in resp.json()[DATA_KEY]

    @pytest.mark.parametrize("role_attr", ["dm_user", "ru_user", "au_user"])
    def test_create_forbidden_roles_403(self, request, role_attr, storage, asset_type, db):
        user = request.getfixturevalue(role_attr)
        body = _create_body(f"bf251-c-{role_attr}", estimated_value="3000.00")
        resp = _client(user).post(LIST_URL, body, format="json")
        assert resp.status_code == 403


class TestUpdateVisibility:
    """update 响应：sys 有值、aa 无键、其余 403。"""

    def _update_body(self) -> dict[str, Any]:
        return {"asset_name": "bf251-updated", "estimated_value": "7777.00"}

    def test_update_system_admin_has_value(self, sys_user, record, db):
        resp = _client(sys_user).put(
            DETAIL_URL_TMPL.format(code=record.unregistered_code), self._update_body(), format="json"
        )
        assert resp.status_code == 200
        assert resp.json()[DATA_KEY][ESTIMATED_FIELD] is not None

    def test_update_asset_admin_key_absent(self, aa_user, dept, storage, asset_type, db):
        # aa 的 Employee 挂 dept（_make_user 创建），记录发现人挂 dept → aa 经
        # 「本部门」路径可见可编辑（§4.5 行级隔离）。AuthUser 无 employee_department 属性。
        own = _make_record(dept, storage, asset_type, "bf251-up-aa")
        resp = _client(aa_user).put(
            DETAIL_URL_TMPL.format(code=own.unregistered_code), self._update_body(), format="json"
        )
        assert resp.status_code == 200
        assert ESTIMATED_FIELD not in resp.json()[DATA_KEY]

    @pytest.mark.parametrize("role_attr", ["dm_user", "ru_user", "au_user"])
    def test_update_forbidden_roles_403(self, request, role_attr, record, db):
        user = request.getfixturevalue(role_attr)
        resp = _client(user).put(
            DETAIL_URL_TMPL.format(code=record.unregistered_code), self._update_body(), format="json"
        )
        assert resp.status_code == 403


class TestBatchCreateVisibility:
    """batch-create 响应：sys 有值、aa 无键（context 注入生效），其余 403。"""

    def _items(self, name: str) -> list[dict[str, Any]]:
        return [_create_body(name, estimated_value="1234.00")]

    def test_batch_create_system_admin_has_value(self, sys_user, db):
        resp = _client(sys_user).post(BATCH_CREATE_URL, {"items": self._items("bf251-b-sys")}, format="json")
        assert resp.status_code == 200
        assert resp.json()[DATA_KEY]["success_items"][0][ESTIMATED_FIELD] is not None

    def test_batch_create_asset_admin_key_absent(self, aa_user, db):
        resp = _client(aa_user).post(BATCH_CREATE_URL, {"items": self._items("bf251-b-aa")}, format="json")
        assert resp.status_code == 200
        assert ESTIMATED_FIELD not in resp.json()[DATA_KEY]["success_items"][0]

    @pytest.mark.parametrize("role_attr", ["dm_user", "ru_user", "au_user"])
    def test_batch_create_forbidden_roles_403(self, request, role_attr, db):
        user = request.getfixturevalue(role_attr)
        resp = _client(user).post(BATCH_CREATE_URL, {"items": self._items(f"bf251-b-{role_attr}")}, format="json")
        assert resp.status_code == 403

    def test_batch_create_fail_items_echo_submitter_input(self, aa_user, db):
        """BF-251 fail_items 例外：input_data 仅回显提交者本人输入，不断言无该字段。"""
        bad_item = _create_body("x", scenario_type="not_a_real_scenario")
        resp = _client(aa_user).post(BATCH_CREATE_URL, {"items": [bad_item]}, format="json")
        assert resp.status_code == 200
        # 失败项存在即可；input_data 回显本人输入属既有契约（batch_mixins B-8），不门控
        assert resp.json()[DATA_KEY]["fail_count"] >= 1


class TestOperationLogSnapshotVisibility:
    """操作日志快照：auditor 客户端 before_data/after_data 无 estimated_value 键。"""

    def _make_log_with_snapshot(self, record: UnregisteredAsset) -> AssetOperationLog:
        return AssetOperationLog.objects.create(
            asset_code=record.unregistered_code,
            operation_type="update",
            description="更新未登记资产",
            operator_jobcode="bf251-sys",
            operator_name="bf251-sys本人",
            before_data={"estimated_value": "5000.00", "asset_name": record.asset_name},
            after_data={"estimated_value": "6000.00", "asset_name": record.asset_name},
        )

    def test_operation_log_auditor_snapshot_strips_estimated_value(self, au_user, record, db):
        log = self._make_log_with_snapshot(record)
        resp = _client(au_user).get(OPERATION_LOGS_URL, {"asset_code": record.unregistered_code})
        assert resp.status_code == 200
        rows = resp.json()[DATA_KEY].get("results", resp.json()[DATA_KEY])
        target = next(r for r in rows if r["id"] == log.id)
        assert ESTIMATED_FIELD not in (target.get("before_data") or {})
        assert ESTIMATED_FIELD not in (target.get("after_data") or {})

    def test_operation_log_serializer_direct_strip(self, au_user, record, db):
        """序列化器直测：带 auditor context 的 to_representation 剔除快照价格键。"""
        log = self._make_log_with_snapshot(record)
        s = AssetOperationLogSerializer(log, context={"request": _CtxRequest(au_user)})
        data = s.data
        assert ESTIMATED_FIELD not in (data["before_data"] or {})
        assert ESTIMATED_FIELD not in (data["after_data"] or {})

    def test_operation_log_system_admin_snapshot_retained(self, sys_user, record, db):
        """真值锚点：system_admin 快照保留 estimated_value（BF-238 审计完整性）。"""
        log = self._make_log_with_snapshot(record)
        s = AssetOperationLogSerializer(log, context={"request": _CtxRequest(sys_user)})
        data = s.data
        assert data["before_data"]["estimated_value"] is not None


class TestSerializerDirectGuards:
    """序列化器直测：过声明锁 + 写侧输入仍接受 + 实例隔离。"""

    def test_no_context_keeps_field(self, record, db):
        """过声明锁：无 context 实例化 estimated_value 仍在（schema 基线根基）。"""
        s = UnregisteredAssetDetailSerializer(record)
        assert ESTIMATED_FIELD in s.fields
        assert ESTIMATED_FIELD in UnregisteredAssetDetailSerializer.Meta.fields

    def test_write_side_input_still_accepted(self, db):
        """写侧输入仍接受：CreateSerializer 无门控，estimated_value 可提交。"""
        from apps.unregisteredasset.serializers import UnregisteredAssetCreateSerializer

        s = UnregisteredAssetCreateSerializer(data=_create_body("bf251-write", estimated_value="888.00"))
        assert s.is_valid(), s.errors
        assert s.validated_data["estimated_value"] == Decimal("888.00")

    def test_instance_isolation(self, sys_user, aa_user, record, db):
        """实例隔离：非授权 context 剔除不影响授权 context 实例（无跨请求污染）。"""
        stripped = UnregisteredAssetDetailSerializer(record, context={"request": _CtxRequest(aa_user)})
        assert ESTIMATED_FIELD not in stripped.fields

        retained = UnregisteredAssetDetailSerializer(record, context={"request": _CtxRequest(sys_user)})
        assert ESTIMATED_FIELD in retained.fields

        # 回头复查前一实例仍被剔除（两实例字段集独立）
        assert ESTIMATED_FIELD not in stripped.fields


class TestSchemaSingleRemoval:
    """schema 唯一删除断言：仅 UnregisteredAssetDetail 组件移除 estimated_value。

    BF-251 拍板「仅 Detail 收缩」：UnregisteredAssetCreate/Update 请求组件保留该
    字段（写侧输入能力不剥夺），Create/Update 响应组件（serializer_map 推断）
    属 BF-237 同向静态过声明，不在本批收缩。
    """

    def _baseline_schemas(self) -> dict[str, Any]:
        baseline_path = Path(__file__).resolve().parents[2] / "api-schema-baseline.json"
        return json.loads(baseline_path.read_text(encoding="utf-8"))["components"]["schemas"]

    def test_detail_component_removes_estimated_value(self, db):
        schemas = self._baseline_schemas()
        assert ESTIMATED_FIELD not in schemas["UnregisteredAssetDetail"]["properties"]

    def test_create_update_request_components_keep_estimated_value(self, db):
        schemas = self._baseline_schemas()
        # 请求组件保留（写侧输入能力）——Create/Update 及其 Request 变体
        assert ESTIMATED_FIELD in schemas["UnregisteredAssetCreate"]["properties"]
        assert ESTIMATED_FIELD in schemas["UnregisteredAssetUpdate"]["properties"]
        assert ESTIMATED_FIELD in schemas["UnregisteredAssetCreateRequest"]["properties"]
        assert ESTIMATED_FIELD in schemas["UnregisteredAssetUpdateRequest"]["properties"]

    def test_list_component_never_had_estimated_value(self, db):
        schemas = self._baseline_schemas()
        assert ESTIMATED_FIELD not in schemas["UnregisteredAssetList"]["properties"]
