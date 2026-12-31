"""BF-275 department 域 OpenAPI schema 组件单源。

仅声明 data 载荷（由 envelope_postprocessor 包信封），不手写信封 {code,message,data}。

BF-275 §五 department 6 端点映射:
- department_tree: DepartmentTreeNodeSerializer（真递归 Serializer 子类，11 键含自引用 children）
- department_children: DepartmentChildrenData {parent, children_count, children}
- department_descendants: DepartmentDescendantsData {current, descendants_count, descendants}
- department_path: DepartmentPathData {current, path, depth}
- department_move: 直引 DepartmentSerializer（视图侧声明，不在此文件）
- department_batch_sort: DepartmentBatchSortData {updated_count}

AST 双侧锚:
- department_tree 11 键权威源: apps/usermanagement/selectors.py:_build_tree_node(:532-544)
- children/descendants 子节点 10 键权威源: department_view.py children(:262-274) / descendants(:329-341)
- path 节点 7 键权威源: department_view.py path(:295-304)
"""

from typing import Any

from drf_spectacular.utils import inline_serializer
from rest_framework import serializers

from apps.usermanagement.department_serializers import DepartmentSerializer


# ==================== 键集常量单源（供 view + schema + AST 双侧锚） ====================

#: department_tree 递归节点 11 键（权威源: selectors.py:_build_tree_node :532-544）
#: 含自引用 children（递归）；与 DepartmentSerializer 10 键不同（无 parent_name，有 children + employee_count）
DEPARTMENT_TREE_NODE_KEYS: frozenset[str] = frozenset(
    {
        "recordcode",
        "department_code",
        "department_name",
        "department_information",
        "parent",
        "parent_department_code",
        "path",
        "level",
        "sort_order",
        "children",
        "employee_count",
    }
)

#: department_children / department_descendants 子节点 10 键（权威源: department_view.py :262-274 / :329-341）
#: 与树节点 11 键差异: 无 children（非递归），有 employee_count
DEPARTMENT_CHILD_NODE_KEYS: frozenset[str] = frozenset(
    {
        "recordcode",
        "department_code",
        "department_name",
        "department_information",
        "parent",
        "parent_department_code",
        "path",
        "level",
        "sort_order",
        "employee_count",
    }
)

#: department_path 路径节点 7 键（权威源: department_view.py :295-304）
#: 与子节点 10 键差异: 无 parent_department_code / sort_order / employee_count
DEPARTMENT_PATH_NODE_KEYS: frozenset[str] = frozenset(
    {
        "recordcode",
        "department_code",
        "department_name",
        "department_information",
        "parent",
        "path",
        "level",
    }
)


# ==================== 递归 Serializer（department_tree 专用） ====================


class DepartmentTreeNodeSerializer(serializers.Serializer):  # type: ignore[type-arg]
    """
    部门树递归节点序列化器（仅文档用途，不用于运行时序列化）。

    11 键逐键对齐 selectors.py:_build_tree_node(:532-544)，含自引用 children。
    使用真 Serializer 子类（非 inline_serializer）以支持类体内自引用——
    inline_serializer 返回 Serializer 实例，无法在类体内引用自身（drf_spectacular
    utils.py:686-697 实证）。

    BF-275 教训: BF-265 悬空 $ref 根因是 _component_ref 用注册名（剥 Serializer 后缀），
    本类注册名为 DepartmentTreeNode（spectacular AutoSchema().get_serializer_name 剥后缀）。
    """

    recordcode = serializers.CharField(help_text="全局唯一编码")
    department_code = serializers.CharField(help_text="部门唯一标识编码")
    department_name = serializers.CharField(help_text="部门显示名称")
    department_information = serializers.CharField(help_text="部门信息负责人")
    # mypy_drf_plugin 为 Field 合成 parent: BaseSerializer 属性（DRF 3.18），
    # 与本文档 Serializer 的 CharField 声明冲突；运行时键名须为 parent，故单行豁免。
    parent = serializers.CharField(allow_null=True, help_text="上级部门编码(FK recordcode), null 表示根部门")  # type: ignore[assignment]
    parent_department_code = serializers.CharField(allow_null=True, help_text="上级部门业务编码")
    path = serializers.CharField(help_text="物化路径")
    level = serializers.IntegerField(help_text="部门层级: 0=根部门")
    sort_order = serializers.IntegerField(help_text="排序顺序")
    employee_count = serializers.IntegerField(help_text="部门员工数量(仅未删除)")
    children = serializers.ListField(child=serializers.JSONField(), help_text="子部门树节点列表(递归)")


# 回填自引用: children 字段类型改为 DepartmentTreeNodeSerializer(many=True)
# 须在类声明完成后赋值（类体内无法引用未完全定义的自身）
DepartmentTreeNodeSerializer._declared_fields["children"] = DepartmentTreeNodeSerializer(many=True)

#: department_tree 200 data 载荷——精确 array schema dict（doc==runtime 裸 list，
#: 避 list 序列化器触发 spectacular _is_list_view() 启发式自动分页包裹）。
#: DepartmentTreeNode 组件经 SPECTACULAR_SETTINGS["APPEND_COMPONENTS"] 显式注册
#: （见 config/settings/base.py），键集与 DepartmentTreeNodeSerializer 声明字段一致。
#: 运行时形态: 裸 list[11 键节点]（selectors.py:_build_tree_node :532-544）。
DEPARTMENT_TREE_NODE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "部门树递归节点（11 键，对齐 selectors.py:_build_tree_node）",
    "properties": {
        "recordcode": {"type": "string", "description": "全局唯一编码"},
        "department_code": {"type": "string", "description": "部门唯一标识编码"},
        "department_name": {"type": "string", "description": "部门显示名称"},
        "department_information": {"type": "string", "description": "部门信息负责人"},
        "parent": {"type": "string", "nullable": True, "description": "上级部门编码(FK recordcode), null 表示根部门"},
        "parent_department_code": {"type": "string", "nullable": True, "description": "上级部门业务编码"},
        "path": {"type": "string", "description": "物化路径"},
        "level": {"type": "integer", "description": "部门层级: 0=根部门"},
        "sort_order": {"type": "integer", "description": "排序顺序"},
        "employee_count": {"type": "integer", "description": "部门员工数量(仅未删除)"},
        "children": {
            "type": "array",
            "items": {"$ref": "#/components/schemas/DepartmentTreeNode"},
            "description": "子部门树节点列表(递归)",
        },
    },
}

#: department_tree 200 data 载荷——array of DepartmentTreeNode（doc==runtime）
DepartmentTreeNodeArraySchema: dict[str, Any] = {
    "type": "array",
    "items": {"$ref": "#/components/schemas/DepartmentTreeNode"},
}


# ==================== Data 组件（inline_serializer，供视图侧 OpenApiResponse 引用） ====================

#: department_children 200 data 载荷: {parent: DepartmentSerializer, children_count, children: list[child_node]}
#: 运行时权威源: department_view.py children(:277-279)
DepartmentChildrenData = inline_serializer(
    name="DepartmentChildren",
    fields={
        "parent": DepartmentSerializer(),
        "children_count": serializers.IntegerField(help_text="直接子部门数量"),
        "children": serializers.ListField(
            child=serializers.JSONField(),
            help_text="直接子部门列表(10 键节点, 键集见 DEPARTMENT_CHILD_NODE_KEYS)",
        ),
    },
)

#: department_descendants 200 data 载荷: {current: DepartmentSerializer, descendants_count, descendants: list[child_node]}
#: 运行时权威源: department_view.py descendants(:344-350)
DepartmentDescendantsData = inline_serializer(
    name="DepartmentDescendants",
    fields={
        "current": DepartmentSerializer(),
        "descendants_count": serializers.IntegerField(help_text="所有后代部门数量"),
        "descendants": serializers.ListField(
            child=serializers.JSONField(),
            help_text="所有后代部门列表(10 键节点, 键集见 DEPARTMENT_CHILD_NODE_KEYS)",
        ),
    },
)

#: department_path 200 data 载荷: {current: DepartmentSerializer, path: list[path_node], depth}
#: 运行时权威源: department_view.py path(:307-313)
DepartmentPathData = inline_serializer(
    name="DepartmentPath",
    fields={
        "current": DepartmentSerializer(),
        "path": serializers.ListField(
            child=serializers.JSONField(),
            help_text="面包屑路径列表(7 键节点, 键集见 DEPARTMENT_PATH_NODE_KEYS)",
        ),
        "depth": serializers.IntegerField(help_text="路径深度(节点数)"),
    },
)

#: department_batch_sort 200 data 载荷: {updated_count}
#: 运行时权威源: department_view.py sort(:426)
DepartmentBatchSortData = inline_serializer(
    name="DepartmentBatchSort",
    fields={
        "updated_count": serializers.IntegerField(help_text="成功更新的部门数量"),
    },
)
