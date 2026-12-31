"""BF-275 role 域 OpenAPI 契约护栏（2 端点）。

锚定面：
- role_permissions GET(200): {role_code, permissions}
- role_permissions POST(200): 空载荷严格 type=object 无 nullable（原示例 data: None 订正为 {}）
- 栈叠装饰器: GET/POST 各自完整 responses（含 400/404 共享常量展开）
- operationId 稳定（role_permissions / role_permissions_2 由 spectacular 消歧产生）
"""

from __future__ import annotations

from typing import Any


def _get_operations_by_method(api_schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """收集 role_permissions 相关 operation（GET + POST）。"""
    result: dict[str, dict[str, Any]] = {}
    for path_item in api_schema.get("paths", {}).values():
        for method, op in path_item.items():
            if isinstance(op, dict):
                oid = str(op.get("operationId", ""))
                if oid in ("role_permissions", "role_permissions_2"):
                    result[f"{oid}_{method}"] = op
    return result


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


def test_role_permissions_get_data_keys(api_schema: dict[str, Any]) -> None:
    """role_permissions GET 200 data 键集 == {role_code, permissions}。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    ops = _get_operations_by_method(api_schema)
    get_op = ops.get("role_permissions_get")
    assert get_op is not None, "role_permissions GET not found"
    data = _get_data_schema(get_op, "200", components)
    actual_keys = set(data.get("properties", {}).keys())
    assert actual_keys == {"role_code", "permissions"}, f"GET data keys mismatch: {actual_keys}"


def test_role_permissions_post_empty_payload(api_schema: dict[str, Any]) -> None:
    """role_permissions POST 200 空载荷严格 type=object 无 nullable（BF-275 订正 data: None→{}）。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    ops = _get_operations_by_method(api_schema)
    post_op = ops.get("role_permissions_2_post") or ops.get("role_permissions_post")
    assert post_op is not None, "role_permissions POST not found"
    data = _get_data_schema(post_op, "200", components)
    assert data.get("type") == "object", f"POST data not object: {data.get('type')}"
    assert data.get("nullable") is not True, "POST data must not be nullable"


def test_role_permissions_both_methods_have_400_404(api_schema: dict[str, Any]) -> None:
    """栈叠装饰器: GET/POST 各自完整 responses 含 400/404（共享常量展开，非仅基块）。"""
    ops = _get_operations_by_method(api_schema)
    for key, op in ops.items():
        resp_keys = set(op.get("responses", {}).keys())
        assert "400" in resp_keys, f"{key} missing 400 response"
        assert "404" in resp_keys, f"{key} missing 404 response"


def test_role_operation_ids_stable(api_schema: dict[str, Any]) -> None:
    """operationId 稳定（role_permissions / role_permissions_2 由 spectacular 消歧产生，禁钉 operation_id）。"""
    ops = _get_operations_by_method(api_schema)
    actual_ids = {k.rsplit("_", 1)[0] for k in ops.keys()}
    assert actual_ids == {"role_permissions", "role_permissions_2"}, f"role operationId drift: {actual_ids}"
