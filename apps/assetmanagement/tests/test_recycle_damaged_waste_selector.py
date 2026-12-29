"""
回收/待报废/已报废选择器测试
"""

import pytest

from apps.assetmanagement.models import DamagedAsset, OutAsset, RecycleAsset, WasteAsset
from apps.assetmanagement.selectors.damaged_asset_selector import DamagedAssetSelector
from apps.assetmanagement.selectors.recycle_asset_selector import RecycleAssetSelector
from apps.assetmanagement.selectors.waste_asset_selector import WasteAssetSelector
from apps.authusermanagement.models import AuthUser
from core.tests import TEST_PASSWORD


@pytest.mark.django_db
class TestRecycleAssetSelector:
    """回收资产选择器测试类"""

    def test_get_queryset_for_user(self, asset, user):
        """RBAC 行级过滤"""
        outasset = OutAsset.objects.create(
            asset_recordcode=asset,
            outasset_date="2024-01-01",
        )
        _ = RecycleAsset.objects.create(
            asset_recordcode=asset,
            outasset_recordcode=outasset,
            recycle_asset_date="2024-01-02",
        )
        # 模拟用户
        auth_user = AuthUser.objects.create_user(auth_username=user.employee_jobcode, password=TEST_PASSWORD)
        user.auth_user = auth_user
        user.save()

        queryset = RecycleAssetSelector.get_queryset_for_user(auth_user)
        assert queryset.count() == 1

    def test_with_asset_details_select_related_keys(self, asset, user):
        """【BF-260 6-5】with_asset_details() 预加载键集合断言（N+1 回归锚）。

        recycle_asset_serializers.py:155-156 正访问 operator_employee.employee_department
        二级链；补 operator_employee__employee_department 预加载前该链逐条追加查询（N+1），
        补后恒为 select_related 一次 JOIN。本断言锁定预加载键集合含二级链——
        与 test_broken_lost_found_repair_selector.py::test_get_queryset_for_user 的
        select_related 键集合断言同范式（稳定，免查询数基线漂移）。

        【BF-260 6-5 残余】扩展断言至三条完整链（entry_person/applicant/manager__employee_department）。"""
        outasset = OutAsset.objects.create(
            asset_recordcode=asset,
            outasset_date="2024-01-01",
        )
        _ = RecycleAsset.objects.create(
            asset_recordcode=asset,
            outasset_recordcode=outasset,
            recycle_asset_date="2024-01-02",
        )
        queryset = RecycleAsset.objects.with_asset_details()
        # 二级链键必在 select_related 嵌套集合（补预加载前此断言红）。
        # 【结构注】select_related 嵌套链挂在父键下：operator_employee → {'employee_department': {}}，
        # 顶层键集合不含二级链字面（直读实证），故断言嵌套形态而非扁平键。
        assert queryset.query.select_related.get("operator_employee", {}).get("employee_department") is not None
        # 【BF-260 6-5 残余】三条完整链断言（嵌套形态：asset_recordcode → {entry_person/applicant/manager: {employee_department: {}}}）
        asset_related = queryset.query.select_related.get("asset_recordcode", {})
        assert asset_related.get("asset_entry_person_recordcode", {}).get("employee_department") is not None
        assert asset_related.get("asset_applicant_recordcode", {}).get("employee_department") is not None
        assert asset_related.get("asset_manager_recordcode", {}).get("employee_department") is not None
        # 一级链键保持（零回归：既有预加载不丢失）
        assert "operator_employee" in queryset.query.select_related
        assert "outasset_recordcode" in queryset.query.select_related
        assert "asset_recordcode" in queryset.query.select_related

    def test_with_detail_relations_prefetch_key(self, asset, user, django_assert_num_queries):
        """【BF-260 6-5 残余】with_detail_relations() 分置锚点：prefetch 仅在详情方法，with_asset_details 不含。

        反向 many=True 的 harddisk_sns 须 prefetch_related 才生效；分置设计锁死——
        若误移回 with_asset_details()，列表路径每次 +1 查询，本断言红暴露。
        用查询数断言验证：详情含 prefetch 2 条（1 JOIN + 1 prefetch），基础不含 prefetch 但序列化器
        仍会触发懒查询（共 2 条），故改为断言 with_detail_relations 有 prefetch 而 with_asset_details 无。"""
        from apps.assetmanagement.models import HardDiskSN

        outasset = OutAsset.objects.create(asset_recordcode=asset, outasset_date="2024-01-01")
        recycle = RecycleAsset.objects.create(
            asset_recordcode=asset, outasset_recordcode=outasset, recycle_asset_date="2024-01-02"
        )
        HardDiskSN.objects.create(asset_recordcode=asset, harddisk_sn_code="SN001", harddisk_status="active")
        # with_detail_relations() 含 prefetch：查询集求值+序列化触发 2 条查询（1 JOIN + 1 prefetch）
        with django_assert_num_queries(2):
            detail_qs = RecycleAsset.objects.with_detail_relations().filter(pk=recycle.pk).first()
            from apps.assetmanagement.serializers.recycle_asset_serializers import RecycleAssetDetailSerializer

            _ = RecycleAssetDetailSerializer(detail_qs).data
        # 分置锁死：with_detail_relations 的 _prefetch_related 含目标键，with_asset_details 不含
        detail_qs = RecycleAsset.objects.with_detail_relations()
        base_qs = RecycleAsset.objects.with_asset_details()
        # Django QuerySet 内部属性检查（不同版本可能变化，用 repr 字符串包含检查）
        assert "asset_recordcode__harddisk_sns" in repr(detail_qs._prefetch_related_lookups)
        assert "asset_recordcode__harddisk_sns" not in repr(base_qs._prefetch_related_lookups)

    def test_get_all_asset_recordcodes(self, asset, user):
        """获取所有资产记录码"""
        outasset = OutAsset.objects.create(
            asset_recordcode=asset,
            outasset_date="2024-01-01",
        )
        _ = RecycleAsset.objects.create(
            asset_recordcode=asset,
            outasset_recordcode=outasset,
            recycle_asset_date="2024-01-02",
        )
        queryset = RecycleAssetSelector.get_all_asset_recordcodes()
        assert queryset.count() == 1

    def test_get_asset_recordcode_by_record_code(self, asset, user):
        """按 recordcode 获取回收记录"""
        outasset = OutAsset.objects.create(
            asset_recordcode=asset,
            outasset_date="2024-01-01",
        )
        recycle = RecycleAsset.objects.create(
            asset_recordcode=asset,
            outasset_recordcode=outasset,
            recycle_asset_date="2024-01-02",
        )
        result = RecycleAssetSelector.get_asset_recordcode_by_record_code(recycle.recordcode)
        assert result is not None
        assert result.recordcode == recycle.recordcode

    def test_get_asset_recordcode_by_record_code_not_found(self):
        """按 recordcode 获取不存在的回收记录"""
        result = RecycleAssetSelector.get_asset_recordcode_by_record_code("notexist")
        assert result is None

    def test_exists_by_outasset(self, asset, user):
        """检查出库记录是否有回收记录"""
        outasset = OutAsset.objects.create(
            asset_recordcode=asset,
            outasset_date="2024-01-01",
        )
        _ = RecycleAsset.objects.create(
            asset_recordcode=asset,
            outasset_recordcode=outasset,
            recycle_asset_date="2024-01-02",
        )
        assert RecycleAssetSelector.exists_by_outasset(outasset.recordcode) is True
        assert RecycleAssetSelector.exists_by_outasset("notexist") is False

    def test_get_by_asset_code(self, asset, user, full_scope_user):
        """按资产编码获取回收记录"""
        outasset = OutAsset.objects.create(
            asset_recordcode=asset,
            outasset_date="2024-01-01",
        )
        _ = RecycleAsset.objects.create(
            asset_recordcode=asset,
            outasset_recordcode=outasset,
            recycle_asset_date="2024-01-02",
        )
        queryset = RecycleAssetSelector.get_by_asset_code("A001", user=full_scope_user)
        assert queryset.count() == 1


@pytest.mark.django_db
class TestDamagedAssetSelector:
    """待报废资产选择器测试类"""

    def test_get_queryset_for_user(self, asset, user):
        """RBAC 行级过滤"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset,
        )
        # 模拟用户
        auth_user = AuthUser.objects.create_user(auth_username=user.employee_jobcode, password=TEST_PASSWORD)
        user.auth_user = auth_user
        user.save()

        queryset = DamagedAssetSelector.get_queryset_for_user(auth_user)
        assert queryset.count() == 1

    def test_get_all_asset_recordcodes(self, asset, user):
        """获取所有资产记录码"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset,
        )
        queryset = DamagedAssetSelector.get_all_asset_recordcodes()
        assert queryset.count() == 1

    def test_exists_by_asset_code(self, asset, user):
        """检查资产编码是否有报废记录"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset,
        )
        assert DamagedAssetSelector.exists_by_asset_code("A001") is True
        assert DamagedAssetSelector.exists_by_asset_code("NOTEXIST") is False

    def test_get_by_asset_code(self, asset, user, full_scope_user):
        """按资产编码获取报废记录"""
        _ = DamagedAsset.objects.create(
            asset_recordcode=asset,
        )
        queryset = DamagedAssetSelector.get_by_asset_code("A001", user=full_scope_user)
        assert queryset.count() == 1

    def test_get_asset_recordcode_for_update_hit(self, asset, full_scope_user):
        """命中:单查询返回加锁实例,可在事务内使用(CT-1)"""
        from django.db import transaction

        damaged = DamagedAsset.objects.create(asset_recordcode=asset)
        with transaction.atomic():
            result = DamagedAssetSelector.get_asset_recordcode_for_update(asset.recordcode, user=full_scope_user)
        assert result.recordcode == damaged.recordcode
        assert result.asset_recordcode_id == asset.recordcode

    def test_get_asset_recordcode_for_update_missing_raises(self, full_scope_user):
        """缺失:抛 DoesNotExist(CT-1 语义锁)"""
        with pytest.raises(DamagedAsset.DoesNotExist):
            DamagedAssetSelector.get_asset_recordcode_for_update("NONEXIST", user=full_scope_user)

    def test_get_asset_recordcode_for_update_soft_deleted_raises(self, asset, full_scope_user):
        """软删除:等同不存在,抛 DoesNotExist(CT-1)"""
        damaged = DamagedAsset.objects.create(asset_recordcode=asset)
        damaged.delete()
        with pytest.raises(DamagedAsset.DoesNotExist):
            DamagedAssetSelector.get_asset_recordcode_for_update(asset.recordcode, user=full_scope_user)


@pytest.mark.django_db
class TestWasteAssetSelector:
    """已报废资产选择器测试类"""

    def test_get_queryset_for_user(self, asset, user):
        """RBAC 行级过滤"""
        # 先创建 DamagedAsset
        damaged = DamagedAsset.objects.create(
            asset_recordcode=asset,
        )
        _ = WasteAsset.objects.create(
            asset_recordcode=asset,
            damaged_recordcode=damaged,
            waste_asset_date="2024-01-01",
        )
        # 模拟用户
        auth_user = AuthUser.objects.create_user(auth_username=user.employee_jobcode, password=TEST_PASSWORD)
        user.auth_user = auth_user
        user.save()

        queryset = WasteAssetSelector.get_queryset_for_user(auth_user)
        assert queryset.count() == 1

    def test_get_all_asset_recordcodes(self, asset, user):
        """获取所有资产记录码"""
        damaged = DamagedAsset.objects.create(
            asset_recordcode=asset,
        )
        _ = WasteAsset.objects.create(
            asset_recordcode=asset,
            damaged_recordcode=damaged,
            waste_asset_date="2024-01-01",
        )
        queryset = WasteAssetSelector.get_all_asset_recordcodes()
        assert queryset.count() == 1

    def test_get_by_asset_code(self, asset, user, full_scope_user):
        """按资产编码获取报废记录"""
        damaged = DamagedAsset.objects.create(
            asset_recordcode=asset,
        )
        _ = WasteAsset.objects.create(
            asset_recordcode=asset,
            damaged_recordcode=damaged,
            waste_asset_date="2024-01-01",
        )
        queryset = WasteAssetSelector.get_by_asset_code("A001", user=full_scope_user)
        assert queryset.count() == 1

    def test_get_statistics_aggregates(self, asset, user, full_scope_user, django_assert_num_queries):
        """【BF-260 6-1】get_statistics 聚合单源：total/current_year/monthly 三键口径
        （查询集由调用方传入，本方法仅聚合，零行为变更）。

        【BF-260 6-1 残余】total/current_year 合并单 aggregate，3→2 条 SQL（monthly 分布独立 1 条）。
        补合并前为 3 条红，合并后恒 2 条绿。"""
        from django.utils import timezone

        damaged = DamagedAsset.objects.create(asset_recordcode=asset)
        current_year = timezone.now().year
        WasteAsset.objects.create(
            asset_recordcode=asset,
            damaged_recordcode=damaged,
            waste_asset_date=f"{current_year}-01-15",
        )
        queryset = WasteAsset.objects.filter(is_deleted=False)
        with django_assert_num_queries(2):
            stats = WasteAssetSelector.get_statistics(queryset)
        assert stats["total_waste"] == 1
        assert stats["current_year_count"] == 1
        assert stats["monthly_distribution"] == {1: 1}
        assert set(stats.keys()) == {"total_waste", "current_year_count", "monthly_distribution"}

    def test_get_statistics_empty_queryset(self, full_scope_user):
        """【BF-260 6-1】空查询集聚合：三键恒 0/空（防除零/None 兜底回归）。"""
        stats = WasteAssetSelector.get_statistics(WasteAsset.objects.none())
        assert stats == {"total_waste": 0, "current_year_count": 0, "monthly_distribution": {}}
