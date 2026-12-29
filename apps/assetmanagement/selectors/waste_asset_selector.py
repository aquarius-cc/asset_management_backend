"""
已报废资产查询选择器

提供已报废资产记录的查询方法。
"""

from datetime import date
from typing import Any

from django.db.models import Count, Q, QuerySet
from django.utils import timezone

from apps.assetmanagement.models import WasteAsset
from core.department_scope import get_asset_linked_queryset_for_user
from core.locks import lock_row_or_409


class WasteAssetSelector:
    """已报废资产查询选择器"""

    @staticmethod
    def get_queryset_for_user(user: Any) -> QuerySet[WasteAsset]:
        """RBAC 行级过滤"""
        return get_asset_linked_queryset_for_user(user, WasteAsset.objects.filter(is_deleted=False))

    @staticmethod
    def apply_date_range_filter(
        queryset: QuerySet[WasteAsset],
        start_date: date | None,
        end_date: date | None,
    ) -> QuerySet[WasteAsset]:
        """[M-LAY-02] 报废日期区间过滤唯一实现（空值短路，谓词不变）。"""
        if start_date is not None:
            queryset = queryset.filter(waste_asset_date__gte=start_date)
        if end_date is not None:
            queryset = queryset.filter(waste_asset_date__lte=end_date)
        return queryset

    @staticmethod
    def get_all_asset_recordcodes() -> QuerySet[WasteAsset]:
        return WasteAsset.objects.filter(is_deleted=False)

    @staticmethod
    def get_for_update_by_asset_code(asset_code: str) -> WasteAsset:
        """按资产编码取已报废记录行锁(M-CONC-01)。

        过滤 asset_recordcode__asset_code 会 JOIN am_asset;of=("self",) 确保
        只锁 am_waste_asset 主表,不扩大阻塞到资产行(对齐 damaged_asset_selector)。
        锁查询自带 is_deleted=False,锁内取到行即锁内复检;锁超时映射 409。
        """
        return lock_row_or_409(
            WasteAsset.objects.filter(
                asset_recordcode__asset_code=asset_code,
                is_deleted=False,
            ).select_for_update(of=("self",))
        )

    @staticmethod
    def get_by_asset_code(asset_code: str, *, user: Any) -> QuerySet[WasteAsset]:
        # 【性能优化】复用模型 QuerySet 的 with_asset_details() 方法
        qs = WasteAsset.objects.filter(asset_recordcode__asset_code=asset_code, is_deleted=False).with_asset_details()
        qs = get_asset_linked_queryset_for_user(user, qs)  # type: ignore[assignment]
        return qs

    @staticmethod
    def get_statistics(queryset: QuerySet[WasteAsset]) -> dict[str, Any]:
        """已报废统计聚合（BF-260 6-1：View 手写聚合下沉单源，DR-3）。

        【BF-260 6-1】查询集由调用方传入（View.get_queryset 已含 RBAC 行级隔离 +
        with_asset_details() 列裁剪），本方法仅做聚合，不改变查询集口径——零行为变更。

        Args:
            queryset: View.get_queryset() 返回的已报废查询集（已含行级隔离与预加载）

        Returns:
            {"total_waste": 总数, "current_year_count": 本年数, "monthly_distribution": {月份: 数量}}
            键与 WasteAssetStatisticsDataSchema / View success_response 逐一对应。
        """
        # 【BF-260 6-1 残余】total/current_year 合并单 aggregate（3→2 条 SQL），口径不变
        current_year = timezone.now().year
        totals = queryset.aggregate(
            total=Count("id"), current_year=Count("id", filter=Q(waste_asset_date__year=current_year))
        )

        monthly: dict[int, int] = {}
        for item in (
            queryset.filter(waste_asset_date__year=current_year)
            .values("waste_asset_date__month")
            .annotate(count=Count("id"))
            .order_by("waste_asset_date__month")
        ):
            monthly[item["waste_asset_date__month"]] = item["count"]

        return {
            "total_waste": totals["total"],
            "current_year_count": totals["current_year"],
            "monthly_distribution": monthly,
        }
