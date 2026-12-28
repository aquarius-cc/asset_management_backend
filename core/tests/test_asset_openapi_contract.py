"""资产域查询 action OpenAPI 契约护栏（C 批/5-4，镜像 test_employee_openapi_contract.py）。

【为什么需要】BF-049/BF-050 类「运行时正确、OpenAPI 失真」缺陷不会让既有测试变红
——既有测试断言 HTTP 行为，没人断言文档。三查询 action（combine_search / search /
search_available）手工读 request.query_params、不跑 filter_queryset，spectacular
自动发现对它们产出「零参数 + 单对象 AssetDetail 响应」，与运行时（消费多键、返回
分页列表）双向失真（审查报告 5-4）。本文件把「文档声明 == 运行时事实」变成断言。

【分工（DR-1/DR-2）】
- 本文件只守护「文档声明」侧：参数集/响应 $ref 与运行时消费事实是否一致。
- 「参数真的生效」已由 DB 级运行时用例守护（test_asset_selector.py::TestCombineSearchBF239、
  test_asset_view_api.py::TestCombineSearchBF239View），不在此重复。

【护栏原理】drf-spectacular 的「手工声明覆盖自动注入」只做替换不做校正，写错不报错
（实测拼错组件名照常生成、退出码 0）。故逐项对照运行时事实断言，$ref 用完整路径
（防前缀撞名），并确认目标组件确实存在（堵悬空 ref 静默失败面）。

【fixture】委托根 conftest.py:17-30 的 session 级 api_schema（全 session 只生成一次）。
"""

import pytest

from apps.assetmanagement.models import Asset
from apps.assetmanagement.schemas.asset_action_schemas import ASSET_LIST_KEYWORD_PARAMETER
from apps.assetmanagement.selectors.combine_search_params import (
    EXACT_FILTER_KEYS,
    FIELD_FILTER_KEYS,
    STATUS_IN_KEY,
)
from apps.assetmanagement.views.asset_view import AssetViewSet


COMBINE_SEARCH_URL = "/api/v1/assets/assets/combine_search/"
SEARCH_URL = "/api/v1/assets/assets/search/"
SEARCH_AVAILABLE_URL = "/api/v1/assets/assets/search_available/"
ASSET_LIST_URL = "/api/v1/assets/assets/"
GET_ASSET_BY_NAME_URL = "/api/v1/assets/assets/get_asset_by_name/{name}/"

# 幽灵参数：filter_backends（DjangoFilterBackend/SearchFilter/OrderingFilter）产物中
# **不被任何 action 显式声明覆盖**的键。四端点（三查询 action + get_asset_by_name）
# 不跑 filter_queryset，这些参数运行时从不消费——声明即「文档有、运行时无」反向失真
# （get_asset_by_name 基线 :1853-1905 反例：asset_current_status/asset_storage_recordcode/
# asset_type_recordcode/ordering/search 五个幽灵）。
# 【批次5 单源化 DR-1】从 AssetViewSet.filterset_fields 运行时推导，但须排除
# combine_search 白名单已覆盖的键（asset_current_status 在 combine_search 里是合法
# 声明，不是幽灵）——否则把列表合法 FilterSet 字段误判为四端点幽灵（假阳性）。
# 排除集 = FIELD_FILTER_KEYS ∪ EXACT_FILTER_KEYS ∪ {STATUS_IN_KEY}（combine_search 白名单单源）。
PHANTOM_PARAMS = {"ordering", "search"} | (
    set(AssetViewSet.filterset_fields) - set(FIELD_FILTER_KEYS) - set(EXACT_FILTER_KEYS) - {STATUS_IN_KEY}
)

# 分页参数：many=True 使 _is_list_view() 为真，CustomPageNumberPagination 自动注入。
PAGINATION_PARAMS = {"page", "page_size"}


def _param_names(schema, url, method="get"):
    return {p["name"] for p in schema["paths"][url][method].get("parameters", [])}


def _response_ref(schema, url, method="get"):
    """响应顶层 $ref（分页响应经 CustomPageNumberPagination 推断为 Paginated* 组件）。

    【实测形态】Paginated* 组件是顶层 $ref 引用，组件本体内联 code/message/data
    全信封属性（无 x-envelope 标记——x-envelope 只在内联信封 schema 上，由
    envelope builder 单点写入；分页组件走 get_paginated_response_schema 路径）。
    故此处断言顶层 $ref 而非下钻 x-envelope。
    """
    resp = schema["paths"][url][method]["responses"]["200"]["content"]["application/json"]["schema"]
    assert "$ref" in resp, "分页响应应为 Paginated* 组件 $ref"
    return resp["$ref"]


def _results_item_ref(schema, url, method="get"):
    """data.results 数组元素的 $ref（列表投影字段断言）。

    Paginated* 组件顶层即 code/message/data 全信封，results 位于
    properties.data.properties.results.items.$ref。
    """
    paginated_ref = _response_ref(schema, url, method).rsplit("/", 1)[-1]
    paginated = schema["components"]["schemas"][paginated_ref]
    return paginated["properties"]["data"]["properties"]["results"]["items"]["$ref"]


# ------------------------------------------------------------------ 正向：参数集 == 运行时消费集


def test_combine_search_params_match_shared_whitelist(api_schema):
    """combine_search 声明参数集 == 共享白名单（7 模糊 + 5 精确 + __in）∪ {page, page_size}。

    白名单单源 = selectors/combine_search_params（View 运行时消费与文档声明共用，
    DR-1）。增删白名单键而漏改声明/运行时，本用例即红。
    """
    expected = set(FIELD_FILTER_KEYS) | set(EXACT_FILTER_KEYS) | {STATUS_IN_KEY} | PAGINATION_PARAMS
    assert _param_names(api_schema, COMBINE_SEARCH_URL) == expected


def test_search_params_match_runtime_consumed(api_schema):
    """search 声明参数集 == 5 个运行时消费键 ∪ {page, page_size}（asset_view 原 :238-242）。"""
    expected = {"keyword", "status", "asset_type", "storage_code", "contract_code"} | PAGINATION_PARAMS
    assert _param_names(api_schema, SEARCH_URL) == expected


def test_search_available_params_match_runtime_consumed(api_schema):
    """search_available 声明参数集 == 6 个手工消费键 ∪ {page, page_size}（Selector get_available_assets）。"""
    expected = {
        "asset_code",
        "asset_name",
        "asset_specification",
        "asset_brand",
        "asset_contract_code",
        "asset_contract_name",
    } | PAGINATION_PARAMS
    assert _param_names(api_schema, SEARCH_AVAILABLE_URL) == expected


def test_combine_search_status_in_declared_as_string_not_enum(api_schema):
    """asset_current_status__in 是逗号分隔 string（OpenApiTypes.STR），不得声明成 enum 数组。

    声明成 enum 会诱导客户端传单元素数组而非逗号串，与运行时解析（split(',')）失真。
    """
    param = next(p for p in api_schema["paths"][COMBINE_SEARCH_URL]["get"]["parameters"] if p["name"] == STATUS_IN_KEY)
    assert param["schema"]["type"] == "string"
    assert "enum" not in param["schema"]


def test_single_status_param_keeps_model_enum(api_schema):
    """单值 asset_current_status 引用 Asset.AssetStatus.values（枚举演进自动跟随，不硬编码）。

    【排序口径】spectacular 0.29 对 enum 按字母排序（与仓内先例
    test_employee_openapi_contract.py::test_filter_params_keep_enum_and_pagination_declared
    用 EmployeeStatus.choices 排序序同口径）——断言用 sorted 而非声明序，
    枚举演进时本用例自动跟随。
    """
    param = next(
        p for p in api_schema["paths"][COMBINE_SEARCH_URL]["get"]["parameters"] if p["name"] == "asset_current_status"
    )
    assert param["schema"].get("enum") == sorted(Asset.AssetStatus.values)


# ------------------------------------------------------------------ 反向：幽灵参数缺席


@pytest.mark.parametrize(
    "url",
    [COMBINE_SEARCH_URL, SEARCH_URL, SEARCH_AVAILABLE_URL, GET_ASSET_BY_NAME_URL],
)
def test_no_phantom_filter_params(api_schema, url):
    """三 action 不跑 filter_queryset，filter_backends 产物（幽灵参数）必须缺席。

    filters=False 经 get_filter_backends() 返回空列表抑制（drf-spectacular
    utils.py:514-515）；一旦误开 ForceFilterDiscoverySchema 或漏 filters=False，
    本用例即红。
    """
    assert not _param_names(api_schema, url) & PHANTOM_PARAMS, url


# ------------------------------------------------------------------ 响应：per-action 投影 + 分页形态


def test_combine_search_response_is_paginated_asset_list(api_schema):
    """combine_search 运行时用 AssetListSerializer（列表投影）→ PaginatedAssetListList。"""
    assert _response_ref(api_schema, COMBINE_SEARCH_URL) == "#/components/schemas/PaginatedAssetListList"
    assert _results_item_ref(api_schema, COMBINE_SEARCH_URL) == "#/components/schemas/AssetList"
    assert "PaginatedAssetListList" in api_schema["components"]["schemas"]


def test_search_response_is_paginated_asset_detail(api_schema):
    """search 运行时用 AssetDetailSerializer（详情投影）→ PaginatedAssetDetailList。"""
    assert _response_ref(api_schema, SEARCH_URL) == "#/components/schemas/PaginatedAssetDetailList"
    assert _results_item_ref(api_schema, SEARCH_URL) == "#/components/schemas/AssetDetail"
    assert "PaginatedAssetDetailList" in api_schema["components"]["schemas"]


def test_search_available_response_is_paginated_asset_detail(api_schema):
    """search_available 经 get_serializer_class 默认分支落 AssetDetailSerializer → PaginatedAssetDetailList。"""
    assert _response_ref(api_schema, SEARCH_AVAILABLE_URL) == "#/components/schemas/PaginatedAssetDetailList"
    assert _results_item_ref(api_schema, SEARCH_AVAILABLE_URL) == "#/components/schemas/AssetDetail"


def test_responses_not_single_object_anymore(api_schema):
    """订正核心断言：三端点响应不得再是单对象 AssetDetail（5-4 原失真形态）。

    运行时一直分页（paginate_queryset），原基线误声明单对象 AssetDetail。若回退
    到单对象 $ref（有人删 responses 声明或改错序列化器），本用例即红。
    【实测形态】响应顶层即 Paginated* 组件 $ref（非内联信封），故断言顶层 ref。
    """
    for url in (COMBINE_SEARCH_URL, SEARCH_URL, SEARCH_AVAILABLE_URL):
        resp = api_schema["paths"][url]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert resp.get("$ref") != "#/components/schemas/AssetDetail", f"{url} 响应回退单对象失真"
        assert resp.get("$ref", "").startswith("#/components/schemas/Paginated"), (
            f"{url} 响应非分页组件: {resp.get('$ref')}"
        )
        paginated_name = resp["$ref"].rsplit("/", 1)[-1]
        assert "data" in api_schema["components"]["schemas"][paginated_name]["properties"], url


def test_pagination_params_declared_on_all_three(api_schema):
    """三端点均分页（many=True → _is_list_view 为真），page/page_size 必须声明。"""
    for url in (COMBINE_SEARCH_URL, SEARCH_URL, SEARCH_AVAILABLE_URL):
        assert PAGINATION_PARAMS <= _param_names(api_schema, url), url


# ------------------------------------------------------------------ BF-271 R3：同名参数异语义描述锁


def _param_descriptions(schema, url, method="get"):
    return {p["name"]: p.get("description", "") for p in schema["paths"][url][method].get("parameters", [])}


def test_search_available_contract_code_description_fuzzy(api_schema):
    """【BF-271 R3】search_available 的 asset_contract_code 描述须为模糊匹配（运行时 icontains）。

    运行时权威源 = asset_selector.get_available_assets（:240-242 icontains，
    【修复】注释留痕）；声明若回落共享表精确匹配长描述即失真（OS-9 同名
    参数异语义须分别如实）。
    """
    desc = _param_descriptions(api_schema, SEARCH_AVAILABLE_URL)["asset_contract_code"]
    assert "模糊匹配" in desc, f"search_available asset_contract_code 描述缺模糊匹配：{desc}"
    assert "精确匹配" not in desc, f"search_available asset_contract_code 描述残留精确匹配：{desc}"


def test_combine_search_contract_code_description_exact(api_schema):
    """【BF-271 R3】combine_search 的 asset_contract_code 描述须保持精确匹配（recordcode 转换）。

    运行时权威源 = combine_search_params.EXACT_FILTER_KEYS + _apply_exact_filters
    （recordcode FK 转换分支）；与 search_available 同名异语义，两向锁防单源漂移。
    """
    desc = _param_descriptions(api_schema, COMBINE_SEARCH_URL)["asset_contract_code"]
    assert "精确匹配" in desc, f"combine_search asset_contract_code 描述缺精确匹配：{desc}"


# ------------------------------------------------------------------ 批次5/5-5+5-6：列表与 get_asset_by_name


def test_asset_list_params_match_runtime(api_schema):
    """[批次5/5-5] 列表声明参数集 == filterset_fields ∪ {ordering, keyword} ∪ 分页，search 缺席。

    keyword 运行时消费（asset_view.py get_queryset → AssetSelector.apply_keyword_filter），
    但不经 FilterSet——须 extend_schema_view 显式声明（OS-3）。SearchFilter 空转
    （无 search_fields）——search 参数不得再声明（文档超前于运行时 = OS-5 失真）。
    """
    expected = set(AssetViewSet.filterset_fields) | {"ordering", ASSET_LIST_KEYWORD_PARAMETER.name} | PAGINATION_PARAMS
    assert _param_names(api_schema, ASSET_LIST_URL) == expected
    assert "search" not in _param_names(api_schema, ASSET_LIST_URL)


def test_get_asset_by_name_params_and_response(api_schema):
    """[批次5/5-6] get_asset_by_name 精确断言：仅 name path + 分页，响应 PaginatedAssetDetailList。

    filters=False 抑制 filter_backends 自动发现（三查询 action 同型，OS-9）；
    响应 many=True → PaginatedAssetDetailList / results item AssetDetail（与运行时
    AssetDetailSerializer(page, many=True) 一致）。
    """
    assert _param_names(api_schema, GET_ASSET_BY_NAME_URL) == {"name"} | PAGINATION_PARAMS
    assert _response_ref(api_schema, GET_ASSET_BY_NAME_URL) == "#/components/schemas/PaginatedAssetDetailList"
    assert _results_item_ref(api_schema, GET_ASSET_BY_NAME_URL) == "#/components/schemas/AssetDetail"
