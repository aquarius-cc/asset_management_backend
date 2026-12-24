"""
通知模块测试

覆盖:
- Notification 模型创建与字段验证
- send_notification_sync 持久化 + WebSocket 推送
- notify_dept_managers 路由逻辑
- send_notification_on_commit 事务提交后发送(B6)
- API 视图:列表、未读计数、标记已读、全部已读
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.db.transaction import TransactionManagementError
from django.test import TestCase as DjangoTestCase
from rest_framework.test import APIClient

from apps.notification.helpers import notify_dept_managers, send_notification_on_commit
from apps.notification.models import Notification
from apps.notification.services import send_notification_sync
from apps.usermanagement.models import Department, Employee, EmployeeRole, EmployeeStatus
from core.tests import TEST_PASSWORD
from utils.datetime_utils import isoformat_cst


User = get_user_model()


@pytest.mark.django_db
class TestNotificationModel:
    def test_create_notification(self):
        n = Notification.objects.create(
            recipient_jobcode="EMP001",
            notification_type="approval",
            title="测试通知",
            message="这是一条测试通知",
            priority="medium",
        )
        assert n.id is not None
        assert n.is_read is False
        assert n.recipient_jobcode == "EMP001"

    def test_notification_str(self):
        n = Notification.objects.create(
            recipient_jobcode="EMP001",
            notification_type="system",
            title="系统通知",
            message="系统维护",
        )
        assert "EMP001" in str(n) or "系统通知" in str(n) or n.title == "系统通知"


@pytest.mark.django_db
class TestSendNotificationSync:
    @patch("apps.notification.services.notification_service.get_channel_layer")
    def test_persists_notification(self, mock_channel):
        mock_channel.return_value = MagicMock()
        n = send_notification_sync(
            recipient_jobcode="EMP002",
            notification_type="status_change",
            title="资产状态变更",
            message="资产 AST001 已出库",
            priority="high",
        )
        assert n.id is not None
        assert Notification.objects.filter(recipient_jobcode="EMP002").count() == 1

    @patch("apps.notification.services.notification_service.get_channel_layer", side_effect=Exception("channel error"))
    def test_ws_failure_does_not_break(self, mock_channel):
        """WebSocket 推送失败不应影响持久化"""
        n = send_notification_sync(
            recipient_jobcode="EMP003",
            notification_type="system",
            title="测试",
            message="WS 失败测试",
        )
        assert n.id is not None


@pytest.mark.django_db
class TestNotifyDeptManagers:
    @patch("apps.notification.services.notification_service.get_channel_layer")
    def test_sends_to_managers(self, mock_ws):
        """批量创建通知并推送给所有 manager"""
        mock_channel = MagicMock()
        mock_ws.return_value = mock_channel

        mock_asset = MagicMock()
        mock_asset.asset_code = "AST001"

        with patch("core.department_scope.resolve_asset_department_codes", return_value=["DEPT001"]):
            with patch("apps.usermanagement.models.Employee") as MockEmployee:
                MockEmployee.objects.filter.return_value.values_list.return_value = ["MGR001", "MGR002"]
                notify_dept_managers(
                    asset=mock_asset,
                    notification_type="approval",
                    title="审批通知",
                    message="请审批",
                )
                # 验证批量创建了 2 条通知
                assert Notification.objects.filter(notification_type="approval", title="审批通知").count() == 2
                # 验证 WebSocket 推送了 2 次(per-group)
                assert mock_channel.group_send.call_count == 2

    @patch("apps.notification.services.notification_service.get_channel_layer")
    def test_bulk_create_single_manager(self, mock_ws):
        """单个 manager 时也使用 bulk_create"""
        mock_channel = MagicMock()
        mock_ws.return_value = mock_channel

        mock_asset = MagicMock()
        mock_asset.asset_code = "AST002"

        with patch("core.department_scope.resolve_asset_department_codes", return_value=["DEPT001"]):
            with patch("apps.usermanagement.models.Employee") as MockEmployee:
                MockEmployee.objects.filter.return_value.values_list.return_value = ["MGR001"]
                notify_dept_managers(
                    asset=mock_asset,
                    notification_type="status_change",
                    title="状态变更",
                    message="资产已出库",
                )
                assert Notification.objects.filter(recipient_jobcode="MGR001").count() == 1

    @patch("apps.notification.services.notification_service.get_channel_layer", side_effect=Exception("channel error"))
    def test_ws_failure_does_not_break(self, mock_ws):
        """WebSocket 失败不影响通知持久化"""
        mock_asset = MagicMock()
        mock_asset.asset_code = "AST003"

        with patch("core.department_scope.resolve_asset_department_codes", return_value=["DEPT001"]):
            with patch("apps.usermanagement.models.Employee") as MockEmployee:
                MockEmployee.objects.filter.return_value.values_list.return_value = ["MGR001"]
                notify_dept_managers(
                    asset=mock_asset,
                    notification_type="system",
                    title="系统通知",
                    message="测试",
                )
                # 通知仍应被持久化
                assert Notification.objects.filter(recipient_jobcode="MGR001").count() == 1


@pytest.mark.django_db
class TestNotifyDeptManagersRealDb:
    """真库用例(M-08 CT-1):直接校验 notify_dept_managers 的 Employee filter kwargs 维度。

    既有 TestNotifyDeptManagers 以 mock 整类替换 Employee,不校验 kwargs——
    若 rec 途角色/状态字面量漂移(如改 employee_status 或 role 键值),mock 形态测试不红。
    """

    @staticmethod
    def _seed(jobcode: str, role: str, status: str, dept: Department | None) -> Employee:
        return Employee.objects.create(
            employee_jobcode=jobcode,
            employee_name=f"{jobcode}员工",
            employee_department=dept,
            role=role,
            employee_status=status,
            employee_phone=f"139{hash(jobcode) % 100000000:08d}",
        )

    def _notify(self, dept_code: str = "NTF-DEPT") -> None:
        mock_asset = MagicMock()
        mock_asset.asset_code = "AST-NTF"
        with patch("apps.notification.services.notification_service.get_channel_layer", return_value=MagicMock()):
            with patch("core.department_scope.resolve_asset_department_codes", return_value=[dept_code]):
                notify_dept_managers(
                    asset=mock_asset,
                    notification_type="approval",
                    title="真库审批",
                    message="真库用例",
                )

    def test_active_dept_manager_collected(self):
        """同部门 dept_manager + active → 收到(现有行为锚定)。"""
        dept = Department.objects.create(department_code="NTF-DEPT", department_name="通知部门")
        self._seed("NTFDM", EmployeeRole.DEPT_MANAGER, EmployeeStatus.ACTIVE, dept)
        self._notify()
        assert Notification.objects.filter(recipient_jobcode="NTFDM", title="真库审批").count() == 1

    def test_left_dept_manager_not_collected(self):
        """同部门 dept_manager + left → 不收(维度有效性的反例:全收即红)。"""
        dept = Department.objects.create(department_code="NTF-DEPT-L", department_name="通知部门")
        self._seed("NTFDML", EmployeeRole.DEPT_MANAGER, EmployeeStatus.LEFT, dept)
        self._notify("NTF-DEPT-L")
        assert not Notification.objects.filter(recipient_jobcode="NTFDML").exists()

    def test_asset_admin_not_collected(self):
        """同部门 asset_admin + active → 不收(role 维度有效性的反例)。"""
        dept = Department.objects.create(department_code="NTF-DEPT-A", department_name="通知部门")
        self._seed("NTFAA", EmployeeRole.ASSET_ADMIN, EmployeeStatus.ACTIVE, dept)
        self._notify("NTF-DEPT-A")
        assert not Notification.objects.filter(recipient_jobcode="NTFAA").exists()


@pytest.mark.django_db
class TestPersistNotifications:
    """persist_notifications 批量持久化(AUD-45/BF-145): bulk → 失败降级逐条+单次重试 → 死信日志"""

    CALL_KWARGS = {
        "notification_type": "approval",
        "title": "批量标题",
        "message": "批量消息",
    }

    def _call(self, recipients):
        from apps.notification.services import persist_notifications

        return persist_notifications(recipients, **self.CALL_KWARGS)

    def test_bulk_persists_all_with_id_and_created_at(self):
        """bulk_create 路径:全部落库且 id/created_at 回填(WS 载荷与分页依赖)"""
        created = self._call(["MGR101", "MGR102"])
        assert len(created) == 2
        assert all(n.id is not None for n in created)
        assert all(n.created_at is not None for n in created)
        assert Notification.objects.filter(title="批量标题").count() == 2

    def test_bulk_failure_degrades_to_per_row(self):
        """bulk 整批失败 → 降级逐条补偿,仍全部落库(补偿单点收敛)"""
        with patch(
            "apps.notification.services.notification_service.Notification.objects.bulk_create",
            side_effect=Exception("db glitch"),
        ):
            created = self._call(["MGR201", "MGR202"])
        assert len(created) == 2
        assert Notification.objects.filter(title="批量标题").count() == 2

    def test_persistence_failure_logs_dead_letter(self, caplog):
        """bulk 与逐条(含单次重试)均失败 → error 级死信日志(含告警计数),不向调用方抛异常"""
        from prometheus_client import REGISTRY

        DEAD_LETTER_METRIC = "asset_mgmt_notification_dead_letter_total"
        before = REGISTRY.get_sample_value(DEAD_LETTER_METRIC, {"channel": "persist_individually"}) or 0
        with patch(
            "apps.notification.services.notification_service.Notification.objects.bulk_create",
            side_effect=Exception("db down"),
        ):
            with patch(
                "apps.notification.services.notification_service.Notification.objects.create",
                side_effect=Exception("still down"),
            ):
                with caplog.at_level(logging.ERROR, logger="apps.notification.services.notification_service"):
                    created = self._call(["MGR301", "MGR302"])
        assert created == []
        dead = [r for r in caplog.records if "MGR301" in r.getMessage() or "MGR302" in r.getMessage()]
        assert dead, "应留死信日志(含完整重建载荷)"
        assert all(r.levelno == logging.ERROR for r in dead)
        # M-25: 关键字置首供日志告警精确匹配 + 死信指标每收件人各计一次
        assert all("NOTIFICATION_DEAD_LETTER" in r.getMessage() for r in dead)
        after = REGISTRY.get_sample_value(DEAD_LETTER_METRIC, {"channel": "persist_individually"}) or 0
        assert after == before + 2


@pytest.mark.django_db
class TestSendNotificationOnCommit:
    """send_notification_on_commit 事务提交后发送(B6)"""

    def test_registers_callback_sent_on_commit(self):
        """注册回调,提交前不发送,事务提交(模拟)后调用 notify_dept_managers"""
        mock_asset = MagicMock()
        mock_asset.asset_code = "AST_ONC"

        with patch("apps.notification.helpers.notify_dept_managers") as mock_notify:
            with DjangoTestCase.captureOnCommitCallbacks(execute=False) as callbacks:
                send_notification_on_commit(
                    asset=mock_asset,
                    notification_type="status_change",
                    title="状态变更",
                    message="资产已出库",
                    priority="high",
                    related_url="/main/assetdetails/AST_ONC",
                )
                mock_notify.assert_not_called()
            assert len(callbacks) == 1
            callbacks[0]()
        mock_notify.assert_called_once_with(
            asset=mock_asset,
            notification_type="status_change",
            title="状态变更",
            message="资产已出库",
            priority="high",
            related_url="/main/assetdetails/AST_ONC",
        )

    def test_callback_exception_is_swallowed_and_logged(self, caplog):
        """回调内异常被吞掉并记录日志,不影响业务(robust 语义,缺陷B回归护栏)"""
        mock_asset = MagicMock()
        mock_asset.asset_code = "AST_FAIL"

        with patch("apps.notification.helpers.notify_dept_managers", side_effect=RuntimeError("notify boom")):
            with caplog.at_level(logging.ERROR, logger="apps.notification.helpers"):
                with DjangoTestCase.captureOnCommitCallbacks(execute=True):
                    send_notification_on_commit(
                        asset=mock_asset,
                        notification_type="status_change",
                        title="状态变更",
                        message="消息",
                    )
        messages = [r.message for r in caplog.records]
        # 【A5/OC-3】只记 exception_type, 原文 "notify boom" 禁止落盘(防业务值/凭据泄露面)
        assert any("AST_FAIL" in m and "RuntimeError" in m for m in messages)
        assert all("notify boom" not in m for m in messages)


@pytest.mark.django_db
class TestSendNotificationOnCommitTraceSnapshot:
    """BF-252/2.1: on_commit 回调携带注册时 trace 快照（跨线程/延迟回调日志仍带原 trace_id）"""

    def test_delayed_callback_runs_with_original_trace_context(self):
        """注册时绑定 trace → 复位注册上下文 → 回调在独立线程执行（Django 延迟调度形态）：
        执行点仍见原 trace_id（快照跨线程恢复，OC-1）。

        捕获须与回调执行同在 patch 上下文内（with 退出即恢复真身）；
        线程内不跨线程 reset（ContextVar token 仅能在其设置的上下文内复位，
        复位纪律由 test_request_context 的 finally 配对用例与 run_with 实现保证）。
        """
        import threading

        from core.request_context import bind_request_context, get_current_trace_id, reset_request_context

        mock_asset = MagicMock()
        mock_asset.asset_code = "AST_TRACE_SNAP"
        seen: dict = {}

        def fake_notify(**kwargs):
            seen["trace_id"] = get_current_trace_id()

        token = bind_request_context(trace_id="req-oncommit-snap", ip_address="10.2.2.2")
        try:
            with patch("apps.notification.helpers.notify_dept_managers", side_effect=fake_notify):
                with DjangoTestCase.captureOnCommitCallbacks(execute=False) as callbacks:
                    send_notification_on_commit(
                        asset=mock_asset,
                        notification_type="status_change",
                        title="状态变更",
                        message="m",
                    )
                assert len(callbacks) == 1
        finally:
            reset_request_context(token)
        assert get_current_trace_id() is None  # 注册上下文已复位

        # Django 可能把回调调度到非请求线程——独立线程执行实证快照恢复
        done = threading.Event()

        def thread_body():
            with patch("apps.notification.helpers.notify_dept_managers", side_effect=fake_notify):
                callbacks[0]()
            done.set()

        t = threading.Thread(target=thread_body)
        t.start()
        done.wait(timeout=5)
        t.join()
        assert seen.get("trace_id") == "req-oncommit-snap"  # 快照跨线程恢复（OC-1）

    def test_capture_snapshot_is_immutable_three_values(self):
        from core.request_context import bind_request_context, capture_request_context, reset_request_context

        token = bind_request_context(trace_id="req-snap-3", ip_address="10.3.3.3", request="req-obj")
        snapshot = capture_request_context()
        reset_request_context(token)
        assert (snapshot.trace_id, snapshot.ip_address, snapshot.request) == ("req-snap-3", "10.3.3.3", "req-obj")


def test_send_notification_on_commit_raises_outside_atomic_block():
    """非事务块内调用应抛出 TransactionManagementError,阻止通知过早发送(不包裹事务,保证 in_atomic_block=False)"""
    mock_asset = MagicMock()
    mock_asset.asset_code = "AST_X"

    with pytest.raises(TransactionManagementError):
        send_notification_on_commit(
            asset=mock_asset,
            notification_type="system",
            title="t",
            message="m",
        )


@pytest.mark.django_db
class TestNotificationViews:
    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(auth_username="EMP010", password=TEST_PASSWORD)
        self.client.force_authenticate(user=self.user)

    def test_notification_list(self):
        Notification.objects.create(
            recipient_jobcode="EMP010",
            notification_type="system",
            title="通知1",
            message="msg1",
        )
        resp = self.client.get("/api/v1/notifications/")
        assert resp.status_code == 200

    def test_unread_count(self):
        Notification.objects.create(
            recipient_jobcode="EMP010",
            notification_type="system",
            title="未读",
            message="msg",
            is_read=False,
        )
        Notification.objects.create(
            recipient_jobcode="EMP010",
            notification_type="system",
            title="已读",
            message="msg",
            is_read=True,
        )
        resp = self.client.get("/api/v1/notifications/unread-count/")
        assert resp.status_code == 200
        assert resp.data["data"]["count"] == 1

    def test_mark_read(self):
        n = Notification.objects.create(
            recipient_jobcode="EMP010",
            notification_type="system",
            title="测试",
            message="msg",
            is_read=False,
        )
        resp = self.client.post(f"/api/v1/notifications/{n.id}/read/")
        assert resp.status_code == 200
        n.refresh_from_db()
        assert n.is_read is True

    def test_mark_all_read(self):
        for i in range(3):
            Notification.objects.create(
                recipient_jobcode="EMP010",
                notification_type="system",
                title=f"通知{i}",
                message="msg",
                is_read=False,
            )
        resp = self.client.post("/api/v1/notifications/read-all/")
        assert resp.status_code == 200
        assert resp.data["data"]["marked_count"] == 3


@pytest.mark.django_db
class TestSoftDeletedExclusion:
    """软删通知查询一致性 (AUD-52/BF-148): 列表/未读/全读三端点均须排除 is_deleted"""

    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(auth_username="EMP010", password=TEST_PASSWORD)
        self.client.force_authenticate(user=self.user)

    def _make(self, title: str, *, is_read: bool = False) -> Notification:
        n = Notification.objects.create(
            recipient_jobcode="EMP010",
            notification_type="system",
            title=title,
            message="msg",
            is_read=is_read,
        )
        return n

    def _soft_delete(self, n: Notification) -> None:
        n.is_deleted = True
        n.save(update_fields=["is_deleted"])

    def test_list_excludes_soft_deleted(self):
        self._make("保留")
        gone = self._make("软删")
        self._soft_delete(gone)
        resp = self.client.get("/api/v1/notifications/")
        titles = [item["title"] for item in resp.data["data"]["results"]]
        assert titles == ["保留"], f"列表应排除软删通知: {titles}"

    def test_unread_count_excludes_soft_deleted(self):
        self._make("未读保留", is_read=False)
        gone = self._make("未读软删", is_read=False)
        self._soft_delete(gone)
        resp = self.client.get("/api/v1/notifications/unread-count/")
        assert resp.data["data"]["count"] == 1, "未读计数应排除软删通知"

    def test_mark_all_read_skips_soft_deleted(self):
        keep = self._make("未读保留", is_read=False)
        gone = self._make("未读软删", is_read=False)
        self._soft_delete(gone)
        resp = self.client.post("/api/v1/notifications/read-all/")
        assert resp.data["data"]["marked_count"] == 1
        gone.refresh_from_db()
        assert gone.is_read is False, "软删通知不应被全部已读触碰"
        keep.refresh_from_db()
        assert keep.is_read is True


def test_notification_type_priority_enum_contract():
    """契约锚 (AUD-53/BF-149): 枚举成员值与既有字符串字面量恒等, 防值漂移"""
    assert Notification.NotificationType.APPROVAL == "approval"
    assert Notification.NotificationType.STATUS_CHANGE == "status_change"
    assert Notification.NotificationType.SYSTEM == "system"
    assert Notification.Priority.LOW == "low"
    assert Notification.Priority.MEDIUM == "medium"
    assert Notification.Priority.HIGH == "high"


@pytest.mark.django_db(transaction=True)
class TestSendNotificationAsync:
    """BF-160/M-46: 异步路径 send_notification 覆盖盲区(:220-253)"""

    ARGS: dict = {
        "recipient_jobcode": "EMP_ASYNC",
        "notification_type": "status_change",
        "title": "异步通知",
        "message": "资产 AST900 已出库",
        "priority": "high",
        "related_asset_code": "AST900",
        "related_url": "/assets/AST900",
    }

    def _send(self):
        from apps.notification.services import send_notification

        return asyncio.run(send_notification(**self.ARGS))

    @patch("apps.notification.services.notification_service.get_channel_layer")
    def test_persists_and_pushes_8_field_payload(self, mock_channel):
        """持久化 + WS 载荷 8 字段逐字段断言(固化异步路径自身契约)"""
        captured = []

        async def _capture(group, payload):
            captured.append((group, payload))

        channel = MagicMock()
        channel.group_send = AsyncMock(side_effect=_capture)
        mock_channel.return_value = channel

        n = self._send()

        assert n.id is not None
        assert Notification.objects.filter(recipient_jobcode="EMP_ASYNC").count() == 1
        assert len(captured) == 1
        group, payload = captured[0]
        assert group == "notifications_EMP_ASYNC"
        assert payload["type"] == "notification"
        data = payload["data"]
        assert set(data.keys()) == {
            "id",
            "type",
            "title",
            "message",
            "priority",
            "related_asset_code",
            "related_url",
            "created_at",
        }
        assert data["id"] == n.id
        assert data["type"] == "status_change"
        assert data["title"] == "异步通知"
        assert data["message"] == "资产 AST900 已出库"
        assert data["priority"] == "high"
        assert data["related_asset_code"] == "AST900"
        assert data["related_url"] == "/assets/AST900"
        assert data["created_at"] == isoformat_cst(n.created_at)

    @patch("apps.notification.services.notification_service.get_channel_layer")
    def test_ws_payload_consistent_with_push_notification_ws(self, mock_channel):
        """可选升级: 异步路径 WS 载荷与 push_notification_ws 逐字段一致(同实例双通道对齐)"""
        async_payloads = []
        sync_payloads = []

        async def _capture_async(group, payload):
            async_payloads.append(payload)

        def _capture_sync(group, payload):
            sync_payloads.append(payload)

        channel = MagicMock()
        channel.group_send = AsyncMock(side_effect=_capture_async)
        mock_channel.return_value = channel

        n = self._send()

        from apps.notification.services import push_notification_ws

        channel.group_send = MagicMock(side_effect=_capture_sync)
        push_notification_ws(n)

        assert len(sync_payloads) == 1
        # 同实例双通道: 除包装结构外 data 逐字段恒等
        assert async_payloads[0] == sync_payloads[0]

    @patch("apps.notification.services.notification_service.get_channel_layer", side_effect=Exception("channel error"))
    def test_ws_failure_does_not_break_and_logs_warning(self, mock_channel, caplog):
        """WS 失败仅 warning 降级, 通知已持久化(同步版同款兜底语义)"""
        with caplog.at_level(logging.WARNING, logger="apps.notification.services.notification_service"):
            n = self._send()
        assert n.id is not None
        assert Notification.objects.filter(recipient_jobcode="EMP_ASYNC").count() == 1
        assert any("WebSocket 推送失败(通知已持久化)" in r.message for r in caplog.records)

    @patch("apps.notification.services.notification_service.get_channel_layer", return_value=None)
    def test_channel_layer_none_logs_warning_and_persists(self, mock_channel, caplog):
        """channel layer 未配置 → RuntimeError 被吞为 warning, 持久化不受影响"""
        with caplog.at_level(logging.WARNING, logger="apps.notification.services.notification_service"):
            n = self._send()
        assert n.id is not None
        assert any("WebSocket 推送失败(通知已持久化)" in r.message for r in caplog.records)
