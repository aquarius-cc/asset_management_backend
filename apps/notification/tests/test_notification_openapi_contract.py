"""notifications 列表端点 OpenAPI 双向契约护栏（D-17 / BF-253 收口）。

锚定面（OS-7：契约类端点必须有 schema 护栏 + 反向护栏，断言值取自权威源）：
- 正向：query 参数集 == NotificationQuerySerializer().fields ∪ {page, page_size}
  （文档 == 运行时消费集，精确相等非子集）；enum == TextChoices.values（单源）。
- 反向（OS-5）：limit（BF-097 已移除）/ search / ordering（全局 filter backend
  幽灵，config/settings/base.py:192-196）与任何 path 参数必须缺席。
- 响应正向：200 有 application/json schema（不再 "No response body"），顶层
  $ref 指向 Paginated* 分页组件，data 7 键 == CustomPageNumberPagination 的
  get_paginated_response_schema 单源，results 元素投影 == NotificationSerializer。
- 响应反向（OS-8）：分页组件本体即信封形态（_schema_is_envelope 为 True），
  data 内不得二次包裹 code/message。
- 稳定性：operationId 钉住 v1_notifications_retrieve（防 oasdiff breaking）；
  security == 全局 [{BearerAuth: []}]。

组件命名不硬编码：仿 core/tests/test_asset_openapi_contract.py:60-69 动态取
$ref 再下钻解析（spectacular 命名规则以实跑为准）。
"""

from __future__ import annotations

from typing import Any

from apps.notification.models import Notification
from apps.notification.schemas import NOTIFICATION_LIST_OPERATION_ID
from apps.notification.serializers import NotificationQuerySerializer, NotificationSerializer
from core.envelope_schema import _schema_is_envelope
from core.pagination import CustomPageNumberPagination


URL = "/api/v1/notifications/"

# 分页参数名单源：分页类属性而非手写字面量（DR-1）。
PAGINATION_PARAMS = {CustomPageNumberPagination.page_query_param, CustomPageNumberPagination.page_size_query_param}

# 运行时从不消费的幽灵参数（OS-5 反向；limit 已随 BF-097 移除）。
PHANTOM_PARAMS = {"limit", "search", "ordering"}


def _operation(api_schema: dict[str, Any]) -> dict[str, Any]:
    return api_schema["paths"][URL]["get"]


def _components(api_schema: dict[str, Any]) -> dict[str, Any]:
    return (api_schema.get("components") or {}).get("schemas") or {}


def _param_names(api_schema: dict[str, Any]) -> set[str]:
    return {p["name"] for p in _operation(api_schema).get("parameters", [])}


def _param_by_name(api_schema: dict[str, Any], name: str) -> dict[str, Any]:
    return next(p for p in _operation(api_schema).get("parameters", []) if p["name"] == name)


def _response_ref(api_schema: dict[str, Any]) -> str:
    """响应顶层 $ref（分页响应经 CustomPageNumberPagination 推断为 Paginated* 组件）。

    【实测形态】Paginated* 组件是顶层 $ref 引用，组件本体内联 code/message/data
    全信封属性（无 x-envelope 标记——x-envelope 只在内联信封 schema 上，由
    envelope builder 单点写入；分页组件走 get_paginated_response_schema 路径）。
    """
    resp = _operation(api_schema)["responses"]["200"]["content"]["application/json"]["schema"]
    assert "$ref" in resp, "分页响应应为 Paginated* 组件 $ref（200 仍无 body 即 D-17 原失真回潮）"
    return resp["$ref"]


def _paginated_component(api_schema: dict[str, Any]) -> dict[str, Any]:
    return _components(api_schema)[_response_ref(api_schema).rsplit("/", 1)[-1]]


def _results_item_ref(api_schema: dict[str, Any]) -> str:
    """data.results 数组元素 $ref（列表投影字段断言，同构 test_asset_openapi_contract.py:73-81）。"""
    return _paginated_component(api_schema)["properties"]["data"]["properties"]["results"]["items"]["$ref"]


# ------------------------------------------------------------------ 正向：参数集 == 运行时消费集


def test_query_params_match_serializer_single_source(api_schema: dict[str, Any]) -> None:
    """声明参数集精确相等 == NotificationQuerySerializer 四键 ∪ {page, page_size}。

    Serializer 是归一化唯一入口（D-7），增删字段而漏改声明/运行时，本用例即红。
    """
    expected = set(NotificationQuerySerializer().fields) | PAGINATION_PARAMS
    assert _param_names(api_schema) == expected


def test_query_params_have_no_path_params(api_schema: dict[str, Any]) -> None:
    """列表端点无 path 参数（防未来误加路径段而声明失真）。"""
    for param in _operation(api_schema).get("parameters", []):
        assert param.get("in") == "query", f"幽灵 path 参数: {param.get('name')}"


def test_is_read_declared_as_boolean(api_schema: dict[str, Any]) -> None:
    """is_read 为 boolean（DRF BooleanField 宽词表在描述说明，不经 enum 限制）。"""
    param = _param_by_name(api_schema, "is_read")
    assert param["schema"]["type"] == "boolean"
    assert "enum" not in param["schema"]


def test_enum_params_follow_text_choices(api_schema: dict[str, Any]) -> None:
    """notification_type / priority enum == sorted(TextChoices.values)（权威源单源）。

    【排序口径】spectacular 0.29 对 enum 按字母排序（test_asset_openapi_contract.py
    :126-137 同口径）——断言用 sorted 而非声明序，枚举演进自动跟随。
    """
    for name, choices in (
        ("notification_type", Notification.NotificationType.values),
        ("priority", Notification.Priority.values),
    ):
        param = _param_by_name(api_schema, name)
        assert param["schema"].get("enum") == sorted(choices), f"{name} enum 与 TextChoices 漂移"


def test_keyword_has_no_enum(api_schema: dict[str, Any]) -> None:
    """keyword 是自由文本模糊匹配，不得声明 enum。"""
    param = _param_by_name(api_schema, "keyword")
    assert param["schema"]["type"] == "string"
    assert "enum" not in param["schema"]


# ------------------------------------------------------------------ 反向：幽灵参数缺席（OS-5）


def test_no_phantom_params(api_schema: dict[str, Any]) -> None:
    """limit（BF-097 已移除）/ search / ordering（全局 filter backend 幽灵）必须缺席。

    filters=False 抑制 DEFAULT_FILTER_BACKENDS 自动发现；漏声明或误开
    ForceFilterDiscoverySchema 即红。
    """
    leaked = _param_names(api_schema) & PHANTOM_PARAMS
    assert not leaked, f"幽灵参数回潮: {sorted(leaked)}"


# ------------------------------------------------------------------ 响应：分页信封形态（动态 $ref）


def test_response_200_has_json_schema(api_schema: dict[str, Any]) -> None:
    """200 有 application/json schema（D-17 原失真「No response body」不得回潮）。"""
    response = _operation(api_schema)["responses"]["200"]
    assert response.get("content", {}).get("application/json"), "200 仍无 JSON body 声明"


def test_response_ref_is_paginated_component(api_schema: dict[str, Any]) -> None:
    """响应顶层 $ref 以 Paginated 开头且组件存在（命名不硬编码，结构锁定）。"""
    ref = _response_ref(api_schema)
    assert ref.startswith("#/components/schemas/Paginated"), f"响应非分页组件: {ref}"
    assert _paginated_component(api_schema), "Paginated* 组件缺失"


def test_envelope_keys_and_data_keys_match_pagination_single_source(api_schema: dict[str, Any]) -> None:
    """组件顶层 == {code, message, data}；data 键集 == get_paginated_response_schema 单源。

    分页 7 键不手写字面量——权威源 = CustomPageNumberPagination 的 schema 生成
    方法（core/pagination.py:85-109 覆写），布局漂移即红（OS-8 防双重包裹的正面）。
    """
    component = _paginated_component(api_schema)
    assert set(component["properties"]) == {"code", "message", "data"}, "顶层信封键漂移"
    data_props = component["properties"]["data"]["properties"]
    expected_data_keys = set(
        CustomPageNumberPagination().get_paginated_response_schema({})["properties"]["data"]["properties"]
    )
    assert set(data_props) == expected_data_keys, "data 7 键与分页单源漂移"


def test_results_items_match_notification_serializer(api_schema: dict[str, Any]) -> None:
    """results 元素投影 == NotificationSerializer 字段集（列表投影，错投影 = 另一种失真）。"""
    item_ref = _results_item_ref(api_schema)
    item_component = _components(api_schema)[item_ref.rsplit("/", 1)[-1]]
    assert set(item_component["properties"]) == set(NotificationSerializer().fields), (
        "results 投影与 NotificationSerializer 漂移"
    )


# ------------------------------------------------------------------ 反向：无二次信封（OS-8）


def test_paginated_component_is_envelope_without_double_wrap(api_schema: dict[str, Any]) -> None:
    """分页组件本体即信封（_schema_is_envelope True）且 data 内无二次 code/message。"""
    components = _components(api_schema)
    component = _paginated_component(api_schema)
    assert _schema_is_envelope(component, components), "分页组件未判信封形态（envelope_postprocessor 会二次包裹）"
    inner = component["properties"]["data"]["properties"]
    assert not ("code" in inner and "message" in inner), "data 内二次包裹 code/message"


# ------------------------------------------------------------------ 稳定性：operationId 与 security


def test_operation_id_and_security_stable(api_schema: dict[str, Any]) -> None:
    """operationId 钉住 v1_notifications_retrieve；security == 全局 [{BearerAuth: []}]。

    operationId 漂移（如 FBV→APIView 命名翻转）会触发 oasdiff breaking，
    客户端 codegen 断链——本用例锁死。
    """
    op = _operation(api_schema)
    assert op.get("operationId") == NOTIFICATION_LIST_OPERATION_ID, "operationId 漂移触发 oasdiff breaking"
    assert op.get("security") == [{"BearerAuth": []}], "security 声明与全局口径漂移"
