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

【BF-264 扩测：三条残留操作的双向护栏】unread-count / read-all / read 三端点
（D-17 残留边界，原留 ENVELOPE_NO_BODY_OPERATIONS 名单）同样纳入「文档 == 运行时」
双向锁定：
- 正向：200 补 application/json body，顶层信封 {code,message,data}，data 载荷
  精确 == 运行时键集（unread-count {count} / read-all {marked_count} / read {}）；
  载荷键名锚定 apps/notification/schemas.py 常量单源（禁字面量漂移）。
- 反向：read-all / unread-count 无 parameters（运行时零参数消费，OS-5 禁硬加声明）；
  read 参数集精确恰 1 个 path 参数 notification_id（无 query 幽灵）；三 operationId
  与 ENVELOPE_NO_BODY_OPERATIONS 交集为空（名单移出不得回潮）。
- AST 双侧锚：views.py 运行期字典键与 schemas.py inline_serializer 字段键均须为
  常量引用（ast.Name），任一侧改字符串字面量即红——防「文档键名与运行时键名各自
  漂移而互不矛盾」的静默失真。
- mark_read 严格断言：data schema 精确 == {"type": "object"} 且无 nullable
  （运行时 success_response 缺省 data → {}，非 null，见 utils/response_utils.py）。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from apps.notification.models import Notification
from apps.notification.schemas import (
    MARK_ALL_READ_DATA_KEY,
    NOTIFICATION_LIST_OPERATION_ID,
    UNREAD_COUNT_DATA_KEY,
)
from apps.notification.serializers import NotificationQuerySerializer, NotificationSerializer
from core.envelope_schema import ENVELOPE_NO_BODY_OPERATIONS, _schema_is_envelope
from core.pagination import CustomPageNumberPagination


URL = "/api/v1/notifications/"

# BF-264：三条残留操作（D-17 残留边界）——URL 与 operationId 双锚。
READ_ALL_URL = "/api/v1/notifications/read-all/"
UNREAD_COUNT_URL = "/api/v1/notifications/unread-count/"
READ_URL = "/api/v1/notifications/{notification_id}/read/"

UNREAD_COUNT_OPERATION_ID = "v1_notifications_unread_count_retrieve"
MARK_ALL_READ_OPERATION_ID = "v1_notifications_read_all_create"
MARK_READ_OPERATION_ID = "v1_notifications_read_create"

# 三操作与名单的交集必须为空（名单移出不得回潮）。
BF264_OPERATION_IDS = frozenset({UNREAD_COUNT_OPERATION_ID, MARK_ALL_READ_OPERATION_ID, MARK_READ_OPERATION_ID})

# AST 双侧锚的源文件（相对本测试文件定位，不硬绑绝对路径）。
_VIEWS_PY = Path(__file__).resolve().parent.parent / "views.py"
_SCHEMAS_PY = Path(__file__).resolve().parent.parent / "schemas.py"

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


# ------------------------------------------------------------------ BF-264：三条残留操作辅助


def _op(api_schema: dict[str, Any], url: str, method: str) -> dict[str, Any]:
    """按 URL + method 取 operation（BF-264 三端点通用；路径锚不绑行号）。"""
    return api_schema["paths"][url][method]


def _response_200_media_schema(api_schema: dict[str, Any], url: str, method: str) -> dict[str, Any]:
    """200 的 application/json schema（缺 body 即响亮失败，不复用静默断言）。"""
    op = _op(api_schema, url, method)
    media = op.get("responses", {}).get("200", {}).get("content", {}).get("application/json")
    assert media, f"{url} [{method}] 200 仍无 JSON body 声明（No response body 失真回潮）"
    schema = media.get("schema")
    assert isinstance(schema, dict) and schema, f"{url} [{method}] 200 media 无 schema"
    return schema


def _resolve_data_schema(api_schema: dict[str, Any], url: str, method: str) -> dict[str, Any]:
    """顶层信封的 data schema（动态 $ref 解析，不硬编码组件命名）。

    形态：200 media schema 为顶层 $ref → 组件本体内联 {code,message,data} 全信封
    （与分页组件同构，见 _response_ref 实测形态注记）。返回解析后的 data 节点。
    """
    components = _components(api_schema)
    schema = _response_200_media_schema(api_schema, url, method)
    if "$ref" in schema:
        schema = components[schema["$ref"].rsplit("/", 1)[-1]]
    assert set(schema.get("properties", {})) >= {"code", "message", "data"}, "顶层非 {code,message,data} 信封"
    data = schema["properties"]["data"]
    if "$ref" in data:
        data = components[data["$ref"].rsplit("/", 1)[-1]]
    return data


def _ast_dict_keys_of_call(source: Path, func_name: str) -> list[ast.keyword]:
    """取 source 中 func_name(...) 调用的全部关键字实参节点（AST 锚，非文本匹配）。"""
    tree = ast.parse(source.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == func_name
    ]
    assert calls, f"{source.name} 未找到 {func_name}(...) 调用（锚缺失 fail-closed）"
    keywords: list[ast.keyword] = []
    for call in calls:
        keywords.extend(call.keywords)
    return keywords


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


# ------------------------------------------------------------------ BF-264：正向——200 补 body 且 data 载荷精确


def test_unread_count_data_payload_matches_runtime(api_schema: dict[str, Any]) -> None:
    """unread-count：200 信封 data 载荷精确 == {count: integer}（运行时 views.py 单源）。"""
    op = _op(api_schema, UNREAD_COUNT_URL, "get")
    assert op.get("operationId") == UNREAD_COUNT_OPERATION_ID, "operationId 漂移触发 oasdiff breaking"
    assert op.get("security") == [{"BearerAuth": []}], "security 声明与全局口径漂移"
    assert _schema_is_envelope(
        _response_200_media_schema(api_schema, UNREAD_COUNT_URL, "get"), _components(api_schema), 1
    ), "200 顶层未判信封形态（envelope_postprocessor 应已包裹）"
    data = _resolve_data_schema(api_schema, UNREAD_COUNT_URL, "get")
    assert set(data.get("properties", {})) == {UNREAD_COUNT_DATA_KEY}, "data 载荷键集与运行时单源漂移"
    assert data["properties"][UNREAD_COUNT_DATA_KEY].get("type") == "integer", "count 非 integer"


def test_read_all_data_payload_matches_runtime(api_schema: dict[str, Any]) -> None:
    """read-all：200 信封 data 载荷精确 == {marked_count: integer}。"""
    op = _op(api_schema, READ_ALL_URL, "post")
    assert op.get("operationId") == MARK_ALL_READ_OPERATION_ID, "operationId 漂移触发 oasdiff breaking"
    assert op.get("security") == [{"BearerAuth": []}], "security 声明与全局口径漂移"
    assert _schema_is_envelope(
        _response_200_media_schema(api_schema, READ_ALL_URL, "post"), _components(api_schema), 1
    ), "200 顶层未判信封形态（envelope_postprocessor 应已包裹）"
    data = _resolve_data_schema(api_schema, READ_ALL_URL, "post")
    assert set(data.get("properties", {})) == {MARK_ALL_READ_DATA_KEY}, "data 载荷键集与运行时单源漂移"
    assert data["properties"][MARK_ALL_READ_DATA_KEY].get("type") == "integer", "marked_count 非 integer"


def test_mark_read_data_is_empty_object_not_null(api_schema: dict[str, Any]) -> None:
    """read：data schema 精确 == {"type": "object"} 且无 nullable（运行时 {} 非 null）。

    运行时 success_response(message=...) 缺省 data → utils/response_utils.py
    `data if data is not None else {}` → 恒空 dict。声明 null 或 nullable 即失真
    （前端 BF-263 立案的正是该漂移的下游后果）。
    """
    op = _op(api_schema, READ_URL, "post")
    assert op.get("operationId") == MARK_READ_OPERATION_ID, "operationId 漂移触发 oasdiff breaking"
    assert op.get("security") == [{"BearerAuth": []}], "security 声明与全局口径漂移"
    data = _resolve_data_schema(api_schema, READ_URL, "post")
    assert data.get("type") == "object", f"mark_read data 应 type=object，实为 {data}"
    assert "nullable" not in data, "mark_read data 不得声明 nullable（运行时恒 {}）"
    assert "properties" not in data and "required" not in data, f"mark_read data 不应有字段声明（空载荷）: {data}"
    assert not ({"code", "message"} & set(data.get("properties", {}))), "data 内二次包裹 code/message（OS-8）"


# ------------------------------------------------------------------ BF-264：反向——参数集精确（OS-5）


def test_read_all_and_unread_count_have_no_params(api_schema: dict[str, Any]) -> None:
    """read-all / unread-count 运行时零参数消费 → 声明须精确空集（缺键或空数组）。

    现基线为**无 parameters 键**形态，故用 .get(..., []) 归一；任何 path/query
    幽灵参数（含全局 filter backend 误发现）即红。
    """
    for url, method in ((READ_ALL_URL, "post"), (UNREAD_COUNT_URL, "get")):
        params = _op(api_schema, url, method).get("parameters", [])
        assert params == [], f"{url} [{method}] 声明了运行时不消费的参数: {params}"


def test_mark_read_params_exact(api_schema: dict[str, Any]) -> None:
    """read：参数集精确恰 1 个 path 参数 notification_id（integer/required，无 query）。"""
    params = _op(api_schema, READ_URL, "post").get("parameters", [])
    assert len(params) == 1, f"read 参数集应恰 1 个，实为 {len(params)}: {params}"
    param = params[0]
    assert param.get("in") == "path", f"notification_id 应在 path，实为 {param.get('in')}"
    assert param.get("name") == "notification_id", f"参数名漂移: {param.get('name')}"
    assert param.get("required") is True, "notification_id 应 required"
    assert param.get("schema", {}).get("type") == "integer", "notification_id 应 integer"


# ------------------------------------------------------------------ BF-264：名单移出不得回潮


def test_three_operations_not_in_envelope_no_body_list(api_schema: dict[str, Any]) -> None:
    """三 operationId 与 ENVELOPE_NO_BODY_OPERATIONS 交集为空（BF-264 名单 20→17）。"""
    leaked = BF264_OPERATION_IDS & set(ENVELOPE_NO_BODY_OPERATIONS)
    assert not leaked, f"三操作回潮 no-body 名单: {sorted(leaked)}"
    by_oid = {str(op.get("operationId", "")) for _, op in _iter_all_operations(api_schema)}
    assert BF264_OPERATION_IDS <= by_oid, "三操作之一不在 schema（路径或命名漂移）"


def _iter_all_operations(api_schema: dict[str, Any]):
    """遍历全量 (method, operation)（信封契约测试同构口径）。"""
    from core.envelope_schema import OPERATION_METHODS

    for path_item in api_schema.get("paths", {}).values():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if method in OPERATION_METHODS and isinstance(operation, dict):
                yield method, operation


# ------------------------------------------------------------------ BF-264：AST 双侧锚（防单侧字面量漂移）


def _keyword_value_names(keyword: ast.keyword) -> set[str] | None:
    """关键字实参若为字典字面量，返回其全部键的 Name id 集；非字典返回 None。"""
    if not isinstance(keyword.value, ast.Dict):
        return None
    names = set()
    for key in keyword.value.keys:
        assert isinstance(key, ast.Name), (
            f"字典键须为常量引用（ast.Name），实为字面量 {ast.dump(key)}——运行期键名与文档键名将各自漂移而互不矛盾"
        )
        names.add(key.id)
    return names


def test_data_keys_ast_anchor_both_sides() -> None:
    """双侧 AST 锚：views.py 运行期字典键与 schemas.py 组件字段键均须常量引用且同名。

    单侧改字符串字面量即红（文档与运行时失去共同单源，静默失真风险回归）。
    【口径分工】本用例 AST 侧比对的是源码中的**常量标识符名**（ast.Name.id）；
    「常量值 == OpenAPI data 组件 property 键名」的一致性由三条正向用例的
    set(properties) == {常量} 断言承担（正向用例已 import 常量模块值）。
    两面合起来封死「单侧字面量」与「常量值漂移」两类静默失真。
    """
    # 侧一：views.py 的 success_response(data={...}) 字典键
    view_key_names: set[str] = set()
    for keyword in _ast_dict_keys_of_call(_VIEWS_PY, "success_response"):
        if keyword.arg != "data":
            continue
        names = _keyword_value_names(keyword)
        if names is not None:
            view_key_names |= names
    assert view_key_names == {"UNREAD_COUNT_DATA_KEY", "MARK_ALL_READ_DATA_KEY"}, (
        f"views.py 运行期 data 键须恰为两常量引用，实为 {sorted(view_key_names)}"
    )

    # 侧二：schemas.py 的 inline_serializer(fields={...}) 字段键
    schema_key_names: set[str] = set()
    for keyword in _ast_dict_keys_of_call(_SCHEMAS_PY, "inline_serializer"):
        if keyword.arg != "fields":
            continue
        names = _keyword_value_names(keyword)
        if names is not None:
            schema_key_names |= names
    assert schema_key_names == {"UNREAD_COUNT_DATA_KEY", "MARK_ALL_READ_DATA_KEY"}, (
        f"schemas.py inline_serializer 字段键须恰为两常量引用，实为 {sorted(schema_key_names)}"
    )

    # 交叉：两常量值互异（正向用例另行锁定各常量值 == 对应组件 property 键名）
    assert UNREAD_COUNT_DATA_KEY != MARK_ALL_READ_DATA_KEY, "两常量值不得相同"
