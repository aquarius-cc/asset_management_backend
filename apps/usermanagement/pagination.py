"""
部门员工列表专用分页（BF-265 ①A 增量分页）

【BF-265 拍板（2026-12-30，用户裁决 5 项之①）】employees 端点响应在保留
department / employees_count / employees 三键的基础上追加分页元数据，
构成 8 键 data 载荷（DEPARTMENT_EMPLOYEE_DATA_KEYS 单源，DR-1）。

【D′ 显式 schema 单源】本端点为 @action(detail=True)，不走 ListModelMixin.list，
不挂 pagination_class（类级 CustomPageNumberPagination 供部门列表，保持不动）；
视图显式实例化本类并调 paginate_queryset → get_paginated_response，
@extend_schema 200 直接引用 department_employees_response_schema() 产出。

【信封纪律（OS-8）】data 内仅扩 8 键，顶层 code/message 信封由基类
get_paginated_response_schema 保留——core.envelope_schema._schema_is_envelope
认顶层 code+message 属性判为信封，envelope_postprocessor 自动跳过，
手包第二层即双重包裹。故本模块只改名/追加 data 键，不再包信封。

【department 注入通道】paginate_queryset(qs, request, view) 从 view.department_context
读取视图侧已 get_object() + is_department_visible 校验过的部门实例并缓存；
缺失即抛错 fail-closed（防绕过校验路径）。响应阶段禁二次 get_object
（重复查询 + 重复权限检查）。ViewSet 实例每请求独立，属性无跨请求共享风险。

【$ref 派生】组件名经 spectacular **注册命名真源** AutoSchema()._get_serializer_name
（私有方法——含 extension/ref_name/component_name 三级 override 链 + **剥离 Serializer
后缀** + Patched 前缀 + COMPONENT_SPLIT_REQUEST Request 后缀）从序列化器类派生——
与 ComponentRegistry.build 实际注册名同源（DepartmentSerializer → Department、
EmployeeSerializer → Employee）。禁手写字面量，命名规则变更自动跟随。

【CI 悬空 $ref 教训（2026-12-30 run 52752416544/52765889445）】初版误用**公开**
get_serializer_name（仅返回 serializer.__class__.__name__ 原始类名，不剥后缀）→
$ref 指向 #/components/schemas/DepartmentSerializer，而注册名为 Department →
oasdiff 加载基线即败（exit 102 "map key DepartmentSerializer not found"）。dict schema
路径（_get_response_for_code「bypass processing and use given schema directly」）
不解析 $ref，悬空引用直落基线。契约锁 test_department_employees_pagination.py 已补
「$ref 解析护栏」防复发（组件名须存在于 schema 注册组件集）。
"""

from typing import Any, Literal, cast

from drf_spectacular.openapi import AutoSchema

from apps.usermanagement.serializers import DepartmentSerializer, EmployeeSerializer
from core.pagination import CustomPageNumberPagination


#: spectacular get_serializer_name 的 direction 参数值域（AutoSchema 内部 Literal 别名
#: 为私有 _SchemaType 不可导入，此处以等价 Literal 承载，调用点字面量恒 'response'）
_SpectacularDirection = Literal["request", "response"]


#: 【BF-265 ①A】employees 端点 data 载荷 8 键（运行期与 schema 共用单源，DR-1）。
#: 派生口径：基类 data 7 键（core/pagination.py get_paginated_response）中
#: count→employees_count、results→employees 为改名非追加，另加 department，总数 8。
#: 契约锁（test_department_employees_pagination.py）四方等值锚定本常量：
#: schema data 键集 == 本常量 == 运行时键集 == 基线键集。
DEPARTMENT_EMPLOYEE_DATA_KEYS: tuple[str, ...] = (
    "department",
    "employees_count",
    "employees",
    "page",
    "page_size",
    "total_pages",
    "next",
    "previous",
)

#: 基类 data 键 → ①A 键改名映射（count/results 改名非追加，禁在此之外新增键）
_BASE_KEY_RENAMES: dict[str, str] = {"count": "employees_count", "results": "employees"}

#: spectacular **注册命名真源**（私有 _get_serializer_name——剥 Serializer 后缀 +
#: 三级 override 链 + Patched/Request 处理，与 ComponentRegistry.build 注册名同源）。
#: 禁改回公开 get_serializer_name（仅返回原始类名不剥后缀 → $ref 悬空，CI oasdiff 败）。
_NAMER = AutoSchema()


def _component_ref(serializer: Any, direction: _SpectacularDirection) -> dict[str, str]:
    """序列化器 → components $ref（组件名经 spectacular 注册命名真源派生，禁字面量）。

    【CI 教训】必须用私有 _get_serializer_name（剥后缀 → Department/Employee），
    公开 get_serializer_name 返回原始类名（DepartmentSerializer）→ $ref 悬空。
    """
    name = _NAMER._get_serializer_name(serializer, direction)
    return cast("dict[str, str]", {"$ref": f"#/components/schemas/{name}"})


class DepartmentEmployeePagination(CustomPageNumberPagination):
    """部门员工列表分页：①A 8 键 data 载荷，page/page_size/max 沿用基类口径。

    page_size 默认 DEFAULT_PAGE_SIZE、上限 MAX_PAGE_SIZE（core/constants.py 单源）
    均继承自 CustomPageNumberPagination，本类不重复声明；无分页参数时基类强制
    第 1 页（②(i) 拍板口径，切断无界查询 OOM 面）。
    """

    def __init__(self) -> None:
        super().__init__()
        #: paginate_queryset 阶段缓存的部门实例（视图已校验，响应阶段复用禁二次 get_object）
        self._department_context: Any = None

    def paginate_queryset(self, queryset: Any, request: Any, view: Any = None) -> list[Any] | None:
        """强制要求 view 携带已校验部门上下文（fail-closed）。

        【BF-265 执行落点】@action(detail=True) 不走 ListModelMixin.list，视图必须
        显式 self.paginate_queryset(employees, request, view=self)——基签名 view
        默认 None，不显式传则此处判缺失抛错（开发期缺陷，非用户输入错误，
        不做静默兜底）。
        """
        if view is None or getattr(view, "department_context", None) is None:
            raise RuntimeError(
                "DepartmentEmployeePagination requires view.department_context "
                "(set by DepartmentViewSet.employees after is_department_visible check)"
            )
        self._department_context = view.department_context
        return super().paginate_queryset(queryset, request, view)

    def get_paginated_response(self, data: Any) -> Any:
        """基类 7 键响应 → ①A 8 键：改名 count/results、追加 department。

        data 入参为已序列化的当前页员工列表（视图侧 EmployeeSerializer(many=True)）。
        仅改 data 内键集合，顶层 code/message 信封逐字保留（OS-8 防双重包裹）。
        """
        response = super().get_paginated_response(data)
        payload = response.data["data"]
        renamed: dict[str, Any] = {}
        for key, value in payload.items():
            renamed[_BASE_KEY_RENAMES.get(key, key)] = value
        renamed["department"] = DepartmentSerializer(self._department_context).data
        response.data["data"] = renamed
        return response

    def get_paginated_response_schema(self, schema: Any) -> Any:
        """基类分页信封 schema → ①A data 键集（D′ 显式单源，禁手写字面量）。

        schema 入参为 employees 数组 schema（department_employees_array_schema()
        从 EmployeeSerializer 派生）；department 的 $ref 同理类名派生。
        顶层 code/message 保留基类产出——_schema_is_envelope 判信封后
        postprocessor 跳过，无双包裹（OS-8）。
        """
        result = super().get_paginated_response_schema(schema)
        data_props: dict[str, Any] = result["properties"]["data"]["properties"]
        renamed_props: dict[str, Any] = {}
        for key, value in data_props.items():
            renamed_props[_BASE_KEY_RENAMES.get(key, key)] = value
        renamed_props["department"] = _component_ref(DepartmentSerializer(), "response")
        # 键序对齐 DEPARTMENT_EMPLOYEE_DATA_KEYS（契约锁按键集等值断言，键序仅文档可读性）
        result["properties"]["data"]["properties"] = {key: renamed_props[key] for key in DEPARTMENT_EMPLOYEE_DATA_KEYS}
        result["properties"]["data"]["required"] = list(DEPARTMENT_EMPLOYEE_DATA_KEYS)
        return result


def department_employees_array_schema() -> dict[str, Any]:
    """employees 数组 schema：从 EmployeeSerializer 派生 items $ref（D′ 单源，禁字面量）。

    视图 @extend_schema(responses={200: ...}) 与契约锁测试共用本函数，
    保证「文档声明的数组投影 == 运行时序列化器投影」（OS-7）。
    """
    return {"type": "array", "items": _component_ref(EmployeeSerializer(), "response")}


def department_employees_response_schema() -> dict[str, Any]:
    """employees 端点 200 完整响应 schema：分页信封 + ①A data 8 键（import 期求值，无副作用）。

    视图 @extend_schema(responses={200: OpenApiResponse(description=..., response=...)})
    直接消费；不手写信封字面量，漂移面收敛到 DepartmentEmployeePagination 单源。
    """
    return cast(
        "dict[str, Any]",
        DepartmentEmployeePagination().get_paginated_response_schema(department_employees_array_schema()),
    )
