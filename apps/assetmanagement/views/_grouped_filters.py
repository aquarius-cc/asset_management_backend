"""资产分组筛选键的**归一化单源**（BF-262，DR-1）。

【为何单独成模块】`AssetGroupQuerySerializer` 是查询串字面量 → Python 类型的唯一
归一化入口（`asset_grouped_selector.py:161-163` 明载：filters 值必须是已归一化的
bool/str，违规 `no_contract` 由 `_resolve_no_contract` 抛 `TypeError`）。该入口原为
`asset_grouped_view._parse_filters` 私有函数，BF-262 后 **Asset 导出端点**也须走同一
归一化（其 `_export_base_queryset` 复用 `_apply_summary_filters`），故提为共享模块，
两处共用一份实现——复制即制造第二套字面量词表（DR-1 禁止，且必然漂移）。

【为何落 views 层而非 selectors 层】`asset_grouped_serializers.py:25` 已单向依赖
`asset_grouped_selector`；若让 Selector 反向导入 Serializer 即成循环。归一化是
「请求解析」职责（View 层），业务过滤仍归 Selector（DR-3），故落本层。

【依赖方向】本模块 → serializers（归一化）+ DRF Request；无人反向依赖本模块之外的
grouped 语义。`asset_grouped_view` 与 `asset_view` 均单向导入本模块。
"""

from typing import Any

from rest_framework.request import Request

from apps.assetmanagement.selectors.asset_grouped_selector import SUMMARY_FILTER_PATHS
from apps.assetmanagement.selectors.combine_search_params import (
    EXACT_FILTER_KEYS,
    FIELD_FILTER_KEYS,
    STATUS_IN_KEY,
    parse_combine_search_params,
)
from apps.assetmanagement.serializers.asset_grouped_serializers import AssetGroupQuerySerializer


__all__ = ["FLAT_EXPORT_DELTA_KEYS", "parse_flat_export_filters", "parse_grouped_filters"]


def parse_grouped_filters(request: Request) -> dict[str, Any]:
    """query 参数 -> Selector 层 filters（已归一化，DR-1 唯一入口）

    形状与取值合法性交给 `AssetGroupQuerySerializer`，实际过滤统一在 Selector 层（DR-3）。
    空串视为未传（与既有 `_apply_summary_filters` 的口径一致）；
    `page` / `page_size` 等未声明参数被序列化器忽略，交由分页器处理。

    非法取值（如 `no_contract=maybe`）经 DRF `raise_exception=True` 抛 400，
    **不静默容错**——静默当作「未传」会多返回数据，错答方向比 400 危险。
    """
    payload = {key: value for key, value in request.query_params.items() if value != ""}
    serializer = AssetGroupQuerySerializer(data=payload)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


# --------------------------------------------------------------------------
# [BF-274] 平铺 delta 键：combine_search 消费但分组 10 键未声明的键
# --------------------------------------------------------------------------
# 【为何落本模块而非 combine_search_params】combine_search_params 的自我限定是
# 「combine_search 白名单 + OpenAPI 声明」单源（其 docstring :8-11），而 delta 键是
# **导出解析的派生集合**（combine_search 运行时消费全部 13 键，delta 只是导出侧缺口）；
# 归入「请求解析」职责（本模块 docstring 已定义）避免把导出语义塞进白名单单源。
# import 图零增重：本模块已 import asset_grouped_serializers（其 :25 即 import
# asset_grouped_selector），而 combine_search_params 仅被 schema/_asset_search_mixin
# 消费——反向拉 selector 链会无谓加宽 schema 模块导入图。
#
# 【计算式而非字面量】两侧操作数各自单源（combine_search_params 13 键 /
# asset_grouped_selector.SUMMARY_FILTER_PATHS 10 键），未来增删键自动跟随（OS-5）。
# 当前差集恰 6 键：asset_contract / asset_storage_name（模糊）+ asset_type /
# asset_storage / asset_contract_code（精确）+ asset_current_status__in（多状态）。
FLAT_EXPORT_DELTA_KEYS: tuple[str, ...] = tuple(
    key for key in (*FIELD_FILTER_KEYS, *EXACT_FILTER_KEYS, STATUS_IN_KEY) if key not in SUMMARY_FILTER_PATHS
)


def parse_flat_export_filters(request: Request) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
    """query 参数 -> (grouped_filters, delta_field_filters, delta_exact_filters)（BF-274）。

    - ``grouped_filters``：分组 10 键归一化结果（:func:`parse_grouped_filters`，含
      ``no_contract`` 互斥 400 校验）——语义与 BF-262 完全一致，零回退。
    - ``delta_field_filters`` / ``delta_exact_filters``：仅 :data:`FLAT_EXPORT_DELTA_KEYS`
      内的 combine_search 键（模糊 / 精确两链），复用
      :func:`parse_combine_search_params` 的白名单词典解析（DR-1，禁另写映射表）。

    两组键在导出基集上**AND 叠加**：``no_contract=true`` 与 ``asset_contract`` 同传
    得自然空集（哨兵组 ∩ 合同编码模糊不可能同时成立），fail-closed 不多返回数据。
    """
    grouped = parse_grouped_filters(request)
    field_filters, exact_filters = parse_combine_search_params(request.query_params)
    delta_field = {k: v for k, v in field_filters.items() if k in FLAT_EXPORT_DELTA_KEYS}
    delta_exact = {k: v for k, v in exact_filters.items() if k in FLAT_EXPORT_DELTA_KEYS}
    return grouped, delta_field, delta_exact
