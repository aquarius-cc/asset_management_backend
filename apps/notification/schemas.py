"""D-17 收口：notifications 列表端点 OpenAPI 文档侧单源声明。

【为什么需要】GET /api/v1/notifications/ 运行时消费 4 个 query 参数
（NotificationQuerySerializer）并返回 7 键分页信封（CustomPageNumberPagination），
但基线声明零 parameters + 200 "No response body"——文档落后于运行时（OS-5 双向失真）。
本模块把「文档声明」钉到与运行时一致，由
apps/notification/tests/test_notification_openapi_contract.py 双向护栏锁定（OS-7）。

【单源约束（DR-1 / OS-9）】
- 参数名/类型/required 从 NotificationQuerySerializer().fields 派生（归一化唯一入口
  即该 Serializer，D-7 收口）；
- enum 权威源 = Notification.NotificationType.values / Notification.Priority.values
  （TextChoices，与 apps/assetmanagement/schemas/asset_action_schemas.py:85 同构先例）；
- 分页 7 键信封与 page/page_size 参数由 pagination_class 经
  CustomPageNumberPagination.get_paginated_response_schema（core/pagination.py:85-109）
  自动生成——不手写信封，否则触发 envelope_postprocessor 双重包裹（OS-8）。

【enum 语义边界】声明 enum 仅钉值域文档；运行时保持宽松（CharField 接受任意字符串，
未知值经 Selector 过滤返回空集、不 400）——零运行时行为变更（OS-5）。

【BF-264 追加】三条残留操作（unread-count / read-all / read）的 data 载荷键名
单源在此（UNREAD_COUNT_DATA_KEY / MARK_ALL_READ_DATA_KEY），运行期视图字典键与
文档侧 inline_serializer 字段键共用同一常量——AST 双侧锚
（test_notification_openapi_contract.py::test_data_keys_ast_anchor_both_sides）
锁定两侧均为常量引用，任一侧改字符串字面量即红。
"""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, inline_serializer
from rest_framework import serializers

from apps.notification.models import Notification
from apps.notification.serializers import NotificationQuerySerializer


#: 基线 operationId 显式钉住（防 FBV→APIView 后 spectacular 默认命名漂移触发
#: oasdiff breaking；v1_notifications_retrieve 为现基线 :12400 既有值）。
NOTIFICATION_LIST_OPERATION_ID = "v1_notifications_retrieve"

#: 参数中文描述表（键 = NotificationQuerySerializer 字段名）。语义与
#: NotificationSelector.list_for_user 过滤口径对齐（DR-1 单源描述）。
_PARAM_DESCRIPTIONS: dict[str, str] = {
    "is_read": "已读状态过滤（DRF BooleanField 宽词表：t/y/yes/true/on/1 与 "
    "f/n/no/false/off/0，大小写不敏感；空串视为不过滤）",
    "notification_type": "通知类型（精确匹配；未知值返回空集、不 400）",
    "priority": "优先级（精确匹配；未知值返回空集、不 400）",
    "keyword": "关键词（标题或内容模糊匹配，icontains）",
}

#: enum 权威源（TextChoices values；护栏对照禁硬编码字面量，OS-7）。
#: TextChoices.values 为 list[str]（非 tuple），类型标注如实。
_ENUM_AUTHORITIES: dict[str, list[str]] = {
    "notification_type": Notification.NotificationType.values,
    "priority": Notification.Priority.values,
}

#: 查询字段类型 → OpenAPI 类型映射（未登记类型 fail-closed，防静默漏声明）。
_FIELD_TYPES: dict[type[serializers.Field], OpenApiTypes] = {  # type: ignore[type-arg]
    serializers.BooleanField: OpenApiTypes.BOOL,
    serializers.CharField: OpenApiTypes.STR,
}


def _param_type(field: serializers.Field) -> OpenApiTypes:  # type: ignore[type-arg]
    """按 Serializer 字段实例类型派生 OpenAPI 类型；未登记类型响亮失败。"""
    for field_cls, openapi_type in _FIELD_TYPES.items():
        if isinstance(field, field_cls):
            return openapi_type
    raise TypeError(f"未登记的查询字段类型: {type(field).__name__}")


#: BF-264：三条残留操作的 data 载荷键名单源（运行期视图与文档侧组件共用）。
#: 字典键必须用本常量计算（禁字符串字面量）——AST 双侧锚
#: test_data_keys_ast_anchor_both_sides 锁定 views.py 与 schemas.py 两侧。
UNREAD_COUNT_DATA_KEY = "count"
MARK_ALL_READ_DATA_KEY = "marked_count"

#: BF-264：data 载荷文档侧组件（fields 键为计算键，ast.Name 锚识别）。
#: mark_read 无载荷组件——运行时 success_response 缺省 data → {}，
#: 视图侧直接声明 OpenApiTypes.OBJECT（见 views.py @extend_schema）。
NotificationUnreadCountData = inline_serializer(
    name="NotificationUnreadCountData",
    fields={UNREAD_COUNT_DATA_KEY: serializers.IntegerField()},
)
NotificationMarkAllReadData = inline_serializer(
    name="NotificationMarkAllReadData",
    fields={MARK_ALL_READ_DATA_KEY: serializers.IntegerField()},
)


def build_notification_list_parameters() -> list[OpenApiParameter]:
    """从 NotificationQuerySerializer 单源生成 query 参数声明（DR-1 / OS-9）。

    required 从 field.required 派生（四键均 required=False → 全可选）；
    enum 仅对登记于 _ENUM_AUTHORITIES 的键产出（is_read/keyword 无 enum）。
    """
    return [
        OpenApiParameter(
            name=name,
            type=_param_type(field),
            location=OpenApiParameter.QUERY,
            description=_PARAM_DESCRIPTIONS.get(name, name),
            required=bool(field.required),
            enum=list(_ENUM_AUTHORITIES[name]) if name in _ENUM_AUTHORITIES else None,
        )
        for name, field in NotificationQuerySerializer().fields.items()
    ]


__all__ = [
    "MARK_ALL_READ_DATA_KEY",
    "NOTIFICATION_LIST_OPERATION_ID",
    "UNREAD_COUNT_DATA_KEY",
    "NotificationMarkAllReadData",
    "NotificationUnreadCountData",
    "build_notification_list_parameters",
]
