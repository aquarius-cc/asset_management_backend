"""
通知路由辅助函数

根据资产归属部门,查找所有 dept_manager 并发送通知。
"""

import logging
from typing import TYPE_CHECKING

from django.db import connection, transaction
from django.db.transaction import TransactionManagementError

from apps.notification.models import Notification
from apps.notification.services import persist_notifications, push_notification_ws
from core.error_reporting import capture_exception_safe, exception_type
from core.request_context import capture_request_context, run_with_request_context


if TYPE_CHECKING:
    from apps.assetmanagement.models import Asset


logger = logging.getLogger(__name__)


def notify_dept_managers(
    asset: "Asset",
    notification_type: Notification.NotificationType,
    title: str,
    message: str,
    priority: Notification.Priority = Notification.Priority.MEDIUM,
    related_url: str | None = None,
) -> None:
    """
    向资产所属部门的所有 dept_manager 发送通知。

    Args:
        asset: 资产实例
        notification_type: 通知类型(approval/status_change/system)
        title: 通知标题
        message: 通知内容
        priority: 优先级(low/medium/high)
        related_url: 关联页面路径
    """
    from apps.usermanagement.models import Employee, EmployeeRole, EmployeeStatus
    from core.department_scope import resolve_asset_department_codes

    dept_codes = resolve_asset_department_codes(asset)
    if not dept_codes:
        # 无法归属部门,仅通知操作人(由调用方处理)
        return

    # 查找该部门的所有 dept_manager
    managers = Employee.objects.filter(
        employee_department__department_code__in=dept_codes,
        role=EmployeeRole.DEPT_MANAGER,
        employee_status=EmployeeStatus.ACTIVE,
        is_deleted=False,
    ).values_list("employee_jobcode", flat=True)

    # 批量持久化(失败降级逐条+单次重试,死信留痕) → WS 推送与持久化解耦
    created = persist_notifications(
        list(managers),
        notification_type=notification_type,
        title=title,
        message=message,
        priority=priority,
        related_asset_code=asset.asset_code,
        related_url=related_url,
    )
    for notification in created:
        push_notification_ws(notification)


def send_notification_on_commit(
    asset: "Asset",
    notification_type: Notification.NotificationType,
    title: str,
    message: str,
    priority: Notification.Priority = Notification.Priority.MEDIUM,
    related_url: str | None = None,
) -> None:
    """
    事务提交后向资产归属部门经理发送通知(B6)。

    必须与 @transaction.atomic 配合使用:将通知注册到 on_commit,
    确保数据提交成功后才推送,避免事务回滚导致误报。
    在非事务块内调用会立即抛出 TransactionManagementError,防止通知过早发送。

    Args:
        asset: 资产实例
        notification_type: 通知类型(approval/status_change/system)
        title: 通知标题
        message: 通知内容
        priority: 优先级(low/medium/high)
        related_url: 关联页面路径
    """
    if not connection.in_atomic_block:
        raise TransactionManagementError("send_notification_on_commit 必须在 @transaction.atomic 事务块内调用")

    # 【BF-252/2.1】注册前捕获请求上下文快照: Django 可能把 on_commit 回调调度到非请求线程,
    # 快照经 run_with_request_context 在执行点恢复, 保证失败日志仍带原 trace_id(OC-1)
    snapshot = capture_request_context()

    def _notify_after_commit() -> None:
        try:
            notify_dept_managers(
                asset=asset,
                notification_type=notification_type,
                title=title,
                message=message,
                priority=priority,
                related_url=related_url,
            )
        except Exception as e:
            # 【A5/OC-3】去 exc_info 防连接串/业务值落盘; 堆栈走 Sentry 捕获唯一出口
            capture_exception_safe(e)
            logger.error(
                "on_commit 通知发送失败 (asset=%s, notification_type=%s): %s",
                asset.asset_code,
                notification_type,
                exception_type(e),
            )

    transaction.on_commit(lambda: run_with_request_context(snapshot, _notify_after_commit), robust=True)
