"""
WebSocket 路由配置
"""

from django.urls import re_path

from apps.notification.consumer import NotificationConsumer


websocket_urlpatterns = [
    # django-stubs 将 re_path 第二参标为 HttpResponse 工厂, channels as_asgi() 为 ASGI 可调用, 属桩不匹配
    # 【BF-278】\w+ 不匹配连字符/点号(EMP-B1 等工号路由即败), 改 [^/]+ 兼容三类工号形态;
    # 含 / 与恰为 . / .. 的工号属不支持形态(前端编码救不了, 账本已登记)
    re_path(r"ws/notifications/(?P<jobcode>[^/]+)/$", NotificationConsumer.as_asgi()),  # type: ignore[arg-type]
]
