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
from core.excel_export.mixin import ExportExcelMixin


EXPORT_URL = "/api/v1/users/employees/export/"
STATS_URL = "/api/v1/users/employees/statistics/"
LIST_URL = "/api/v1/users/employees/"
SORT_URL = "/api/v1/users/employees/sort/"

# BF-049 收口（2026-12-25）：裸导出集合不再静态枚举——旧列表锁死 10 条且注释
# 「全基线共 12」自 BF-099（新增 harddisk-sn / unregistered-assets 两条裸导出）
# 起即陈旧。现从基线**动态枚举**全部 ``/export/`` 路径，扣除三类豁免后全量纳入，
# 未来新增导出端点自动落入护栏（fail-closed）。当前口径：全基线 15 条 export
# 路径 = 13 个 Mixin 挂载端点 + 2 个自实现 APIView；其中裸导出（只声明
# limit/offset 且运行时不跑 filter_queryset）12 条。
BARE_EXPORT_EXEMPT_URLS = frozenset(
    {
        # 员工导出：BF-049 已修，运行时消费筛选参数，由本文件正向护栏守护
        EXPORT_URL,
        # operation-logs / audit-logs：自实现 APIView（非 Mixin），已自带业务筛选参数
        "/api/v1/assets/operation-logs/export/",
        "/api/v1/audit-logs/export/",
    }
)

# 覆写 get_export_queryset 但**不消费筛选参数**的合法白名单（BF-047 扩展点契约，
# test_export_excel.py::test_export_uses_overridden_queryset_hook 锁死其合法性）：
# DamagedAssetViewSet 有意写死 approval_status='pending'（P2-04：页面恒 pending、
# 无审批状态筛选 UI，沿用默认会把 approved/rejected 泄进「待报废」导出）。
# 白名单成员必须同时满足下方 AST 断言「覆写体不调用 filter_queryset/filterset」。
NON_FILTER_OVERRIDING_EXPORT_VIEWS = frozenset({DamagedAssetViewSet})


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


def _overridden_get_export_queryset(view_cls) -> bool:
    """视图类是否覆写了 Mixin 默认 ``get_export_queryset``。"""
    return view_cls.get_export_queryset is not ExportExcelMixin.get_export_queryset


def _assert_no_filter_consuming_call(source: str) -> None:
    """AST 断言：源码中不存在 ``filter_queryset`` / ``*filterset*`` 调用。

    用 AST 而非文本匹配：``damaged_asset_view.py`` 的 docstring 原文含
    「ExportExcelMixin 默认不吃 filterset」，文本断言会把说明文案当命中而误红；
    docstring/注释天然不参与 ``ast.Call`` 遍历。间接封装的筛选调用虽逃过本检查，
    仍被文档侧「参数集恰为 {limit, offset}」与 ``force_filter_discovery_actions``
    断言截住——双向护栏闭环。
    """
    tree = ast.parse(textwrap.dedent(source))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = getattr(func, "attr", None) or getattr(func, "id", None)
        assert name is None or (name != "filter_queryset" and "filterset" not in name.lower()), (
            f"覆写体消费筛选参数: {name}（{inspect.getsourcefile(_assert_no_filter_consuming_call)}"
            " 所在护栏仅允许非筛选收窄）"
        )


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


def test_bare_asset_exports_not_overstated(employee_schema):
    """反向护栏（文档侧）：裸导出端点运行时**不**消费筛选参数，不得顺手工声明。

    BF-049 收口：集合改从基线动态枚举（扣三类豁免），不再静态锁死 10 条——
    误加会制造「文档有、运行时无」的反向失真，和 BF-049 同类、方向相反。
    非空断言防枚举失效静默空转；参数集恰等 {limit, offset} 锁死「如实声明」。
    """
    bare = _bare_export_urls(employee_schema)
    assert bare, "动态枚举失效：扣除豁免后裸导出集合为空（豁免名单或路径形态已变）"
    for url in bare:
        assert _param_names(employee_schema, url) == {"limit", "offset"}, url


def test_bare_export_views_do_not_consume_filters(employee_schema):
    """反向护栏（运行时侧，OS-7 双向对称）：裸导出 ViewSet 不得接入筛选。

    与上一条文档侧护栏对称——文档侧锁「只声明 limit/offset」，本条锁「运行时
    确实不消费筛选参数」。任一裸导出接入 filter_queryset（或手工声明筛选参数）
    而另一侧未同步，本条即红。三类豁免端点不在此列（员工/operation-logs/
    audit-logs 已各自支持筛选）。
    """
    for url in _bare_export_urls(employee_schema):
        view_cls = _resolve_view_class(url)
        if _overridden_get_export_queryset(view_cls):
            # 合法覆写（如 DamagedAsset 的 P2-04 写死 pending）必须在白名单内，
            # 且覆写体经 AST 确认不消费筛选参数。
            assert view_cls in NON_FILTER_OVERRIDING_EXPORT_VIEWS, (
                f"{url} 的 {view_cls.__name__} 覆写 get_export_queryset 但不在非筛选白名单"
            )
            _assert_no_filter_consuming_call(inspect.getsource(view_cls.get_export_queryset))
        else:
            # 默认实现：不得经 force_filter_discovery_actions 打开筛选参数发现。
            forced = getattr(view_cls, "force_filter_discovery_actions", frozenset())
            assert "export_excel" not in forced, f"{url} 的 {view_cls.__name__} 不应 opt-in export_excel"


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
