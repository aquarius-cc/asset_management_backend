"""
通知 API 视图

提供通知的 CRUD 操作:
- GET /api/notifications/ — 获取当前用户通知列表
- GET /api/notifications/unread-count/ — 获取未读数量
- POST /api/notifications/<id>/read/ — 标记已读
- POST /api/notifications/read-all/ — 全部标记已读
"""

from typing import Any, NotRequired, TypedDict, cast

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import permissions
from rest_framework.decorators import api_view, permission_classes
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.notification.schemas import (
    MARK_ALL_READ_DATA_KEY,
    NOTIFICATION_LIST_OPERATION_ID,
    UNREAD_COUNT_DATA_KEY,
    NotificationMarkAllReadData,
    NotificationUnreadCountData,
    build_notification_list_parameters,
)
from apps.notification.selectors import NotificationSelector
from apps.notification.serializers import NotificationQuerySerializer, NotificationSerializer
from apps.notification.services import mark_all_notifications_read, mark_notification_read
from core.pagination import CustomPageNumberPagination
from utils.response_utils import error_response, success_response


class _NotificationFilters(TypedDict):
    """notification_list 查询参数归一化结果(D-7 收口)

    - is_read: 布尔或 None(None = 不过滤); 键恒存在(Serializer 侧 default=None)
    - 其余三项 NotRequired(View 侧已滤掉空串, 缺省即不参与过滤)
    """

    is_read: bool | None
    notification_type: NotRequired[str]
    priority: NotRequired[str]
    keyword: NotRequired[str]


def _parse_notification_filters(request: Request) -> _NotificationFilters:
    """解析并归一化查询参数(D-7 收口: 归一化唯一入口 = Serializer)

    空串过滤是 BooleanField 的承重屏障: '' ∈ BooleanField.NULL_VALUES 且
    allow_null=False, 不过滤则 "?is_read=" 会判 invalid → 400; 而"全部"语义
    本就是不传参, 故此处按"未传"处理。
    """
    raw = {key: value for key, value in request.query_params.items() if value != ""}
    serializer = NotificationQuerySerializer(data=raw)
    serializer.is_valid(raise_exception=True)
    return cast(_NotificationFilters, dict(serializer.validated_data))


class NotificationListView(APIView):
    """获取当前用户通知列表(分页信封, P1-02 重构 / D-17 收口)

    D-17 收口(FBV→APIView): 显式挂 pagination_class 使 drf-spectacular 经
    CustomPageNumberPagination.get_paginated_response_schema 生成 Paginated* 组件
    (信封单源, 不手写信封防 OS-8 双重包裹); @extend_schema filters=False 抑制
    全局 DEFAULT_FILTER_BACKENDS(config/settings/base.py:192-196)的 search/ordering
    幽灵参数; 参数声明从 NotificationQuerySerializer 单源派生(apps/notification/schemas.py)。
    零运行时行为变更(OS-5): 过滤语义/分页形态/响应信封逐行沿用原 FBV。
    """

    permission_classes = [permissions.IsAuthenticated]
    pagination_class = CustomPageNumberPagination

    @extend_schema(
        operation_id=NOTIFICATION_LIST_OPERATION_ID,
        filters=False,
        parameters=build_notification_list_parameters(),
        responses={200: NotificationSerializer(many=True)},
    )
    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """获取当前用户通知列表(分页信封, P1-02 重构)"""
        jobcode = request.user.auth_username  # type: ignore[union-attr]
        filters = _parse_notification_filters(request)
        queryset = NotificationSelector.list_for_user(
            jobcode,
            is_read=filters.get("is_read"),
            notification_type=filters.get("notification_type"),
            priority=filters.get("priority"),
            keyword=filters.get("keyword"),
        )

        # 统一分页格式: data 为 {count,total_pages,page,page_size,next,previous,results}
        # (内部已含 success_response 单层信封, 禁止二次包装)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request)

        if page is not None:
            data = [NotificationSerializer(notification).data for notification in page]
            return paginator.get_paginated_response(data)  # type: ignore[no-any-return]

        # CustomPageNumberPagination 强制分页, 此分支恒不可达(与 operation_log_views 同构兜底)
        data = [NotificationSerializer(notification).data for notification in queryset]
        return success_response(data=data)


@extend_schema(responses={200: OpenApiResponse(response=NotificationUnreadCountData, description="未读通知数量")})
@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def unread_count(request: Request) -> Response:
    """获取当前用户未读通知数量"""
    jobcode = request.user.auth_username  # type: ignore[union-attr]
    # AUD-52: 查询收敛 Selector(含 is_deleted 过滤), 不再直查 ORM
    count = NotificationSelector.list_for_user(jobcode, is_read=False).count()
    return success_response(data={UNREAD_COUNT_DATA_KEY: count})


@extend_schema(responses={200: OpenApiResponse(response=OpenApiTypes.OBJECT, description="已标记为已读")})
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def mark_read(request: Request, notification_id: int) -> Response:
    """标记单条通知为已读"""
    jobcode = request.user.auth_username  # type: ignore[union-attr]
    # AUD-52: 读经 Selector(排除软删), 写下沉 Service
    notification = NotificationSelector.get_for_user(jobcode, notification_id)
    if notification is None:
        return error_response(message="通知不存在", status_code=404)
    mark_notification_read(notification)
    return success_response(message="已标记为已读")


@extend_schema(responses={200: OpenApiResponse(response=NotificationMarkAllReadData, description="已标记为已读数量")})
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def mark_all_read(request: Request) -> Response:
    """将当前用户所有未读通知标记为已读"""
    jobcode = request.user.auth_username  # type: ignore[union-attr]
    # AUD-52: 写下沉 Service(排除软删)
    count = mark_all_notifications_read(jobcode)
    return success_response(data={MARK_ALL_READ_DATA_KEY: count})
