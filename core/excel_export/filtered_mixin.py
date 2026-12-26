"""带筛选的 Excel 导出 Mixin（BF-262，方案 B 落地）。

【为何独立成 Mixin 而非逐 ViewSet 复制】
规格 `09-数据导入导出规范.md` §2.1 要求导出「当前筛选条件下的」数据，而
:class:`~core.excel_export.mixin.ExportExcelMixin` 的默认
``get_export_queryset()`` 原样返回 ``get_queryset()``（**不跑** ``filter_queryset``），
故 12 个裸导出端点此前为「缺省全量」口径。BF-262 拍板方案 B 后须逐 ViewSet 接入
筛选——三件套（``get_export_queryset`` 覆写 + ``schema`` + ``force_filter_discovery_actions``）
若逐个 ViewSet 复制即 12 份 DR-1 违反，且 asset_view.py 已近 BR-6 500 逻辑行红线
（442/500，实测），复制必触顶。故机制写一次、opt-in 写在混入的 ViewSet 上
（与 ``core/schema.py`` 的 ``ForceFilterDiscoverySchema`` 同范式）。

【不变量（护栏断言锚，改前必读）】
1. ``get_export_queryset()`` 恒等于 ``self.filter_queryset(self._export_base_queryset())``
   —— ``filter_queryset`` 只叠加在**含行级隔离**的基集之上（B12），**不得**越过
   ``_export_base_queryset()`` 直接对 ``Model.objects`` 施筛，否则行级隔离被绕过、
   越权放大。
2. 子类需要改变取行口径时**只覆写 ``_export_base_queryset()``**（如 DamagedAsset
   的 pending 收窄、Asset 的分组 10 键 Selector 路径），不得覆写本 Mixin 的
   ``get_export_queryset``——覆写它即脱离上述不变量。
3. **禁改** :class:`ExportExcelMixin` 的默认 ``get_export_queryset``：
   ``test_export_excel.py`` 的 ``_FakeView`` 以 ``request=None`` 调用 ``export_excel()``，
   且 ``test_default_export_queryset_delegates_to_get_queryset`` 正向锁死「默认原样
   返回 ``get_queryset()``」。本 Mixin 是**另一条**实现，不改那条。

【``force_filter_discovery_actions`` 名单里是 action 方法名】
``export_excel`` 而非 ``url_path`` 的 ``export``——写错不报错、不警告、静默不生效
（OS-2，见 ``core/schema.py`` 背景段）。

【为何不在本 Mixin 里做 Asset 的分组键归一化】
资产域的 10 键（``SUMMARY_FILTER_PATHS``）口径含 Selector 归一化与自定义模糊映射，
属**业务规则**，按 DR-3 归 Selector/ViewSet 侧；本 Mixin 只提供「基集 + 声明式筛选」
的通用骨架。Asset 侧经覆写 ``_export_base_queryset()`` 接入（BF-262 §三案 (b)）。
"""

from __future__ import annotations

from typing import Any

from .mixin import ExportExcelMixin


__all__ = ["FilteredExportMixin"]


class FilteredExportMixin(ExportExcelMixin):
    """导出「当前筛选结果」而非全量的 ExportExcelMixin 扩展（BF-262）。

    混入方式：把 ViewSet 继承链中的 ``ExportExcelMixin`` 替换为本类（单行改动）。
    默认行为即「导出行集合 == 列表接口在当前筛选参数下的可见集合」；无筛选参数时
    等价于全量（向后兼容，``filter_queryset`` 对空 query 不施加约束）。

    【schema 声明为何在 ViewSet 而非本类】``schema = ForceFilterDiscoverySchema()``
    是**实例**声明，而 ``rest_framework.views.APIView.schema = DefaultSchema()``
    同为实例（views.py:120）。本类不继承任何 DRF 基类，故 mypy 无法为两棵 MRO 上的
    同名实例属性建立兼容关系，会报 ``Definition of "schema" ... is incompatible``
    （[misc]）。仓内既有做法是把该声明放在 ViewSet 类级、由类级
    ``# type: ignore[misc]`` 压过（employee_view.py:54 先例；本批 9 个 ViewSet
    类级均已带该 ignore，故下放**不新增任何 ignore 行**）。本类只保留机制单源：
    ``force_filter_discovery_actions`` opt-in 名单 + ``get_export_queryset`` 不变量。
    """

    #: opt-in 名单。**只**含 export——statistics 等其它 action 的发现行为保持库默认。
    #: 配套的 ``schema = ForceFilterDiscoverySchema()`` 须由宿主 ViewSet 声明（见上）。
    force_filter_discovery_actions = frozenset({"export_excel"})

    def _export_base_queryset(self) -> Any:
        """导出基集钩子：默认与列表接口同源（含行级隔离，B12）。

        子类**只**覆写本方法以改变取行口径，勿覆写 ``get_export_queryset``
        （见模块 docstring 不变量 2）。覆写体仍须返回「已施行级隔离」的 QuerySet。
        """
        return self.get_queryset()  # type: ignore[attr-defined]

    def get_export_queryset(self) -> Any:
        """导出取行口径 = 声明式筛选 ∩ 基集（BF-262 方案 B）。

        ``filter_queryset`` 施加的约束**只可能收窄**基集（DjangoFilterBackend 按
        ``filterset_fields``、SearchFilter 按 ``search_fields``、OrderingFilter 只
        改序不改集），故导出永不放大列表可见范围。

        参数取自 ``self.request.query_params``（DRF 视图实例在 action 调用前已绑定
        request；``export_excel`` 亦经 ``getattr(request, "query_params", None)``
        取同一来源做 limit/offset，两处口径一致）。
        """
        return self.filter_queryset(self._export_base_queryset())  # type: ignore[attr-defined]
