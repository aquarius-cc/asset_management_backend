"""BF-275 auth 域 OpenAPI 契约护栏（5 端点）。

锚定面：
- auth_login(200) / auth_register(201) / v1_auth_token_refresh_create(200): data 键集 == {user, access, refresh} / {access, refresh}
- auth_logout(200): 空载荷严格 type=object 无 nullable
- my_permissions(200): data_scope 内联 oneOf 双对象字面量（零 $ref）
- operationId 稳定、security 不变
"""

from __future__ import annotations

from typing import Any

import pytest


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


@pytest.mark.parametrize(
    "operation_id,code,expected_keys",
    [
        ("auth_login", "200", {"user", "access", "refresh"}),
        ("auth_register", "201", {"user", "access", "refresh"}),
        ("v1_auth_token_refresh_create", "200", {"access", "refresh"}),
    ],
)
def test_auth_token_data_keys(
    api_schema: dict[str, Any], operation_id: str, code: str, expected_keys: set[str]
) -> None:
    """正向 data 键集 == 预期常量单源。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    op = _get_operation(api_schema, operation_id)
    data = _get_data_schema(op, code, components)
    actual_keys = set(data.get("properties", {}).keys())
    assert actual_keys == expected_keys, f"{operation_id} data keys mismatch: {actual_keys} != {expected_keys}"


def test_auth_logout_empty_payload(api_schema: dict[str, Any]) -> None:
    """auth_logout 200 空载荷严格 type=object 无 nullable（BF-264 mark_read 口径）。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    op = _get_operation(api_schema, "auth_logout")
    data = _get_data_schema(op, "200", components)
    assert data.get("type") == "object", f"auth_logout data not object: {data.get('type')}"
    assert data.get("nullable") is not True, "auth_logout data must not be nullable"


def test_my_permissions_data_scope_oneof(api_schema: dict[str, Any]) -> None:
    """my_permissions data_scope 内联 oneOf 双对象字面量（零 $ref 零悬空风险）。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    op = _get_operation(api_schema, "my_permissions")
    data = _get_data_schema(op, "200", components)
    data_scope = data.get("properties", {}).get("data_scope", {})
    oneof = data_scope.get("oneOf")
    assert isinstance(oneof, list) and len(oneof) == 2, (
        f"my_permissions data_scope not oneOf with 2 branches: {data_scope}"
    )
    for branch in oneof:
        assert not branch.get("$ref"), f"my_permissions data_scope branch has $ref (must be inline): {branch}"
    scope_types = {b.get("properties", {}).get("scope_type", {}).get("enum", [None])[0] for b in oneof}
    assert scope_types == {"all", "departments"}, f"my_permissions scope_type enum mismatch: {scope_types}"


def test_auth_operation_ids_stable(api_schema: dict[str, Any]) -> None:
    """operationId 稳定（防 oasdiff breaking）。"""
    expected_ids = {"auth_login", "auth_register", "auth_logout", "v1_auth_token_refresh_create", "my_permissions"}
    actual_ids: set[str] = set()
    for path_item in api_schema.get("paths", {}).values():
        for _method, op in path_item.items():
            if isinstance(op, dict):
                oid = str(op.get("operationId", ""))
                if oid in expected_ids:
                    actual_ids.add(oid)
    assert actual_ids == expected_ids, (
        f"auth operationId drift: missing={expected_ids - actual_ids}, extra={actual_ids - expected_ids}"
    )
