"""BF-275 auth 域 OpenAPI schema 组件单源。

仅声明 data 载荷（由 envelope_postprocessor 包信封），不手写信封 {code,message,data}。
组件名经 spectacular AutoSchema().get_serializer_name 剥 Serializer 后缀注册为组件。

BF-275 §五 auth 5 端点映射:
- auth_login / auth_register: AuthTokenData {user: AuthUserSerializer, access, refresh}
- v1_auth_token_refresh_create: TokenRefreshData {access, refresh}
- my_permissions: 内联 oneOf（零 $ref，在 my_permissions_view.py 中声明）
- auth_logout: OpenApiTypes.OBJECT（空载荷，在 views.py 中直接引用）
"""

from drf_spectacular.utils import inline_serializer
from rest_framework import serializers

from apps.authusermanagement.serializers import AuthUserSerializer


#: login/register 200/201 data 载荷: {user, access, refresh}
#: 运行时权威源: views.py LoginAPIView.post(:324) / RegisterAPIView.post(:244)
#:   data = {"user": AuthUserSerializer(user).data, **AuthService.issue_tokens(user)}
#: issue_tokens 返回 {"refresh": str, "access": str}（services.py:191）
AuthTokenData = inline_serializer(
    name="AuthToken",
    fields={
        "user": AuthUserSerializer(),
        "access": serializers.CharField(help_text="JWT access token"),
        "refresh": serializers.CharField(help_text="JWT refresh token"),
    },
)

#: token_refresh 200 data 载荷: {access, refresh}
#: 运行时权威源: services.py AuthService.refresh_tokens(:219-235)
#:   两分支均含 refresh（轮换 :233 / 非轮换 :235）
TokenRefreshData = inline_serializer(
    name="TokenRefreshResponse",
    fields={
        "access": serializers.CharField(help_text="JWT access token"),
        "refresh": serializers.CharField(help_text="JWT refresh token"),
    },
)
