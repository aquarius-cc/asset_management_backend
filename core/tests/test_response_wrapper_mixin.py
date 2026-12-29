"""【R5/§5.2】ResponseWrapperMixin 错误码归位回归（层 1/2a/2b）。

范围：
- 层 1（mixin 不吞 + 分支在场）：五方法对 PermissionError/IntegrityError 裸 raise
  （capture 不被调用）；RuntimeError → 500 + 逐方法 resp_msg + capture 恰一次 +
  log_msg 关键字断言；update 新增 Http404 本地分支（404，capture 不调用）；
  _handle_service_error 恒 500。
- 层 2a（透传全局 handler）：mixin 放行的 PermissionError/IntegrityError 经 DRF
  exception_handler 归位 403/400（端到端委托链，全等响应）。
- 层 2b（mixin 本地分支）：Http404 本地 404 全等响应。

夹具纪律：
- 层 1 直接调五方法，内部调用点（get_object/filter_queryset/perform_*）monkeypatch
  抛指定异常——真实 mixin 分支路径，不依赖 router 上下文。
- _view 保留锁定方案的 initialize_request 探针（断言继承链可得）；层 1 实际绑定
  Request 走回退形态（initialize_request 依赖 action_map，仅 as_view 注入，见锁定
  方案「回退 view.request = Request(...)」预案）。
- 层 1 的 logger.error 夹具直接捕获 logged（不嵌套 monkeypatch，避免内层覆盖外层）。
- 层 2 走 DefaultRouter + APIClient 真实路由（action_map 由 router 注入）。

断言纪律：全等断言用 dict 字面量（code/message/data 三键），零正则、零快照。
"""

from typing import Any

import pytest
from django.db import IntegrityError
from django.http import Http404
from django.test import SimpleTestCase
from django.urls import include, path
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.viewsets import ModelViewSet

from core.mixins import ResponseWrapperMixin, _handle_service_error


class _NullSerializer:
    """哑对象序列化器：is_valid 恒真、data 恒空（层 2 端到端真实链路需）。

    裸 Serializer() 的 create 路径触发 ModelMixin 断言（无 model 属性 →
    AssertionError → 通用 except → 500），永远到不了 perform_create。
    哑对象替代使 perform_create 成为真实链路第一失败点。
    """

    data: dict[str, Any] = {}

    def is_valid(self, raise_exception: bool = False) -> bool:
        return True


class _ProbeViewSet(ResponseWrapperMixin, ModelViewSet):
    """探针 ViewSet：无模型依赖，仅验证 mixin 分支形态。"""

    permission_classes: Any = []
    authentication_classes: Any = []
    queryset: Any = []

    def get_queryset(self) -> Any:
        return []

    def get_object(self) -> Any:
        # 层 2 端到端：空 queryset 的默认 get_object 抛 Http404（走 mixin 本地 404），
        # 永远到不了 perform_destroy/perform_create。返回哑对象使 perform_* 成为
        # 真实链路第一失败点（层 1 的 _call 已 monkeypatch 覆盖此方法，不受影响）。
        return object()

    def get_serializer(self, *args: Any, **kwargs: Any) -> Any:
        # 哑序列化器：is_valid 无字段校验通过、data 可读（层 2 端到端真实链路需）
        return _NullSerializer()


def _view(action: str) -> tuple[_ProbeViewSet, Request]:
    """构造 Request 并绑定探针 ViewSet。

    锁定方案探针：initialize_request 在 ModelViewSet 继承链上可得（APIView 定义，
    实际依赖 action_map 由 as_view 注入，直接 new 的实例不可用 → 回退 Request 构造）。
    """
    assert hasattr(_ProbeViewSet, "initialize_request"), "initialize_request 在继承链上不可得"
    view = _ProbeViewSet()
    view.action = action
    view.format_kwarg = None
    view.kwargs = {"pk": 1} if action in ("retrieve", "update", "destroy") else {}
    factory = APIRequestFactory()
    if action in ("list", "retrieve"):
        raw = factory.get("/")
    elif action == "destroy":
        raw = factory.delete("/", format="json")
    else:  # create / update
        raw = factory.post("/", {"name": "合法值"}, format="json")
    # 回退形态（锁定方案预案）：initialize_request 需 action_map，直接 new 不可用
    view.request = Request(raw, parsers=[JSONParser()])
    return view, view.request


_ACTIONS = ("list", "create", "retrieve", "update", "destroy")
_RESP_MSG = {
    "list": "查询失败,请稍后重试",
    "create": "创建失败,请稍后重试",
    "retrieve": "查询失败,请稍后重试",
    "update": "更新失败,请稍后重试",
    "destroy": "删除失败,请稍后重试",
}
_LOG_KEYWORDS = {"list": "列表", "create": "创建", "retrieve": "详情", "update": "更新", "destroy": "删除"}


def _call(
    action: str, boom: BaseException, monkeypatch: pytest.MonkeyPatch, logged: list[str] | None = None
) -> Response:
    """调用五方法之一，内部调用点抛 boom；返回响应（或异常向上抛由调用方断言）。

    logged 非 None 时捕获 logger.error 参数（层 1 log_msg 断言用），否则静默。
    """
    view, _ = _view(action)
    if logged is not None:
        # 【BF-261 R3】_handle_service_error 现传 extra=stack_frames_extra(exc)，mock 须收 **kwargs
        monkeypatch.setattr(
            "core.mixins.logger.error", lambda msg, *args, **kwargs: logged.append(msg % args if args else msg)
        )
    else:
        monkeypatch.setattr("core.mixins.logger.error", lambda *a, **k: None)
    monkeypatch.setattr("core.mixins.logger.warning", lambda *a, **k: None)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise boom

    if action == "list":
        # list: filter_queryset(get_queryset()) 为第一个内部调用
        monkeypatch.setattr(view, "filter_queryset", _boom)
    elif action == "create":
        # create: get_serializer(data=...) 为第一个内部调用
        monkeypatch.setattr(view, "get_serializer", _boom)
    elif action in ("retrieve", "update", "destroy"):
        # 三方法: get_object() 为第一个内部调用
        monkeypatch.setattr(view, "get_object", _boom)
    return getattr(view, action)(view.request)


# ==================== 层 1：mixin 不吞 + 分支在场 ====================


class TestMixinReraiseAndFallback:
    """层 1：PermissionError/IntegrityError 裸 raise；RuntimeError → 500 兜底。"""

    @pytest.mark.parametrize("action", _ACTIONS)
    def test_permission_error_reraised_without_capture(self, action: str, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[BaseException] = []
        monkeypatch.setattr("core.mixins.capture_exception_safe", captured.append)
        with pytest.raises(PermissionError):
            _call(action, PermissionError("readonly protection"), monkeypatch)
        assert captured == []

    @pytest.mark.parametrize("action", _ACTIONS)
    def test_integrity_error_reraised_without_capture(self, action: str, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[BaseException] = []
        monkeypatch.setattr("core.mixins.capture_exception_safe", captured.append)
        with pytest.raises(IntegrityError):
            _call(action, IntegrityError("duplicate key value violates unique constraint"), monkeypatch)
        assert captured == []

    @pytest.mark.parametrize("action", _ACTIONS)
    def test_runtime_error_returns_500_with_resp_msg_and_capture_once(
        self, action: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[BaseException] = []
        logged: list[str] = []
        monkeypatch.setattr("core.mixins.capture_exception_safe", captured.append)

        response = _call(action, RuntimeError("service failure"), monkeypatch, logged=logged)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.data == {"code": 500, "message": _RESP_MSG[action], "data": {}}
        assert len(captured) == 1
        # log_msg 断言：五方法日志含各自操作关键字（列表/创建/详情/更新/删除）
        assert any(_LOG_KEYWORDS[action] in m for m in logged), f"log_msg 应含 {_LOG_KEYWORDS[action]}，实测 {logged}"

    def test_handle_service_error_always_500(self) -> None:
        """_handle_service_error 恒 500（非 DRF 兜底唯一出口）"""
        response = _handle_service_error(RuntimeError("x"), "日志消息", "响应消息")
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.data == {"code": 500, "message": "响应消息", "data": {}}

    def test_update_http404_local_branch_404(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """update 新增 Http404 本地分支（get_object 资源不存在）→ 404，capture 不调用"""
        captured: list[BaseException] = []
        monkeypatch.setattr("core.mixins.capture_exception_safe", captured.append)
        response = _call("update", Http404(), monkeypatch)
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.data == {"code": 404, "message": "资源不存在或已被删除", "data": {}}
        assert captured == []

    def test_handle_service_error_stack_frames_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """【R3】LOG_STACK_FRAMES=False 时 _handle_service_error 无 stack_frames（default-deny）"""
        from django.conf import settings

        logged: list[str] = []
        monkeypatch.setattr(settings, "LOG_STACK_FRAMES", False, raising=False)
        monkeypatch.setattr(
            "core.mixins.logger.error", lambda msg, *args, **kwargs: logged.append(msg % args if args else msg)
        )

        response = _handle_service_error(RuntimeError("x"), "日志消息", "响应消息")
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        # 关态：log_msg 含 exception_type，无 stack_frames 关键字
        assert len(logged) == 1
        assert "exception_type=RuntimeError" in logged[0]
        assert "stack_frames" not in logged[0]

    def test_handle_service_error_stack_frames_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """【R3】LOG_STACK_FRAMES=True 时 _handle_service_error 日志附 stack_frames（与全局 handler 同口径）"""
        from django.conf import settings

        extra_captured: list[dict] = []
        monkeypatch.setattr(settings, "LOG_STACK_FRAMES", True, raising=False)

        def _capture_error(msg, *args, **kwargs):
            extra = kwargs.get("extra", {})
            extra_captured.append(extra)

        monkeypatch.setattr("core.mixins.logger.error", _capture_error)

        try:
            raise ValueError("mixin-stack-test")
        except ValueError as exc:
            response = _handle_service_error(exc, "日志消息", "响应消息")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert len(extra_captured) == 1
        assert "stack_frames" in extra_captured[0]
        assert isinstance(extra_captured[0]["stack_frames"], list)
        assert len(extra_captured[0]["stack_frames"]) > 0


# ==================== 层 2：端到端委托链（DefaultRouter + APIClient） ====================

_router = DefaultRouter()
_router.register(r"probe", _ProbeViewSet, basename="probe")
urlpatterns = [path("api/v1/", include(_router.urls))]


@pytest.mark.urls(__name__)
class TestMixinEndToEnd(SimpleTestCase):
    """层 2a/2b：mixin 放行/本地分支 → 全局 handler 归位（全等响应）。"""

    def test_permission_error_end_to_end_403(self) -> None:
        """PermissionError → mixin 放行 → 全局 handler → 403 全等响应"""
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                _ProbeViewSet, "perform_destroy", lambda self, instance: (_ for _ in ()).throw(PermissionError())
            )
            response = APIClient().delete("/api/v1/probe/1/", content_type="application/json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json() == {"code": 403, "message": "权限不足,无法执行此操作", "data": {}}

    def test_integrity_error_end_to_end_400(self) -> None:
        """IntegrityError → mixin 放行 → 全局 handler → 400 全等响应"""
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                _ProbeViewSet,
                "perform_create",
                lambda self, serializer: (_ for _ in ()).throw(IntegrityError("unique constraint")),
            )
            response = APIClient().post("/api/v1/probe/", {"name": "x"}, content_type="application/json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"code": 400, "message": "数据已存在,请勿重复提交", "data": {}}

    def test_http404_local_branch_404(self) -> None:
        """Http404 → mixin 本地分支 → 404 全等响应（capture 不调用）"""
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_ProbeViewSet, "get_object", lambda self: (_ for _ in ()).throw(Http404()))
            response = APIClient().patch("/api/v1/probe/1/", {"name": "x"}, content_type="application/json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {"code": 404, "message": "资源不存在或已被删除", "data": {}}
