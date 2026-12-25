"""
资产选择器测试
"""

from uuid import uuid4

import pytest

from apps.assetmanagement.models import Asset, Storage
from apps.assetmanagement.selectors.asset_selector import (
    AssetSelector,
    AssetTypeSelector,
    _apply_exact_filters,
)
from apps.authusermanagement.models import AuthUser
from apps.usermanagement.models import Department, Employee
from core.tests import TEST_PASSWORD


@pytest.mark.django_db
class TestAssetSelector:
    """资产选择器测试类"""

    def test_get_queryset_for_user_system_admin(self, asset):
        """系统管理员应看到所有资产"""
        # 创建系统管理员用户
        employee = Employee.objects.create(
            employee_jobcode="ADMIN001",
            employee_name="系统管理员",
            employee_department=Department.objects.first(),
            employee_phone="13800132001",
        )
        # 模拟系统管理员权限(is_superuser=True)
        auth_user = AuthUser.objects.create_superuser(auth_username="admin", password=TEST_PASSWORD)
        employee.auth_user = auth_user
        employee.save()

        queryset = AssetSelector.get_queryset_for_user(auth_user)
        assert queryset.count() >= 1

    def test_get_queryset_for_user_regular_user(self, asset, user):
        """普通用户应只能看到本部门资产"""
        # 创建另一个部门
        other_department = Department.objects.create(
            department_code="D002",
            department_name="其他部门",
        )
        # employee_jobcode 必须匹配 auth_username,否则 get_employee_for_user 查不到
        _ = Employee.objects.create(
            employee_jobcode="other",
            employee_name="其他用户",
            employee_department=other_department,
            employee_phone="13800132002",
        )
        other_user = AuthUser.objects.create_user(auth_username="other", password=TEST_PASSWORD)

        # 普通用户应看不到资产(因为资产在测试部门)
        queryset = AssetSelector.get_queryset_for_user(other_user)
        assert queryset.count() == 0

    def test_get_all_assets(self, asset):
        """应返回所有未删除的资产"""
        queryset = AssetSelector.get_all_assets()
        assert queryset.count() == 1
        assert queryset.first().asset_code == "A001"

    def test_get_assets_for_list(self, asset):
        """应返回列表视图的资产"""
        queryset = AssetSelector.get_assets_for_list()
        assert queryset.count() == 1

    def test_get_assets_with_all_relations(self, asset):
        """应返回包含所有关联关系的资产"""
        queryset = AssetSelector.get_assets_with_all_relations()
        assert queryset.count() == 1

    def test_get_available_assets(self, asset, admin_auth_user):
        """应返回可用资产(in_store 或 recycled_pending)"""
        queryset = AssetSelector.get_available_assets(user=admin_auth_user)
        # 当前资产状态是 in_store,应该返回
        assert queryset.count() == 1

    def test_get_available_assets_with_code_filter(self, asset, admin_auth_user):
        """按资产编码过滤可用资产"""
        queryset = AssetSelector.get_available_assets(asset_code="A001", user=admin_auth_user)
        assert queryset.count() == 1

    def test_get_available_assets_with_name_filter(self, asset, admin_auth_user):
        """按资产名称过滤可用资产"""
        queryset = AssetSelector.get_available_assets(asset_name="测试", user=admin_auth_user)
        assert queryset.count() == 1

    def test_get_assets_by_status(self, asset, admin_auth_user):
        """按状态获取资产"""
        queryset = AssetSelector.get_assets_by_status("in_store", user=admin_auth_user)
        assert queryset.count() == 1

    def test_get_asset_by_code(self, asset, admin_auth_user):
        """按编码获取资产"""
        result = AssetSelector.get_asset_by_code("A001", user=admin_auth_user)
        assert result is not None
        assert result.asset_code == "A001"

    def test_get_asset_by_code_not_found(self, admin_auth_user):
        """按编码获取不存在的资产"""
        result = AssetSelector.get_asset_by_code("NOTEXIST", user=admin_auth_user)
        assert result is None

    def test_get_asset_detail_by_code(self, asset, admin_auth_user):
        """按编码获取资产详情"""
        result = AssetSelector.get_asset_detail_by_code("A001", user=admin_auth_user)
        assert result is not None
        assert result.asset_code == "A001"

    def test_get_asset_detail_by_code_not_found(self, admin_auth_user):
        """按编码获取不存在的资产详情"""
        result = AssetSelector.get_asset_detail_by_code("NOTEXIST", user=admin_auth_user)
        assert result is None

    def test_search_assets(self, asset, admin_auth_user):
        """搜索资产"""
        queryset = AssetSelector.search_assets(keyword="测试", user=admin_auth_user)
        assert queryset.count() == 1

    def test_search_assets_by_status(self, asset, admin_auth_user):
        """按状态搜索资产"""
        queryset = AssetSelector.search_assets(status="in_store", user=admin_auth_user)
        assert queryset.count() == 1

    def test_search_assets_by_type(self, asset, asset_type, admin_auth_user):
        """按类型搜索资产"""
        queryset = AssetSelector.search_assets(asset_type="AT001", user=admin_auth_user)
        assert queryset.count() == 1

    def test_search_assets_by_storage(self, asset, storage, admin_auth_user):
        """按仓库搜索资产"""
        queryset = AssetSelector.search_assets(storage_code="S001", user=admin_auth_user)
        assert queryset.count() == 1

    def test_get_asset_statistics(self, asset, full_scope_user):
        """获取资产统计信息"""
        # [BF-237 口径①] can_view_purchase_price 必填仅关键字——本用例写于门控不存在
        # 之时,测的是真实总额路径,故显式传 True 保持语义逐字节等同。
        # 【B-47 后续·提交 3】user 亦必填,full_scope_user(superuser)全量统计等价。
        stats = AssetSelector.get_asset_statistics(user=full_scope_user, can_view_purchase_price=True)
        assert "total_count" in stats
        assert "total_value" in stats
        assert "status_distribution" in stats
        assert stats["total_count"] == 1

    def test_get_assets_by_type(self, asset, asset_type, admin_auth_user):
        """按类型获取资产"""
        queryset = AssetSelector.get_assets_by_type("AT001", user=admin_auth_user)
        assert queryset.count() == 1

    def test_exists_by_code(self, asset):
        """检查资产编码是否存在"""
        assert AssetSelector.exists_by_code("A001") is True
        assert AssetSelector.exists_by_code("NOTEXIST") is False

    def test_get_assets_by_storage(self, asset, storage, admin_auth_user):
        """按仓库获取资产"""
        queryset = AssetSelector.get_assets_by_storage("S001", user=admin_auth_user)
        assert queryset.count() == 1

    def test_combine_search(self, asset):
        """组合搜索"""
        queryset = AssetSelector.combine_search(field_filters={"asset_code": "A001"}, exact_filters={})
        assert queryset.count() == 1


@pytest.mark.django_db
class TestAssetTypeSelector:
    """资产类型选择器测试类"""

    def test_get_all_asset_types(self, asset_type):
        """获取所有资产类型"""
        queryset = AssetTypeSelector.get_all_asset_types()
        assert queryset.count() == 1

    def test_get_asset_type_by_code(self, asset_type):
        """按类型代码获取资产类型"""
        result = AssetTypeSelector.get_asset_type_by_code("AT001")
        assert result is not None
        assert result.type_code == "AT001"

    def test_get_asset_type_by_code_not_found(self):
        """按类型代码获取不存在的资产类型"""
        result = AssetTypeSelector.get_asset_type_by_code("NOTEXIST")
        assert result is None

    def test_get_asset_type_by_recordcode(self, asset_type):
        """按 recordcode 获取资产类型"""
        result = AssetTypeSelector.get_asset_type_by_recordcode(asset_type.recordcode)
        assert result is not None
        assert result.recordcode == asset_type.recordcode

    def test_get_asset_type_by_recordcode_not_found(self):
        """按 recordcode 获取不存在的资产类型"""
        result = AssetTypeSelector.get_asset_type_by_recordcode("notexist")
        assert result is None

    def test_exists_by_code(self, asset_type):
        """检查类型代码是否存在"""
        assert AssetTypeSelector.exists_by_code("AT001") is True
        assert AssetTypeSelector.exists_by_code("NOTEXIST") is False

    def test_get_root_types(self, asset_type):
        """获取顶级资产类型"""
        queryset = AssetTypeSelector.get_root_types()
        # 测试用的 asset_type 是顶级类型
        assert queryset.count() == 1

    def test_get_children(self, asset_type):
        """获取子类型"""
        queryset = AssetTypeSelector.get_children("AT001")
        # 当前没有子类型
        assert queryset.count() == 0

    def test_get_children_not_found(self):
        """获取不存在类型的子类型"""
        queryset = AssetTypeSelector.get_children("NOTEXIST")
        assert queryset.count() == 0

    def test_get_all_descendants(self, asset_type):
        """获取所有后代类型"""
        descendants = AssetTypeSelector.get_all_descendants("AT001")
        # 当前没有后代
        assert len(descendants) == 0

    def test_get_all_descendants_not_found(self):
        """获取不存在类型的所有后代"""
        descendants = AssetTypeSelector.get_all_descendants("NOTEXIST")
        assert len(descendants) == 0

    def test_get_type_path(self, asset_type):
        """获取类型路径"""
        # get_type_path 解析 path 中的 type_code 片段,path 格式为 /type_code1/type_code2
        asset_type.path = f"/{asset_type.type_code}"
        asset_type.save()

        path = AssetTypeSelector.get_type_path("AT001")
        # 当前类型是顶级,路径应只包含自身
        assert len(path) == 1
        assert path[0].type_code == "AT001"

    def test_get_type_path_not_found(self):
        """获取不存在类型的路径"""
        path = AssetTypeSelector.get_type_path("NOTEXIST")
        assert len(path) == 0


@pytest.mark.django_db
class TestAssetSelectorPublicScan:
    def test_get_asset_for_public_scan_found(self, asset):
        result = AssetSelector.get_asset_for_public_scan(asset.recordcode)
        assert result is not None
        assert result.asset_code == "A001"
        assert hasattr(result, "asset_type_recordcode")
        assert hasattr(result, "asset_storage_recordcode")

    def test_get_asset_for_public_scan_not_found(self):
        result = AssetSelector.get_asset_for_public_scan("nonexistent")
        assert result is None

    def test_get_asset_for_public_scan_deleted(self, asset):
        asset.is_deleted = True
        asset.save(update_fields=["is_deleted"])
        result = AssetSelector.get_asset_for_public_scan(asset.recordcode)
        assert result is None


@pytest.mark.django_db
class TestReferencedEmployeeRecordcodes:
    """AssetSelector.referenced_employee_recordcodes 单元测试(B-20 守卫收敛)"""

    @staticmethod
    def _create_employee(department: Department, jobcode: str) -> Employee:
        return Employee.objects.create(
            employee_jobcode=jobcode,
            employee_name=f"关联员工{jobcode}",
            employee_department=department,
            employee_phone="137" + uuid4().hex[:8],
        )

    @staticmethod
    def _create_asset(
        storage: Storage,
        asset_type,
        *,
        applicant: Employee | None = None,
        manager: Employee | None = None,
    ) -> Asset:
        return Asset.objects.create(
            asset_code=f"REF-{uuid4().hex[:8].upper()}",
            asset_name="引用检查资产",
            asset_purchase_price=1000.00,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
            asset_applicant_recordcode=applicant,
            asset_manager_recordcode=manager,
        )

    def test_empty_candidates(self):
        assert AssetSelector.referenced_employee_recordcodes([]) == set()

    def test_applicant_hit(self, department, storage, asset_type):
        employee = self._create_employee(department, "REF-EMP-01")
        self._create_asset(storage, asset_type, applicant=employee)
        assert AssetSelector.referenced_employee_recordcodes([employee.recordcode]) == {employee.recordcode}

    def test_manager_hit(self, department, storage, asset_type):
        employee = self._create_employee(department, "REF-EMP-02")
        self._create_asset(storage, asset_type, manager=employee)
        assert AssetSelector.referenced_employee_recordcodes([employee.recordcode]) == {employee.recordcode}

    def test_both_roles_dedup(self, department, storage, asset_type):
        applicant = self._create_employee(department, "REF-EMP-03")
        manager = self._create_employee(department, "REF-EMP-04")
        self._create_asset(storage, asset_type, applicant=applicant)
        self._create_asset(storage, asset_type, manager=manager)
        result = AssetSelector.referenced_employee_recordcodes([applicant.recordcode, manager.recordcode])
        assert result == {applicant.recordcode, manager.recordcode}

    def test_soft_deleted_asset_excluded(self, department, storage, asset_type):
        employee = self._create_employee(department, "REF-EMP-05")
        asset = self._create_asset(storage, asset_type, applicant=employee)
        asset.is_deleted = True
        asset.save(update_fields=["is_deleted"])
        assert AssetSelector.referenced_employee_recordcodes([employee.recordcode]) == set()

    def test_unreferenced_excluded(self, department, storage, asset_type):
        linked = self._create_employee(department, "REF-EMP-06")
        unrelated = self._create_employee(department, "REF-EMP-07")
        self._create_asset(storage, asset_type, applicant=linked)
        assert AssetSelector.referenced_employee_recordcodes([linked.recordcode, unrelated.recordcode]) == {
            linked.recordcode
        }


@pytest.mark.django_db
class TestApplyKeywordFilter:
    """[B-28/M-06] 资产关键词过滤唯一实现：命中/不命中/空串短路"""

    def test_hit_by_code(self, asset):
        qs = AssetSelector.apply_keyword_filter(Asset.objects.all(), "A001")
        assert qs.filter(pk=asset.pk).exists()

    def test_hit_by_name(self, asset):
        qs = AssetSelector.apply_keyword_filter(Asset.objects.all(), "测试资产")
        assert qs.filter(pk=asset.pk).exists()

    def test_miss(self, asset):
        qs = AssetSelector.apply_keyword_filter(Asset.objects.all(), "ZZZ-NOMATCH")
        assert not qs.filter(pk=asset.pk).exists()

    def test_empty_string_short_circuit(self, asset):
        qs = Asset.objects.all()
        assert AssetSelector.apply_keyword_filter(qs, "   ") is qs


@pytest.mark.django_db
class TestGetAssetDetailByCodeSoftDelete:
    """[M-14] 软删除显式契约：不依赖 SoftDeleteManager 隐式行为"""

    def test_soft_deleted_asset_not_visible(self, asset, admin_auth_user):
        """行为契约：软删除资产对详情查询不可见"""
        asset.delete()  # SoftDeleteModel: is_deleted=True
        assert AssetSelector.get_asset_detail_by_code(asset.asset_code, user=admin_auth_user) is None

    def test_query_carries_explicit_is_deleted_filter(self, asset, admin_auth_user):
        """[M-14] 显式契约断言：查询 SQL 必须自带 is_deleted 过滤（防 manager 行为回退）。

        红基线：原实现仅靠 SoftDeleteManager 隐式过滤，SQL 无 is_deleted 谓词。
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            AssetSelector.get_asset_detail_by_code(asset.asset_code, user=admin_auth_user)
        assert any("is_deleted" in q["sql"] for q in ctx.captured_queries)


@pytest.mark.django_db
class TestApplyExactFilters:
    """[BF-209] _apply_exact_filters：asset_type 双尝试、category 展开、空集防线"""

    def test_empty_filters_passthrough(self, asset):
        """空 exact_filters 原样透传，不动 queryset"""

        qs = Asset.objects.all()
        assert _apply_exact_filters(qs, {}) is qs

    def test_asset_type_code_converts_to_recordcode(self, asset):
        """asset_type 传类型代码：转换为 recordcode 后精确过滤命中"""

        qs = _apply_exact_filters(Asset.objects.all(), {"asset_type": "AT001"})
        assert qs.filter(pk=asset.pk).exists()

    def test_asset_type_recordcode_direct_hit(self, asset):
        """asset_type 传 recordcode：直接命中"""

        qs = _apply_exact_filters(Asset.objects.all(), {"asset_type": asset.asset_type_recordcode.recordcode})
        assert qs.filter(pk=asset.pk).exists()

    def test_asset_type_miss_returns_none(self, asset):
        """asset_type 双尝试均失败：返回空集（防全表误匹配）"""

        qs = _apply_exact_filters(Asset.objects.all(), {"asset_type": "NO-SUCH-TYPE"})
        assert qs.count() == 0

    def test_category_expand_hit(self, asset):
        """asset_type_category 命中：展开该分类下所有类型 recordcode"""

        qs = _apply_exact_filters(Asset.objects.all(), {"asset_type_category": "AT001"})
        assert qs.filter(pk=asset.pk).exists()

    def test_category_miss_returns_none(self, asset):
        """asset_type_category 无对应类型：返回空集"""

        qs = _apply_exact_filters(Asset.objects.all(), {"asset_type_category": "NO-CAT"})
        assert qs.count() == 0


@pytest.mark.django_db
class TestCombineSearch:
    """[BF-209] combine_search：无条件空集、模糊+精确 AND 组合"""

    def test_no_filters_returns_none(self):
        """双过滤均空：返回空集（防全表扫描）"""
        assert AssetSelector.combine_search({}, {}).count() == 0

    def test_fuzzy_and_exact_combined(self, asset):
        """模糊（asset_name icontains）+ 精确（asset_type 转换）AND 命中"""
        qs = AssetSelector.combine_search(
            {"asset_name": "测试"},
            {"asset_type": "AT001"},
        )
        assert qs.filter(pk=asset.pk).exists()

    def test_fuzzy_hit_exact_miss(self, asset):
        """模糊命中但精确条件无匹配：空集"""
        qs = AssetSelector.combine_search(
            {"asset_name": "测试"},
            {"asset_type": "NO-SUCH-TYPE"},
        )
        assert qs.count() == 0

    def test_fuzzy_only(self, asset):
        """仅模糊条件：命中"""
        qs = AssetSelector.combine_search({"asset_name": "测试"}, {})
        assert qs.filter(pk=asset.pk).exists()

    def test_exact_only(self, asset):
        """仅精确条件：命中"""
        qs = AssetSelector.combine_search({}, {"asset_type": "AT001"})
        assert qs.filter(pk=asset.pk).exists()


@pytest.mark.django_db
class TestCombineSearchBF239:
    """[BF-239] combine_search 收口：__in 状态过滤、asset_storage 500 修复、别名键、5-3。

    红测基线（实现前预期失败面）：
    - asset_storage 经 _apply_exact_filters 直传模型不存在的字段 → FieldError(500)
    - asset_current_status__in / asset_storage_name / asset_contract_code /
      asset_type_category 经 View 白名单静默丢弃 → 参数无效（全量或 400 语义失真）
    """

    def test_storage_exact_hit(self, asset, storage):
        """asset_storage 有效编码：转换 recordcode 后命中该仓库资产（原实现必 500）"""
        qs = AssetSelector.combine_search({}, {"asset_storage": storage.storage_code})
        assert qs.filter(pk=asset.pk).exists()

    def test_storage_exact_miss_returns_none(self, asset):
        """asset_storage 未知编码：fail-closed 空集（与 asset_type 分支同构）"""
        qs = AssetSelector.combine_search({}, {"asset_storage": "NO-SUCH-STORAGE"})
        assert qs.count() == 0

    def test_status_in_hit(self, asset):
        """asset_current_status__in 列表命中指定状态"""
        qs = AssetSelector.combine_search({}, {"asset_current_status__in": ["in_store", "in_use"]})
        assert qs.filter(pk=asset.pk).exists()

    def test_status_in_miss_returns_none(self, asset):
        """asset_current_status__in 不含资产实际状态：空集"""
        qs = AssetSelector.combine_search({}, {"asset_current_status__in": ["in_use", "broken"]})
        assert qs.count() == 0

    def test_status_in_combined_with_fuzzy(self, asset):
        """__in 与模糊条件 AND 组合命中"""
        qs = AssetSelector.combine_search({"asset_name": "测试"}, {"asset_current_status__in": ["in_store"]})
        assert qs.filter(pk=asset.pk).exists()

    def test_storage_name_fuzzy_hit(self, asset):
        """asset_storage_name 模糊侧别名：按仓库名称 icontains 命中"""
        qs = AssetSelector.combine_search({"asset_storage_name": "测试仓库"}, {})
        assert qs.filter(pk=asset.pk).exists()

    def test_contract_code_exact_hit(self, asset, contract):
        """asset_contract_code 精确侧：ContractSelector 转换 recordcode 后命中"""
        asset.asset_contract_recordcode = contract
        asset.save(update_fields=["asset_contract_recordcode"])
        qs = AssetSelector.combine_search({}, {"asset_contract_code": contract.contract_code})
        assert qs.filter(pk=asset.pk).exists()

    def test_contract_code_exact_miss_returns_none(self, asset):
        """asset_contract_code 未知编码：fail-closed 空集"""
        qs = AssetSelector.combine_search({}, {"asset_contract_code": "NO-SUCH-CONTRACT"})
        assert qs.count() == 0

    def test_contract_fuzzy_and_exact_coexist(self, asset, contract):
        """[BF-239] asset_contract（模糊 icontains）与 asset_contract_code（精确转换）
        两键并存不互斥、同传为 AND 且各自语义独立（防后人误改合并；JSDoc 留痕的测试锚）。

        构造：资产合同编码 = "CT-FULL-001"。模糊键传前缀 "CT-FULL"（icontains 命中），
        精确键传全码（recordcode 转换命中）→ AND 双命中。再把精确键改为不匹配全码的
        另一合同编码 → AND 之一 miss → 空集（证明两键独立参与，非互相覆盖）。
        """
        asset.asset_contract_recordcode = contract
        asset.save(update_fields=["asset_contract_recordcode"])
        # 双键同传且都命中：AND 交集保留该资产
        qs = AssetSelector.combine_search(
            {"asset_contract": contract.contract_code[:6]},
            {"asset_contract_code": contract.contract_code},
        )
        assert qs.filter(pk=asset.pk).exists()
        # 精确键换成不存在的编码：AND 之一 miss → 空集（两键独立，模糊命中不兜底）
        qs_miss = AssetSelector.combine_search(
            {"asset_contract": contract.contract_code[:6]},
            {"asset_contract_code": "NO-SUCH-CONTRACT"},
        )
        assert qs_miss.count() == 0
