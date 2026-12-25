"""导出端点的 OpenAPI 复用片段。

【为什么需要本模块】
``ExportExcelMixin.export_excel`` 是全部 13 个 Mixin 挂载导出端点（12 个
裸资产导出 + 员工）的唯一实现，故 schema 声明必须挂在 Mixin 上，否则每个
ViewSet 都要复制一份 ``@extend_schema``（DR-1 违反）。operation-logs /
audit-logs 两个自实现 APIView 不走 Mixin（自行编排 queryset），因此把可
复用片段抽到本模块，两侧共用。全基线 export 路径共 15 条（13 Mixin + 2
APIView）；BF-099 新增 harddisk-sn / unregistered-assets 两条裸导出。

【关于 200 响应 media type】
drf-spectacular 0.29 的 ``responses`` 字典中，tuple 键 ``(code, media_type)``
表示"该 media type 的响应"，其值按 **schema** 解析；直接传
``OpenApiResponse(content=...)`` 会被当作 schema 而报
``SchemaValidationError``。故此处写字面 schema 字典。
"""

from typing import Any

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse

from .streaming import XLSX_CONTENT_TYPE


__all__ = [
    "EXPORT_ACTION_SCHEMA",
    "EXPORT_PAGINATION_PARAMETERS",
    "XLSX_EXPORT_RESPONSES",
]

#: xlsx 二进制体。客户端须按二进制下载，不可当 JSON 解析。
XLSX_BINARY_SCHEMA: dict[str, str] = {"type": "string", "format": "binary"}

#: 分批导出参数。两个均缺省表示全量，仍受 ``EXPORT_MAX_ROWS`` 总量守卫。
EXPORT_PAGINATION_PARAMETERS = [
    OpenApiParameter(
        name="limit",
        type=OpenApiTypes.INT,
        location=OpenApiParameter.QUERY,
        description="单批条数上限(缺省为全量)",
        required=False,
    ),
    OpenApiParameter(
        name="offset",
        type=OpenApiTypes.INT,
        location=OpenApiParameter.QUERY,
        description="跳过前 N 条(缺省为全量)",
        required=False,
    ),
]

#: 导出端点的标准响应集合：二进制 200 + 参数错误 400 + 无权限 403。
XLSX_EXPORT_RESPONSES = {
    (200, XLSX_CONTENT_TYPE): XLSX_BINARY_SCHEMA,
    400: OpenApiResponse(description="参数错误或超出导出行数上限"),
    403: OpenApiResponse(description="无导出权限"),
}

#: Mixin 上 ``export_excel`` action 的 ``@extend_schema`` 参数集合（DR-1 单一来源）。
#: 抽成字典而非让每个 ViewSet 手写 ``summary`` / ``responses``：子类若需**重声明同一
#: action**（如 ``EmployeeViewSet`` 为追加 ``keyword`` 而局部覆盖，见 BF-049），
#: 必须复用同一份声明，否则 Mixin 与子类会漂移。
#: 注意：xlsx 二进制响应会让 drf-spectacular 的 ``_is_list_view()`` 关闭筛选参数
#: 自动发现（见 ``core/schema.py``），故 ``parameters`` 里的 limit/offset 是
#: 显式声明而非冗余。
EXPORT_ACTION_SCHEMA: dict[str, Any] = {
    "summary": "导出当前列表数据为 Excel",
    "parameters": EXPORT_PAGINATION_PARAMETERS,
    "responses": XLSX_EXPORT_RESPONSES,
}
