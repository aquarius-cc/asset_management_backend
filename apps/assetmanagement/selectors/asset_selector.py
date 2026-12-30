"""
资产查询选择器

提供资产数据的查询方法。
"""

from collections.abc import Callable, Iterable
from typing import Any, TypeVar, cast

from django.db.models import Count, Q, QuerySet, Sum

from apps.assetmanagement.models import Asset, AssetOperationLog, AssetType, Contract, Storage
from apps.assetmanagement.selectors.contract_selector import ContractSelector
from apps.assetmanagement.selectors.storage_selector import StorageSelector
from core.department_scope import build_asset_owned_department_q, get_department_codes_for_user


# [B-28/M-06] 关键词过滤透传 QuerySet 子类（AssetQuerySet 等），保 select_related 链类型
AssetQS = TypeVar("AssetQS", bound=QuerySet[Asset])


def _build_fuzzy_q(field_filters: dict[str, str]) -> Q | None:
    """构造字段映射后的 AND 组合模糊 Q(空值跳过; 无有效条件返回 None)"""
    FIELD_NAME_MAPPING = {
        "asset_contract": "asset_contract_recordcode__contract_code",
        "asset_contract_name": "asset_contract_recordcode__contract_name",
        "asset_type": "asset_type_recordcode__type_code",
        "asset_storage": "asset_storage_recordcode__storage_code",
        # [BF-239] ScrapableAssetsSearch 的「仓库」搜索框发的是仓库名称（自由文本，
        # ScrapableAssetsSearch.vue:52-58），走模糊侧按名 icontains；与 asset_storage
        # （精确编码，exact 侧转换分支）语义不同。asset_storage 虽在 combine_search
        # 中成为死映射（View 只放行到 exact 侧），保留作防御回退——未来误加键时
        # 防再次触发 FieldError。
        "asset_storage_name": "asset_storage_recordcode__storage_name",
    }

    q_objects = [
        Q(**{f"{FIELD_NAME_MAPPING.get(field, field)}__icontains": value})
        for field, value in field_filters.items()
        if value
    ]
    if not q_objects:
        return None
    combined_q = q_objects[0]
    for q in q_objects[1:]:
        combined_q &= q
    return combined_q


def _resolve_fk_recordcode(
    exact_filters: dict[str, Any], src_key: str, dst_key: str, resolver: Callable[[str], Any]
) -> Any:
    """[BF-244/BF-239] 业务码 → FK recordcode 转换唯一实现（DR-1，四个同构分支消重）。

    从 exact_filters 弹出 src_key，经 resolver（StorageSelector.get_storage_by_code /
    ContractSelector.get_contract_by_code / AssetTypeSelector 双尝试）解析为实体：
    - 命中 → 写 dst_key = 实体 recordcode；
    - 未命中 → 返回 None（调用方据此 queryset.none()，fail-closed，与 asset_type
      未命中口径一致，防全表误匹配）。
    圈复杂度收敛点：原 _apply_exact_filters 内联四个同构 if/else 分支被 C90 判 11>10
    （BF-239 批加 storage/contract_code 两分支推过线），抽此 helper 后主体仅余分支调用。
    """
    code = exact_filters.pop(src_key)
    entity = resolver(code)
    if not entity:
        return None
    exact_filters[dst_key] = entity.recordcode
    return entity


def _resolve_asset_type(code: str) -> Any:
    """asset_type 双尝试解析器：先 recordcode 后 type_code（模型字段已重命名 asset_type_recordcode）。"""
    asset_type = AssetTypeSelector.get_asset_type_by_recordcode(code)
    if not asset_type:
        asset_type = AssetTypeSelector.get_asset_type_by_code(code)
    return asset_type


def _apply_exact_filters(queryset: QuerySet[Asset], exact_filters: dict[str, Any]) -> QuerySet[Asset]:
    """叠加精确过滤条件(AND)并处理业务码→recordcode 转换与 category 分类展开。

    四个业务码转换分支（asset_type 双尝试 / asset_storage / asset_contract_code /
    asset_type_category）经 _resolve_fk_recordcode 单源收敛（BF-239/BF-244，C90 消重）；
    找不到对应实体时返回空集（fail-closed，避免全表返回误匹配）。
    """
    if not exact_filters:
        return queryset

    # 业务码 → FK recordcode 转换（_resolve_fk_recordcode 单源；未命中返 None → 空集）
    if (
        exact_filters.get("asset_type")
        and _resolve_fk_recordcode(exact_filters, "asset_type", "asset_type_recordcode", _resolve_asset_type) is None
    ):
        return queryset.none()
    if (
        exact_filters.get("asset_storage")
        and _resolve_fk_recordcode(
            exact_filters, "asset_storage", "asset_storage_recordcode", StorageSelector.get_storage_by_code
        )
        is None
    ):
        return queryset.none()
    if (
        exact_filters.get("asset_contract_code")
        and _resolve_fk_recordcode(
            exact_filters, "asset_contract_code", "asset_contract_recordcode", ContractSelector.get_contract_by_code
        )
        is None
    ):
        return queryset.none()

    # asset_type_category 字段:通过 AssetType 关联查询
    if exact_filters.get("asset_type_category"):
        category = exact_filters.pop("asset_type_category")
        # 查找该分类下所有 AssetType 的 recordcode
        type_recordcodes = AssetType.objects.filter(type_code=category, is_deleted=False).values_list(
            "recordcode", flat=True
        )
        if type_recordcodes:
            exact_filters["asset_type_recordcode__in"] = list(type_recordcodes)
        else:
            return queryset.none()

    # 叠加精确过滤条件(AND 关系)
    return queryset.filter(**{k: v for k, v in exact_filters.items() if v is not None})


class AssetSelector:
    """资产管理查询选择器

    行级隔离约定(B12 加固):
    - 所有对外资产查询方法**必须**接收 `user` 参数并在返回前施 `apply_user_scope`
      (不可见与不存在同义,单条方法返回 None,列表方法为空集)。
    - 显式豁免(调用方不得自行移除标注,改动需评审):
      1. exists_by_code — 资产编码全局唯一性校验(录入防重除外),故意不做行级过滤;
      2. get_asset_for_public_scan — 匿名公开扫码(R4-04),无用户上下文;
      3. get_all_assets / get_assets_for_list / get_assets_with_all_relations —
         基础查询体,调用方**必须**经 get_queryset_for_user/apply_user_scope 包裹;
      4. combine_search — 存量调用方已 _scoped(asset_view.combine_search),二期收敛;
      5. get_operation_logs_for_asset — 入参 asset 已由调用方 scoped 可见性保证;
      6. get_queryset_for_user / apply_user_scope / ensure_asset_visible — 机制本身;
      7. exists_by_storage — 主数据删除守卫(仓库引用存在性, 全局资源, 无部门语义);
      8. exists_by_contract — 主数据删除守卫(合同引用存在性, 全局资源, 无部门语义);
      9. exists_by_asset_type — 主数据删除守卫(类型引用存在性, 全局资源, 无部门语义);
      10. referenced_employee_recordcodes — 员工删除守卫(资产引用存在性检查, 全局资源, 无部门语义);
    """

    @staticmethod
    def apply_user_scope(queryset: QuerySet[Asset], user: Any) -> QuerySet[Asset]:
        """
        RBAC 行级部门范围过滤(全项目唯一实现入口)。

        - dept_codes is None(无限制) → 原样返回
        - dept_codes 为空(无 Employee 或部门级角色无部门,最严兜底) → 空集
        - 非空 → 按资产三路径部门归属过滤
        """
        dept_codes = get_department_codes_for_user(user)
        if dept_codes is None:
            return queryset
        if not dept_codes:
            return queryset.none()
        return queryset.filter(build_asset_owned_department_q(dept_codes))

    @staticmethod
    def get_queryset_for_user(user: Any) -> QuerySet[Asset]:
        """
        根据用户角色返回行级过滤后的 QuerySet(RBAC 行级数据隔离)。

        - system_admin / auditor / is_superuser: 无限制
        - dept_manager: 本部门 + 下级部门的资产
        - asset_admin / regular_user: 本部门资产
        """
        return AssetSelector.apply_user_scope(Asset.objects.for_list(), user)

    @staticmethod
    def ensure_asset_visible(asset: Asset, user: Any) -> None:
        """
        行级隔离校验(SC-4/BEQ-02): 校验资产在用户的可见范围内, 越权抛 404 语义异常。

        创建入口(报废/损坏/遗失/送修申请)统一前置调用, 与 by_asset 查询侧口径一致。
        """
        from core.exceptions import AppValidationError

        if not AssetSelector.get_queryset_for_user(user).filter(pk=asset.pk).exists():
            raise AppValidationError(detail=f"资产 {asset.asset_code} 不存在或无权操作", error_code="ASSET_NOT_VISIBLE")

    @staticmethod
    def get_all_assets() -> QuerySet[Asset]:
        return Asset.objects.filter(is_deleted=False)

    @staticmethod
    def get_assets_for_list() -> QuerySet[Asset]:
        return Asset.objects.for_list().all()

    @staticmethod
    def get_assets_with_all_relations() -> QuerySet[Asset]:
        return Asset.objects.with_all_relations().with_harddisk_sns().all()

    @staticmethod
    def get_available_assets(
        asset_code: str | None = None,
        asset_name: str | None = None,
        asset_specification: str | None = None,
        asset_brand: str | None = None,
        asset_contract_code: str | None = None,
        asset_contract_name: str | None = None,
        *,
        user: Any,
    ) -> QuerySet[Asset]:
        """
        获取可用资产列表(支持多条件搜索)

        Args:
            asset_code: 资产编码(模糊匹配)
            asset_name: 资产名称(模糊匹配)
            asset_specification: 资产规格(模糊匹配)
            asset_brand: 资产品牌(模糊匹配)
            asset_contract_code: 合同编码(模糊匹配)
            asset_contract_name: 合同名称(模糊匹配)
            user: 操作人,用于行级部门范围隔离(B12 必填)

        Returns:
            QuerySet[Asset]: 可用资产列表
        """
        queryset = Asset.objects.filter(
            Q(asset_current_status=Asset.AssetStatus.IN_STORE)
            | Q(asset_current_status=Asset.AssetStatus.RECYCLED_PENDING),
            is_deleted=False,
            is_active=True,
        ).select_related("asset_type_recordcode", "asset_storage_recordcode", "asset_contract_recordcode")

        if asset_code:
            queryset = queryset.filter(asset_code__icontains=asset_code)
        if asset_name:
            queryset = queryset.filter(asset_name__icontains=asset_name)
        if asset_specification:
            queryset = queryset.filter(asset_specification__icontains=asset_specification)
        if asset_brand:
            queryset = queryset.filter(asset_brand__icontains=asset_brand)
        if asset_contract_code:
            # 【修复】改为模糊匹配,支持部分合同编码模糊搜索则添加'__icontains',删掉就是精确匹配
            queryset = queryset.filter(asset_contract_recordcode__contract_code__icontains=asset_contract_code)
        if asset_contract_name:
            queryset = queryset.filter(asset_contract_recordcode__contract_name__icontains=asset_contract_name)

        return AssetSelector.apply_user_scope(queryset, user)

    @staticmethod
    def get_assets_by_status(status: str, *, user: Any) -> QuerySet[Asset]:
        return AssetSelector.apply_user_scope(Asset.objects.filter(asset_current_status=status, is_deleted=False), user)

    @staticmethod
    def get_asset_by_code(asset_code: str, *, user: Any) -> Asset | None:
        try:
            queryset = Asset.objects.select_related(
                "asset_type_recordcode", "asset_storage_recordcode", "asset_contract_recordcode"
            ).filter(asset_code=asset_code, is_deleted=False)
            return AssetSelector.apply_user_scope(queryset, user).get()
        except Asset.DoesNotExist:
            return None

    @staticmethod
    def get_asset_by_recordcode(recordcode: str, *, user: Any) -> Asset | None:
        """按 recordcode 查询单条资产(未软删除,施行级隔离)"""
        try:
            queryset = Asset.objects.filter(recordcode=recordcode, is_deleted=False)
            return AssetSelector.apply_user_scope(queryset, user).get()
        except Asset.DoesNotExist:
            return None

    @staticmethod
    def get_asset_for_public_scan(recordcode: str) -> Asset | None:
        """公开扫码查询:按 recordcode 获取资产(仅基本字段,不做关联预加载)。

        与 get_asset_by_recordcode 的区别:本方法面向 public_scan_view 的
        6 字段白名单返回,无 select_related JOIN(R4-04 最小暴露收敛)。
        行级隔离豁免:匿名公开扫码,无用户上下文(AssetSelector 行级约定豁免 #2)。
        """
        try:
            return cast(Asset, Asset.objects.get(recordcode=recordcode, is_deleted=False))
        except Asset.DoesNotExist:
            return None

    @staticmethod
    def get_asset_detail_by_code(asset_code: str, *, user: Any) -> Asset | None:
        """[M-14] 显式软删除契约：filter 自带 is_deleted=False，不依赖
        SoftDeleteManager 的隐式行为（防 manager 行为回退时软删资产泄漏）。"""
        try:
            queryset = Asset.objects.select_related(
                "asset_type_recordcode",
                "asset_storage_recordcode",
                "asset_contract_recordcode",
                "asset_entry_person_recordcode",
                "asset_manager_recordcode",
            ).filter(asset_code=asset_code, is_deleted=False)
            return AssetSelector.apply_user_scope(queryset, user).get()
        except Asset.DoesNotExist:
            return None

    @staticmethod
    def apply_keyword_filter(queryset: AssetQS, keyword: str) -> AssetQS:
        """[B-28/M-06] 资产 4 字段关键词过滤唯一实现（空串短路，无谓词改写）。

        字段集为列表/搜索契约的一部分：asset_code / asset_name / asset_brand /
        asset_specification。View 层禁止再手写该 Q 链（DR-1）。
        """
        kw = keyword.strip()
        if not kw:
            return queryset
        return queryset.filter(
            Q(asset_code__icontains=kw)
            | Q(asset_name__icontains=kw)
            | Q(asset_brand__icontains=kw)
            | Q(asset_specification__icontains=kw)
        )

    @staticmethod
    def exists_by_code_for_user(asset_code: str, *, user: Any) -> bool:
        """资产可见性校验唯一实现（沿用 get_queryset_for_user 行级隔离，DR-3）。"""
        return AssetSelector.get_queryset_for_user(user).filter(asset_code=asset_code).exists()

    @staticmethod
    def get_visible_asset_by_code(asset_code: str, *, user: Any) -> Asset | None:
        """按资产编码取可见资产（越权/不存在均为 None）。

        contract_by_asset 需对象；与 exists_by_code_for_user 语义不同，不合并。
        """
        return AssetSelector.get_queryset_for_user(user).filter(asset_code=asset_code).first()

    @staticmethod
    def apply_recordcode_filter(queryset: QuerySet[Asset], recordcode: str) -> QuerySet[Asset]:
        """按 recordcode 过滤唯一实现（保留调用方作用域与预加载链）。"""
        if not recordcode:
            return queryset
        return queryset.filter(recordcode=recordcode)

    @staticmethod
    def get_visible_asset_codes(queryset: QuerySet[Asset], codes: list[str]) -> set[str]:
        """批量删除前置过滤唯一实现（越权资产视同不存在，set 天然去重）。"""
        return set(queryset.filter(asset_code__in=codes).values_list("asset_code", flat=True))

    @staticmethod
    def search_assets(
        keyword: str | None = None,
        status: str | None = None,
        asset_type: str | None = None,
        storage_code: str | None = None,
        contract_code: str | None = None,
        *,
        user: Any,
    ) -> QuerySet[Asset]:
        queryset = Asset.objects.filter(is_deleted=False).select_related(
            "asset_type_recordcode", "asset_storage_recordcode", "asset_contract_recordcode"
        )
        if keyword:
            queryset = AssetSelector.apply_keyword_filter(queryset, keyword)
        if status:
            queryset = queryset.filter(asset_current_status=status)
        if asset_type:
            queryset = queryset.filter(asset_type_recordcode__type_code=asset_type)
        if storage_code:
            queryset = queryset.filter(asset_storage_recordcode__storage_code=storage_code)
        if contract_code:
            queryset = queryset.filter(asset_contract_recordcode__contract_code=contract_code)
        return AssetSelector.apply_user_scope(queryset, user).order_by("-asset_entry_date")

    @staticmethod
    def get_asset_statistics(*, user: Any, can_view_purchase_price: bool) -> dict[str, Any]:
        """资产统计。[BF-237 口径①] can_view_purchase_price 必填仅关键字无默认
        (与 dashboard_selector.py:59 can_view_contracts 的 D3 先例同构):忘注入即
        TypeError 当场暴露,杜绝 fail-open 静默泄漏。Selector 不 import permissions,
        由 View 注入 can_view_asset_purchase_price(request.user)(D3 拍板)。
        【B-47 后续·提交 3】user 亦改必填仅关键字,原 `if user is not None` 守卫删除,
        无条件 apply_user_scope——user=None 经提交 1 机制层 → 空集(失败关闭非放行)。
        非授权 total_value 恒 0 **不删键**——响应结构保持完整(common_serializers
        的 total_value 为必填 DecimalField,删键破坏契约;且与 total_contracts 恒 0 同构)。
        """
        queryset: QuerySet[Asset] = Asset.objects.filter(is_deleted=False)
        queryset = AssetSelector.apply_user_scope(queryset, user)
        status_values = queryset.values("asset_current_status")
        status_counts: Iterable[dict[str, Any]] = cast(
            "Iterable[dict[str, Any]]", status_values.annotate(count=Count("id")).order_by("asset_current_status")
        )
        status_choices = dict(Asset.ASSET_STATUS_CHOICES)
        status_distribution = {}
        for item in status_counts:
            status_code = item["asset_current_status"]
            status_distribution[status_code] = {
                "name": status_choices.get(status_code, status_code),
                "count": item["count"],
            }
        for status_code, status_name in status_choices.items():
            if status_code not in status_distribution:
                status_distribution[status_code] = {"name": status_name, "count": 0}
        total_value = (
            queryset.aggregate(Sum("asset_purchase_price"))["asset_purchase_price__sum"] or 0
            if can_view_purchase_price
            else 0
        )
        return {
            "total_count": queryset.count(),
            "total_value": total_value,
            "status_distribution": status_distribution,
        }

    @staticmethod
    def get_assets_by_type(asset_type: str, *, user: Any) -> QuerySet[Asset]:
        return AssetSelector.apply_user_scope(
            Asset.objects.filter(asset_type_recordcode__type_code=asset_type, is_deleted=False), user
        )

    @staticmethod
    def exists_by_code(asset_code: str) -> bool:
        # 【P0-19 修复】显式过滤 is_deleted=False,防御性编码
        # 行级隔离豁免:资产编码全局唯一性校验(录入防重),故意不做行级过滤
        # (AssetSelector 行级约定豁免 #1),禁止为配合行级隔离而擅自改此方法。
        return Asset.objects.filter(asset_code=asset_code, is_deleted=False).exists()

    @staticmethod
    def exists_by_storage(storage: Storage) -> bool:
        # 行级隔离豁免:主数据删除守卫(仓库引用存在性, 全局资源, 无部门语义)
        # (AssetSelector 行级约定豁免 #7)
        return Asset.objects.filter(asset_storage_recordcode=storage, is_deleted=False).exists()

    @staticmethod
    def exists_by_contract(contract: Contract) -> bool:
        # 行级隔离豁免:主数据删除守卫(合同引用存在性, 全局资源, 无部门语义)
        # (AssetSelector 行级约定豁免 #8)
        return Asset.objects.filter(asset_contract_recordcode=contract, is_deleted=False).exists()

    @staticmethod
    def exists_by_asset_type(asset_type: AssetType) -> bool:
        # 行级隔离豁免:主数据删除守卫(类型引用存在性, 全局资源, 无部门语义)
        # (AssetSelector 行级约定豁免 #9)
        return Asset.objects.filter(asset_type_recordcode=asset_type, is_deleted=False).exists()

    @staticmethod
    def referenced_employee_recordcodes(employee_recordcodes: Iterable[str]) -> set[str]:
        # 【B-20 收敛】员工批量删除守卫统一入口(入库人/申请人/保管人三处引用检查收敛于此)
        # 行级隔离豁免:员工删除守卫(全局引用存在性检查, 无部门语义)
        # (AssetSelector 行级约定豁免 #10),不做行级过滤
        # FK to_field="recordcode":values_list 运行时返回 recordcode 字符串;
        # django-stubs 按 pk 类型(int)推算,统一 str() 归一,符合运行时语义。
        employee_list = list(employee_recordcodes)
        if not employee_list:
            return set()
        referenced: set[str] = set()
        for recordcode in Asset.objects.filter(
            asset_applicant_recordcode__in=employee_list, is_deleted=False
        ).values_list("asset_applicant_recordcode", flat=True):
            if recordcode:
                referenced.add(str(recordcode))
        for recordcode in Asset.objects.filter(
            asset_manager_recordcode__in=employee_list, is_deleted=False
        ).values_list("asset_manager_recordcode", flat=True):
            if recordcode:
                referenced.add(str(recordcode))
        for recordcode in Asset.objects.filter(
            asset_entry_person_recordcode__in=employee_list, is_deleted=False
        ).values_list("asset_entry_person_recordcode", flat=True):
            if recordcode:
                referenced.add(str(recordcode))
        return referenced

    @staticmethod
    def get_assets_by_storage(storage_code: str, *, user: Any) -> QuerySet[Asset]:
        return AssetSelector.apply_user_scope(
            Asset.objects.filter(asset_storage_recordcode__storage_code=storage_code, is_deleted=False), user
        )

    @staticmethod
    def apply_combine_filters(
        queryset: QuerySet[Asset], field_filters: dict[str, str], exact_filters: dict[str, Any]
    ) -> QuerySet[Asset]:
        """[BF-274] 在**已含行级隔离**的基集上叠加 combine_search 双链过滤（导出侧公开入口）。

        与 :meth:`combine_search` 的分工（DR-1 单源、行为分界）：
        - 本方法**只叠加过滤**：不重置基集、不施权、不 select_related、不带空条件
          ``none()`` 守卫（空入参即原样返回基集——导出无 delta 键时不得退化空集）。
        - 模糊链委托 `_build_fuzzy_q`、精确链委托 `_apply_exact_filters`，与
          combine_search / _apply_summary_filters 共用同一套映射（禁另写映射表）。
        - **exact_filters 传副本**：`_apply_exact_filters` 会就地 pop 源键并改写目标键
          （:63/:92/:97/:105/:114），直接透传会让调用方字典在转换后漂移；`__in=[]`
          经末行 `filter(**...)` 天然空集，无需另写守卫。
        - 只收窄不放大：导出行集恒为入参基集子集（FilteredExportMixin 不变量 1）。

        调用方（AssetViewSet._export_base_queryset）传入的 queryset 必须已含
        B12 行级隔离——本方法签名不含 user，即契约（同 build_filtered_queryset）。
        """
        if not field_filters and not exact_filters:
            return queryset
        fuzzy_q = _build_fuzzy_q(field_filters)
        if fuzzy_q is not None:
            queryset = queryset.filter(fuzzy_q)
        return _apply_exact_filters(queryset, dict(exact_filters))

    @staticmethod
    def combine_search(field_filters: dict[str, str], exact_filters: dict[str, Any]) -> QuerySet[Asset]:
        """
        多字段 AND 模糊搜索。

        支持前端传入 asset_type_code(类型代码或 recordcode,自动转换)与
        asset_type_category(经 AssetType 关联查询)。模糊委托 `_build_fuzzy_q`,
        精确委托 `_apply_exact_filters`（双链收敛至 :meth:`apply_combine_filters`）。
        """
        queryset: QuerySet[Asset] = Asset.objects.filter(is_deleted=False)

        # 1. 如果没有传入任何过滤条件,返回空集(避免全表扫描)
        if not field_filters and not exact_filters:
            return queryset.none()

        # 2+3. 双链过滤（BF-274 委托单源；空条件守卫留在本方法，导出侧不触发）
        queryset = AssetSelector.apply_combine_filters(queryset, field_filters, exact_filters)

        # 4. 预加载关联数据
        queryset = queryset.select_related(
            "asset_type_recordcode", "asset_contract_recordcode", "asset_storage_recordcode"
        )

        return queryset

    @staticmethod
    def get_operation_logs_for_asset(asset: Asset, limit: int = 50) -> QuerySet[AssetOperationLog]:
        """获取资产的操作日志"""
        return AssetOperationLog.objects.filter(asset_code=asset.asset_code).order_by("-operation_time")[:limit]


class AssetTypeSelector:
    """
    资产类型查询选择器

    树形关联设计(方案 D):
    - 使用 parent FK 查询父子关系
    - 使用 path 字段加速子孙查询和面包屑导航
    """

    @staticmethod
    def get_all_asset_types() -> QuerySet[AssetType]:
        return AssetType.objects.filter(is_deleted=False).select_related("parent")

    @staticmethod
    def get_asset_type_by_code(type_code: str) -> AssetType | None:
        """按类型代码查询"""
        try:
            return AssetType.objects.get(type_code=type_code, is_deleted=False)  # type: ignore[no-any-return]
        except AssetType.DoesNotExist:
            return None

    @staticmethod
    def get_asset_type_by_recordcode(recordcode: str) -> AssetType | None:
        """按 recordcode 查询"""
        try:
            return AssetType.objects.get(recordcode=recordcode, is_deleted=False)  # type: ignore[no-any-return]
        except AssetType.DoesNotExist:
            return None

    @staticmethod
    def exists_by_code(type_code: str) -> bool:
        # 显式过滤 is_deleted=False,防御性编码
        return AssetType.objects.filter(type_code=type_code, is_deleted=False).exists()

    @staticmethod
    def lock_row_for_update(type_code: str) -> AssetType | None:
        """更新专用(M6): 行锁内读取未删除资产类型, 不存在返回 None。

        锁形态与同域 get_*_for_update 范式一致(damaged/outasset/contract/waste);
        M-27 裸 select_for_update 口径, 无超时映射。显式 is_deleted=False 为
        防御性冗余(SoftDeleteManager 已隐式排除), 随本 Selector 既有编码风格。
        须在调用方 @transaction.atomic 内使用。

        Args:
            type_code: 资产类型编码

        Returns:
            锁内资产类型实例或 None
        """
        return AssetType.objects.select_for_update().filter(type_code=type_code, is_deleted=False).first()

    @staticmethod
    def get_root_types() -> QuerySet[AssetType]:
        """获取所有顶级资产类型(parent FK 为 null)"""
        return AssetType.objects.filter(parent__isnull=True).order_by("sort_order", "type_code")

    @staticmethod
    def get_children(type_code: str) -> QuerySet[AssetType]:
        """获取指定资产类型的直接子类型"""
        parent = AssetTypeSelector.get_asset_type_by_code(type_code)
        if not parent:
            return AssetType.objects.none()
        return AssetType.objects.filter(parent=parent).order_by("sort_order", "type_code")

    @staticmethod
    def get_all_descendants(type_code: str) -> list[str]:
        """获取指定资产类型的所有后代 type_code(基于 path 查询)"""
        at = AssetTypeSelector.get_asset_type_by_code(type_code)
        if not at or not at.path:
            return []
        return list(AssetType.objects.filter(path__startswith=f"{at.path}/").values_list("type_code", flat=True))

    @staticmethod
    def get_type_path(type_code: str) -> list[AssetType]:
        """获取从顶级到当前类型的路径(用于面包屑导航)"""
        at = AssetTypeSelector.get_asset_type_by_code(type_code)
        if not at or not at.path:
            return []
        codes = [c for c in at.path.split("/") if c]
        departments = {d.type_code: d for d in AssetType.objects.filter(type_code__in=codes, is_deleted=False)}
        return [departments[c] for c in codes if c in departments]
