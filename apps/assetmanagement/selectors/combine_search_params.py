"""[BF-239] combine_search 查询参数白名单与解析（View / schema 声明单源，DR-1）。

【背景】asset_view.combine_search 原内联白名单存在三处静默失效（审查报告 5-1/5-3）：
- asset_current_status__in（报废申请表单 fixedParams）被丢弃 → 返回全量未删除资产；
- asset_storage_name / asset_contract_code（ScrapableAssetsSearch 搜索框）被丢弃；
- asset_current_status 直传模型不存在的字段（模型仅 asset_storage_recordcode）→ FieldError 500。

【单源约束】FIELD_FILTER_KEYS / EXACT_FILTER_KEYS / STATUS_IN_KEY 同时供：
1. parse_combine_search_params（View 运行时消费）；
2. C 批 OpenAPI schema 参数声明（文档契约）。
增删参数只改本模块，防文档与运行时漂移（OS-5）。

【fail-closed 语义】asset_current_status__in 参数存在且非空但全部非法值 →
返回空列表（View 侧经 _apply_exact_filters 得空集），绝不退化为全量；
缺失或纯空白 → 不参与过滤（与缺失同语义）。
"""

from typing import Any

from apps.assetmanagement.models import Asset


#: 模糊匹配键（icontains，经 FIELD_NAME_MAPPING 别名解析）
FIELD_FILTER_KEYS: tuple[str, ...] = (
    "asset_name",
    "asset_specification",
    "asset_brand",
    "asset_code",
    "asset_contract",
    "asset_contract_name",
    "asset_storage_name",
)

#: 精确匹配键（asset_type/asset_storage/asset_contract_code 经 recordcode 转换分支；
#: asset_type_category 经 AssetType 分类展开；asset_current_status 为模型真实字段）
EXACT_FILTER_KEYS: tuple[str, ...] = (
    "asset_current_status",
    "asset_type",
    "asset_type_category",
    "asset_storage",
    "asset_contract_code",
)

#: 多状态过滤键（逗号分隔 string → list；合法值白名单 = Asset.AssetStatus）
STATUS_IN_KEY = "asset_current_status__in"

#: 合法状态值集合（权威源 = 模型 TextChoices，禁硬编码字面量）
VALID_ASSET_STATUSES: frozenset[str] = frozenset(Asset.AssetStatus.values)


def parse_status_in_param(raw: str) -> list[str]:
    """解析 asset_current_status__in：逗号切分 → strip → 忽略空白项 → 合法值过滤。

    返回合法状态列表；调用方负责区分「参数缺失/空白」（不参与过滤）与
    「非空但全非法」（fail-closed 空集）——本函数只看切分结果。
    """
    return [item.strip() for item in raw.split(",") if item.strip() and item.strip() in VALID_ASSET_STATUSES]


def parse_combine_search_params(query_params: Any) -> tuple[dict[str, str], dict[str, Any]]:
    """解析 combine_search 查询参数为 (field_filters, exact_filters)。

    返回形态与 AssetSelector.combine_search 入参一致；exact_filters 值域含
    list（asset_current_status__in），故签名放宽为 dict[str, Any]。
    空白值（strip 后为空）一律不参与过滤。
    """
    field_filters: dict[str, str] = {}
    exact_filters: dict[str, Any] = {}
    for param in FIELD_FILTER_KEYS:
        value = query_params.get(param, "").strip()
        if value:
            field_filters[param] = value
    for param in EXACT_FILTER_KEYS:
        value = query_params.get(param, "").strip()
        if value:
            exact_filters[param] = value
    raw_status_in = query_params.get(STATUS_IN_KEY)
    if raw_status_in is not None:
        statuses = parse_status_in_param(raw_status_in)
        # fail-closed：参数存在且含非空白项但全部非法 → 空列表（下游空集），
        # 纯空白/缺失 → 不参与过滤（与无该参数同语义）。
        has_non_blank = any(item.strip() for item in raw_status_in.split(","))
        if has_non_blank:
            exact_filters[STATUS_IN_KEY] = statuses
    return field_filters, exact_filters
