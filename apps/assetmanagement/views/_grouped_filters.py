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

from apps.assetmanagement.serializers.asset_grouped_serializers import AssetGroupQuerySerializer


__all__ = ["parse_grouped_filters"]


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
