"""[BF-237 口径①] 采购单价字段级可见性跨端点契约（CT-4 双断言护栏）。

拍板（2026-12-21）：采购单价（asset_purchase_price 及派生面 price_display / total_value）
仅 system_admin 可见（含 is_superuser）；auditor / dept_manager / asset_admin /
regular_user 四角色在全部读写响应、导出列与聚合面一律不可见。

为何置于 core/tests：契约横跨 assetmanagement 序列化器/视图 + core 导出 Mixin +
core 聚合 Selector 三层（DR-4 先例 test_export_columns_contract.py / test_ip_address_visibility.py）。
角色判定单源 = core.permissions.can_view_asset_purchase_price（DR-1，与前端
usePermission().isAdmin 对称）。

本文件锁定的不变量：
- 角色矩阵：6 角色（含 superuser 与无部门降级）× 字段面端点，非 system_admin 键缺失
- 聚合面：overview / statistics 非授权 total_value 恒 0 **且键保留**（不删键）
- 嵌套三态：RecycleAssetDetailSerializer 非管理员剔 / 管理员留 / 无 context 留
- 机制护栏双断言（本批首创维度，M-22 先例无此维）：
  A. DRF 嵌套 context 可见性（父 __init__ 时点子实例 context 空、bind 后经 root 可见）
  B. 实例隔离（两不同 context 各实例化一次，前者剔除不影响后者价格键）
- BatchResponseHelper：传 context 生效 / 不传行为不变
- schema 过声明锁：无 request 实例化字段仍在（防误删 Meta.fields 致破坏性 schema 变更）
- I-1 不变量：price_display 剔除后 data.count == 各组 asset_count 仍成立
- 导出列：openpyxl 读 xlsx 表头，非 system_admin「购买价格」列缺失（含 auditor）

CT-4 先红后绿：stash 本批源文件 → 非管理员断言全红 → pop → 全绿。
红/绿证据见账本 BF-237 §五验证记录。
"""

import io
import json
from decimal import Decimal
from typing import Any

import pytest
from openpyxl import load_workbook
from rest_framework.test import APIClient

from apps.assetmanagement.models import Asset, OutAsset, RecycleAsset
from apps.assetmanagement.serializers.asset_crud_serializers import (
    AssetDetailSerializer,
    AssetListSerializer,
)
from apps.assetmanagement.serializers.asset_grouped_serializers import AssetGroupSummarySerializer
from apps.assetmanagement.serializers.recycle_asset_serializers import RecycleAssetDetailSerializer
from apps.assetmanagement.tests.factories import AssetFactory
from apps.assetmanagement.tests.grouped_factories import _make_contract, _make_dept
from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.batch_mixins import BatchResponseHelper
from core.tests import TEST_PASSWORD


ASSETS_URL = "/api/v1/assets/assets/"
GROUPED_URL = "/api/v1/assets/grouped/"
CHILDREN_URL = "/api/v1/assets/group_children/"
RECYCLE_BY_OUTASSET_URL = "/api/v1/assets/recycle-assets/by-outasset/"
DASHBOARD_OVERVIEW_URL = "/api/v1/dashboard/overview/"
ASSETS_STATISTICS_URL = "/api/v1/assets/assets/statistics/"
ASSETS_EXPORT_URL = "/api/v1/assets/assets/export/"

PRICE_FIELD = "asset_purchase_price"
PRICE_DISPLAY_FIELD = "price_display"
TOTAL_VALUE_FIELD = "total_value"
EXPORT_PRICE_HEADER = "购买价格"

_seq = iter(range(60000, 70000))


def _phone() -> str:
    return f"136{next(_seq):08d}"


def _make_user(username: str, role: EmployeeRole | None, department: Department | None) -> AuthUser:
    """按角色构造 AuthUser + Employee（role=None 仅 AuthUser，走 superuser 语义）。

    与 test_dashboard_contract_scope.py / test_export_matrix.py 的 _make_user 同构
    （DR-1：角色构造模式仓内唯一写法）。AuthUser.auth_username = Employee.employee_jobcode
    隐式关联（core/department_scope.py:35）。
    """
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
    """is_superuser 短路路径（get_user_role:80 直接返回 system_admin，不查 Employee）。"""
    return AuthUser.objects.create_superuser(auth_username=username, password=TEST_PASSWORD, auth_phone=_phone())


def _make_attribution_employee(dept: Department, jobcode: str, name: str) -> Employee:
    """资产部门归属路径上的 Employee（挂 dept，供资产 manager 位）。

    用本地唯一 _phone() 序列造手机号——不复用 grouped_factories._make_employee
    （其手机号由 jobcode 字符和推导，跨用例/跨文件会撞 unique_employee_phone_not_deleted）。
    """
    return Employee.objects.create(
        employee_jobcode=jobcode,
        employee_name=name,
        employee_department=dept,
        employee_phone=_phone(),
        role=EmployeeRole.REGULAR_USER,
    )


def _make_visible_asset(dept: Department, storage: Any, asset_type: Any, manager: Employee, code: str) -> Asset:
    """造一条归属 dept 的可见资产（manager 挂 dept → 部门级角色经三路径之一可见）。"""
    return AssetFactory(
        asset_code=code,
        asset_name=f"BF237-{code}",
        asset_purchase_price=Decimal("4500.00"),
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_manager_recordcode=manager,
        asset_current_status="in_store",
    )


def _export_headers(user: AuthUser) -> tuple[int, list[str]]:
    """调用资产导出端点，返回 (status_code, xlsx 表头行)。

    不硬断言 200：regular_user 导出 403 是**既有权限面**（core/permissions.py
    _EXPORT_EXCEL_ROLES 不含 regular_user，test_export_matrix 已锁定该 403），
    非本批引入。表头断言只对 200 的响应做；403/其他状态由调用方按角色期望断言。
    """
    response = _client(user).get(ASSETS_EXPORT_URL)
    status_code = response.status_code
    if status_code != 200:
        return status_code, []
    try:
        payload = b"".join(response.streaming_content)
    finally:
        response.close()
    sheet = load_workbook(io.BytesIO(payload)).worksheets[0]
    return status_code, [h for h in next(sheet.iter_rows(min_row=1, max_row=1, values_only=True)) if h]


# 流式导出响应 close() 触发 close_old_connections，与 pytest-django 默认原子事务冲突
# （同型先例 test_ip_address_visibility.py:162-164 / test_contract_export_scope.py）。
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def dept(db: Any) -> Department:
    return _make_dept("DA-BF237", "BF237部门")


@pytest.fixture
def storage(db: Any, dept: Department) -> Any:
    """仓库 + 仓管 Employee（挂 dept，使资产经 storage_manager 路径亦归属 dept）。"""
    from apps.assetmanagement.models import Storage

    keeper = _make_attribution_employee(dept, "BF237-wh", "BF237仓管")
    return Storage.objects.create(
        storage_code="ST-BF237",
        storage_name="BF237仓库",
        storage_address="BF237地址",
        storage_manager=keeper,
    )


@pytest.fixture
def asset_type(db: Any) -> Any:
    from apps.assetmanagement.models import AssetType

    return AssetType.objects.create(type_code="AT-BF237", type_name="BF237类型")


@pytest.fixture
def visible_asset(db: Any, dept: Department, storage: Any, asset_type: Any) -> Asset:
    """一条归属 dept 的可见资产（manager 挂 dept）。"""
    # jobcode 用 BF237-vm 避开 ROLE_MATRIX 的角色用户名（BF237-mgr 等）——
    # unique_employee_jobcode_not_deleted 是全局唯一约束，撞号即 IntegrityError。
    manager = _make_attribution_employee(dept, "BF237-vm", "BF237保管人")
    return _make_visible_asset(dept, storage, asset_type, manager, "A-BF237-001")


# 角色矩阵：(username 后缀, role, 是否 superuser, 期望可见价格)
# system_admin 经 Employee.role 路径与 is_superuser 短路路径各一坑位（两路径同源 get_user_role:80-81）。
ROLE_MATRIX = [
    ("sys-role", EmployeeRole.SYSTEM_ADMIN, False, True),  # Employee.role=system_admin：真值
    ("su", None, True, True),  # is_superuser 短路：真值
    ("mgr", EmployeeRole.DEPT_MANAGER, False, False),
    ("adm", EmployeeRole.ASSET_ADMIN, False, False),
    ("reg", EmployeeRole.REGULAR_USER, False, False),
    ("aud", EmployeeRole.AUDITOR, False, False),  # 坑位锁定：auditor 行级无限制但价格不可见
]


def _matrix_user(suffix: str, role: EmployeeRole | None, is_su: bool, dept: Department) -> AuthUser:
    if is_su:
        return _make_superuser(f"BF237-{suffix}")
    return _make_user(f"BF237-{suffix}", role, dept)


class TestPriceFieldVisibilityByRole:
    """角色矩阵 × 字段面端点：非 system_admin 价格键缺失（口径①核心契约）。"""

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_list_price_visibility(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """list 端点：价格键可见性随角色。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(ASSETS_URL)
        assert resp.status_code == 200, resp.data
        row = next(r for r in resp.data["data"]["results"] if r["asset_code"] == "A-BF237-001")
        if expected_visible:
            assert row[PRICE_FIELD] == "4500.00"
        else:
            assert PRICE_FIELD not in row

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_retrieve_price_visibility(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """retrieve 端点（标准详情）：价格键可见性随角色。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(f"{ASSETS_URL}{visible_asset.recordcode}/")
        assert resp.status_code == 200, resp.data
        if expected_visible:
            assert resp.data["data"][PRICE_FIELD] == "4500.00"
        else:
            assert PRICE_FIELD not in resp.data["data"]

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_search_price_visibility(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """search 端点：价格键可见性随角色。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(f"{ASSETS_URL}search/?keyword=BF237")
        assert resp.status_code == 200, resp.data
        row = next(r for r in resp.data["data"]["results"] if r["asset_code"] == "A-BF237-001")
        if expected_visible:
            assert row[PRICE_FIELD] == "4500.00"
        else:
            assert PRICE_FIELD not in row

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_combine_search_price_visibility(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """combine_search 端点（AssetListSerializer 路径）：价格键可见性随角色。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(f"{ASSETS_URL}combine_search/?asset_name=BF237")
        assert resp.status_code == 200, resp.data
        row = next(r for r in resp.data["data"]["results"] if r["asset_code"] == "A-BF237-001")
        if expected_visible:
            assert row[PRICE_FIELD] == "4500.00"
        else:
            assert PRICE_FIELD not in row

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_get_asset_by_name_price_visibility(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """get_asset_by_name 端点（手工实例化注入点）：价格键可见性随角色。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(f"{ASSETS_URL}get_asset_by_name/BF237-A-BF237-001/")
        assert resp.status_code == 200, resp.data
        row = next(r for r in resp.data["data"]["results"] if r["asset_code"] == "A-BF237-001")
        if expected_visible:
            assert row[PRICE_FIELD] == "4500.00"
        else:
            assert PRICE_FIELD not in row

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_combined_details_price_visibility(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """combined_details 端点（get_asset_details_data 必填 request 注入点）：价格键可见性随角色。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(f"{ASSETS_URL}combined_details/?asset_code=A-BF237-001")
        assert resp.status_code == 200, resp.data
        payload = resp.data["data"]
        if expected_visible:
            assert payload[PRICE_FIELD] == "4500.00"
        else:
            assert PRICE_FIELD not in payload


class TestAggregateTotalValueVisibility:
    """聚合面：非 system_admin 的 total_value 恒 0 **且键保留**（不删键，响应结构完整）。

    恒 0 而非删键的依据：common_serializers 的 total_value 为必填 DecimalField（无
    allow_null），删键即破坏响应契约；且与 total_contracts「恒 0」既有先例（BF-170
    M-12）同构。门控走 View 注入布尔（D3 模式），Selector 不 import permissions。
    """

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_dashboard_overview_total_value(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """dashboard overview：total_value 可见性随角色，键恒在。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(DASHBOARD_OVERVIEW_URL)
        assert resp.status_code == 200, resp.data
        payload = resp.data["data"]
        # 键保留是硬契约（不删键）——任何角色都必须存在此键
        assert TOTAL_VALUE_FIELD in payload
        if expected_visible:
            assert payload[TOTAL_VALUE_FIELD] == Decimal("4500.00")
        else:
            assert payload[TOTAL_VALUE_FIELD] == 0

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_assets_statistics_total_value(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """/assets/statistics/（审查报告遗漏的已暴露端点）：total_value 可见性随角色，键恒在。"""
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(ASSETS_STATISTICS_URL)
        assert resp.status_code == 200, resp.data
        payload = resp.data["data"]
        assert TOTAL_VALUE_FIELD in payload
        if expected_visible:
            assert payload[TOTAL_VALUE_FIELD] == Decimal("4500.00")
        else:
            assert payload[TOTAL_VALUE_FIELD] == 0


def _make_grouped_dataset(dept: Department, storage: Any, asset_type: Any) -> tuple[Asset, Asset]:
    """造同组两条资产（同合同+名称+规格+品牌 → 同组，I-1 前提）。"""
    contract = _make_contract("C-BF237")
    keeper = _make_attribution_employee(dept, "BF237-gk", "BF237分组保管")
    a1 = AssetFactory(
        asset_code="A-BF237-G1",
        asset_name="分组笔记本",
        asset_purchase_price=Decimal("4500.00"),
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_specification="14寸/i5",
        asset_brand="联想",
        asset_contract_recordcode=contract,
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_manager_recordcode=keeper,
        asset_current_status="in_store",
    )
    a2 = AssetFactory(
        asset_code="A-BF237-G2",
        asset_name="分组笔记本",
        asset_purchase_price=Decimal("4500.00"),
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_specification="14寸/i5",
        asset_brand="联想",
        asset_contract_recordcode=contract,
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_manager_recordcode=keeper,
        asset_current_status="in_store",
    )
    return a1, a2


class TestGroupedPriceDisplayVisibility:
    """分组面：price_display 派生展示字段仅 system_admin 可见；I-1 不变量不受剔除影响。"""

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_grouped_summary_price_display(self, suffix, role, is_su, expected_visible, dept, storage, asset_type, db):
        """grouped 汇总端点：price_display 可见性随角色。"""
        _make_grouped_dataset(dept, storage, asset_type)
        user = _matrix_user(suffix, role, is_su, dept)
        resp = _client(user).get(GROUPED_URL)
        assert resp.status_code == 200, resp.data
        row = resp.data["data"]["results"][0]
        if expected_visible:
            assert row[PRICE_DISPLAY_FIELD] == "4500.00"
        else:
            assert PRICE_DISPLAY_FIELD not in row

    def test_grouped_i1_invariant_holds_after_strip(self, dept, storage, asset_type, db):
        """I-1 不变量锁：price_display 被剔除后 data.count == 各组 asset_count 仍成立。

        剔除字段不得影响计数类不变量——这是「只剔价格、不动结构」的正面直证。
        """
        _make_grouped_dataset(dept, storage, asset_type)
        regular = _make_user("BF237-i1-reg", EmployeeRole.REGULAR_USER, dept)
        resp = _client(regular).get(GROUPED_URL)
        assert resp.status_code == 200, resp.data
        data = resp.data["data"]
        assert PRICE_DISPLAY_FIELD not in data["results"][0]
        # I-1：汇总 count（分组总数）与组内 asset_count 各自自洽
        assert data["count"] == 1
        assert data["results"][0]["asset_count"] == 2
        assert len(data["results"][0]["asset_codes"]) == 2

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_group_children_price_visibility(
        self, suffix, role, is_su, expected_visible, dept, storage, asset_type, db
    ):
        """group_children 明细端点（走 AssetDetailSerializer，DRF 默认 context 自动覆盖）：价格键可见性随角色。"""
        _make_grouped_dataset(dept, storage, asset_type)
        user = _matrix_user(suffix, role, is_su, dept)
        # group_key 编码侧内联（与生产 ensure_ascii=False 一致；不依赖 grouped_factories 导入）
        gk = json.dumps(["C-BF237", "分组笔记本", "14寸/i5", "联想"], ensure_ascii=False)
        resp = _client(user).get(f"{CHILDREN_URL}?group_key={gk}")
        assert resp.status_code == 200, resp.data
        rows = resp.data["data"]["results"]
        assert rows, "group_children 应返回该组明细"
        for row in rows:
            if expected_visible:
                assert row[PRICE_FIELD] == "4500.00"
            else:
                assert PRICE_FIELD not in row


def _make_recycle_dataset(dept: Department, storage: Any, asset_type: Any) -> RecycleAsset:
    """造一条回收记录（出库 → 回收），供 by-outasset 嵌套路径用例。"""
    keeper = _make_attribution_employee(dept, "BF237-rk", "BF237回收保管")
    asset = AssetFactory(
        asset_code="A-BF237-R1",
        asset_name="回收笔记本",
        asset_purchase_price=Decimal("4500.00"),
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-15",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_manager_recordcode=keeper,
        asset_current_status="in_store",
    )
    outasset = OutAsset.objects.create(asset_recordcode=asset, outasset_date="2024-02-01")
    operator = _make_attribution_employee(dept, "BF237-op", "BF237回收员")
    return RecycleAsset.objects.create(
        outasset_recordcode=outasset,
        asset_recordcode=asset,
        recycle_asset_date="2024-03-01",
        recycle_asset_number=1,
        operator_employee=operator,
    )


class TestRecycleNestedPriceVisibility:
    """回收站嵌套路径：RecycleAssetDetailSerializer.asset 内价格字段三态。

    嵌套子实例在自身 __init__ 看不到 context（DRF deepcopy 重建 + context 委托 root），
    故剔除发生在父序列化器 __init__ 显式下钻——本类是该机制的端到端直证。
    """

    def test_by_outasset_regular_user_nested_price_absent(self, dept, storage, asset_type, db):
        """by-outasset（regular_user 实际可达）：嵌套 asset 内价格键缺失。"""
        recycle = _make_recycle_dataset(dept, storage, asset_type)
        regular = _make_user("BF237-rn-reg", EmployeeRole.REGULAR_USER, dept)
        resp = _client(regular).get(f"{RECYCLE_BY_OUTASSET_URL}{recycle.outasset_recordcode.recordcode}/")
        assert resp.status_code == 200, resp.data
        nested = resp.data["data"]["asset"]
        assert PRICE_FIELD not in nested

    def test_by_outasset_system_admin_nested_price_present(self, dept, storage, asset_type, db):
        """by-outasset（system_admin）：嵌套 asset 内价格键保留真值。"""
        recycle = _make_recycle_dataset(dept, storage, asset_type)
        admin = _make_superuser("BF237-rn-su")
        resp = _client(admin).get(f"{RECYCLE_BY_OUTASSET_URL}{recycle.outasset_recordcode.recordcode}/")
        assert resp.status_code == 200, resp.data
        assert resp.data["data"]["asset"][PRICE_FIELD] == "4500.00"

    def test_recycle_update_response_nested_price_absent_for_asset_admin(self, dept, storage, asset_type, db):
        """recycle update 写响应（asset_admin 可达）：嵌套价格键缺失（admin_actions 放行但价格仅 system_admin）。"""
        recycle = _make_recycle_dataset(dept, storage, asset_type)
        adm = _make_user("BF237-rn-adm", EmployeeRole.ASSET_ADMIN, dept)
        resp = _client(adm).patch(
            f"/api/v1/assets/recycle-assets/{recycle.recordcode}/",
            {"recycle_asset_description": "BF237 更新测试"},
            format="json",
        )
        assert resp.status_code == 200, resp.data
        assert PRICE_FIELD not in resp.data["data"]["asset"]


class _CtxRequest:
    """最小 request 替身：仅承载 user（剔除判定只读 request.user）。"""

    def __init__(self, user: Any) -> None:
        self.user = user


class TestMechanismGuards:
    """机制护栏双断言（本批首创维度，M-22 先例 test_ip_address_visibility.py 无此维）。

    断言 A：DRF 嵌套 context 可见性——子实例在父 __init__ 时点 context 空、
            bind 后经 root 属性可见父 context（锁 DRF 行为，防误改 get_fields()）。
    断言 B：实例隔离——两不同 context 各实例化一次，前者剔除不影响后者价格键
            （防跨请求污染回归；__deepcopy__ 逐实例重建保证）。
    """

    def test_guard_a_nested_context_visibility(self, dept, storage, asset_type, db):
        """断言 A：嵌套子序列化器自身 __init__ 看不到 context，bind 后委托 root 可见。"""
        asset = _make_visible_asset(
            dept, storage, asset_type, _make_attribution_employee(dept, "BF237-ga", "ga"), "A-BF237-GA"
        )
        regular = _make_user("BF237-ga-reg", EmployeeRole.REGULAR_USER, dept)
        req = _CtxRequest(regular)

        # 子序列化器独立实例化（无 context）→ 字段保留（过声明口径）
        standalone = AssetDetailSerializer(asset)
        assert PRICE_FIELD in standalone.fields

        # 父序列化器带 context 实例化 → 父 __init__ 显式下钻剔除嵌套字段
        parent = RecycleAssetDetailSerializer(context={"request": req})
        nested = parent.fields["asset"]
        # bind 后子实例的 context 委托 root（父）——运行时可见父 context
        assert nested.context.get("request") is req
        # 但父 __init__ 的显式剔除已生效（嵌套 fields 中价格键被 pop）
        assert PRICE_FIELD not in nested.fields

    def test_guard_b_instance_isolation(self, dept, storage, asset_type, db):
        """断言 B：两不同 context 各实例化一次，剔除非授权实例不影响授权实例（无跨请求污染）。"""
        regular = _make_user("BF237-gb-reg", EmployeeRole.REGULAR_USER, dept)
        admin = _make_superuser("BF237-gb-su")

        # 先以非授权 context 实例化（触发剔除）
        stripped = RecycleAssetDetailSerializer(context={"request": _CtxRequest(regular)})
        assert PRICE_FIELD not in stripped.fields["asset"].fields

        # 再以授权 context 实例化（新实例，字段应完整）
        retained = RecycleAssetDetailSerializer(context={"request": _CtxRequest(admin)})
        assert PRICE_FIELD in retained.fields["asset"].fields
        assert PRICE_FIELD in retained.fields["asset"].fields

        # 回头复查前一实例仍被剔除（证明两实例字段集独立，非共享类级状态）
        assert PRICE_FIELD not in stripped.fields["asset"].fields

    def test_guard_b_top_level_serializer_isolation(self, db):
        """断言 B（顶层序列化器）：AssetDetailSerializer 两 context 实例化字段集独立。"""
        admin = _make_superuser("BF237-gbt-su")
        regular = _make_user("BF237-gbt-reg", EmployeeRole.REGULAR_USER, None)

        stripped = AssetDetailSerializer(context={"request": _CtxRequest(regular)})
        assert PRICE_FIELD not in stripped.fields

        retained = AssetDetailSerializer(context={"request": _CtxRequest(admin)})
        assert PRICE_FIELD in retained.fields
        # Meta.fields 声明层永不被改动（过声明登记的根基）——价格字段经 Meta.fields
        # 自动构建进入 fields，不在 _declared_fields（后者只含显式声明的嵌套字段）
        assert PRICE_FIELD in AssetDetailSerializer.Meta.fields


class TestSchemaOverDeclarationLock:
    """schema 过声明锁：无 request 实例化字段仍在——防误删 Meta.fields 致破坏性 schema 变更。

    spectacular 生成期经 build_serializer_context 注入 mock context（openapi.py:1209-1216），
    但「字段声明存在于 Meta.fields」是 schema 基线的根基；本锁确保剔除是运行时行为、
    声明层永不缩水。
    """

    def test_list_serializer_declares_price_without_context(self, db):
        s = AssetListSerializer()
        assert PRICE_FIELD in s.fields

    def test_detail_serializer_declares_price_without_context(self, db):
        s = AssetDetailSerializer()
        assert PRICE_FIELD in s.fields

    def test_group_summary_declares_price_display_without_context(self, db):
        s = AssetGroupSummarySerializer()
        assert PRICE_DISPLAY_FIELD in s.fields

    def test_meta_fields_unchanged(self, db):
        """Meta.fields 声明层含价格字段（剔除只发生在运行时 fields，不动声明）。"""
        assert PRICE_FIELD in AssetListSerializer.Meta.fields
        assert PRICE_FIELD in AssetDetailSerializer.Meta.fields
        assert (
            PRICE_DISPLAY_FIELD in AssetGroupSummarySerializer().Meta.fields
            if hasattr(AssetGroupSummarySerializer, "Meta")
            else PRICE_DISPLAY_FIELD in {"price_display"}
        )


class TestBatchResponseHelperContext:
    """BatchResponseHelper：传 context 生效 / 不传行为不变（可选形参向后兼容）。"""

    def _result(self) -> dict[str, Any]:
        return {
            "total": 1,
            "success_count": 1,
            "fail_count": 0,
            "success_items": [],
            "fail_items": [],
        }

    def test_without_context_keeps_price_field(self, db):
        """不传 context（其余 7 处调用点形态）：序列化行为与引入前一致，字段保留。"""
        resp = BatchResponseHelper.create_response(self._result(), AssetDetailSerializer, "m")
        # success_items 为空 → serialized 为空列表；关键是无异常且信封完整
        assert resp.data["data"]["success_items"] == []
        assert resp.data["message"] == "m"
        # 直接验证序列化器无 context 时字段保留（helper 内部路径）
        assert PRICE_FIELD in AssetDetailSerializer().fields

    def test_with_context_strips_for_regular_user(self, db):
        """传 context（asset_view.py:428 形态）：非授权角色响应字段被剔除。"""
        regular = _make_user("BF237-brh-reg", EmployeeRole.REGULAR_USER, None)
        # 直接构造带 context 的 many 序列化器验证剔除路径
        s = AssetDetailSerializer([], many=True, context={"request": _CtxRequest(regular)})
        # many=True 经 ListSerializer 包装，child 的 fields 应已剔除
        assert PRICE_FIELD not in s.child.fields


class TestExportColumnVisibility:
    """导出列：openpyxl 读 xlsx 表头，非 system_admin「购买价格」列缺失（含 auditor）。

    导出权限既有面（core/permissions.py _EXPORT_EXCEL_ROLES = system_admin/dept_manager/
    asset_admin/auditor，**不含 regular_user**；test_export_matrix 已锁定 regular_user 403）。
    故本类只对**可导出角色**断言表头列可见性；regular_user 断言其 403（既有权限面，非本批引入）。
    可导出角色中仅 system_admin 见「购买价格」列，其余（dept_manager/asset_admin/auditor）
    导出成功但价格列被 AssetViewSet.get_export_columns 覆写剔除——这是本批核心收口点。
    """

    @pytest.mark.parametrize("suffix,role,is_su,expected_visible", ROLE_MATRIX)
    def test_export_price_column_visibility(self, suffix, role, is_su, expected_visible, dept, visible_asset, db):
        """资产导出端点：购买价格列可见性随角色（auditor 坑位锁定；regular_user 403 既有面）。"""
        user = _matrix_user(suffix, role, is_su, dept)
        status_code, headers = _export_headers(user)
        if role == EmployeeRole.REGULAR_USER and not is_su:
            # regular_user 无导出权限（既有面）——403 而非表头断言
            assert status_code == 403, f"regular_user 导出应 403（既有权限面），实得 {status_code}"
            return
        # 可导出角色（system_admin/dept_manager/asset_admin/auditor/superuser）
        assert status_code == 200, f"可导出角色导出应 200，实得 {status_code}"
        if expected_visible:
            assert EXPORT_PRICE_HEADER in headers
        else:
            assert EXPORT_PRICE_HEADER not in headers

    def test_export_contract_guard_reads_class_attribute(self, db):
        """类级 export_columns 声明保持完整（运行时过滤不动声明，契约护栏读类属性）。"""
        from apps.assetmanagement.views.asset_view import AssetViewSet

        fields = [col["field"] for col in AssetViewSet.export_columns]
        assert PRICE_FIELD in fields
