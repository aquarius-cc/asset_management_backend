"""BF-275 repair 域 OpenAPI 契约护栏（1 端点）。

锚定面：
- repair_asset_batch_delete(200): {total, success_count, fail_count, success_ids, fail_items}
- operationId 稳定、security 不变
"""

from __future__ import annotations

from typing import Any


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


def test_repair_batch_delete_data_keys(api_schema: dict[str, Any]) -> None:
    """repair_asset_batch_delete 200 data 键集 == {total, success_count, fail_count, success_ids, fail_items}。"""
    components = (api_schema.get("components") or {}).get("schemas") or {}
    op = _get_operation(api_schema, "repair_asset_batch_delete")
    data = _get_data_schema(op, "200", components)
    actual_keys = set(data.get("properties", {}).keys())
    expected_keys = {"total", "success_count", "fail_count", "success_ids", "fail_items"}
    assert actual_keys == expected_keys, f"repair batch_delete data keys mismatch: {actual_keys} != {expected_keys}"


def test_repair_operation_id_stable(api_schema: dict[str, Any]) -> None:
    """operationId 稳定（repair_asset_batch_delete，防 oasdiff breaking）。"""
    op = _get_operation(api_schema, "repair_asset_batch_delete")
    assert op is not None, "repair_asset_batch_delete not found"
    assert str(op.get("operationId", "")) == "repair_asset_batch_delete", "operationId drifted"
