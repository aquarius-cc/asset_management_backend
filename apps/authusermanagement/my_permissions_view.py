"""
当前用户权限查询视图(MyPermissionsAPIView)

提供 /api/v1/auth/my-permissions/ 端点,返回当前登录用户的权限码列表与数据范围。

权限码来源:PermissionService.get_effective_permissions_for_user(superuser 全量 + G6 回退)
数据范围来源:core.department_scope.get_effective_data_scope_for_user(G1-B flavor a)
"""

from typing import Any

from drf_spectacular.utils import OpenApiExample, OpenApiResponse, extend_schema
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.usermanagement.services.permission_service import PermissionService
from core.department_scope import get_effective_data_scope_for_user
from utils.response_utils import success_response


#: BF-275 my_permissions 200 data 载荷——OpenApiTypes.OBJECT 直接声明（零 Serializer 依赖、零 $ref）
#: 权威源: core/department_scope.py get_effective_data_scope_for_user(:139-156)
#:   两态: {"scope_type": "all"} / {"scope_type": "departments", "department_codes": [...], "include_children": bool}
#: 注: inline_serializer 的 fields 只接受 DRF Field 实例，原始 dict 被静默丢弃——
#:   故改用 OpenApiTypes.OBJECT + @extend_schema 层精确声明 oneOf（零悬空风险）。
MY_PERMISSIONS_DATA_SCHEMA = {
    "type": "object",
    "properties": {
        "permissions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "当前用户的有效权限码列表",
        },
        "data_scope": {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {
                        "scope_type": {"type": "string", "enum": ["all"]},
                    },
                    "required": ["scope_type"],
                },
                {
                    "type": "object",
                    "properties": {
                        "scope_type": {"type": "string", "enum": ["departments"]},
                        "department_codes": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "include_children": {"type": "boolean"},
                    },
                    "required": ["scope_type", "department_codes", "include_children"],
                },
            ],
        },
    },
    "required": ["permissions", "data_scope"],
}


class MyPermissionsAPIView(APIView):
    """
    当前用户权限查询视图(只读)

    返回 {permissions: [...], data_scope: {...}},对齐前端 MyPermissionsResponse。
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        operation_id="my_permissions",
        summary="获取当前用户权限",
        description="返回当前登录用户的权限码列表与数据范围。",
        responses={
            200: OpenApiResponse(
                response=MY_PERMISSIONS_DATA_SCHEMA,
                description="权限列表与数据范围",
                examples=[
                    OpenApiExample(
                        "权限查询成功",
                        value={
                            "code": 0,
                            "message": "获取成功",
                            "data": {
                                "permissions": ["asset:read", "asset:create"],
                                "data_scope": {
                                    "scope_type": "departments",
                                    "department_codes": ["DEPT001"],
                                    "include_children": False,
                                },
                            },
                        },
                    ),
                ],
            ),
        },
        tags=["认证管理"],
    )
    def get(self, request: Any) -> Response:
        user = request.user
        data = {
            "permissions": PermissionService.get_effective_permissions_for_user(user),
            "data_scope": get_effective_data_scope_for_user(user),
        }
        return success_response(data=data, message="获取成功")
