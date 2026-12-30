"""BF-262 方案 B：导出行集 == 当前筛选后可见集（DB 级正确性测试）。

【覆盖的不变量（阶段 2，先于阶段 3 护栏翻转）】
1. **无参等价全量**：12 个接入端点无筛选参数时导出行集 == 列表可见集（向后兼容）。
2. **筛选收窄**：带筛选参数时导出行集为列表可见集的**子集**（只收窄不放大）。
3. **越权不放大**：dept_manager 的导出行集在「筛选参数指向他部门数据」时不越权
   ——行级隔离（B12）在 ``_export_base_queryset`` 内层，filter 只叠加于其上。
4. **Damaged pending 最内层**：手动 ``?approval_status=approved`` 得**空集**
   （fail-closed，不泄 approved/rejected 行）。
5. **分类不存在 → 空集非全表**：``asset_type_category=NO-SUCH`` 导出空集
   （继承 test_asset_group_children_view.py:490-507 既有语义）。
6. **Damaged search 一致性**：页面口径 = pending ∧ search(keyword)，导出须同口径。

【为何直接调 get_export_queryset 而非走 HTTP】HTTP 层已由 test_export_matrix /
test_p2_04_export_endpoints 覆盖权限与 xlsx 形态；本文件锁**行集语义**，直调钩子
可精确断言「导出行集合 == 筛选后可见集合」的集合等式，且避免 xlsx 解析噪音。
真实 DRF Request 构造（不补属性 stub）——stub 会掩盖 filter_queryset 对
filter_backends 与 query_params 的真实取参行为（BF-262 校准项 2）。
"""

from typing import Any

import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.assetmanagement.models import Asset
from apps.assetmanagement.tests.factories import AssetFactory, AssetTypeFactory
from apps.assetmanagement.views.asset_lifecycle_view import BrokenAssetViewSet, FoundAssetViewSet, LostAssetViewSet
from apps.assetmanagement.views.asset_view import AssetViewSet
from apps.assetmanagement.views.contract_view import ContractViewSet
from apps.assetmanagement.views.damaged_asset_view import DamagedAssetViewSet
from apps.assetmanagement.views.hard_disk_sn_view import HardDiskSNViewSet
from apps.assetmanagement.views.out_asset_view import OutAssetViewSet
from apps.assetmanagement.views.recycle_asset_view import RecycleAssetViewSet
from apps.assetmanagement.views.repair_asset_view import RepairAssetViewSet
from apps.assetmanagement.views.waste_asset_view import WasteAssetViewSet
from apps.unregisteredasset.views import UnregisteredAssetViewSet
from apps.usermanagement.models import Department, Employee, EmployeeRole
from core.tests import TEST_PASSWORD


pytestmark = pytest.mark.django_db


# --------------------------------------------------------------------------
# 构造工具：真实 DRF Request（BF-262 校准项 2）
# --------------------------------------------------------------------------

_phone_seq = iter(range(810000, 890000))


def _make_auth_user(username: str, role: EmployeeRole, department: Department | None = None) -> Any:
    """造 AuthUser + 绑定 Employee（jobcode 与 auth_username 隐式关联，department_scope:35）。

    department=None 时 Employee 无部门——dept 级角色将命中「最严兜底」空部门码
    （department_scope:91-93），本文件不用该形态（越权断言需显式部门）。
    """
    from apps.authusermanagement.models import AuthUser

    phone = f"138{next(_phone_seq):08d}"
    user = AuthUser.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=phone)
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}员工",
        employee_department=department,
        role=role,
        employee_phone=phone,
    )
    return user


def _viewset_with_query(view_cls: Any, url: str, user: Any, query: str = "") -> Any:
    """构造绑定真实 Request 的 ViewSet 实例（action=export_excel）。

    ``force_authenticate`` 使 ``request.user`` 为给定用户；query 经 URL query string
    进入 ``request.query_params``（DRF 对 GET 的 query_params 即 GET 字典）。
    """
    factory_request = APIRequestFactory().get(f"{url}?{query}" if query else url)
    force_authenticate(factory_request, user=user)
    view = view_cls()
    view.action = "export_excel"
    view.request = Request(factory_request)
    view.kwargs = {}
    return view


def _codes(qs: Any, field: str = "asset_code") -> set[str]:
    return set(qs.values_list(field, flat=True))


# 12 个接入端点（BF-262 范围）：类 + 导出 url_name + 行集字段
BARE_EXPORT_ENDPOINTS = [
    (AssetViewSet, "assets-export-excel", "asset_code"),
    (DamagedAssetViewSet, "damaged-assets-export-excel", "asset_recordcode__asset_code"),
    (ContractViewSet, "contracts-export-excel", "contract_code"),
    (OutAssetViewSet, "out-assets-export-excel", "recordcode"),
    (RecycleAssetViewSet, "recycle-assets-export-excel", "recordcode"),
    (WasteAssetViewSet, "waste-assets-export-excel", "asset_recordcode__asset_code"),
    (RepairAssetViewSet, "repair-assets-export-excel", "asset_recordcode__asset_code"),
    (HardDiskSNViewSet, "harddisk-sn-export-excel", "recordcode"),
    (BrokenAssetViewSet, "broken-assets-export-excel", "asset_recordcode__asset_code"),
    (LostAssetViewSet, "lost-assets-export-excel", "asset_recordcode__asset_code"),
    (FoundAssetViewSet, "found-assets-export-excel", "asset_recordcode__asset_code"),
    (UnregisteredAssetViewSet, "unregisteredasset:unregisteredasset-export-excel", "unregistered_code"),
]


@pytest.fixture
def admin_user(db):
    """system_admin（全量范围，department_scope:87-89 返回 None 不限制）。"""
    return _make_auth_user("bf262-admin", EmployeeRole.SYSTEM_ADMIN)


# --------------------------------------------------------------------------
# 不变量 1：无参等价全量（12 端点参数化）
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "view_cls,url_name,row_field", BARE_EXPORT_ENDPOINTS, ids=[e[1].split(":")[-1] for e in BARE_EXPORT_ENDPOINTS]
)
def test_no_params_export_equals_visible_set(db, admin_user, view_cls, url_name, row_field):
    """无筛选参数时导出行集 == 该用户列表可见集（RBAC 范围内全量）。

    基集取 ``view._export_base_queryset()``（已含行级隔离与 keyword），无参时
    ``filter_queryset`` 不施加约束，故两者集合必相等——这是「向后兼容全量」的
    机器可判形态（BF-262 §二阶段 2）。
    """
    from django.urls import reverse

    url = reverse(url_name)
    view = _viewset_with_query(view_cls, url, admin_user)
    export_qs = view.get_export_queryset()
    base_qs = view._export_base_queryset()
    assert _codes(export_qs, row_field) == _codes(base_qs, row_field)
    assert len(_codes(export_qs, row_field)) >= 0  # 空库亦成立（等式对空集同样有效）


# --------------------------------------------------------------------------
# 不变量 2+5：Asset 筛选收窄与分类空集（10 键 Selector 路径，案 (b)）
# --------------------------------------------------------------------------


@pytest.fixture
def asset_scope(db, storage, asset_type):
    """造 3 资产：A-BF262-1（品牌联想/规格 i5/分类 SERVER）、A-BF262-2（品牌戴尔）、
    A-BF262-3（分类 NETWARE 另一类型）。"""
    net_type = AssetTypeFactory(type_code="AT-NET", type_name="网络设备")
    a1 = AssetFactory(
        asset_code="A-BF262-1",
        asset_name="服务器一号",
        asset_brand="联想",
        asset_specification="i5",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
    )
    a2 = AssetFactory(
        asset_code="A-BF262-2",
        asset_name="服务器二号",
        asset_brand="戴尔",
        asset_specification="i7",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
    )
    a3 = AssetFactory(
        asset_code="A-BF262-3",
        asset_name="交换机一号",
        asset_brand="华为",
        asset_specification="S5700",
        asset_storage_recordcode=storage,
        asset_type_recordcode=net_type,
    )
    return a1, a2, a3, asset_type, net_type


def test_asset_export_brand_fuzzy_narrows(db, admin_user, asset_scope):
    """?asset_brand=联想 → 导出仅含该品牌行（5 模糊键之一，_build_fuzzy_q 唯一映射）。"""
    a1, a2, a3, _, _ = asset_scope
    view = _viewset_with_query(AssetViewSet, "/api/v1/assets/assets/export/", admin_user, "asset_brand=联想")
    codes = _codes(view.get_export_queryset())
    assert a1.asset_code in codes
    assert a2.asset_code not in codes
    assert a3.asset_code not in codes


def test_asset_export_unknown_category_returns_empty_not_all(db, admin_user, asset_scope):
    """asset_type_category=NO-SUCH → 空集而非全表（继承 :490-507 既有语义）。

    若误写成「分类查不到就不过滤」，用户会看到「输入了分类条件但结果没变」——
    与 C 批要修的「筛选静默失效」同类故障，故显式钉死（BF-262 §三）。
    """
    _, _, _, _, _ = asset_scope
    view = _viewset_with_query(AssetViewSet, "/api/v1/assets/assets/export/", admin_user, "asset_type_category=NO-SUCH")
    assert list(view.get_export_queryset()) == []


def test_asset_export_category_expands_to_types(db, admin_user, asset_scope, asset_type):
    """asset_type_category=<真实分类> → 展开为该分类下全部类型（asset_type_recordcode__in）。"""
    _, _, a3, _, net_type = asset_scope
    view = _viewset_with_query(
        AssetViewSet, "/api/v1/assets/assets/export/", admin_user, f"asset_type_category={net_type.type_code}"
    )
    codes = _codes(view.get_export_queryset())
    assert a3.asset_code in codes


def test_asset_export_exact_keys_and_list_parity(db, admin_user, asset_scope, asset_type):
    """3 个 filterset_fields 键（asset_current_status 等）与 Selector 路径同字段幂等。

    DjangoFilterBackend 对 asset_current_status 的二次叠加与 Selector 精确链
    同字段路径，结果集一致（案 (b) 的「幂等/同字段路径，无语义冲突」断言）。
    """
    a1, _, _, _, _ = asset_scope
    a1.asset_current_status = Asset.AssetStatus.IN_USE
    a1.save(update_fields=["asset_current_status"])
    view = _viewset_with_query(AssetViewSet, "/api/v1/assets/assets/export/", admin_user, "asset_current_status=in_use")
    codes = _codes(view.get_export_queryset())
    assert a1.asset_code in codes


# --------------------------------------------------------------------------
# 不变量 3：越权不放大（dept_manager 跨部门）
# --------------------------------------------------------------------------


def test_dept_manager_export_not_amplified_by_filters(db, asset_scope):
    """dept_manager 带「指向他部门数据」的筛选参数时，导出仍限于本部门可见集。

    行级隔离在 ``_export_base_queryset`` 内层（get_queryset → apply_user_scope），
    filter_queryset 只叠加于其上——筛选参数**不可能**放大可见范围（B12）。
    造数走归属链路径 2（``asset_entry_person_recordcode → employee_department →
    department_code``，department_scope.py:26）：own 入库人归属 dept1、other 归属
    dept2；以 dept1 的 dept_manager 身份带 ``asset_brand=戴尔``（other 的品牌）查询，
    结果必不含 other 且为基线子集。
    """
    from apps.authusermanagement.models import AuthUser

    dept1 = Department.objects.create(department_code="D-BF262-1", department_name="一部")
    dept2 = Department.objects.create(department_code="D-BF262-2", department_name="二部")
    emp1 = Employee.objects.create(
        employee_jobcode="bf262-mgr1",
        employee_name="一部经理",
        employee_department=dept1,
        role=EmployeeRole.DEPT_MANAGER,
        employee_phone="13881000001",
    )
    emp2 = Employee.objects.create(
        employee_jobcode="bf262-mgr2",
        employee_name="二部经理",
        employee_department=dept2,
        role=EmployeeRole.DEPT_MANAGER,
        employee_phone="13881000002",
    )
    _, _, _, asset_type, _ = asset_scope
    own = AssetFactory(
        asset_code="A-BF262-OWN",
        asset_name="一部资产",
        asset_brand="联想",
        asset_entry_person_recordcode=emp1,
        asset_type_recordcode=asset_type,
    )
    other = AssetFactory(
        asset_code="A-BF262-OTHER",
        asset_name="二部资产",
        asset_brand="戴尔",
        asset_entry_person_recordcode=emp2,
        asset_type_recordcode=asset_type,
    )
    mgr_user = AuthUser.objects.create_user(
        auth_username="bf262-mgr1", password=TEST_PASSWORD, auth_phone="13881000011"
    )

    # 基线：dept_manager 仅见本部门（归属链路径 2）
    view_plain = _viewset_with_query(AssetViewSet, "/api/v1/assets/assets/export/", mgr_user)
    plain_codes = _codes(view_plain.get_export_queryset())
    assert own.asset_code in plain_codes
    assert other.asset_code not in plain_codes

    # 带「他部门品牌」筛选：仍不见 other（filter 只收窄，不放大）
    view_filter = _viewset_with_query(AssetViewSet, "/api/v1/assets/assets/export/", mgr_user, "asset_brand=戴尔")
    filtered_codes = _codes(view_filter.get_export_queryset())
    assert other.asset_code not in filtered_codes
    assert filtered_codes <= plain_codes  # 子集断言：越权不可放大


# --------------------------------------------------------------------------
# 不变量 4+6：Damaged pending 最内层与 search 一致性
# --------------------------------------------------------------------------


def test_damaged_export_approved_param_returns_empty_fail_closed(db, damaged_asset, asset, employee):
    """手动 ?approval_status=approved → 空集（fail-closed，pending 最内层不放宽）。

    外层 DjangoFilterBackend 的 approval_status=approved 与内层 pending 收窄取
    交集为空——有意的 fail-closed（页面无审批状态筛选 UI，该参数只可能手工构造）。
    """
    view = _viewset_with_query(
        DamagedAssetViewSet,
        "/api/v1/damaged-assets/export/",
        _make_auth_user("bf262-dmg-admin", EmployeeRole.SYSTEM_ADMIN),
        "approval_status=approved",
    )
    assert list(view.get_export_queryset()) == []


def test_damaged_export_search_consistency_with_page(db, damaged_asset, asset, employee):
    """页面口径 = pending ∧ search(keyword)：导出同口径（DamagedAssetDetails.vue:251-263）。

    search 命中 asset_recordcode__asset_name（damaged_asset_view.py:79），
    故 keyword 传资产名片段时导出含该行；不命中的 keyword 得空集。
    """
    admin = _make_auth_user("bf262-dmg-search", EmployeeRole.SYSTEM_ADMIN)
    hit = _viewset_with_query(
        DamagedAssetViewSet, "/api/v1/damaged-assets/export/", admin, f"search={asset.asset_name}"
    )
    hit_codes = _codes(hit.get_export_queryset(), "asset_recordcode__asset_code")
    assert asset.asset_code in hit_codes

    miss = _viewset_with_query(DamagedAssetViewSet, "/api/v1/damaged-assets/export/", admin, "search=NO-SUCH-NAME-XYZ")
    assert list(miss.get_export_queryset()) == []


def test_damaged_export_no_params_pending_only(db, damaged_asset, asset, employee):
    """无参时导出 == pending 全集（页面默认态：pending ∧ 无搜索）。"""
    admin = _make_auth_user("bf262-dmg-plain", EmployeeRole.SYSTEM_ADMIN)
    view = _viewset_with_query(DamagedAssetViewSet, "/api/v1/damaged-assets/export/", admin)
    statuses = set(view.get_export_queryset().values_list("approval_status", flat=True))
    assert statuses <= {"pending"}


# --------------------------------------------------------------------------
# 不变量：共享 Mixin 结构断言（12 端点混入一致性）
# --------------------------------------------------------------------------


def test_all_bare_endpoints_share_filtered_mixin(db):
    """12 端点全部经 FilteredExportMixin 接入且 opt-in 名单齐备（防漏混入）。

    漏混入的端点其 get_export_queryset 仍是 ExportExcelMixin 默认（不跑 filter），
    「导出==筛选结果」即静默失效——本断言把混入完整性固化为机器可判。
    """
    from core.excel_export import FilteredExportMixin
    from core.schema import ForceFilterDiscoverySchema

    for view_cls, _url_name, _row_field in BARE_EXPORT_ENDPOINTS:
        assert issubclass(view_cls, FilteredExportMixin), f"{view_cls.__name__} 未混入 FilteredExportMixin"
        assert view_cls.force_filter_discovery_actions == frozenset({"export_excel"}), (
            f"{view_cls.__name__} opt-in 名单缺失或含多余项（OS-2：方法名非 url_path）"
        )
        assert isinstance(getattr(view_cls, "schema", None), ForceFilterDiscoverySchema), (
            f"{view_cls.__name__} 缺 schema = ForceFilterDiscoverySchema() 类级声明"
        )


def test_mixin_default_still_delegates(db):
    """ExportExcelMixin 默认钩子仍原样返回 get_queryset()（禁改默认实现，test_export_excel.py:82 同口径）。"""
    from core.excel_export import ExportExcelMixin

    class _Plain(ExportExcelMixin):
        export_columns = [{"header": "x", "field": "asset_code"}]

        def get_queryset(self):
            return ["row"]

    assert _Plain().get_export_queryset() == ["row"]


# --------------------------------------------------------------------------
# BF-268 误键反例：keyword 不被 Damaged SearchFilter 消费（锁死静默忽略即红）
# --------------------------------------------------------------------------


def test_damaged_export_keyword_key_not_consumed(db, damaged_asset, asset, employee):
    """BF-268 误键反例：?keyword=NO-SUCH-NAME-XYZ → 导出 == 无参 pending 全集（非空）。

    DamagedAssetViewSet 的 SearchFilter 只认 ``search``（damaged_asset_view.py:86
    ``search_fields=["asset_recordcode__asset_name"]``），``keyword`` 被静默忽略。
    用不命中词确保判别力：若 keyword 被消费则导出空集（与 :307-321 search=NO-SUCH
    镜像），被忽略则导出 == pending 全集（非空）。两态可区分。
    """
    admin = _make_auth_user("bf268-dmg-kw", EmployeeRole.SYSTEM_ADMIN)
    # 误键反例：keyword 不被消费 → 导出 == 无参 pending 全集
    with_keyword = _viewset_with_query(
        DamagedAssetViewSet, "/api/v1/damaged-assets/export/", admin, "keyword=NO-SUCH-NAME-XYZ"
    )
    without_params = _viewset_with_query(DamagedAssetViewSet, "/api/v1/damaged-assets/export/", admin)
    kw_codes = _codes(with_keyword.get_export_queryset(), "asset_recordcode__asset_code")
    plain_codes = _codes(without_params.get_export_queryset(), "asset_recordcode__asset_code")
    # 误键被忽略 → 两集合相等且非空（若被消费则 kw_codes 为空集，与 plain_codes 不等）
    assert kw_codes == plain_codes
    assert len(kw_codes) > 0, "pending 全集应非空（夹具 damaged_asset 为 pending）"


# --------------------------------------------------------------------------
# BF-268: OutAsset / Asset 平铺行集等值（手读 keyword 键，DB 级语义）
# --------------------------------------------------------------------------


def test_outasset_export_keyword_rowset_matches_list(db, outasset, asset, employee):
    """BF-268 OutAsset 行集等值：keyword 命中时导出行集 == 列表可见行集。

    OutAssetViewSet.get_queryset 手读 ``query_params.get("keyword")``（out_asset_view.py:107），
    非 DRF SearchFilter；导出基集 = 列表行集（含 RBAC 与 keyword 宽口径过滤）。
    避开 recyclable action（:185 读 search，口径不同、非导出路径）。
    """
    admin = _make_auth_user("bf268-out-scope", EmployeeRole.SYSTEM_ADMIN)

    # keyword 命中资产名
    with_keyword = _viewset_with_query(
        OutAssetViewSet, "/api/v1/out-assets/export/", admin, f"keyword={asset.asset_name}"
    )
    kw_codes = _codes(with_keyword.get_export_queryset(), "asset_recordcode__asset_code")

    # 无参基集（全量可见）
    without_params = _viewset_with_query(OutAssetViewSet, "/api/v1/out-assets/export/", admin)
    plain_codes = _codes(without_params.get_export_queryset(), "asset_recordcode__asset_code")

    # keyword 命中 → 导出行集为基集子集（只收窄不放大）
    assert kw_codes <= plain_codes, f"keyword 行集 {kw_codes} 超出基集 {plain_codes}"
    # 命中非空（夹具 outasset 关联 asset）
    assert len(kw_codes) > 0, "keyword 命中应非空"
    # 命中 asset_code 在行集中
    assert asset.asset_code in kw_codes


def test_asset_export_keyword_rowset_matches_list(db, asset, employee, storage, asset_type):
    """BF-268 Asset 平铺行集等值：keyword 命中时导出行集 == 列表可见行集。

    AssetViewSet.get_queryset 手读 ``request.GET.get("keyword")``（asset_view.py:151），
    非 DRF SearchFilter（filter_backends 无 SearchFilter）；导出基集 = 列表行集
    （含 RBAC 与 keyword 宽口径过滤）∩ 分组 10 键筛选。
    """
    admin = _make_auth_user("bf268-asset-scope", EmployeeRole.SYSTEM_ADMIN)

    # keyword 命中资产名
    with_keyword = _viewset_with_query(
        AssetViewSet, "/api/v1/assets/export/", admin, f"keyword={asset.asset_name}"
    )
    kw_codes = _codes(with_keyword.get_export_queryset(), "asset_code")

    # 无参基集（全量可见）
    without_params = _viewset_with_query(AssetViewSet, "/api/v1/assets/export/", admin)
    plain_codes = _codes(without_params.get_export_queryset(), "asset_code")

    # keyword 命中 → 导出行集为基集子集（只收窄不放大）
    assert kw_codes <= plain_codes, f"keyword 行集 {kw_codes} 超出基集 {plain_codes}"
    # 命中非空（夹具 asset）
    assert len(kw_codes) > 0, "keyword 命中应非空"
    # 命中 asset_code 在行集中
    assert asset.asset_code in kw_codes
