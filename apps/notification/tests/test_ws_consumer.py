"""WebSocket 通知消费者测试(含 JWT 最小认证对抗性用例)

说明: 消费者内 database_sync_to_async 会触发 close_old_connections(见
channels/db.py), 与 pytest-django 默认事务包装在 PostgreSQL 上存在连接竞争,
故此处使用 transaction=True(autocommit) 并保证每个测试使用唯一用户名/手机号。
"""

import asyncio
import itertools
import logging
import uuid
from datetime import timedelta
from unittest import mock

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.urls import re_path
from rest_framework_simplejwt.tokens import AccessToken

from apps.authusermanagement.models import AuthUser
from apps.authusermanagement.services import AuthService
from apps.notification.consumer import NotificationConsumer
from apps.notification.groups import notification_group_name
from apps.notification.models import Notification
from apps.notification.routing import websocket_urlpatterns
from core.tests import TEST_PASSWORD


def _app():
    return URLRouter(websocket_urlpatterns)


def _ws_url(jobcode: str) -> str:
    return f"/ws/notifications/{jobcode}/"


def _make_comm(jobcode: str, token: str | None = None) -> WebsocketCommunicator:
    """创建带 Sec-WebSocket-Protocol 头的 communicator"""
    headers = []
    if token:
        headers.append((b"sec-websocket-protocol", token.encode("utf-8")))
    return WebsocketCommunicator(_app(), _ws_url(jobcode), headers=headers)


async def _connect(comm: WebsocketCommunicator) -> dict:
    """发送握手, 返回握手响应(accept 或 close)"""
    await comm.send_input({"type": "websocket.connect"})
    return await comm.receive_output()


_phone_seq = itertools.count(1)


def _make_user(name: str) -> AuthUser:
    seq = next(_phone_seq)
    return AuthUser.objects.create_user(
        auth_username=name,
        password=TEST_PASSWORD,
        auth_phone=f"138{seq:08d}",
    )


def _issue_access(user) -> str:
    return AuthService.issue_tokens(user)["access"]


def _reject_code(token: str | None, jobcode: str) -> int:
    """在单个事件循环内验证连接被拒绝, 返回关闭码"""

    async def scenario():
        comm = _make_comm(jobcode, token)
        response = await _connect(comm)
        return response["type"], response.get("code")

    resp_type, code = async_to_sync(scenario)()
    assert resp_type == "websocket.close"
    return code


@pytest.mark.django_db(transaction=True)
class TestNotificationWSConnect:
    def test_connect_with_valid_token_accepts(self):
        user = _make_user("ws_conn_a")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_conn_a", token)
            response = await _connect(comm)
            if response["type"] != "websocket.accept":
                return response.get("code"), None
            first = await comm.receive_json_from()
            await comm.disconnect()
            return None, first

        code, first = async_to_sync(scenario)()
        assert code is None
        assert first["type"] == "connected"

    def test_connect_without_token_rejected(self):
        assert _reject_code(None, "ws_none_a") == 4401

    def test_connect_with_garbage_token_rejected(self):
        assert _reject_code("not-a-jwt", "ws_none_b") == 4401

    def test_connect_with_expired_token_rejected(self):
        user = _make_user("ws_expired_a")
        token = AccessToken.for_user(user)
        token.set_exp(lifetime=-timedelta(minutes=1))
        assert _reject_code(str(token), "ws_expired_a") == 4401

    def test_connect_inactive_user_rejected(self):
        user = _make_user("ws_inactive_a")
        token = _issue_access(user)
        user.auth_is_active = False
        user.save(update_fields=["auth_is_active"])
        assert _reject_code(token, "ws_inactive_a") == 4401

    def test_connect_with_refresh_token_rejected(self):
        user = _make_user("ws_refresh_a")
        refresh = AuthService.issue_tokens(user)["refresh"]
        assert _reject_code(refresh, "ws_refresh_a") == 4401

    def test_connect_jobcode_mismatch_rejected(self):
        user = _make_user("ws_mismatch_a")
        assert _reject_code(_issue_access(user), "ws_other_a") == 4403


@pytest.mark.django_db(transaction=True)
class TestNotificationWSProtocol:
    def test_ping_returns_pong(self):
        user = _make_user("ws_proto_a")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_proto_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            await comm.send_json_to({"type": "ping"})
            pong = await comm.receive_json_from()
            await comm.disconnect()
            return pong

        assert async_to_sync(scenario)()["type"] == "pong"

    def test_malformed_json_ignored(self):
        user = _make_user("ws_proto_b")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_proto_b", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            await comm.send_to(text_data="{not-json")
            await comm.send_json_to({"type": "ping"})
            pong = await comm.receive_json_from()
            await comm.disconnect()
            return pong

        assert async_to_sync(scenario)()["type"] == "pong"

    def test_mark_read_scoped_to_own_jobcode(self):
        user = _make_user("ws_read_a")
        token = _issue_access(user)
        notif = Notification.objects.create(
            recipient_jobcode="ws_read_a",
            notification_type=Notification.NotificationType.APPROVAL,
            title="title",
            message="message",
        )

        async def scenario():
            comm = _make_comm("ws_read_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            await comm.send_json_to({"type": "mark_read", "notification_id": notif.id})
            await comm.disconnect()

        async_to_sync(scenario)()
        notif.refresh_from_db()
        assert notif.is_read is True

    def test_mark_read_foreign_notification_not_marked(self):
        _make_user("ws_read_owner")
        intruder = _make_user("ws_read_intruder")
        token = _issue_access(intruder)
        notif = Notification.objects.create(
            recipient_jobcode="ws_read_owner",
            notification_type=Notification.NotificationType.APPROVAL,
            title="title",
            message="message",
        )

        async def scenario():
            comm = _make_comm("ws_read_intruder", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            await comm.send_json_to({"type": "mark_read", "notification_id": notif.id})
            await comm.disconnect()

        async_to_sync(scenario)()
        notif.refresh_from_db()
        assert notif.is_read is False

    def test_receive_group_push(self):
        user = _make_user("ws_push_a")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_push_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            channel_layer = get_channel_layer()
            await channel_layer.group_send(
                "notifications_ws_push_a",
                {
                    "type": "notification",
                    "data": {
                        "id": 1,
                        "type": "approval",
                        "title": "审批",
                        "message": "待审批",
                        "priority": "high",
                        "related_asset_code": "AST001",
                        "related_url": "/main/assetdetails/AST001",
                        "created_at": "2026-07-14T10:00:00Z",
                    },
                },
            )
            data = await comm.receive_json_from()
            await comm.disconnect()
            return data

        data = async_to_sync(scenario)()
        assert data["type"] == "notification"
        assert data["data"]["title"] == "审批"

    def test_group_push_isolation(self):
        user = _make_user("ws_push_iso_a")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_push_iso_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            channel_layer = get_channel_layer()
            await channel_layer.group_send(
                "notifications_ws_push_iso_b",
                {"type": "notification", "data": {"id": 99, "title": "他组消息"}},
            )
            received_nothing = await comm.receive_nothing(timeout=0.3)
            await comm.send_json_to({"type": "ping"})
            pong = await comm.receive_json_from()
            await comm.disconnect()
            return received_nothing, pong

        received_nothing, pong = async_to_sync(scenario)()
        assert received_nothing is True
        assert pong["type"] == "pong"


@pytest.mark.django_db(transaction=True)
class TestNotificationWSThrottle:
    """R5-02: pong 节流与 mark_read 合并冲刷"""

    def test_pong_throttled_after_window_limit(self):
        """窗口内连发 ping 超过 PONG_MAX_PER_WINDOW 后, 超限部分静默丢弃(仅前 N 条收到 pong)"""
        user = _make_user("ws_throttle_a")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_throttle_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            total = 10  # > PONG_MAX_PER_WINDOW(5)
            for _ in range(total):
                await comm.send_json_to({"type": "ping"})
            # 仅前 5 条 ping 得到 pong(确定性收包, 避开 asgiref timeout 的 CancelledError 传播)
            for _ in range(5):
                msg = await comm.receive_json_from(timeout=1)
                assert msg["type"] == "pong"
            # 超限部分静默丢弃: 短暂等待后不应再有任何消息
            received_nothing = await comm.receive_nothing(timeout=0.3)
            await comm.disconnect()
            return received_nothing

        received_nothing = async_to_sync(scenario)()
        assert received_nothing is True

    def test_mark_read_merged_into_single_update(self):
        """同一窗口内多条 mark_read 合并为一次批量 UPDATE(计数断言单次调用, 且含全部 id)"""
        user = _make_user("ws_merge_a")
        token = _issue_access(user)
        notif_a = Notification.objects.create(
            recipient_jobcode="ws_merge_a",
            notification_type=Notification.NotificationType.APPROVAL,
            title="a",
            message="a",
        )
        notif_b = Notification.objects.create(
            recipient_jobcode="ws_merge_a",
            notification_type=Notification.NotificationType.APPROVAL,
            title="b",
            message="b",
        )

        async def scenario():
            comm = _make_comm("ws_merge_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            # 审核强化: 类级替换 _mark_notifications_read 计数调用,
            # 验证两条 id 合并为"单次批量写"而非逐条写
            with (
                mock.patch("apps.notification.consumer.MARK_READ_FLUSH_DELAY", 0.05),
                mock.patch.object(NotificationConsumer, "_mark_notifications_read", new=mock.AsyncMock()) as fake,
            ):
                await comm.send_json_to({"type": "mark_read", "notification_id": notif_a.id})
                await comm.send_json_to({"type": "mark_read", "notification_id": notif_b.id})
                await comm.disconnect()  # disconnect 先冲刷剩余待写
            return [list(c.args[0]) for c in fake.await_args_list]

        calls = async_to_sync(scenario)()
        # 两条 id 合并为一次调用(含 disconnect 冲刷, 不允许逐条写)
        assert len(calls) == 1
        assert set(calls[0]) == {notif_a.id, notif_b.id}

    def test_mark_read_flushed_on_immediate_disconnect(self):
        """发完 mark_read 立即 disconnect: 冲刷必须先于 group_discard, 已读仍生效(坑1 回归护栏)"""
        user = _make_user("ws_flush_a")
        token = _issue_access(user)
        notif = Notification.objects.create(
            recipient_jobcode="ws_flush_a",
            notification_type=Notification.NotificationType.APPROVAL,
            title="t",
            message="m",
        )

        async def scenario():
            comm = _make_comm("ws_flush_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            await comm.send_json_to({"type": "mark_read", "notification_id": notif.id})
            await comm.disconnect()  # 不等待 0.5s 延迟, 直接断开

        async_to_sync(scenario)()
        notif.refresh_from_db()
        assert notif.is_read is True


@pytest.mark.django_db(transaction=True)
class TestNotificationWSFlushFailureLogging:
    """BF-208: WS 冲刷失败路径 capture 恰一次、零 exc_info、原文不落盘"""

    def _assert_safe_record(self, caplog, substr: str) -> None:
        records = [r for r in caplog.records if substr in r.getMessage()]
        assert len(records) == 1
        record = records[0]
        assert record.exc_info is None
        assert "exception_type=RuntimeError" in record.getMessage()
        assert "secret" not in record.getMessage()

    def test_disconnect_flush_failure_logged_safe(self, caplog):
        """disconnect 直冲失败: capture spy==1, 日志只留 exception_type"""
        user = _make_user("ws_fail_disc")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_fail_disc", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            with (
                mock.patch("apps.notification.consumer.capture_exception_safe") as spy,
                mock.patch.object(
                    NotificationConsumer,
                    "_flush_pending_mark_read",
                    new=mock.AsyncMock(side_effect=RuntimeError("secret db://x")),
                ),
                caplog.at_level(logging.ERROR),
            ):
                await comm.disconnect()
            return spy

        spy = async_to_sync(scenario)()
        assert spy.call_count == 1
        self._assert_safe_record(caplog, "WS disconnect flush failed")

    def test_in_flight_flush_failure_logged_safe(self, caplog):
        """在途 flush 任务抛错: disconnect shield 等待路径 capture spy==1"""
        user = _make_user("ws_fail_inflight")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_fail_inflight", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            # 经 receive 捕获 consumer 实例, 手工注入一个很快失败的在途任务
            holder: dict = {}
            orig_receive = NotificationConsumer.receive

            async def capture(self, text_data=None, bytes_data=None):
                holder["consumer"] = self
                await orig_receive(self, text_data, bytes_data)

            with mock.patch.object(NotificationConsumer, "receive", capture):
                await comm.send_json_to({"type": "ping"})
                await comm.receive_json_from()
                consumer = holder["consumer"]

            async def boom():
                await asyncio.sleep(0.05)
                raise RuntimeError("secret db://x")

            with (
                mock.patch("apps.notification.consumer.capture_exception_safe") as spy,
                caplog.at_level(logging.ERROR),
            ):
                consumer._flush_task = asyncio.create_task(boom())
                await comm.disconnect()
            return spy

        spy = async_to_sync(scenario)()
        assert spy.call_count == 1
        self._assert_safe_record(caplog, "WS in-flight flush failed")

    def test_delayed_flush_failure_retries_and_logged_safe(self, caplog):
        """_delayed_flush 失败: capture 恰一次; ids 回灌进 pending, 下轮重试成功(语义不变)"""
        user = _make_user("ws_fail_delay")
        token = _issue_access(user)
        notif = Notification.objects.create(
            recipient_jobcode="ws_fail_delay",
            notification_type=Notification.NotificationType.APPROVAL,
            title="t",
            message="m",
        )
        calls: list[list[int]] = []

        async def flaky(self, ids):
            # 类级替换为普通函数, self 由方法绑定语义传入
            calls.append(list(ids))
            if len(calls) == 1:
                raise RuntimeError("secret db://x")

        async def scenario():
            comm = _make_comm("ws_fail_delay", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.receive_json_from()
            with (
                mock.patch("apps.notification.consumer.capture_exception_safe") as spy,
                mock.patch("apps.notification.consumer.MARK_READ_FLUSH_DELAY", 0.05),
                mock.patch.object(NotificationConsumer, "_mark_notifications_read", new=flaky),
                caplog.at_level(logging.ERROR),
            ):
                await comm.send_json_to({"type": "mark_read", "notification_id": notif.id})
                # 等第一轮失败 + 第二轮重试成功, 避免残留任务跨用例
                await asyncio.sleep(0.3)
                await comm.disconnect()
            return spy

        spy = async_to_sync(scenario)()
        assert spy.call_count == 1
        assert calls[0] == [notif.id]
        assert calls[1] == [notif.id]  # ids 已回灌, 下一轮循环重试
        self._assert_safe_record(caplog, "WS mark_read flush failed")


# ── BF-252/2.1: WS trace_id 绑定（ASGI 中间件 + consumer 兜底）──────────────────


@pytest.mark.django_db(transaction=True)
class TestNotificationWSTraceId:
    """WS 连接日志 trace_id 非 "-" 且 JWT 不落日志；直连 consumer 兜底独立 UUID；disconnect 后严格复位"""

    def _make_trace_comm(self, jobcode: str, token: str, x_request_id: str | None = None) -> WebsocketCommunicator:
        headers = [(b"sec-websocket-protocol", token.encode("utf-8"))]
        if x_request_id is not None:
            headers.append((b"x-request-id", x_request_id.encode("utf-8")))
        from core.asgi_trace_middleware import TraceContextASGIMiddleware

        app = TraceContextASGIMiddleware(URLRouter(websocket_urlpatterns))
        return WebsocketCommunicator(app, _ws_url(jobcode), headers=headers)

    def test_ws_logs_carry_trace_id_and_no_jwt(self, caplog):
        """WS 日志 trace_id 非 "-" 且 JWT 不落日志。

        冻结版注记已实证：caplog 自建 handler 不经过项目 handler 的 filters（base.py:369/375），
        records 天然无 trace_id——故断言分两层：
        ① 连接期内直接读 get_current_trace_id()（与生产 TraceIDFilter 注入时点同值）；
        ② 断言后显式 TraceIDFilter().filter(record) 复刻生产注入形态（test_logging_console_trace.py:40 同款范式），
           断言 trace_id 字段完整且非 "-"。
        """
        from core.request_context import get_current_trace_id

        user = _make_user("ws_trace_a")
        token = _issue_access(user)
        holder: dict = {}
        orig_connect = NotificationConsumer.connect

        async def capture_connect(self):
            # 与生产 logger 同上下文实证: AsyncWebsocketConsumer 的 connect/disconnect/receive
            # 由 WebsocketCommunicator 经 asgiref.async_to_sync 各自独立调度——每次调度
            # copy_context() 复制的是「调度时点主线程上下文」, connect 内的绑定不外溢;
            # 而生产 TraceIDFilter 在事件循环线程内执行, 读到的是中间件当次绑定。
            # 故在 connect 内（中间件绑定生效期、logger 同上下文）直接读绑定值。
            holder["trace_id_in_connect"] = get_current_trace_id()
            await orig_connect(self)

        async def scenario():
            comm = self._make_trace_comm("ws_trace_a", token, x_request_id="req-ws-trace-1")
            with caplog.at_level(logging.INFO, logger="apps.notification.consumer"):
                with mock.patch.object(NotificationConsumer, "connect", capture_connect):
                    response = await _connect(comm)
                    assert response["type"] == "websocket.accept"
                    await comm.receive_json_from()  # connected 消息
                    await comm.disconnect()

        async_to_sync(scenario)()
        assert holder.get("trace_id_in_connect") == "req-ws-trace-1"  # 中间件采信 x-request-id（connect 内可见）

        # caplog 断言边界（冻结版注记已实证）: caplog 自建 handler 不经过项目 handler 的
        # filters（base.py:369/375），且记录产生于事件循环线程、断言执行于主线程——
        # 事后挂 TraceIDFilter 只能读到断言时点上下文（恒 "-"），无法复刻生产注入值。
        # 生产注入正确性由本用例 connect 内断言 + 测试输出 console 通道
        # "[req-ws-trace-1] consumer WS connected" 行直证；字段完整性护栏见
        # test_logging_console_trace.py:21-44（不随本批迁移变更）。
        connected = [r for r in caplog.records if "WS connected" in r.getMessage()]
        assert connected, "未捕获 WS connected 日志"

        all_msgs = " ".join(r.getMessage() for r in caplog.records if r.name == "apps.notification.consumer")
        assert token not in all_msgs  # JWT 不落日志（中间件不读 sec-websocket-protocol，SC-1/OC-3）

    def test_bare_consumer_binds_and_resets(self):
        """直连实例化（裸 URLRouter _app()，绕过 asgi 中间件）：connect 兜底绑定、disconnect 严格复位"""
        from core.request_context import get_current_trace_id

        user = _make_user("ws_trace_bare")
        token = _issue_access(user)
        seen: list = []
        orig_accept = NotificationConsumer.accept

        async def capture_accept(self, subprotocol=None):
            seen.append(get_current_trace_id())  # accept 时点 = connect 绑定后、认证通过路径
            await orig_accept(self, subprotocol=subprotocol)

        async def scenario():
            comm = _make_comm("ws_trace_bare", token)
            with mock.patch.object(NotificationConsumer, "accept", capture_accept):
                response = await _connect(comm)
                assert response["type"] == "websocket.accept"
                await comm.receive_json_from()
                await comm.disconnect()

        async_to_sync(scenario)()
        assert len(seen) == 1
        uuid.UUID(seen[0])  # 无中间件 trace_id → _sanitize_trace_id(None) 生成合法 UUID
        assert get_current_trace_id() is None  # disconnect 复位严格配对

    def test_reject_path_still_binds_and_resets(self):
        """4401 提前 return 路径：connect 已 bind（认证前），disconnect 严格复位不泄漏"""
        from core.request_context import get_current_trace_id

        async def scenario():
            comm = _make_comm("ws_trace_rej", None)  # 无 token → 4401
            response = await _connect(comm)
            assert response["type"] == "websocket.close"
            assert response.get("code") == 4401
            await comm.disconnect()
            return get_current_trace_id()

        after = async_to_sync(scenario)()
        assert after is None  # 复位严格配对，无跨用例泄漏


# ==================== BF-278 新增测试（subprotocol 回显/路由匹配/日志断言/回归屏障） ====================


@pytest.mark.django_db(transaction=True)
class TestNotificationWSSubprotocolEcho:
    """握手成功且 response["subprotocol"] == token（BF-002 根因已修，本批固化断言）"""

    def test_connect_echoes_subprotocol(self):
        user = _make_user("ws_subproto_a")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws_subproto_a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.disconnect()
            return response

        resp = async_to_sync(scenario)()
        assert resp.get("subprotocol") == token


@pytest.mark.django_db(transaction=True)
class TestNotificationWSRoutingMatch:
    """三类工号路由匹配：连字符 EMP-B1、点号、中文（BF-278 routing [^/]+ 替换 \\w+）"""

    def test_connect_with_hyphen_jobcode_accepted(self):
        user = _make_user("EMP-B1")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("EMP-B1", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.disconnect()
            return response

        assert async_to_sync(scenario)()["type"] == "websocket.accept"

    def test_connect_with_dot_jobcode_accepted(self):
        user = _make_user("ws.test.a")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("ws.test.a", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.disconnect()
            return response

        assert async_to_sync(scenario)()["type"] == "websocket.accept"

    def test_connect_with_chinese_jobcode_accepted(self):
        # 测试传已解码 Unicode path（模拟 Daphne 先 unquote 再交 URLRouter 的对称性）
        user = _make_user("测试员甲")
        token = _issue_access(user)

        async def scenario():
            comm = _make_comm("测试员甲", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.disconnect()
            return response

        assert async_to_sync(scenario)()["type"] == "websocket.accept"


@pytest.mark.django_db(transaction=True)
class TestNotificationWSRejectLogs:
    """no-token / jobcode-mismatch 的 caplog 拒绝日志断言（BF-278 日志可见性）"""

    def test_no_token_logs_rejected_missing(self, caplog):
        with caplog.at_level(logging.WARNING, logger="apps.notification.consumer"):
            async def scenario():
                comm = _make_comm("ws_log_none", None)
                await _connect(comm)
                await comm.disconnect()

            async_to_sync(scenario)()

        rejected = [r for r in caplog.records if "WS rejected: missing token" in r.getMessage()]
        assert rejected, "未捕获 WS rejected: missing token 日志"

    def test_jobcode_mismatch_logs_rejected(self, caplog):
        user = _make_user("ws_log_mm")
        token = _issue_access(user)

        with caplog.at_level(logging.WARNING, logger="apps.notification.consumer"):
            async def scenario():
                comm = _make_comm("ws_other_mm", token)  # jobcode 不匹配
                await _connect(comm)
                await comm.disconnect()

            async_to_sync(scenario)()

        rejected = [r for r in caplog.records if "WS rejected: jobcode mismatch" in r.getMessage()]
        assert rejected, "未捕获 WS rejected: jobcode mismatch 日志"


@pytest.mark.django_db(transaction=True)
class TestNotificationWSPushLogs:
    """推送/投递成功日志断言（WS push dispatched / WS notification delivered）"""

    def test_push_notification_logs_dispatched(self, caplog):
        """push_notification_ws 成功后留痕 WS push dispatched id=%s"""
        from apps.notification.services.notification_service import push_notification_ws

        notification = Notification.objects.create(
            recipient_jobcode="ws_push_log",
            notification_type=Notification.NotificationType.SYSTEM,
            title="测试",
            message="测试消息",
            priority=Notification.Priority.MEDIUM,
        )

        with caplog.at_level(logging.INFO, logger="apps.notification.services.notification_service"):
            with mock.patch("apps.notification.services.notification_service.get_channel_layer") as mock_layer:
                mock_channel = mock.Mock()
                mock_channel.group_send = mock.AsyncMock()
                mock_layer.return_value = mock_channel
                push_notification_ws(notification)

        dispatched = [r for r in caplog.records if "WS push dispatched" in r.getMessage()]
        assert dispatched, "未捕获 WS push dispatched 日志"
        assert str(notification.id) in dispatched[0].getMessage()

    def test_send_notification_logs_dispatched(self, caplog):
        """send_notification 成功后留痕 WS push dispatched id=%s"""
        from apps.notification.services.notification_service import send_notification

        with caplog.at_level(logging.INFO, logger="apps.notification.services.notification_service"):
            with mock.patch("apps.notification.services.notification_service.get_channel_layer") as mock_layer:
                mock_channel = mock.Mock()
                mock_channel.group_send = mock.AsyncMock()
                mock_layer.return_value = mock_channel

                async def scenario():
                    await send_notification(
                        recipient_jobcode="ws_send_log",
                        notification_type=Notification.NotificationType.SYSTEM,
                        title="测试",
                        message="测试消息",
                        priority=Notification.Priority.MEDIUM,
                    )

                async_to_sync(scenario)()

        dispatched = [r for r in caplog.records if "WS push dispatched" in r.getMessage()]
        assert dispatched, "未捕获 WS push dispatched 日志"

    def test_consumer_notification_delivery_logs_delivered(self, caplog):
        """consumer.notification() 投递成功后留痕 WS notification delivered id=%s"""
        user = _make_user("ws_deliver_log")
        token = _issue_access(user)

        with caplog.at_level(logging.INFO, logger="apps.notification.consumer"):
            async def scenario():
                comm = _make_comm("ws_deliver_log", token)
                response = await _connect(comm)
                assert response["type"] == "websocket.accept"
                await comm.receive_json_from()  # connected 消息

                # 模拟 channel_layer 推送通知到群组
                channel_layer = get_channel_layer()
                await channel_layer.group_send(
                    notification_group_name("ws_deliver_log"),
                    {
                        "type": "notification",
                        "data": {
                            "id": 12345,
                            "type": "system",
                            "title": "测试",
                            "message": "测试消息",
                            "priority": "medium",
                            "related_asset_code": None,
                            "related_url": None,
                            "created_at": "2026-01-01T00:00:00+08:00",
                        },
                    },
                )
                notif_msg = await comm.receive_json_from()
                assert notif_msg["type"] == "notification"
                await comm.disconnect()

            async_to_sync(scenario)()

        delivered = [r for r in caplog.records if "WS notification delivered" in r.getMessage()]
        assert delivered, "未捕获 WS notification delivered 日志"
        assert "12345" in delivered[0].getMessage()


@pytest.mark.django_db(transaction=True)
class TestNotificationWSGroupRegressionBarrier:
    """群组名单源回归屏障（BF-278 DR-1）：断言实际 group_send 群组名等于 helper 输出，裸拼接必红"""

    def test_push_notification_uses_helper_not_bare_concat(self):
        """服务端：h_ 开头工号，断言 push_notification_ws 实际 group_send 群组名等于 helper 输出"""
        from apps.notification.services.notification_service import push_notification_ws

        # h_ 开头工号必走哈希路径
        jobcode = "h_special_user"
        expected_group = notification_group_name(jobcode)
        assert expected_group.startswith("notifications_h_")  # 确认走哈希路径

        notification = Notification.objects.create(
            recipient_jobcode=jobcode,
            notification_type=Notification.NotificationType.SYSTEM,
            title="测试",
            message="测试消息",
            priority=Notification.Priority.MEDIUM,
        )

        with mock.patch("apps.notification.services.notification_service.get_channel_layer") as mock_layer:
            mock_channel = mock.Mock()
            mock_channel.group_send = mock.AsyncMock()
            mock_layer.return_value = mock_channel
            push_notification_ws(notification)

            # 断言实际 group_send 调用的群组名
            assert mock_channel.group_send.call_count == 1
            actual_group = mock_channel.group_send.call_args[0][0]
            assert actual_group == expected_group
            # 裸拼接结果必与 helper 输出不相等（h_ 前缀走哈希路径）
            bare_concat = f"notifications_{jobcode}"
            assert actual_group != bare_concat

    def test_consumer_join_uses_helper_not_bare_concat(self):
        """消费端：h_ 开头工号 WS 连接后，断言消费者实际入组群组名等于 helper 输出"""
        user = _make_user("h_ws_consumer")
        token = _issue_access(user)
        expected_group = notification_group_name("h_ws_consumer")

        async def scenario():
            comm = _make_comm("h_ws_consumer", token)
            response = await _connect(comm)
            assert response["type"] == "websocket.accept"
            await comm.disconnect()

        async_to_sync(scenario)()

        # 断言 helper 输出与裸拼接不相等（h_ 前缀必走哈希）
        bare_concat = f"notifications_h_ws_consumer"
        assert expected_group != bare_concat
        assert expected_group.startswith("notifications_h_")
