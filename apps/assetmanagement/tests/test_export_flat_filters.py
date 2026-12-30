"""BF-274 批次 B：平铺组合筛选导出对称（delta 6 键，导出 ⊆ combine_search 列表行集）。

【缺陷】平铺 SearchBar 的 `asset_contract`（合同编码模糊，useAssetListConfig.ts:93）经
combine_search 收窄列表后，导出端 `AssetGroupQuerySerializer` 仅声明精确 `contract_code`
（asset_grouped_serializers.py:104），`asset_contract` 被 DRF 静默丢弃 → 导出多出本应
被筛掉的行。同类漏键共 6 个 delta（(FIELD ∪ EXACT ∪ {STATUS_IN}) − SUMMARY_FILTER_PATHS）：
asset_contract / asset_storage_name / asset_type / asset_storage / asset_contract_code /
asset_current_status__in。

【覆盖点】
1. 6 个 delta 键逐一收窄导出行集（DB 级 get_export_queryset）；
2. HTTP 级行集等值：GET combine_search（同 query）vs GET export xlsx + X-Export-Total-Count；
3. `asset_current_status__in` 全非法 → fail-closed 空集；
4. `no_contract=true` 与 `asset_contract` 同传 → 自然空集（合同哨兵 ∩ 编码模糊）；
5. 分组 10 键回归：`contract_code` 精确 / `asset_name` 模糊语义不变；
6. description 原文锁定（OS-5 文档==运行时）。

【禁区】不触 AssetGroupQuerySerializer / SUMMARY_FUZZY_FILTER_KEYS（分组契约面）。
"""

import io

import pytest
from django.urls import reverse
from openpyxl import load_workbook
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.assetmanagement.tests.factories import (
    AssetFactory,
    AssetTypeFactory,
    ContractFactory,
    StorageFactory,
)
from apps.assetmanagement.views.asset_view import AssetViewSet
from apps.authusermanagement.tests.factories import SuperUserFactory
from core.tests import TEST_PASSWORD


pytestmark = pytest.mark.django_db


def _export_codes(user, query: str = "", field: str = "asset_code") -> set[str]:
    """DB 级导出行集（get_export_queryset，FilteredExportMixin 不变量 1）。"""
    request = APIRequestFactory().get(
        f"/api/v1/assets/assets/export/?{query}" if query else "/api/v1/assets/assets/export/"
    )
    force_authenticate(request, user=user)
    view = AssetViewSet()
    view.action = "export_excel"
    from rest_framework.request import Request

    view.request = Request(request)
    view.kwargs = {}
    return set(view.get_export_queryset().values_list(field, flat=True))


def _http_export_asset_codes(user, query: str) -> tuple[set[str], str | None]:
    """HTTP 级导出：xlsx「资产编码」列集合 + X-Export-Total-Count 头。"""
    url = reverse("assets-export-excel")
    request = APIRequestFactory().get(f"{url}?{query}" if query else url)
    force_authenticate(request, user=user)
    response = AssetViewSet.as_view({"get": "export_excel"})(request)
    assert response.status_code == 200, getattr(response, "data", response.status_code)
    try:
        payload = b"".join(response.streaming_content)
        total_count = response.headers.get("X-Export-Total-Count")
    finally:
        response.close()
    sheet = load_workbook(io.BytesIO(payload))["资产列表"]
    headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    assert "资产编码" in headers, f"表头缺「资产编码」: {headers}"
    idx = headers.index("资产编码") + 1
    values = {
        row[0] for row in sheet.iter_rows(min_row=2, min_col=idx, max_col=idx, values_only=True) if row[0] is not None
    }
    return values, total_count


def _http_combine_search_asset_codes(user, query: str) -> set[str]:
    """HTTP 级列表（combine_search，平铺多参数搜索路径）。"""
    url = reverse("assets-combine-search")
    request = APIRequestFactory().get(f"{url}?{query}")
    force_authenticate(request, user=user)
    response = AssetViewSet.as_view({"get": "combine_search"})(request)
    assert response.status_code == 200, getattr(response, "data", response.status_code)
    data = response.data["data"] if isinstance(response.data, dict) and "data" in response.data else response.data
    results = data.get("results", data if isinstance(data, list) else [])
    return {r["asset_code"] for r in results}


@pytest.fixture
def su(db):
    """is_superuser 短路部门隔离（BF-268 同型），保证 list 与 export 同可见集。"""
    return SuperUserFactory.create(auth_username="bf274-flat-su", password=TEST_PASSWORD, auth_phone="13800267401")


@pytest.fixture
def flat_world(su):
    """两份合同/仓库/资产的世界：一份应被 delta 键筛掉，一份应保留。

    ⚠️ token 互不为子串（icontains 判别力）：曾用「命中/未命中」前缀命名，
    「未命中资产」内含「命中资产」子串 → icontains 双命中，断言假红（CT-4 校准）。
    """
    contract_hit = ContractFactory.create(contract_code="CT274AAA", contract_name="甲合同")
    contract_miss = ContractFactory.create(contract_code="CT274BBB", contract_name="乙合同")
    storage_hit = StorageFactory.create(storage_code="ST274AAA", storage_name="甲仓库")
    storage_miss = StorageFactory.create(storage_code="ST274BBB", storage_name="乙仓库")
    type_hit = AssetTypeFactory.create(type_code="TP274AAA", type_name="甲分类")
    type_miss = AssetTypeFactory.create(type_code="TP274BBB", type_name="乙分类")

    hit = AssetFactory.create(
        asset_code="AS274AAA",
        asset_name="甲资产",
        asset_contract_recordcode=contract_hit,
        asset_storage_recordcode=storage_hit,
        asset_type_recordcode=type_hit,
        asset_current_status="in_use",
    )
    miss = AssetFactory.create(
        asset_code="AS274BBB",
        asset_name="乙资产",
        asset_contract_recordcode=contract_miss,
        asset_storage_recordcode=storage_miss,
        asset_type_recordcode=type_miss,
        asset_current_status="in_store",
    )
    return {
        "hit": hit,
        "miss": miss,
        "contract_hit": contract_hit,
        "contract_miss": contract_miss,
        "storage_hit": storage_hit,
        "storage_miss": storage_miss,
        "type_hit": type_hit,
        "type_miss": type_miss,
    }


# --------------------------------------------------------------------------
# 1. 6 个 delta 键逐一收窄（DB 级）
# --------------------------------------------------------------------------


def test_delta_asset_contract_fuzzy_narrows_export(su, flat_world):
    """asset_contract（合同编码模糊）：前缀命中 → 只导出 hit。"""
    codes = _export_codes(su, "asset_contract=CT274AAA")
    assert codes == {"AS274AAA"}, f"asset_contract 未收窄: {codes}"


def test_delta_asset_storage_name_fuzzy_narrows_export(su, flat_world):
    """asset_storage_name（仓库名称模糊）：命中仓库名 → 只导出 hit。"""
    codes = _export_codes(su, "asset_storage_name=甲仓库")
    assert codes == {"AS274AAA"}, f"asset_storage_name 未收窄: {codes}"


def test_delta_asset_type_exact_narrows_export(su, flat_world):
    """asset_type（类型 recordcode/type_code 双尝试精确）：type_code 命中 → 只导出 hit。"""
    codes = _export_codes(su, "asset_type=TP274AAA")
    assert codes == {"AS274AAA"}, f"asset_type 未收窄: {codes}"


def test_delta_asset_storage_exact_narrows_export(su, flat_world):
    """asset_storage（仓库编码精确 → recordcode 转换）：storage_code 命中 → 只导出 hit。"""
    codes = _export_codes(su, "asset_storage=ST274AAA")
    assert codes == {"AS274AAA"}, f"asset_storage 未收窄: {codes}"


def test_delta_asset_contract_code_exact_narrows_export(su, flat_world):
    """asset_contract_code（合同编码精确 → recordcode 转换）：contract_code 命中 → 只导出 hit。"""
    codes = _export_codes(su, "asset_contract_code=CT274AAA")
    assert codes == {"AS274AAA"}, f"asset_contract_code 未收窄: {codes}"


def test_delta_status_in_narrows_export(su, flat_world):
    """asset_current_status__in（多状态逗号列表）：in_use → 只导出 hit。"""
    codes = _export_codes(su, "asset_current_status__in=in_use")
    assert codes == {"AS274AAA"}, f"asset_current_status__in 未收窄: {codes}"


# --------------------------------------------------------------------------
# 2. HTTP 级行集等值 + X-Export-Total-Count
# --------------------------------------------------------------------------


def test_http_export_rowset_matches_combine_search(su, flat_world):
    """GET combine_search(?asset_contract=...) 行集 == GET export(同 query) 行集。

    平铺组合搜索与导出取参同源（getCurrentFilterParams），本例锁 HTTP 级精确等值 +
    X-Export-Total-Count == len(results)（BF-268 :321 同构）。
    """
    query = "asset_contract=CT274AAA"
    list_codes = _http_combine_search_asset_codes(su, query)
    export_codes, total_count = _http_export_asset_codes(su, query)

    assert list_codes == {"AS274AAA"}, f"combine_search 行集异常: {list_codes}"
    assert export_codes == list_codes, f"导出行集 {export_codes} != 列表行集 {list_codes}"
    assert total_count == str(len(list_codes)), f"X-Export-Total-Count {total_count} != {len(list_codes)}"


# --------------------------------------------------------------------------
# 3. fail-closed 语义
# --------------------------------------------------------------------------


def test_status_in_all_invalid_fail_closed_empty(su, flat_world):
    """asset_current_status__in 全非法 → 空集（不退化全量，combine_search_params fail-closed）。"""
    codes = _export_codes(su, "asset_current_status__in=not_a_status,also_bad")
    assert codes == set(), f"全非法 __in 应空集: {codes}"


def test_no_contract_with_asset_contract_naturally_empty(su, flat_world):
    """no_contract=true 与 asset_contract 同传 → 自然空集（哨兵组 ∩ 编码模糊不可能同时成立）。"""
    codes = _export_codes(su, "no_contract=true&asset_contract=CT274AAA")
    assert codes == set(), f"no_contract+asset_contract 应空集: {codes}"


# --------------------------------------------------------------------------
# 4. 分组 10 键回归（语义不变）
# --------------------------------------------------------------------------


def test_grouped_contract_code_exact_still_applies(su, flat_world):
    """contract_code（分组侧精确，CONTRACT_CODE_PATH）语义不变：命中 → 只导出 hit。"""
    codes = _export_codes(su, "contract_code=CT274AAA")
    assert codes == {"AS274AAA"}, f"contract_code 回归失败: {codes}"


def test_grouped_asset_name_fuzzy_still_applies(su, flat_world):
    """asset_name（分组侧模糊）语义不变：命中 → 只导出 hit。"""
    codes = _export_codes(su, "asset_name=甲资产")
    assert codes == {"AS274AAA"}, f"asset_name 回归失败: {codes}"


# --------------------------------------------------------------------------
# 5. description 原文锁定（OS-5）
# --------------------------------------------------------------------------


def test_export_delta_param_descriptions_locked(api_schema):
    """导出端点 delta 参数描述 == _PARAM_DESCRIPTIONS 单源原文（模糊/精确语义不失真）。"""
    url = "/api/v1/assets/assets/export/"
    descriptions = {p["name"]: p.get("description", "") for p in api_schema["paths"][url]["get"].get("parameters", [])}

    assert descriptions.get("asset_contract") == "合同编码（模糊匹配）", (
        f"asset_contract 描述失真: {descriptions.get('asset_contract')!r}"
    )
    assert "精确匹配" in descriptions.get("asset_contract_code", ""), (
        f"asset_contract_code 描述失真: {descriptions.get('asset_contract_code')!r}"
    )
    # 共享表原文含 ScrapableAssetsSearch 出处（asset_action_schemas.py:51），断言语义词而非全文
    assert "模糊匹配" in descriptions.get("asset_storage_name", ""), (
        f"asset_storage_name 描述失真: {descriptions.get('asset_storage_name')!r}"
    )
    assert "asset_current_status__in" in descriptions, "delta 键 asset_current_status__in 未声明"
