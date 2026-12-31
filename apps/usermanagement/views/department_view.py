"""
部门管理视图
"""

from typing import Any, cast

from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.openapi import OpenApiParameter  # type: ignore[attr-defined]
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from apps.usermanagement.department_schemas import (
    DepartmentBatchSortData,
    DepartmentChildrenData,
    DepartmentDescendantsData,
    DepartmentPathData,
    DepartmentTreeNodeArraySchema,
)
from apps.usermanagement.models import Department, EmployeeStatus
from apps.usermanagement.pagination import DepartmentEmployeePagination, department_employees_response_schema
from apps.usermanagement.selectors import DepartmentSelector, EmployeeSelector
from apps.usermanagement.serializers import (
    DepartmentBatchCreateSerializer,
    DepartmentBatchDeleteSerializer,
    DepartmentBatchSortSerializer,
    DepartmentMoveSerializer,
    DepartmentSerializer,
    EmployeeSerializer,
)
from apps.usermanagement.services import DepartmentService
from core.batch_mixins import BatchDeleteViewMixin, BatchResponseHelper
from core.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from core.department_scope import is_department_visible
from core.mixins import LoggingMixin, ResponseWrapperMixin
from core.pagination import CustomPageNumberPagination
from core.permissions import IsSystemAdmin
from utils.response_utils import error_response, success_response
from utils.user_utils import resolve_operator


#: 【BF-265】include_descendants 合法值集（小写归一后比对；缺省 false）
_VALID_BOOLEAN_PARAMS = ("true", "false")

#: 【BF-265】employees 端点 200 响应 schema——D′ 显式单源（分页类方法产出，
#: import 期求值无副作用；不手写信封字面量，漂移面收敛 DepartmentEmployeePagination）
_EMPLOYEES_RESPONSE_SCHEMA = department_employees_response_schema()


class DepartmentViewSet(
    BatchDeleteViewMixin,
    LoggingMixin,
    ResponseWrapperMixin,
    viewsets.ModelViewSet,  # type: ignore[type-arg]
):
    """
    部门管理视图集

    统一使用 ResponseWrapperMixin 确保响应格式一致
    统一使用 LoggingMixin 记录日志
    统一使用 GetSerializerClassMixin 自动选择序列化器

    【修复 S12】管理操作需要管理员权限,防止普通用户创建/修改/删除部门
    """

    queryset = Department.objects.select_related("parent")
    serializer_class = DepartmentSerializer
    pagination_class = CustomPageNumberPagination

    #: 【BF-265】employees action 经 is_department_visible 校验后的部门实例（每请求独立赋值）。
    #: DepartmentEmployeePagination.paginate_queryset 从此读取（fail-closed：缺失即抛错），
    #: 响应阶段复用，禁二次 get_object（重复查询 + 重复权限检查）。
    department_context: Department | None = None

    def get_serializer_class(self):  # type: ignore[no-untyped-def]
        """【BF-204】create 使用可写 parent_department_code 的子序列化器;
        【M1】update/partial_update 使用白名单 DepartmentUpdateSerializer(层级字段只读);
        其余沿用基类"""
        if self.action == "create":
            from apps.usermanagement.department_serializers import DepartmentCreateSerializer

            return DepartmentCreateSerializer
        if self.action in ("update", "partial_update"):
            from apps.usermanagement.department_serializers import DepartmentUpdateSerializer

            return DepartmentUpdateSerializer
        return super().get_serializer_class()

    def perform_create(self, serializer) -> None:  # type: ignore[no-untyped-def]
        """【BF-204】创建委托 DepartmentService(层级/路径/sort_order/审计统一在服务层)"""
        serializer.instance = DepartmentService.create_department(dict(serializer.validated_data))

    def perform_update(self, serializer) -> None:  # type: ignore[no-untyped-def]
        """【M1】更新委托 DepartmentService(白名单/行锁/重名映射/审计统一在服务层)"""
        operator_jobcode, operator_name = resolve_operator(self.request.user)  # type: ignore[arg-type]
        DepartmentService.update_department(
            serializer.instance.department_code,
            dict(serializer.validated_data),
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        serializer.instance.refresh_from_db()

    def perform_destroy(self, instance: Any) -> None:
        """【BF-215/S1】单条删除下沉 DepartmentService,守卫/行锁/审计与批量同源"""
        # [HALT] 删除为高危写操作,业务守卫在 Service 内(锁内复检+双守卫+审计)
        # 权限门(IsSystemAdmin)保证已登录: request.user stubs 的 AnonymousUser 联合分支不可达
        operator_jobcode, operator_name = resolve_operator(self.request.user)  # type: ignore[arg-type]
        DepartmentService.delete_department(instance, operator_jobcode=operator_jobcode, operator_name=operator_name)

    def get_permissions(self) -> list[BasePermission]:
        """
        自定义权限:管理员可管理部门,普通用户只能查看
        """
        if self.action in [
            "create",
            "update",
            "partial_update",
            "destroy",
            "batch_create",
            "batch_delete",
            "sort",
            "move",
        ]:
            permission_classes = [IsSystemAdmin]
        else:
            permission_classes = [permissions.IsAuthenticated]  # type: ignore[list-item]
        return [permission() for permission in permission_classes]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ["department_name", "department_code"]
    ordering_fields = ["department_code", "department_name"]
    ordering = ["department_code"]
    lookup_field = "department_code"

    @extend_schema(
        operation_id="department_employees_list",
        summary="获取部门员工列表",
        description="分页获取指定部门(可选含子树)下的员工列表,支持按状态筛选。BF-265 ①A 增量分页:8 键 data 载荷",
        parameters=[
            OpenApiParameter(
                name="status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="员工状态筛选(可选):active-在职, left-离职, retirement-退休",
                required=False,
            ),
            OpenApiParameter(
                name="include_descendants",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="是否聚合子树员工(可选,缺省 false):true/false 大小写不敏感,其余值 400",
                required=False,
            ),
            OpenApiParameter(
                name="page",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description=f"页码(可选,缺省 1);无分页参数时强制第 1 页(单页上限 {MAX_PAGE_SIZE})",
                required=False,
            ),
            OpenApiParameter(
                name="page_size",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description=f"每页条数(可选,缺省 {DEFAULT_PAGE_SIZE},上限 {MAX_PAGE_SIZE},超限静默夹取)",
                required=False,
            ),
        ],
        responses={
            # 【BF-265 D′】200 响应 schema 从分页类单源派生(import 期求值,见 _EMPLOYEES_RESPONSE_SCHEMA);
            # 不手写信封字面量(OS-8 防双重包裹由 _schema_is_envelope 判定路径承载)
            200: OpenApiResponse(description="成功获取员工列表(8 键分页信封)", response=_EMPLOYEES_RESPONSE_SCHEMA),
            404: OpenApiResponse(description="部门不存在"),
        },
        tags=["部门管理"],
    )
    @action(detail=True, methods=["get"], url_path="employees")
    def employees(self, request: Any, department_code: str | None = None) -> Response:
        """
        分页获取指定部门(可选含子树)下的员工列表

        【BF-265 ①A/②(i)/③(a)】响应为 8 键 data 载荷(department/employees_count/
        employees/page/page_size/total_pages/next/previous,单源
        apps.usermanagement.pagination.DEPARTMENT_EMPLOYEE_DATA_KEYS);
        无分页参数强制第 1 页;根部门聚合走 include_descendants 后端子树单查询
        (替代前端逐子部门 N 次请求)。

        Query Parameters:
            status: 员工状态筛选(可选): active/left/retirement
            include_descendants: 子树聚合(可选,缺省 false): true/false 大小写不敏感,其余 400
            page / page_size: 分页参数(可选,缺省第 1 页 / DEFAULT_PAGE_SIZE,上限 MAX_PAGE_SIZE)
        """
        department: Department = self.get_object()
        # BF-170 OP-01:员工域行级隔离——越权访问与部门不存在同形 404(不泄露存在性)
        if not is_department_visible(department.department_code, request.user):
            raise Http404("部门不存在")
        # 【BF-265】已校验部门实例注入分页类通道(fail-closed:缺失即抛错,禁二次 get_object)
        self.department_context = department

        status_filter: str | None = request.query_params.get("status")
        if status_filter:
            valid_statuses: list[str] = list(EmployeeStatus.values)
            if status_filter not in valid_statuses:
                return error_response(
                    message=f"无效的状态值: {status_filter},有效值为: {', '.join(valid_statuses)}",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        # 【BF-265】include_descendants 解析:缺省 false;true/false 大小写不敏感;其余 400
        include_descendants_raw = request.query_params.get("include_descendants")
        include_descendants = False
        if include_descendants_raw is not None:
            normalized = include_descendants_raw.strip().lower()
            if normalized not in _VALID_BOOLEAN_PARAMS:
                return error_response(
                    message=f"无效的 include_descendants 值: {include_descendants_raw},有效值为: true, false",
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            include_descendants = normalized == "true"

        # 【BF-260 6-1/BF-265 ③(a)】状态过滤+子树聚合+行级隔离下沉 EmployeeSelector 单源
        # (status 合法值校验仍在视图边界,400 语义保留;user kw-only 必填 B15/G-12)
        employees = EmployeeSelector.get_employees_by_department_instance(
            department, status=status_filter, user=request.user, include_descendants=include_descendants
        )

        # 【BF-265 ①A】局部实例化专用分页类(类级 pagination_class 供部门列表,保持不动);
        # view=self 显式传入——@action(detail=True) 不走 ListModelMixin.list
        paginator = DepartmentEmployeePagination()
        page = paginator.paginate_queryset(employees, request, view=self)
        serializer = EmployeeSerializer(page, many=True)
        return cast("Response", paginator.get_paginated_response(serializer.data))

    # ==================== 部门树形结构相关接口 ====================

    @extend_schema(
        operation_id="department_tree",
        summary="获取部门树",
        description="返回完整的部门树形结构,包含子部门和员工数量统计",
        responses={200: OpenApiResponse(response=DepartmentTreeNodeArraySchema, description="部门树")},
        tags=["部门管理"],
    )
    @action(detail=False, methods=["get"])
    def tree(self, request: Any) -> Response:
        """获取部门树形结构"""
        tree = DepartmentSelector.build_department_tree()
        return success_response(data=tree)

    @extend_schema(
        operation_id="department_children",
        summary="获取子部门",
        description="获取指定部门的直接子部门列表",
        responses={
            200: OpenApiResponse(response=DepartmentChildrenData, description="子部门列表"),
            404: OpenApiResponse(description="部门不存在"),
        },
        tags=["部门管理"],
    )
    @action(detail=True, methods=["get"])
    def children(self, request: Any, department_code: Any = None) -> Response:
        """获取指定部门的直接子部门"""
        department = self.get_object()
        children = DepartmentSelector.get_children(department_code)

        data = [
            {
                "recordcode": child.recordcode,
                "department_code": child.department_code,
                "department_name": child.department_name,
                "department_information": child.department_information,
                "parent": child.parent_id,
                "parent_department_code": child.parent.department_code if child.parent else None,
                "path": child.path,
                "level": child.level,
                "sort_order": child.sort_order,
                "employee_count": child.employee_count,  # type: ignore[attr-defined]
            }
            for child in children
        ]

        return success_response(
            data={"parent": DepartmentSerializer(department).data, "children_count": len(data), "children": data}
        )

    @extend_schema(
        operation_id="department_path",
        summary="获取部门路径(面包屑导航)",
        description="获取从根部门到指定部门的完整路径,用于面包屑导航",
        responses={
            200: OpenApiResponse(response=DepartmentPathData, description="部门路径"),
            404: OpenApiResponse(description="部门不存在"),
        },
        tags=["部门管理"],
    )
    @action(detail=True, methods=["get"])
    def path(self, request: Any, department_code: Any = None) -> Response:
        """获取部门路径(面包屑导航)"""
        department = self.get_object()
        path_departments = DepartmentSelector.get_department_path(department_code)

        path_data = [
            {
                "recordcode": dept.recordcode,
                "department_code": dept.department_code,
                "department_name": dept.department_name,
                "department_information": dept.department_information,
                "parent": dept.parent_id,
                "path": dept.path,
                "level": dept.level,
            }
            for dept in path_departments
        ]

        return success_response(
            data={
                "current": DepartmentSerializer(department).data,
                "path": path_data,
                "depth": len(path_data),
            }
        )

    @extend_schema(
        operation_id="department_descendants",
        summary="获取所有后代部门",
        description="递归获取指定部门的所有后代部门(子部门、孙部门等)",
        responses={
            200: OpenApiResponse(response=DepartmentDescendantsData, description="后代部门列表"),
            404: OpenApiResponse(description="部门不存在"),
        },
        tags=["部门管理"],
    )
    @action(detail=True, methods=["get"])
    def descendants(self, request: Any, department_code: Any = None) -> Response:
        """获取所有后代部门"""
        department = self.get_object()
        descendant_departments = DepartmentSelector.get_all_descendants(department_code)

        descendants_data = [
            {
                "recordcode": dept.recordcode,
                "department_code": dept.department_code,
                "department_name": dept.department_name,
                "department_information": dept.department_information,
                "parent": dept.parent_id,
                "parent_department_code": dept.parent.department_code if dept.parent else None,
                "path": dept.path,
                "level": dept.level,
                "sort_order": dept.sort_order,
                "employee_count": dept.employee_count,  # type: ignore[attr-defined]
            }
            for dept in descendant_departments
        ]

        return success_response(
            data={
                "current": DepartmentSerializer(department).data,
                "descendants_count": len(descendants_data),
                "descendants": descendants_data,
            }
        )

    @action(detail=True, methods=["get"])
    def parent(self, request: Any, department_code: Any = None) -> Response:
        """获取父部门信息"""
        department = self.get_object()

        if not department.parent:
            return error_response(
                message=f"部门 {department_code} 是根部门,没有上级部门", status_code=status.HTTP_404_NOT_FOUND
            )

        parent = department.parent
        return success_response(
            data={
                "recordcode": parent.recordcode,
                "department_code": parent.department_code,
                "department_name": parent.department_name,
                "level": parent.level,
                "parent_department_code": parent.parent.department_code if parent.parent else None,
                "path": parent.path,
            }
        )

    @extend_schema(
        operation_id="department_move",
        summary="移动部门",
        description="修改部门的父级关系,支持拖拽排序场景。会自动验证循环引用和层级约束(最大6层)",
        request=DepartmentMoveSerializer,
        responses={
            200: OpenApiResponse(response=DepartmentSerializer, description="移动成功"),
            400: OpenApiResponse(description="参数错误或层级超限"),
            404: OpenApiResponse(description="部门不存在"),
        },
        tags=["部门管理"],
    )
    @action(detail=True, methods=["put"])
    def move(self, request: Any, department_code: Any = None) -> Response:
        """移动部门到新的父部门下(支持拖拽排序)"""
        # get_object() 触发 404(部门不存在);验证与兜底由 Service 锁内承担(M-30 A′)
        self.get_object()
        serializer = DepartmentMoveSerializer(data=request.data)

        if not serializer.is_valid():
            return error_response(message="参数验证失败", errors=serializer.errors)

        target_parent_code = serializer.validated_data.get("target_parent_department_code")
        operator_jobcode, operator_name = resolve_operator(request.user)
        updated_department = DepartmentService.move_department(
            department_code=department_code,
            target_parent_code=target_parent_code,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )

        return success_response(data=DepartmentSerializer(updated_department).data, message="部门移动成功")

    @extend_schema(
        operation_id="department_batch_sort",
        summary="批量排序",
        description="批量更新部门的 sort_order 字段,支持前端拖拽排序",
        request=DepartmentBatchSortSerializer,
        responses={
            200: OpenApiResponse(response=DepartmentBatchSortData, description="排序成功"),
            400: OpenApiResponse(description="参数验证失败"),
        },
        tags=["部门管理"],
    )
    @action(detail=False, methods=["put"])
    def sort(self, request: Any) -> Response:
        """批量更新部门排序"""
        serializer = DepartmentBatchSortSerializer(data=request.data)

        if not serializer.is_valid():
            return error_response(message="参数验证失败", errors=serializer.errors)

        items = serializer.validated_data["items"]
        updated_count = DepartmentService.batch_update_sort_order(items)

        return success_response(data={"updated_count": updated_count}, message="排序更新成功")

    @action(detail=False, methods=["post"], url_path="batch-create")
    def batch_create(self, request: Any) -> Response:
        """批量创建部门"""
        serializer = DepartmentBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        result = DepartmentService.batch_create_department(serializer.validated_data["items"])

        return BatchResponseHelper.create_response(
            result,
            DepartmentSerializer,
            message=f"批量创建完成,成功 {result['success_count']} 条,失败 {result['fail_count']} 条",
        )

    batch_delete_serializer = DepartmentBatchDeleteSerializer
    batch_delete_service = DepartmentService.batch_delete_department
    batch_delete_passes_operator = True
