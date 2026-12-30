"""P2-04 后端导出端点回归测试。

覆盖:
- DamagedAssetViewSet.get_export_queryset 写死 pending(混入 approved/rejected 时行集只含 pending)
- HardDiskSNViewSet 挂 ExportExcelMixin 后 /export/ 端点可用 + RBAC
- 导出行集与列表口径一致(Damaged: pagination.total 即 pending 行数)

xlsx 断言先例: test_operation_log_export_scope.py(load_workbook 解析内容,非仅状态码)。
"""

import io
from datetime import date, datetime

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from openpyxl import load_workbook
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.assetmanagement.models import Asset, DamagedAsset, HardDiskSN, OutAsset
from apps.assetmanagement.views.asset_view import AssetViewSet
from apps.assetmanagement.views.damaged_asset_view import DamagedAssetViewSet
from apps.assetmanagement.views.hard_disk_sn_view import HardDiskSNViewSet
from apps.assetmanagement.views.out_asset_view import OutAssetViewSet
from apps.authusermanagement.tests.factories import SuperUserFactory
from apps.usermanagement.models import Employee, EmployeeRole
from core.tests import TEST_PASSWORD


User = get_user_model()

pytestmark = pytest.mark.django_db(transaction=True)


def _phone_seq():
    n = 0
    while True:
        n += 1
        yield f"139{n:08d}"


_phones = _phone_seq()


def _make_user(username, role=EmployeeRole.ASSET_ADMIN, department=None):
    user = User.objects.create_user(
        auth_username=username,
        password=TEST_PASSWORD,
        auth_is_staff=(role == EmployeeRole.SYSTEM_ADMIN),
        auth_phone=next(_phones),
    )
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}员工",
        employee_department=department,
        role=role,
        employee_phone=next(_phones),
    )
    return user


def _export_first_column(view_cls, url_name, user, sheet_name):
    """调用导出端点并返回 xlsx 第一列(排除表头)。"""
    url = reverse(url_name)
    request = APIRequestFactory().get(url)
    force_authenticate(request, user=user)
    response = view_cls.as_view({"get": "export_excel"})(request)
    assert response.status_code == 200, getattr(response, "data", response.status_code)
    try:
        payload = b"".join(response.streaming_content)
    finally:
        response.close()
    sheet = load_workbook(io.BytesIO(payload))[sheet_name]
    return {row[0] for row in sheet.iter_rows(min_row=2, max_col=1, values_only=True) if row[0] is not None}


def _export_column_by_header(view_cls, url_name, user, sheet_name, header, query=""):
    """调用导出端点并按表头定位列, 返回该列非空单元格值列表(排除表头)。

    不硬编码列序号: 列序是导出配置的自由, 断言应绑定表头语义(M-04)。
    query 可选: BF-268 HTTP 等值用例需带筛选参数导出(默认空串向后兼容)。
    """
    url = reverse(url_name)
    request = APIRequestFactory().get(f"{url}?{query}" if query else url)
    force_authenticate(request, user=user)
    response = view_cls.as_view({"get": "export_excel"})(request)
    assert response.status_code == 200, getattr(response, "data", response.status_code)
    try:
        payload = b"".join(response.streaming_content)
        total_count = response.headers.get("X-Export-Total-Count")
    finally:
        response.close()
    sheet = load_workbook(io.BytesIO(payload))[sheet_name]
    headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    assert header in headers, f"表头 {header!r} 不在导出列 {headers} 中"
    idx = headers.index(header) + 1
    values = [
        row[0] for row in sheet.iter_rows(min_row=2, min_col=idx, max_col=idx, values_only=True) if row[0] is not None
    ]
    return values, total_count


# --------------------------------------------------------------------------
# Damaged: get_export_queryset 写死 pending
# --------------------------------------------------------------------------


class TestDamagedExportPendingOnly:
    def test_get_export_queryset_filters_pending(self, damaged_asset, asset, employee, storage, asset_type):
        """混入 approved 时导出行集只含 pending(独立资产规避 uq_damaged_asset_active_asset)。"""
        from apps.assetmanagement.models import Asset

        approved_asset = Asset.objects.create(
            asset_code="A-APPROVED-QS",
            asset_name="已审批资产QS",
            asset_purchase_price=888,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="waste",
        )
        approved = DamagedAsset.objects.create(
            asset_recordcode=approved_asset,
            damaged_date="2024-06-02",
            damaged_asset_description="approved行",
            damaged_asset_number=1,
            approval_status="approved",
            approver=employee,
        )
        # BF-262: 统一 opt-in 后 get_export_queryset 走 filter_queryset（依赖 filter_backends
        # 与 self.request.query_params），故须真实 Request——补属性 stub 会掩盖
        # OrderingFilter/SearchFilter 的真实取参行为（校准项 2）。
        viewset = DamagedAssetViewSet()
        viewset.action = "export_excel"
        factory_request = APIRequestFactory().get("/api/v1/damaged-assets/export/")
        force_authenticate(factory_request, user=_make_user("exp-dmg-admin", EmployeeRole.SYSTEM_ADMIN))
        viewset.request = Request(factory_request)
        qs = viewset.get_export_queryset()
        statuses = set(qs.values_list("approval_status", flat=True))
        assert statuses == {"pending"}
        assert approved.recordcode not in {r.recordcode for r in qs}
        assert damaged_asset.recordcode in {r.recordcode for r in qs}

    def test_damaged_export_xlsx_only_pending(self, damaged_asset, asset, employee, storage, asset_type):
        """端到端: 导出 xlsx 行集只含 pending(混入 approved 且用独立资产区分首列)。"""
        from apps.assetmanagement.models import Asset

        approved_asset = Asset.objects.create(
            asset_code="A-APPROVED-EXP",
            asset_name="已审批资产",
            asset_purchase_price=999,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="waste",
        )
        DamagedAsset.objects.create(
            asset_recordcode=approved_asset,
            damaged_date="2024-06-04",
            damaged_asset_description="approved端到端",
            damaged_asset_number=1,
            approval_status="approved",
            approver=employee,
        )
        user = _make_user("exp-dmg-xlsx", EmployeeRole.SYSTEM_ADMIN)
        codes = _export_first_column(DamagedAssetViewSet, "damaged-assets-export-excel", user, "待报废资产")
        assert asset.asset_code in codes
        assert "A-APPROVED-EXP" not in codes

    def test_damaged_export_requires_export_permission(self, damaged_asset):
        """regular_user 无导出权限(CanExportExcel)。"""
        user = _make_user("exp-dmg-regular", EmployeeRole.REGULAR_USER)
        url = reverse("damaged-assets-export-excel")
        request = APIRequestFactory().get(url)
        force_authenticate(request, user=user)
        response = DamagedAssetViewSet.as_view({"get": "export_excel"})(request)
        assert response.status_code == 403


# --------------------------------------------------------------------------
# HardDiskSN: 挂 mixin 后 /export/ 可用
# --------------------------------------------------------------------------


class TestHardDiskSNExport:
    def test_harddisk_export_returns_xlsx(self, asset):
        HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="HD-EXP-001", harddisk_type="SSD")
        user = _make_user("exp-hd-admin", EmployeeRole.SYSTEM_ADMIN)
        codes = _export_first_column(HardDiskSNViewSet, "harddisk-sn-export-excel", user, "硬盘序列号")
        assert "HD-EXP-001" not in codes  # 首列是资产编码,非 SN
        assert asset.asset_code in codes

    def test_harddisk_export_regular_user_403(self, asset):
        HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="HD-EXP-002")
        user = _make_user("exp-hd-regular", EmployeeRole.REGULAR_USER)
        url = reverse("harddisk-sn-export-excel")
        request = APIRequestFactory().get(url)
        force_authenticate(request, user=user)
        response = HardDiskSNViewSet.as_view({"get": "export_excel"})(request)
        assert response.status_code == 403


# --------------------------------------------------------------------------
# M-04: 导出列按表头语义断言(原 field 拼错 damaged_asset_date 致「损坏日期」列恒空)
# --------------------------------------------------------------------------


def test_damaged_export_damaged_date_cell_matches_db(damaged_asset):
    """「损坏日期」列非空且等于库值。

    field 拼错为 damaged_asset_date 时该列恒空: 修复前必红(断言 len==1 失败)。
    """
    user = _make_user("exp-dmg-date", EmployeeRole.SYSTEM_ADMIN)
    values, _total_count = _export_column_by_header(
        DamagedAssetViewSet, "damaged-assets-export-excel", user, "待报废资产", "损坏日期"
    )
    assert len(values) == 1
    got = values[0]
    # openpyxl 写入 date 后回读为 datetime, 归一后再比较
    got_date = got.date() if isinstance(got, datetime) else got
    assert got_date == date(2024, 6, 1)  # conftest damaged_asset 夹具值


# --------------------------------------------------------------------------
# BF-268: HTTP 层精确行集等值（GET list vs GET export 同 query）
# --------------------------------------------------------------------------


class TestDamagedHttpRowSetEquivalence:
    """BF-268 HTTP 等值用例：GET list（带 search）与 GET export（同 query）行集精确等值。

    方案 ①：list results 的 asset_recordcode（pk 字符串）经 Asset.objects.filter(recordcode__in=...)
    批量映射 asset_code，与 xlsx「资产编码」列（表头定位）作集合等值断言；
    附带 X-Export-Total-Count == len(results)。
    """

    def test_damaged_export_search_query_rowset_matches_list(self, damaged_asset, asset, employee, storage, asset_type):
        """search=<资产名片段> → 导出行集 == 列表可见行集（映射后精确等值）。

        DamagedAssetViewSet search_fields=["asset_recordcode__asset_name"]，
        search 命中时列表与导出应同口径。
        BF-268: 用 SuperUserFactory（is_superuser 短路，绕过部门隔离）确保 list 与 export 同可见集。
        """
        su = SuperUserFactory.create(
            auth_username="bf268-dmg-equiv-su", password=TEST_PASSWORD, auth_phone="13800268001"
        )

        # GET list（带 search）
        list_url = reverse("damaged-assets-list")
        list_request = APIRequestFactory().get(f"{list_url}?search={asset.asset_name}")
        force_authenticate(list_request, user=su)
        list_response = DamagedAssetViewSet.as_view({"get": "list"})(list_request)
        assert list_response.status_code == 200
        # 分页器响应形态：{code, message, data: {count, results}}（CustomPageNumberPagination:50-80）
        list_data = list_response.data["data"]
        list_results = list_data.get("results", [])
        assert len(list_results) > 0, "search 命中应非空"

        # 从 list results 提取 asset_recordcode（pk 字符串）并映射 asset_code
        recordcodes = [r["asset_recordcode"] for r in list_results]
        asset_code_map = dict(Asset.objects.filter(recordcode__in=recordcodes).values_list("recordcode", "asset_code"))
        list_asset_codes = {asset_code_map.get(rc) for rc in recordcodes if rc in asset_code_map}

        # GET export（同 query）
        export_values, total_count = _export_column_by_header(
            DamagedAssetViewSet,
            "damaged-assets-export-excel",
            su,
            "待报废资产",
            "资产编码",
            query=f"search={asset.asset_name}",
        )
        export_asset_codes = set(export_values)

        # 精确行集等值
        assert export_asset_codes == list_asset_codes, f"导出行集 {export_asset_codes} != 列表行集 {list_asset_codes}"
        # X-Export-Total-Count == len(results)
        assert total_count == str(len(list_results)), (
            f"X-Export-Total-Count {total_count} != len(results) {len(list_results)}"
        )

    def test_damaged_export_no_query_returns_all_pending(self, damaged_asset, asset, employee, storage, asset_type):
        """无 query → 导出 == pending 全集（基线对照，确保 search 用例的等值非偶然）。"""
        su = SuperUserFactory.create(
            auth_username="bf268-dmg-baseline-su", password=TEST_PASSWORD, auth_phone="13800268002"
        )

        # GET list（无 query）
        list_url = reverse("damaged-assets-list")
        list_request = APIRequestFactory().get(list_url)
        force_authenticate(list_request, user=su)
        list_response = DamagedAssetViewSet.as_view({"get": "list"})(list_request)
        assert list_response.status_code == 200
        # 分页器响应形态：{code, message, data: {count, results}}
        list_results = list_response.data["data"].get("results", [])

        # 映射 asset_code
        recordcodes = [r["asset_recordcode"] for r in list_results]
        asset_code_map = dict(Asset.objects.filter(recordcode__in=recordcodes).values_list("recordcode", "asset_code"))
        list_asset_codes = {asset_code_map.get(rc) for rc in recordcodes if rc in asset_code_map}

        # GET export（无 query）
        export_values, total_count = _export_column_by_header(
            DamagedAssetViewSet, "damaged-assets-export-excel", su, "待报废资产", "资产编码"
        )
        export_asset_codes = set(export_values)

        assert export_asset_codes == list_asset_codes
        assert total_count == str(len(list_results))


# --------------------------------------------------------------------------
# BF-268: OutAsset / Asset 平铺 HTTP 行集等值（手读 keyword 键，避开 recyclable）
# --------------------------------------------------------------------------


class TestOutAssetHttpRowSetEquivalence:
    """BF-268 HTTP 等值用例：GET list（带 keyword）与 GET export（同 query）行集精确等值。

    OutAssetViewSet.get_queryset 手读 ``query_params.get("keyword")``（out_asset_view.py:107），
    非 DRF SearchFilter；导出基集 = 列表行集（含 RBAC 与 keyword 宽口径过滤）。
    避开 recyclable action（:185 读 search，口径不同、非导出路径）。
    """

    def test_outasset_export_keyword_query_rowset_matches_list(self, outasset, asset, user):
        """keyword=<资产名片段> → 导出行集 == 列表可见行集（映射后精确等值）。

        BF-268: 用 SuperUserFactory（is_superuser 短路，绕过部门隔离）确保 list 与 export 同可见集。
        """
        su = SuperUserFactory.create(
            auth_username="bf268-out-equiv-su", password=TEST_PASSWORD, auth_phone="13800268003"
        )

        # GET list（带 keyword）
        list_url = reverse("out-assets-list")
        list_request = APIRequestFactory().get(f"{list_url}?keyword={asset.asset_name}")
        force_authenticate(list_request, user=su)
        list_response = OutAssetViewSet.as_view({"get": "list"})(list_request)
        assert list_response.status_code == 200
        list_data = list_response.data["data"]
        list_results = list_data.get("results", [])
        assert len(list_results) > 0, "keyword 命中应非空"

        # 从 list results 提取 recordcode（OutAsset pk）
        recordcodes = [r["recordcode"] for r in list_results]
        # 映射 asset_code（经 asset_recordcode 外键）
        out_qs = OutAsset.objects.filter(recordcode__in=recordcodes).select_related("asset_recordcode")
        list_asset_codes = {oa.asset_recordcode.asset_code for oa in out_qs}

        # GET export（同 query）
        export_values, total_count = _export_column_by_header(
            OutAssetViewSet,
            "out-assets-export-excel",
            su,
            "出库记录",
            "资产编码",
            query=f"keyword={asset.asset_name}",
        )
        export_asset_codes = set(export_values)

        # 精确行集等值
        assert export_asset_codes == list_asset_codes, (
            f"导出行集 {export_asset_codes} != 列表行集 {list_asset_codes}"
        )
        # X-Export-Total-Count == len(results)
        assert total_count == str(len(list_results)), (
            f"X-Export-Total-Count {total_count} != len(results) {len(list_results)}"
        )


class TestAssetHttpRowSetEquivalence:
    """BF-268 HTTP 等值用例：GET list（带 keyword）与 GET export（同 query）行集精确等值。

    AssetViewSet.get_queryset 手读 ``request.GET.get("keyword")``（asset_view.py:151），
    非 DRF SearchFilter（filter_backends 无 SearchFilter）；导出基集 = 列表行集
    （含 RBAC 与 keyword 宽口径过滤）∩ 分组 10 键筛选。
    """

    def test_asset_export_keyword_query_rowset_matches_list(self, asset, employee, storage, asset_type):
        """keyword=<资产名片段> → 导出行集 == 列表可见行集（asset_code 直接等值）。

        BF-268: 用 SuperUserFactory（is_superuser 短路，绕过部门隔离）确保 list 与 export 同可见集。
        """
        su = SuperUserFactory.create(
            auth_username="bf268-asset-equiv-su", password=TEST_PASSWORD, auth_phone="13800268004"
        )

        # GET list（带 keyword）
        list_url = reverse("assets-list")
        list_request = APIRequestFactory().get(f"{list_url}?keyword={asset.asset_name}")
        force_authenticate(list_request, user=su)
        list_response = AssetViewSet.as_view({"get": "list"})(list_request)
        assert list_response.status_code == 0 or list_response.status_code == 200, (
            f"list 响应状态码 {list_response.status_code}"
        )
        list_data = list_response.data["data"]
        list_results = list_data.get("results", [])
        assert len(list_results) > 0, "keyword 命中应非空"

        # Asset 列表直接含 asset_code（无需映射）
        list_asset_codes = {r["asset_code"] for r in list_results}

        # GET export（同 query）
        export_values, total_count = _export_column_by_header(
            AssetViewSet,
            "assets-export-excel",
            su,
            "资产列表",
            "资产编码",
            query=f"keyword={asset.asset_name}",
        )
        export_asset_codes = set(export_values)

        # 精确行集等值
        assert export_asset_codes == list_asset_codes, (
            f"导出行集 {export_asset_codes} != 列表行集 {list_asset_codes}"
        )
        # X-Export-Total-Count == len(results)
        assert total_count == str(len(list_results)), (
            f"X-Export-Total-Count {total_count} != len(results) {len(list_results)}"
        )
