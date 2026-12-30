"""[C 批/5-4] 三查询 action 的共享 @extend_schema 声明常量。

【为什么需要】三 action 运行时手工读 request.query_params、不跑 filter_queryset，
 spectacular 的自动发现对它们产出「零参数 + 单对象 AssetDetail 响应」——与运行时
（消费多键、返回分页列表）双向失真（审查报告 5-4）。本模块把「文档声明」钉到与
运行时一致，并由 core/tests/test_asset_openapi_contract.py 双向护栏锁定。

【单源约束（DR-1）】combine_search 参数集从 selectors/combine_search_params 的
FIELD_FILTER_KEYS / EXACT_FILTER_KEYS / STATUS_IN_KEY 生成——View 运行时消费与
文档声明共用同一白名单，增删参数只改 combine_search_params 一处。

【三条硬约束（BF-049/BF-050 教训）】
1. filters=False：三 action 不跑 filter_queryset，自动 FilterSet/Search/Ordering
   发现会产出幽灵参数（get_asset_by_name 基线 :1853-1905 反例实证）。
2. 禁 ForceFilterDiscoverySchema：该机制只开 filter_backends 发现，对本类手工
   读参 action 同样产出幽灵参数。
3. 不手写信封：分页响应经 CustomPageNumberPagination.get_paginated_response_schema
   自带 code/message/data 全信封（core/pagination.py:85-109），envelope_postprocessor
   对已信封 schema 判跳过——手写会双重包裹。

【per-action 序列化器映射（不可一刀切）】三 action 运行时序列化器不同：
combine_search → AssetListSerializer（列表投影）；search / search_available →
AssetDetailSerializer（详情投影，search_available 经 get_serializer_class 默认分支）。
声明错投影 = 从「单对象失真」修成「投影失真」，仍违 OS-5。
"""

from collections.abc import Sequence
from typing import Any

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from apps.assetmanagement.models import Asset
from apps.assetmanagement.selectors.combine_search_params import (
    EXACT_FILTER_KEYS,
    FIELD_FILTER_KEYS,
    STATUS_IN_KEY,
    VALID_ASSET_STATUSES,
)
from apps.assetmanagement.serializers import AssetDetailSerializer, AssetListSerializer
from core.excel_export.schema import EXPORT_ACTION_SCHEMA


#: 参数中文描述表（键 = 参数名）。模糊/精确语义与 combine_search_params 白名单对齐。
_PARAM_DESCRIPTIONS: dict[str, str] = {
    "asset_name": "资产名称（模糊匹配）",
    "asset_specification": "资产规格（模糊匹配）",
    "asset_brand": "资产品牌（模糊匹配）",
    "asset_code": "资产编码（模糊匹配）",
    "asset_contract": "合同编码（模糊匹配）",
    "asset_contract_name": "合同名称（模糊匹配）",
    "asset_storage_name": "仓库名称（模糊匹配，ScrapableAssetsSearch「仓库」搜索框）",
    "asset_current_status": "资产当前状态（精确匹配，单值）",
    "asset_type": "资产类型编码（精确匹配，类型代码或 recordcode 自动转换）",
    "asset_type_category": "资产分类（精确匹配，经 AssetType 分类展开）",
    "asset_storage": "仓库编码（精确匹配，storage_code 转 FK recordcode）",
    "asset_contract_code": "合同编码（精确匹配，contract_code 转 FK recordcode；与 asset_contract 模糊语义不同，两键并存不互斥）",
    STATUS_IN_KEY: "多状态过滤（逗号分隔字符串，如 in_use,recycled_pending,broken,lost；非法值被丢弃，全非法时返回空集）",
    "keyword": "关键词（宽口径模糊搜索）",
    "status": "资产状态（精确匹配）",
    "storage_code": "仓库编码（精确匹配）",
    "contract_code": "合同编码（精确匹配）",
}

#: 【BF-271 R3】search_available per-action 描述覆盖表（OS-9：同名参数异语义分别声明）。
#: 运行时权威源 = asset_selector.get_available_assets（6 键全部 icontains，:232-244）。
#: 仅列与共享表语义不同的键；asset_code 文本与共享表一致，显式登记防表演进漂移。
_SEARCH_AVAILABLE_PARAM_OVERRIDES: dict[str, str] = {
    "asset_code": "资产编码（模糊匹配）",
    "asset_contract_code": "合同编码（模糊匹配）",
}


def _query_param(name: str, *, enum: Sequence[str] | None = None, description: str | None = None) -> OpenApiParameter:
    """构造单个可选 query 参数声明（描述缺失时回落参数名，防 KeyError 静默）。

    enum 显式传入时产出 OpenAPI enum 数组（如单值 asset_current_status 引
    Asset.AssetStatus.values）；省略时 spectacular 只产裸 string（实测：裸 STR
    声明不自动带 enum，与 filter_backends 自动发现的 ChoiceField 路径不同）。

    【BF-271 R3】description 显式传入时优先（per-action 语义覆盖，如
    search_available 的 asset_contract_code 运行时为 icontains 模糊，
    与 _PARAM_DESCRIPTIONS 共享的 combine_search 精确语义不同），
    否则回落共享表 _PARAM_DESCRIPTIONS.get(name, name)。
    """
    return OpenApiParameter(
        name=name,
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description=description if description is not None else _PARAM_DESCRIPTIONS.get(name, name),
        required=False,
        enum=list(enum) if enum is not None else None,
    )


def _combine_search_parameters() -> list[OpenApiParameter]:
    """combine_search 参数集：从共享白名单单源生成（模糊侧 + 精确侧 + __in）。"""
    return [
        _query_param(name, enum=Asset.AssetStatus.values if name == "asset_current_status" else None)
        for name in (*FIELD_FILTER_KEYS, *EXACT_FILTER_KEYS, STATUS_IN_KEY)
    ]


def build_combine_search_schema() -> dict[str, Any]:
    """combine_search 的 @extend_schema 参数包（供 _asset_search_mixin 引用）。"""
    return {
        "filters": False,
        "parameters": _combine_search_parameters(),
        "responses": {200: AssetListSerializer(many=True)},
    }


def build_flat_export_schema(keys: Sequence[str]) -> dict[str, Any]:
    """[BF-274] export_excel 的完整 @extend_schema 参数包（BR-6 收纳口）。

    AssetViewSet 的覆写体若把参数拼装内联进视图会推过 500 逻辑行红线（实测
    471→501），按预案把「EXPORT_ACTION_SCHEMA + delta 键」的组装收进本模块：
    视图侧只剩一行 ``@extend_schema(**build_flat_export_schema(self.flat_export_delta_keys))``
    （类属性单源三用之②）。描述仍取 :data:`_PARAM_DESCRIPTIONS`，与
    :func:`build_flat_export_delta_parameters` 共用 ``_query_param`` 工厂。
    """
    return {
        **EXPORT_ACTION_SCHEMA,
        "parameters": [*EXPORT_ACTION_SCHEMA["parameters"], *build_flat_export_delta_parameters(keys)],
    }


def build_flat_export_delta_parameters(keys: Sequence[str]) -> list[OpenApiParameter]:
    """[BF-274] 平铺导出 delta 键的 OpenApiParameter 列表（描述取 _PARAM_DESCRIPTIONS 单源）。

    【为何 keys 入参而非本模块持有集合】delta 集合是「导出解析派生量」，归属
    ``views/_grouped_filters.FLAT_EXPORT_DELTA_KEYS``（请求解析层，DR-3 分层）；
    本模块只做「键 -> 声明」的机械转换，描述仍从 :data:`_PARAM_DESCRIPTIONS` 取
    ——增删键只改集合单源，描述只改共享表，OS-5 文档==运行时由
    ``test_export_flat_filters.py::test_export_delta_param_descriptions_locked`` 钉死。

    【与 :func:`_combine_search_parameters` 的关系】后者声明 combine_search 全量
    13 键；本函数是其**子集视图**（导出端点只补分组 10 键之外的缺口），两处共用
    ``_query_param`` 工厂，描述不可能漂移（DR-1）。
    """
    # enum 与 _combine_search_parameters 同口径：仅单值键给 enum，`__in` 是逗号串不枚举
    return [_query_param(name) for name in keys]


def build_search_schema() -> dict[str, Any]:
    """search 的 @extend_schema 参数包（5 个运行时消费键，asset_view 原 :238-242）。"""
    return {
        "filters": False,
        "parameters": [
            _query_param(name) for name in ("keyword", "status", "asset_type", "storage_code", "contract_code")
        ],
        "responses": {200: AssetDetailSerializer(many=True)},
    }


def build_search_available_schema() -> dict[str, Any]:
    """search_available 的 @extend_schema 参数包（6 个手工消费键，Selector get_available_assets）。

    【BF-271 R3】asset_contract_code 显式覆盖为模糊匹配描述——运行时
    asset_selector.get_available_assets 对 6 键全部 icontains（:232-244），
    与 combine_search 的 asset_contract_code 精确匹配（recordcode 转换）
    同名异语义，须分别如实声明（OS-9）。asset_code 覆盖文本与
    _PARAM_DESCRIPTIONS 相同（显式化防共享表演进漂移），零基线文本变化。
    """
    return {
        "filters": False,
        "parameters": [
            _query_param(
                name,
                description=_SEARCH_AVAILABLE_PARAM_OVERRIDES.get(name),
            )
            for name in (
                "asset_code",
                "asset_name",
                "asset_specification",
                "asset_brand",
                "asset_contract_code",
                "asset_contract_name",
            )
        ],
        "responses": {200: AssetDetailSerializer(many=True)},
    }


#: 状态枚举权威源（供护栏测试对照；禁在声明里硬编码字面量）
ASSET_STATUS_VALUES: tuple[str, ...] = tuple(Asset.AssetStatus.values)
assert frozenset(ASSET_STATUS_VALUES) == VALID_ASSET_STATUSES, "状态枚举权威源与白名单模块漂移"

#: [批次5/5-5] 资产列表 keyword 参数声明常量。list 跑 DjangoFilterBackend + keyword
#: 运行时消费（asset_view.py get_queryset → AssetSelector.apply_keyword_filter），
#: 但 keyword 不经 FilterSet——须显式声明（OS-3「自动注入无法表达的语义」）。
#: 常量导出本身不改变生成的 schema；接入 View 由 asset_view.py 的 extend_schema_view 完成。
ASSET_LIST_KEYWORD_PARAMETER = _query_param("keyword")

# extend_schema 仅 re-export 供 mixin 引用（避免 mixin 重复导入 drf_spectacular）
__all__ = [
    "ASSET_LIST_KEYWORD_PARAMETER",
    "ASSET_STATUS_VALUES",
    "build_combine_search_schema",
    "build_search_available_schema",
    "build_search_schema",
    "extend_schema",
]
