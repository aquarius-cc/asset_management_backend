"""员工域 OpenAPI 契约回归（BF-049 / BF-050 / BF-057）。

**为什么需要这个文件**：BF-049 / BF-050 都是「运行时正确、OpenAPI 失真」类缺陷，
不会让任何既有测试变红——既有测试断言的是 HTTP 行为，没人断言文档。已实测：
BF-050 的三处错误（错误响应结构 / 无处可填的 path 参数 / 虚假分页参数）在
1595 个用例全绿的情况下长期存在。故此处把「基线必须与运行时一致」变成断言。

**护栏原理**：drf-spectacular 的「手工声明覆盖自动注入」机制只做替换、不做校正，
写错不报错。因此护栏必须**逐项对照运行时事实**断言，而不是快照整个文件
（快照会把无关变更卷进来，也指不出错在哪）。

**分工（避免重复造测试，DR-1/DR-2）**：
- 本文件只守护「文档声明」这一侧：参数/响应结构与运行时消费的事实是否一致。
- 「参数真的生效」已由 DB 级运行时用例守护，无需在此重复：
  ``test_employee_export.py:196`` keyword、``:226`` employee_status、
  ``:231`` department_code、``:258`` limit/offset。
"""

import ast
import inspect
import textwrap

import pytest
from django.urls import resolve

from apps.assetmanagement.views.damaged_asset_view import DamagedAssetViewSet
from apps.usermanagement.models import EmployeeStatus
from core.excel_export import FilteredExportMixin


EXPORT_URL = "/api/v1/users/employees/export/"
STATS_URL = "/api/v1/users/employees/statistics/"
LIST_URL = "/api/v1/users/employees/"
SORT_URL = "/api/v1/users/employees/sort/"

# BF-049 收口（2026-12-25）：导出集合从基线**动态枚举**全部 ``/export/`` 路径，
# 扣除三类豁免后全量纳入，未来新增导出端点自动落入护栏（fail-closed）。
# 当前口径：全基线 15 条 export 路径 = 13 个 Mixin 挂载端点 + 2 个自实现 APIView。
#
# 【BF-262 方案 B 翻转（2026-12-26）】12 个原「裸导出」端点已全部接入筛选
# （FilteredExportMixin：get_export_queryset = filter_queryset(_export_base_queryset())），
# 故「裸导出」不再是合法状态——本文件的豁免集语义由「不消费筛选的端点」改为
# 「**不走共享 Mixin 筛选链**的端点」：员工导出（BF-049 自有覆写 + 正向护栏守护）、
# operation-logs / audit-logs（自实现 APIView 非 Mixin）。12 端点全部移出豁免、
# 纳入下方双向断言。BF-049「重开条件」（活账本 :2947）在此正式触发。
BARE_EXPORT_EXEMPT_URLS = frozenset(
    {
        # 员工导出：BF-049 已修，运行时消费筛选参数，由本文件正向护栏守护
        EXPORT_URL,
        # operation-logs / audit-logs：自实现 APIView（非 Mixin），已自带业务筛选参数
        "/api/v1/assets/operation-logs/export/",
        "/api/v1/audit-logs/export/",
    }
)


def _bare_export_urls(schema) -> set[str]:
    """从基线动态枚举裸导出路径（扣除豁免），供双向护栏共用（DR-1）。"""
    return {url for url in schema["paths"] if url.endswith("/export/")} - BARE_EXPORT_EXEMPT_URLS


def _resolve_view_class(url: str):
    """路径 → ViewSet 类。DRF 3.18 router 视图只暴露 ``.cls``，APIView 暴露
    ``.view_class``，双取兜底（实测 hasattr(view_class)=False / hasattr(cls)=True）。
    """
    func = resolve(url).func
    view_cls = getattr(func, "cls", None) or getattr(func, "view_class", None)
    assert view_cls is not None, f"{url} 未解析出视图类"
    return view_cls


def _uses_filtered_export_chain(view_cls) -> bool:
    """视图类是否经 BF-262 共享链 ``FilteredExportMixin.get_export_queryset`` 取行。"""
    return view_cls.get_export_queryset is FilteredExportMixin.get_export_queryset


def _assert_calls_filter_queryset_on_base_hook(source: str) -> None:
    """AST 断言：源码含 ``filter_queryset(_export_base_queryset(...))`` 调用形态。

    共享 Mixin 单源（12 端点恒等，故本断言对全体执行一次即可）与**覆写体**
    （如 Asset 的 ``_export_base_queryset`` 内 ``build_filtered_queryset`` 链）
    共用本判定——判的是「筛选只叠加在基集之上」这一不变量本身（B12），
    不判方法归属。

    用 AST 而非文本匹配：docstring 含「filter_queryset」字样会被文本断言误命中；
    docstring/注释天然不参与 ``ast.Call`` 遍历。
    """
    tree = ast.parse(textwrap.dedent(source))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    filter_calls = [n for n in calls if getattr(n.func, "attr", None) == "filter_queryset"]
    assert len(filter_calls) == 1, f"应恰有一处 filter_queryset 调用，实为 {len(filter_calls)}"
    arg = filter_calls[0].args[0] if filter_calls[0].args else None
    assert isinstance(arg, ast.Call) and getattr(arg.func, "attr", None) == "_export_base_queryset", (
        "filter_queryset 的实参必须是 _export_base_queryset()（行级隔离只施加一次，B12）"
    )


def _assert_pending_innermost(source: str) -> None:
    """AST 断言（Damaged 专用）：``_export_base_queryset`` 覆写体调用
    ``apply_pending_approval_filter`` 且**不**含 ``filter_queryset``（pending 最内层）。

    BF-262 白名单语义升级：Damaged 不再「覆写 get_export_queryset 但不消费筛选」
    （旧白名单成员资格），改为「覆写 _export_base_queryset 做 pending 收窄、
    筛选由共享 Mixin 统一叠加」——结构不变量从「禁筛选」翻转为「pending 在最内层」。
    """
    tree = ast.parse(textwrap.dedent(source))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    names = {getattr(n.func, "attr", None) or getattr(n.func, "id", None) for n in calls}
    assert "apply_pending_approval_filter" in names, "Damaged 覆写体必须调用 apply_pending_approval_filter"
    assert "filter_queryset" not in names, (
        "Damaged 覆写体不得调用 filter_queryset（筛选由共享 Mixin 叠加，pending 须最内层）"
    )


def _backend_produces_search(view_cls) -> bool:
    """filter_backends 含 SearchFilter ⇒ 文档侧必有 ``search`` 参数（实测口径）。

    判据是 **backend 成员资格**而非 ``search_fields`` 声明：drf-spectacular 对
    SearchFilter backend 无条件产出 ``search`` 参数（不读 search_fields），
    而 SearchFilter 运行时对空 search_fields 不消费（rest_framework/filters.py:142-144）。
    二者错位即「文档有、运行时无」——由下方失真登记表显式承接，不在本函数掩盖。
    """
    backends = getattr(view_cls, "filter_backends", None) or []
    return any(getattr(b, "__name__", "") == "SearchFilter" for b in backends)


def _declared_param_names(view_cls) -> set[str]:
    """从 ViewSet **自身声明**派生文档侧期望参数集（DR-1，防硬编码漂移）。

    = ``filterset_fields`` ∪ （filter_backends 含 SearchFilter ⇒ ``search``）
    ∪ ``ordering_fields``（有则 +ordering）∪ ``limit`` ∪ ``offset``。
    生命周期基类的 ``search_fields``/``ordering_fields`` 为 property（:100-105），
    类属性取值即 property 对象（truthy），不影响本派生（search 判据走 backend）。

    【已知边界（BF-262 残余观察项）】Asset 的 ``no_contract`` / ``contract_code``
    经 Selector 10 键路径（``_export_base_queryset`` → ``parse_grouped_filters``）
    运行时真实消费，但**不经** filter_backends 自动发现——文档侧不声明二者。
    此为案 (b) 拍板的有意口径（资产侧 10 键超集，登记于 BF-262 §四-2），
    不属「文档有、运行时无」失真方向；运行时消费由
    ``test_export_filter_scope.py`` 的 DB 级断言守护。
    """
    names = set(getattr(view_cls, "filterset_fields", []) or [])
    if _backend_produces_search(view_cls):
        names |= {"search"}
    if getattr(view_cls, "ordering_fields", None):
        names |= {"ordering"}
    names |= {"limit", "offset"}
    return names


@pytest.fixture(scope="module")
def employee_schema(api_schema):
    """委托给 session 级共享 fixture（BF-051 起上提至 conftest，全 session 只生成一次）。

    保留本别名是为让既有 6 处 ``employee_schema`` 参数零改动——本文件是 C 批已提交的
    护栏，不因本次重构而改动其断言正文。
    """
    return api_schema


def _param_names(schema, url, method="get"):
    return {p["name"] for p in schema["paths"][url][method].get("parameters", [])}


def _param(schema, url, name, method="get"):
    return next(p for p in schema["paths"][url][method]["parameters"] if p["name"] == name)


# ------------------------------------------------------------------ BF-050


def test_statistics_response_is_aggregate_dict_not_paginated_list(employee_schema):
    """statistics 返回聚合字典，不得再声明为分页员工数组。

    OP-09 批次 8 提交 2：响应经 envelope_postprocessor 信封化，聚合体移入 ``data``
    （顶层新增 code/message），``$ref`` 断言随之下钻（T2.7 断言改写）。
    """
    response = employee_schema["paths"][STATS_URL]["get"]["responses"]["200"]
    schema = response["content"]["application/json"]["schema"]
    assert schema["x-envelope"] is True
    ref = schema["properties"]["data"]
    assert ref["$ref"] == "#/components/schemas/EmployeeStatistics"

    props = employee_schema["components"]["schemas"]["EmployeeStatistics"]["properties"]
    assert set(props) == {
        "total_employees",
        "active_employees",
        "by_status",
        "by_department",
    }


def test_statistics_drops_phantom_path_and_pagination_params(employee_schema):
    """``name``(path) 无处可填、page/page_size 端点不分页，三者必须消失。"""
    names = _param_names(employee_schema, STATS_URL)
    assert not names & {"name", "page", "page_size"}


def test_statistics_keeps_runtime_effective_filters(employee_schema):
    """修对响应会让自动筛选参数消失（``_is_list_view`` 启发式），必须显式找回。

    运行时 ``statistics`` 走 ``filter_queryset(get_queryset())``，确实接受这四个
    参数；一旦丢声明就退回「文档缺参」——即 BF-049/BF-050 的原症状。
    """
    names = _param_names(employee_schema, STATS_URL)
    assert {"employee_status", "department_code", "ordering", "search"} <= names


# ------------------------------------------------------------------ BF-049


def test_employee_export_declares_runtime_effective_filters(employee_schema):
    """员工导出走 ``_filtered_employee_queryset``，实际消费这些筛选参数，必须声明。"""
    names = _param_names(employee_schema, EXPORT_URL)
    assert {"keyword", "employee_status", "department_code", "ordering", "search"} <= names


def test_filter_params_keep_enum_and_pagination_declared(employee_schema):
    """两处回归防线：

    1. 手工追加 ``keyword`` 若覆盖而非合并自动注入，会削平 employee_status 的 enum
       （BF-047 回归）——手工声明是替换语义，必须锁死 enum。
    2. ``limit``/``offset`` 来自 Mixin 的共享 schema，追随其导入不能丢分页声明。

    enum 期望值直接取自 ``EmployeeStatus``（§3 跨端契约的权威源），不在测试里
    硬编码字面量：枚举演进时本用例应自动跟随，而不是靠人工同步。
    """
    expected = [code for code, _label in EmployeeStatus.choices]
    for url in (EXPORT_URL, STATS_URL):
        assert _param(employee_schema, url, "employee_status")["schema"]["enum"] == expected

    assert {"limit", "offset"} <= _param_names(employee_schema, EXPORT_URL)


def test_filtered_exports_declare_exactly_their_own_filters(employee_schema):
    """正向护栏（文档侧，BF-262 方案 B）：12 端点参数集 == 各自声明派生集 ∪ {limit, offset}。

    BF-049 旧口径「恰等 {limit, offset}」随方案 B 翻转失效——12 端点已全部接入
    筛选（FilteredExportMixin），文档侧必须如实声明各自 filter_backends 可产出
    的参数。期望集从各 ViewSet **自身声明**派生（``_declared_param_names``，
    DR-1 防硬编码漂移）：新增端点/改声明自动落入，漏声明或多声明即红。

    【边界（BF-274 泛化）】Asset 的 10 键分组筛选（no_contract / contract_code 等）
    与平铺 delta 6 键不经 filter_backends 自动发现，改经 ViewSet 显式
    ``@extend_schema`` 声明（案 (b) + BF-274 批次 B）。期望集从**两处自身声明**
    派生：``_declared_param_names``（filter_backends 产物）∪
    ``flat_export_delta_keys``（显式 schema 属性，无该属性的 ViewSet 落空集）。
    「运行时超集于文档」的剩余部分（分组 10 键中未显式声明者）仍属案 (b) 有意
    方向，由 test_export_filter_scope.py / test_export_flat_filters.py 守护。
    """
    urls = _bare_export_urls(employee_schema)
    assert urls, "动态枚举失效：扣除豁免后导出集合为空（豁免名单或路径形态已变）"
    for url in sorted(urls):
        view_cls = _resolve_view_class(url)
        # 显式 schema 声明面（BF-274）：无该属性的 ViewSet 落空集，不改旧口径
        explicit_delta = set(getattr(view_cls, "flat_export_delta_keys", ()) or ())
        expected = _declared_param_names(view_cls) | {"limit", "offset"} | explicit_delta
        assert _param_names(employee_schema, url) == expected, (
            f"{url} 参数集失真：文档 {sorted(_param_names(employee_schema, url))} "
            f"!= 声明派生 {sorted(expected)}（{view_cls.__name__}）"
        )


def test_filtered_exports_consume_filters_via_shared_chain(employee_schema):
    """正向护栏（运行时侧，OS-7 双向对称）：12 端点确实经共享链消费筛选。

    与上一条文档侧护栏对称——文档侧锁「声明集 == 自身 filter_backends 派生集」，
    本条锁「运行时确实跑 filter_queryset(_export_base_queryset())」。任一端点
    脱离共享链（覆写 get_export_queryset 绕开 Mixin）而文档侧未同步，本条即红。

    【Damaged 特殊】其 ``get_export_queryset`` 仍为共享链恒等（未覆写），
    pending 收窄在 ``_export_base_queryset`` 覆写体内——结构断言改为
    「apply_pending_approval_filter 被调用且不含 filter_queryset」（pending 最内层，
    P2-04 回归防线）。旧 NON_FILTER_OVERRIDING_EXPORT_VIEWS 白名单随本批清空退役。
    """
    for url in sorted(_bare_export_urls(employee_schema)):
        view_cls = _resolve_view_class(url)
        # 恒等断言：get_export_queryset 必须是共享 Mixin 单源实现（防绕开）
        assert _uses_filtered_export_chain(view_cls), (
            f"{url} 的 {view_cls.__name__} 未走 FilteredExportMixin 共享链（get_export_queryset 被覆写绕开）"
        )
        _assert_calls_filter_queryset_on_base_hook(inspect.getsource(FilteredExportMixin.get_export_queryset))
        # opt-in 名单齐备（OS-2：方法名 export_excel 非 url_path export）
        assert view_cls.force_filter_discovery_actions == frozenset({"export_excel"}), (
            f"{url} 的 {view_cls.__name__} opt-in 名单缺失或含多余项"
        )
        # Damaged：pending 最内层结构断言（白名单语义升级承接者）。
        # 【身份判定必须按类直取】Asset **也**覆写了 _export_base_queryset（10 键
        # Selector 路径），经 ``view_cls._export_base_queryset`` 取值会因 MRO 命中
        # Asset 自身覆写体、误入本 Damaged 专属断言（实测红）。故：覆写探测按
        # ``view_cls.__dict__``，断言源码按 ``DamagedAssetViewSet.__dict__`` 直取。
        if view_cls is DamagedAssetViewSet and "_export_base_queryset" in view_cls.__dict__:
            _assert_pending_innermost(inspect.getsource(DamagedAssetViewSet.__dict__["_export_base_queryset"]))


# ------------------------------------------------------------------ BF-057


def test_sort_response_is_bare_array(employee_schema):
    """``sort`` 运行时返回裸数组（不经过 paginate_queryset），不得声明成分页对象。

    修法是给 ``responses`` 传 raw dict（见 employee_view.py 的 BF-057 注释）——
    传 ``EmployeeSerializer(many=True)`` 会被 :1500 的分页包装分支覆盖成
    PaginatedEmployeeList，且连带打开 get_filter_backends() 泄漏筛选参数。

    OP-09 批次 8 提交 2：响应经 envelope_postprocessor 信封化，裸数组下钻至
    ``data`` 内层（顶层新增 code/message），T2.7 断言同步改写。

    ref 用**完整路径**断言而非 ``in`` 子串匹配：raw dict 是字面量，拼错组件名时
    drf-spectacular **不报错**（实测写 ``EmployeeTYPO`` 照常生成、退出码 0），
    子串匹配会漏过 ``EmployeeExtended`` 之类的前缀撞名。第二条断言直接确认
    目标组件确实存在，把悬空 ref 这个静默失败面一并堵住。
    """
    schema = employee_schema["paths"][SORT_URL]["put"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["x-envelope"] is True
    data = schema["properties"]["data"]
    assert data["type"] == "array"
    assert data["items"]["$ref"] == "#/components/schemas/Employee"
    assert "Employee" in employee_schema["components"]["schemas"]


def test_sort_declares_no_runtime_unused_params(employee_schema):
    """反向护栏（OS-5）：``sort`` 端点不得声明任何查询参数。

    ``batch_sort`` 是 ``methods=["put"]``，直接调 ``EmployeeService.batch_update_sort``（M-35 后写
    在 Service、读在 Selector），**全程不跑 ``filter_queryset``**。一旦 ``_is_list_view()`` 被翻 True，
    ``get_filter_backends()`` 会给它加上 department_code /
    employee_department__department_code / employee_status / ordering / search
    共 5 条运行时从不消费的参数——「文档有、运行时无」的反向失真。
    """
    assert _param_names(employee_schema, SORT_URL, method="put") == set()


def test_sort_change_does_not_affect_list(employee_schema):
    """sort 端点走 raw dict 旁路，不得波及 ``list``（员工域分页入口）。

    旁路只作用于声明了 raw dict 的 operation；``list`` 仍须是分页对象并保留
    page / page_size。缺这条护栏时，未来有人把 raw dict 误提到类级或改走
    AutoSchema 全局豁免，本用例即为唯一拦截点。
    """
    list_response = employee_schema["paths"][LIST_URL]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert list_response["$ref"] == "#/components/schemas/PaginatedEmployeeList"
    assert {"page", "page_size"} <= _param_names(employee_schema, LIST_URL)
