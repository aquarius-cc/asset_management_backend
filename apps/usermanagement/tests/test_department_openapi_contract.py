"""BF-275 department 域 OpenAPI 契约护栏（6 端点）。

锚定面：
- department_tree(200): 递归 Serializer 11 键含自引用 children，$ref 可解析
- department_children(200): {parent, children_count, children}
- department_descendants(200): {current, descendants_count, descendants}
- department_path(200): {current, path, depth}
- department_move(200): DepartmentSerializer 10 字段直引
- department_batch_sort(200): {updated_count}
- AST 双侧锚: selectors.py:_build_tree_node 11 键 == DEPARTMENT_TREE_NODE_KEYS
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from apps.usermanagement.department_schemas import (
    DEPARTMENT_CHILD_NODE_KEYS,
    DEPARTMENT_PATH_NODE_KEYS,
    DEPARTMENT_TREE_NODE_KEYS,
)


def _get_operation(api_schema: dict[str, Any], operation_id: str) -> dict[str, Any]:
    for path_item in api_schema.get("paths", {}).values():
        for _method, op in path_item.items():
            if isinstance(op, dict) and str(op.get("operationId", "")) == operation_id:
                return op
    raise AssertionError(f"operationId {operation_id} not found in schema")


def _resolve_ref(schema: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref", "")
    name = ref.rsplit("/", 1)[-1] if ref else ""
    target = components.get(name)
    assert isinstance(target, dict), f"$ref {ref} unresolvable"
    return target


def _get_data_schema(op: dict[str, Any], code: str, components: dict[str, Any]) -> dict[str, Any]:
    resp = op["responses"][code]
    content = resp.get("content", {})
    media = content.get("application/json", {})
    schema = media.get("schema", {})
    data_prop = schema.get("properties", {}).get("data", {})
    if data_prop.get("$ref"):
        return _resolve_ref(data_prop, components)
    return data_prop


def test_department_tree_recursive_ref_resolvable(api_schema: dict[str, Any]) -> None:
    """department_tree 200 递归 Serializer $ref 可解析（防 BF-265 悬空 $ref 复发）。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    op = _get_operation(api_schema, "department_tree")
    data = _get_data_schema(op, "200", components)
    assert data.get("type") == "array", f"department_tree data not array: {data.get('type')}"
    items = data.get("items", {})
    if items.get("$ref"):
        node = _resolve_ref(items, components)
    else:
        node = items
    node_keys = set(node.get("properties", {}).keys())
    assert node_keys == set(DEPARTMENT_TREE_NODE_KEYS), (
        f"tree node keys mismatch: {node_keys} != {set(DEPARTMENT_TREE_NODE_KEYS)}"
    )


@pytest.mark.parametrize(
    "operation_id,code,expected_keys",
    [
        ("department_children", "200", {"parent", "children_count", "children"}),
        ("department_descendants", "200", {"current", "descendants_count", "descendants"}),
        ("department_path", "200", {"current", "path", "depth"}),
        ("department_batch_sort", "200", {"updated_count"}),
    ],
)
def test_department_data_keys(
    api_schema: dict[str, Any], operation_id: str, code: str, expected_keys: set[str]
) -> None:
    """正向 data 键集 == 预期常量单源。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    op = _get_operation(api_schema, operation_id)
    data = _get_data_schema(op, code, components)
    actual_keys = set(data.get("properties", {}).keys())
    assert actual_keys == expected_keys, f"{operation_id} data keys mismatch: {actual_keys} != {expected_keys}"


def test_department_move_direct_ref(api_schema: dict[str, Any]) -> None:
    """department_move 200 直引 DepartmentSerializer（10 字段，禁复制）。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    op = _get_operation(api_schema, "department_move")
    data = _get_data_schema(op, "200", components)
    assert data.get("type") == "object", f"department_move data not object: {data.get('type')}"
    field_keys = set(data.get("properties", {}).keys())
    assert len(field_keys) == 10, (
        f"department_move expected 10 fields (DepartmentSerializer), got {len(field_keys)}: {field_keys}"
    )


def test_ast_tree_node_keys_match_constant() -> None:
    """AST 双侧锚: selectors.py:_build_tree_node 返回字典键集 == DEPARTMENT_TREE_NODE_KEYS。"""
    selectors_path = Path(__file__).resolve().parent.parent / "selectors.py"
    source = selectors_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_build_tree_node":
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
                    dict_keys = {k.value for k in stmt.value.keys if isinstance(k, ast.Constant)}
                    assert dict_keys == set(DEPARTMENT_TREE_NODE_KEYS), (
                        f"_build_tree_node keys drift: {dict_keys} != {set(DEPARTMENT_TREE_NODE_KEYS)}"
                    )
                    return
    raise AssertionError("_build_tree_node not found in selectors.py")


def _extract_listcomp_dict_keys(func_node: ast.AST, target_name: str) -> set[str]:
    """从函数内提取 ``target_name = [... for ...]`` 列表推导式的字典键集。

    运行时形态: ``data = [{...} for child in children]``（列表推导式，AST 为 ListComp），
    非 ``data = [{...}]``（字面列表，AST 为 List）。两种形态均须覆盖。
    """
    for stmt in ast.walk(func_node):
        if not isinstance(stmt, ast.Assign):
            continue
        for target in stmt.targets:
            if not (isinstance(target, ast.Name) and target.id == target_name):
                continue
            value = stmt.value
            # 形态 1: 字面列表 data = [{...}]
            if isinstance(value, ast.List) and value.elts:
                first_el = value.elts[0]
                if isinstance(first_el, ast.Dict):
                    return {k.value for k in first_el.keys if isinstance(k, ast.Constant)}
            # 形态 2: 列表推导式 data = [{...} for ...]
            if isinstance(value, ast.ListComp) and isinstance(value.elt, ast.Dict):
                return {k.value for k in value.elt.keys if isinstance(k, ast.Constant)}
    return set()


def test_ast_child_node_keys_match_constant() -> None:
    """AST 双侧锚: department_view.py children 方法 data 字典键集 == DEPARTMENT_CHILD_NODE_KEYS。"""
    view_path = Path(__file__).resolve().parent.parent / "views" / "department_view.py"
    source = view_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "children":
            dict_keys = _extract_listcomp_dict_keys(node, "data")
            assert dict_keys, "children data list/listcomp not found in department_view.py"
            assert dict_keys == set(DEPARTMENT_CHILD_NODE_KEYS), (
                f"children data keys drift: {dict_keys} != {set(DEPARTMENT_CHILD_NODE_KEYS)}"
            )
            return
    raise AssertionError("children method not found in department_view.py")


def test_ast_path_node_keys_match_constant() -> None:
    """AST 双侧锚: department_view.py path 方法 path_data 字典键集 == DEPARTMENT_PATH_NODE_KEYS。"""
    view_path = Path(__file__).resolve().parent.parent / "views" / "department_view.py"
    source = view_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "path":
            dict_keys = _extract_listcomp_dict_keys(node, "path_data")
            assert dict_keys, "path_data list/listcomp not found in department_view.py"
            assert dict_keys == set(DEPARTMENT_PATH_NODE_KEYS), (
                f"path data keys drift: {dict_keys} != {set(DEPARTMENT_PATH_NODE_KEYS)}"
            )
            return
    raise AssertionError("path method not found in department_view.py")
