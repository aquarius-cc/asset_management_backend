"""
ASGI config for config project.

支持 HTTP + WebSocket 协议(P1-8 实时通知)
"""

import os

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from django.core.asgi import get_asgi_application


os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

django_asgi_app = get_asgi_application()

# 延迟导入 WebSocket 路由与 trace 中间件,避免 AppRegistryNotReady(BF-252/2.1 中间件仅依赖 stdlib+core,同批延迟)
from apps.notification.routing import websocket_urlpatterns  # noqa: E402
from core.asgi_trace_middleware import TraceContextASGIMiddleware  # noqa: E402


application = ProtocolTypeRouter(
    {
        "http": django_asgi_app,
        # django-stubs 的 URLRouter 路由类型与 channels re_path URLPattern 桩不完全兼容
        # 【BF-252/2.1】TraceContextASGIMiddleware 最外层包裹: WS 连接独立 trace_id(仅 websocket 分支)
        "websocket": TraceContextASGIMiddleware(AuthMiddlewareStack(URLRouter(websocket_urlpatterns))),  # type: ignore[arg-type]
    }
)
