"""[C 批/5-4] 资产查询 Action Mixin：combine_search / search / search_available。

【为何拆出】asset_view.py 逻辑行 497/500 近 DR-5 红线（LT-1~LT-3），C 批需为三
查询 action 加 @extend_schema 声明与导入，直接内联必破线。仿 _mixins.py 先例拆出，
AssetViewSet 继承之。DRF 对继承的 @action 方法照常注册路由，route name 仍为
assets-combine-search / assets-search-assets / assets-search-available（router
按 basename + url_path 生成，与定义所在类无关）。

【行为零变更】三 action 方法体逐字搬移（含 BF-239 注释与 _scoped 行级隔离调用），
仅定义位置变化；C-0 验收以既有测试全绿 + 路由名不变为准。

【依赖契约】mixin 假设宿主 ViewSet 提供：
- self._scoped(queryset)（asset_view.py:144，RBAC 部门范围）
- self.paginate_queryset / self.get_paginated_response（PaginateAndRespondMixin）
- self.get_serializer（search_available 经 get_serializer_class 默认分支落
  AssetDetailSerializer，asset_view.py:119-126）
"""

from typing import Any

from rest_framework.decorators import action
from rest_framework.response import Response

from apps.assetmanagement.schemas.asset_action_schemas import (
    build_combine_search_schema,
    build_search_available_schema,
    build_search_schema,
    extend_schema,
)
from apps.assetmanagement.selectors import AssetSelector
from apps.assetmanagement.selectors.combine_search_params import parse_combine_search_params
from apps.assetmanagement.serializers import AssetDetailSerializer, AssetListSerializer
from utils.response_utils import success_response


class AssetSearchActionMixin:
    """资产查询 Action 集合（只读，行级隔离经宿主 _scoped / Selector user 参数）。

    【mypy 行内豁免先例】本 mixin 假设宿主 ViewSet 提供 request / _scoped /
    paginate_queryset / get_paginated_response / get_serializer（见模块 docstring
    依赖契约），与 _mixins.py RecordcodeLookupMixin 的 attr-defined 行内豁免同构
    （_mixins.py:28-46 先例）。宿主为 viewsets.ModelViewSet，MRO 上这些属性均存在。

    【C 批/5-4 schema 声明】三 action 各挂 @extend_schema(**build_*_schema())——
    声明常量从 schemas/asset_action_schemas 引用（参数集从 combine_search_params
    白名单单源驱动，DR-1）；filters=False 防幽灵参数；responses per-action 映射
    防投影失真。护栏：core/tests/test_asset_openapi_contract.py。
    """

    @extend_schema(**build_combine_search_schema())
    @action(detail=False, methods=["get"], url_path="combine_search")
    def combine_search(self, request: Any) -> Response:
        # [BF-239] 参数白名单与解析单源收敛至 selectors/combine_search_params
        # （View 与 C 批 OpenAPI schema 声明共用，DR-1；原内联白名单三键静默丢弃 +
        # asset_storage 直传 FieldError 500 已修复）。_scoped 行级隔离与分页响应不变。
        field_filters, exact_filters = parse_combine_search_params(request.query_params)
        assets = self._scoped(AssetSelector.combine_search(field_filters, exact_filters))  # type: ignore[attr-defined]
        page = self.paginate_queryset(assets)  # type: ignore[attr-defined]
        if page is not None:
            serializer = AssetListSerializer(page, many=True, context={"request": request})
            return self.get_paginated_response(serializer.data)  # type: ignore[attr-defined,no-any-return]
        serializer = AssetListSerializer(assets, many=True, context={"request": request})
        return success_response(data={"count": assets.count(), "results": serializer.data}, message="查询成功")

    @extend_schema(**build_search_schema())
    @action(detail=False, methods=["get"], url_path="search")
    def search_assets(self, request: Any) -> Response:
        keyword = request.query_params.get("keyword", "").strip() or None
        status_filter = request.query_params.get("status", "").strip() or None
        asset_type = request.query_params.get("asset_type", "").strip() or None
        storage_code = request.query_params.get("storage_code", "").strip() or None
        contract_code = request.query_params.get("contract_code", "").strip() or None
        assets = AssetSelector.search_assets(
            keyword=keyword,
            status=status_filter,
            asset_type=asset_type,
            storage_code=storage_code,
            contract_code=contract_code,
            user=self.request.user,  # type: ignore[attr-defined]
        )
        page = self.paginate_queryset(assets)  # type: ignore[attr-defined]
        if page is not None:
            serializer = AssetDetailSerializer(page, many=True, context={"request": request})
            return self.get_paginated_response(serializer.data)  # type: ignore[attr-defined,no-any-return]
        serializer = AssetDetailSerializer(assets, many=True, context={"request": request})
        return success_response(data={"count": assets.count(), "results": serializer.data}, message="查询成功")

    @extend_schema(**build_search_available_schema())
    @action(detail=False, methods=["get"], url_path="search_available")
    def search_available(self, request: Any) -> Response:
        available = AssetSelector.get_available_assets(
            asset_code=request.query_params.get("asset_code"),
            asset_name=request.query_params.get("asset_name"),
            asset_specification=request.query_params.get("asset_specification"),
            asset_brand=request.query_params.get("asset_brand"),
            asset_contract_code=request.query_params.get("asset_contract_code"),
            asset_contract_name=request.query_params.get("asset_contract_name"),
            user=self.request.user,  # type: ignore[attr-defined]
        )
        page = self.paginate_queryset(available)  # type: ignore[attr-defined]
        if page is not None:
            serializer = self.get_serializer(page, many=True)  # type: ignore[attr-defined]
            return self.get_paginated_response(serializer.data)  # type: ignore[attr-defined,no-any-return]
        serializer = self.get_serializer(available, many=True)  # type: ignore[attr-defined]
        return success_response(data={"count": available.count(), "results": serializer.data})
