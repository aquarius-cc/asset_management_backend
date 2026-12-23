"""
资产管理 ViewSet API 测试

测试 AssetViewSet 的 API 端点:
- list, create, retrieve, update, partial_update, destroy
- 自定义 actions
"""

from decimal import Decimal
from unittest import mock

import pytest
from django.urls import reverse
from rest_framework import status

from apps.assetmanagement.models import Asset, AssetOperationLog
from apps.assetmanagement.services.asset_service import AssetService


@pytest.fixture
def authenticated_client(api_client, auth_user):
    api_client.force_authenticate(user=auth_user)
    return api_client


@pytest.fixture
def admin_authenticated_client(api_client, admin_auth_user):
    api_client.force_authenticate(user=admin_auth_user)
    return api_client


@pytest.mark.django_db
class TestAssetViewSet:
    def test_list_assets(self, authenticated_client, asset):
        url = reverse("assets-list")
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert "results" in response.data["data"]

    def test_create_asset(self, admin_authenticated_client, storage, asset_type):
        url = reverse("assets-list")
        data = {
            "asset_name": "新资产",
            "asset_purchase_price": "2000.00",
            "asset_purchase_date": "2024-02-01",
            "asset_entry_date": "2024-02-15",
            "asset_storage": storage.storage_code,
            "asset_type": asset_type.type_code,
        }
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["code"] == 0
        # 【P0-1 回归】DB 层断言:创建后落库状态固定为 in_store
        created = response.data["data"][0]
        asset = Asset.objects.get(asset_code=created["asset_code"])
        assert asset.asset_current_status == "in_store"

    def test_create_asset_ignores_status_field(self, admin_authenticated_client, storage, asset_type):
        """【P0-1 回归】客户端传非法初始状态被忽略,Service 强制 in_store 兜底(状态机绕过防线,CT-3)

        基于决策:CreateSerializer 不加 StrictUnknownFieldMixin(静默忽略+Service 兜底),
        与 Update 侧"显式 400"策略区分。DB 断言防止"serializer 看起来对,service 仍可绕过"。
        """
        url = reverse("assets-list")
        data = {
            "asset_name": "新资产",
            "asset_purchase_price": "2000.00",
            "asset_purchase_date": "2024-02-01",
            "asset_entry_date": "2024-02-15",
            "asset_storage": storage.storage_code,
            "asset_type": asset_type.type_code,
            "asset_current_status": "scrapped",
        }
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["code"] == 0
        created = response.data["data"][0]
        asset = Asset.objects.get(asset_code=created["asset_code"])
        assert asset.asset_current_status == "in_store"

    def test_retrieve_asset(self, authenticated_client, asset):
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert response.data["data"]["asset_code"] == asset.asset_code

    def test_update_asset(self, admin_authenticated_client, asset, storage, asset_type, contract, employee):
        """全表单载荷(含 FK SlugRelatedField 键)——修复既有"整表单编辑 400"缺陷的回归锚点

        注:asset_purchase_number(录入倍数)已列入 ASSET_UPDATE_IMMUTABLE_FIELDS,
        编辑载荷必须剔除,否则 400 FIELD_NOT_ALLOWED;其禁改行为由
        test_update_asset_rejects_purchase_number_change 单独锚定。
        """
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        data = {
            "version": asset.version,
            "asset_name": "更新后的资产名称",
            "asset_purchase_price": "1500.00",
            "asset_unit": "台",
            "asset_brand": "品牌B",
            "asset_specification": "规格B",
            "asset_type": asset_type.type_code,
            "asset_contract": contract.contract_code,
            "asset_purchase_date": "2026-01-01",
            "asset_warranty_period": 24,
            "asset_entry_date": "2026-01-02",
            "asset_storage": storage.storage_code,
            "asset_entry_person": employee.employee_jobcode,
            "asset_applicant": employee.employee_jobcode,
            "asset_manager": employee.employee_jobcode,
            "asset_using_location": "办公区B",
            "asset_description": "更新后的描述",
        }
        response = admin_authenticated_client.patch(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        asset.refresh_from_db()
        assert asset.asset_name == "更新后的资产名称"
        assert asset.asset_type_recordcode == asset_type
        assert asset.asset_contract_recordcode == contract
        assert asset.asset_storage_recordcode == storage
        assert asset.asset_entry_person_recordcode == employee
        assert asset.asset_unit == "台"
        assert asset.asset_purchase_price == Decimal("1500.00")

    def test_update_asset_put_full_form(
        self, admin_authenticated_client, asset, storage, asset_type, contract, employee
    ):
        """PUT(partial=False)全表单路径回归护栏（此前 PUT 无任何用例覆盖）"""
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        data = {
            "version": asset.version,
            "asset_name": "PUT全量更新",
            "asset_type": asset_type.type_code,
            "asset_storage": storage.storage_code,
            "asset_contract": contract.contract_code,
            "asset_entry_person": employee.employee_jobcode,
        }
        response = admin_authenticated_client.put(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        asset.refresh_from_db()
        assert asset.asset_name == "PUT全量更新"

    def test_update_asset_rejects_status_field(self, admin_authenticated_client, asset):
        """PATCH asset_current_status → 400:Serializer 未知字段拦截(状态变更只走 FSM 入口,CT-3)"""
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.patch(
            url, {"asset_current_status": "in_store", "version": asset.version}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_asset_rejects_unknown_field(self, admin_authenticated_client, asset):
        """PATCH 未知字段 → 400:StrictUnknownFieldMixin 收紧 DRF 默认静默忽略"""
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.patch(url, {"bogus_field": 1, "version": asset.version}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_asset_rejects_purchase_number_change(self, admin_authenticated_client, asset):
        """【W-3 回归·API 层】PATCH 录入倍数 → 400 FIELD_NOT_ALLOWED

        服务端禁改(ASSET_UPDATE_IMMUTABLE_FIELDS)+ 前端编辑载荷剔除 构成一对:
        任一侧单独上线都会让「整表单编辑」全线 400。
        """
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.patch(
            url, {"asset_purchase_number": 3, "version": asset.version}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["data"]["error_code"] == "FIELD_NOT_ALLOWED"
        asset.refresh_from_db()
        assert asset.asset_purchase_number == 1

    def test_create_asset_rejects_zero_purchase_number(self, admin_authenticated_client, storage, asset_type):
        """【W-4 回归】录入倍数 0 → 400(序列化层前移),而非服务层 ValueError 冒泡成 500"""
        url = reverse("assets-list")
        data = {
            "asset_name": "录入数量非法资产",
            "asset_type": asset_type.type_code,
            "asset_storage": storage.storage_code,
            "asset_purchase_price": "1000.00",
            "asset_purchase_date": "2026-01-01",
            "asset_entry_date": "2026-01-02",
            "asset_purchase_number": 0,
        }
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "asset_purchase_number" in response.data["data"]
        assert Asset.objects.filter(asset_name="录入数量非法资产").count() == 0

    def test_partial_update_asset(self, admin_authenticated_client, asset):
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        data = {"asset_name": "部分更新后的资产名称", "version": asset.version}
        response = admin_authenticated_client.patch(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK

    def test_destroy_asset(self, admin_authenticated_client, asset):
        url = reverse("assets-detail", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.delete(url)
        assert response.status_code == status.HTTP_200_OK

    def test_get_asset_by_name(self, authenticated_client, asset):
        url = reverse("assets-get-asset-by-name", kwargs={"name": asset.asset_name})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["data"]["count"] >= 1

    def test_get_asset_by_name_is_paginated(self, authenticated_client, asset):
        """【BF-139 / M-33 回归】全库唯一漏分页资产查询入口已对齐 paginate_queryset

        断言分页信封(total_pages/page/page_size)存在且 page_size 生效——
        修复前全量序列化, 传 page_size=1 不截断。
        """
        Asset.objects.create(
            asset_code="M33-P2",
            asset_name=asset.asset_name,
            asset_purchase_price=Decimal("200.00"),
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-02",
            asset_storage_recordcode=asset.asset_storage_recordcode,
            asset_type_recordcode=asset.asset_type_recordcode,
            asset_entry_person_recordcode=asset.asset_entry_person_recordcode,
            asset_current_status="in_store",
        )
        url = reverse("assets-get-asset-by-name", kwargs={"name": asset.asset_name})
        response = authenticated_client.get(url, {"page": 1, "page_size": 1})
        assert response.status_code == status.HTTP_200_OK
        data = response.data["data"]
        assert data["count"] == 2
        assert data["page_size"] == 1
        assert data["total_pages"] == 2
        assert len(data["results"]) == 1

    def test_get_asset_by_recordcode(self, authenticated_client, asset):
        url = reverse("assets-get-asset-by-recordcode", kwargs={"recordcode": asset.recordcode})
        response = authenticated_client.get(url, {"recordcode": asset.recordcode})
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["data"]) >= 1

    def test_get_asset_by_recordcode_path_only(self, authenticated_client, asset):
        """[D-5 回归护栏] 纯路径调用（无 ?recordcode=）此前被 query 读取遮蔽必 400"""
        url = reverse("assets-get-asset-by-recordcode", kwargs={"recordcode": asset.recordcode})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["data"]) >= 1

    # 注：400"缺少 recordcode 参数"分支现为防御性代码——url_path 捕获组 [^/.]+
    # 要求路径段非空，路由层无法产生空 recordcode 请求，故不设集成用例。

    def test_combine_search(self, authenticated_client, asset):
        url = reverse("assets-combine-search")
        response = authenticated_client.get(url, {"asset_name": asset.asset_name})
        assert response.status_code == status.HTTP_200_OK


@pytest.mark.django_db
class TestCombineSearchBF239View:
    """[BF-239] combine_search 端点级收口（View 白名单 + selector 转换链路）。

    红测基线：asset_storage 参数现状经白名单入 exact_filters → FieldError 500；
    __in / asset_storage_name / asset_contract_code / asset_type_category 静默丢弃。
    """

    def test_storage_param_no_longer_500(self, admin_authenticated_client, asset, storage):
        """asset_storage 有效编码：200 且只含该仓库资产（原实现必 500）"""
        url = reverse("assets-combine-search")
        response = admin_authenticated_client.get(url, {"asset_storage": storage.storage_code})
        assert response.status_code == status.HTTP_200_OK
        codes = [r["asset_code"] for r in response.data["data"]["results"]]
        assert asset.asset_code in codes

    def test_status_in_filters_excluded_statuses(self, admin_authenticated_client, asset, storage, asset_type):
        """asset_current_status__in 排除不可报废状态（报废申请表单契约）"""
        from apps.assetmanagement.tests.factories import AssetFactory

        AssetFactory(
            asset_code="A-BF239-STORED",
            asset_name="BF239在库资产",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
        )
        AssetFactory(
            asset_code="A-BF239-SCRAPPED",
            asset_name="BF239已报废资产",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="scrapped",
        )
        url = reverse("assets-combine-search")
        response = admin_authenticated_client.get(
            url,
            {"asset_current_status__in": "in_use,recycled_pending,broken,lost"},
        )
        assert response.status_code == status.HTTP_200_OK
        codes = [r["asset_code"] for r in response.data["data"]["results"]]
        assert "A-BF239-STORED" not in codes
        assert "A-BF239-SCRAPPED" not in codes

    def test_status_in_all_invalid_returns_empty(self, admin_authenticated_client, asset):
        """__in 全非法值：fail-closed 空集（不退化全量）"""
        url = reverse("assets-combine-search")
        response = admin_authenticated_client.get(url, {"asset_current_status__in": "not-a-status,also-bad"})
        assert response.status_code == status.HTTP_200_OK
        assert response.data["data"]["results"] == []

    def test_status_in_whitespace_only_not_filter(self, admin_authenticated_client, asset):
        """__in 空白：不参与过滤（与缺失同语义，非 fail-closed）"""
        url = reverse("assets-combine-search")
        response = admin_authenticated_client.get(url, {"asset_current_status__in": "  ,  "})
        assert response.status_code == status.HTTP_200_OK
        # 空白 __in 不参与过滤 → 无任何有效条件 → combine_search 空集守卫
        assert response.data["data"]["results"] == []

    def test_storage_name_fuzzy_param_consumed(self, admin_authenticated_client, asset):
        """asset_storage_name 模糊键：按仓库名称命中（原白名单静默丢弃）"""
        url = reverse("assets-combine-search")
        response = admin_authenticated_client.get(url, {"asset_storage_name": "测试仓库"})
        assert response.status_code == status.HTTP_200_OK
        codes = [r["asset_code"] for r in response.data["data"]["results"]]
        assert asset.asset_code in codes

    def test_contract_code_exact_param_consumed(self, admin_authenticated_client, asset, contract):
        """asset_contract_code 精确键：转换后命中（原白名单静默丢弃）"""
        asset.asset_contract_recordcode = contract
        asset.save(update_fields=["asset_contract_recordcode"])
        url = reverse("assets-combine-search")
        response = admin_authenticated_client.get(url, {"asset_contract_code": contract.contract_code})
        assert response.status_code == status.HTTP_200_OK
        codes = [r["asset_code"] for r in response.data["data"]["results"]]
        assert asset.asset_code in codes

    def test_type_category_param_consumed(self, admin_authenticated_client, asset):
        """5-3：asset_type_category 经 View 放行后生效（selector 已实现仅差白名单）"""
        url = reverse("assets-combine-search")
        response = admin_authenticated_client.get(url, {"asset_type_category": "AT001"})
        assert response.status_code == status.HTTP_200_OK
        codes = [r["asset_code"] for r in response.data["data"]["results"]]
        assert asset.asset_code in codes

    def test_search_assets(self, authenticated_client, asset):
        url = reverse("assets-search-assets")
        response = authenticated_client.get(url, {"keyword": asset.asset_name})
        assert response.status_code == status.HTTP_200_OK

    def test_statistics(self, authenticated_client):
        url = reverse("assets-statistics")
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0

    def test_search_available(self, authenticated_client, asset):
        url = reverse("assets-search-available")
        response = authenticated_client.get(url, {"asset_code": asset.asset_code})
        assert response.status_code == status.HTTP_200_OK

    def test_change_status(self, admin_authenticated_client, admin_auth_user, asset):
        url = reverse("assets-change-status", kwargs={"recordcode": asset.recordcode})
        data = {"status": "in_use", "description": "测试状态变更"}
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        asset.refresh_from_db()
        assert asset.asset_current_status == "in_use"
        log = (
            AssetOperationLog.objects.filter(
                asset_code=asset.asset_code,
                operation_type="state_change",
                description__contains="manual_change",
            )
            .order_by("-operation_time")
            .first()
        )
        assert log is not None
        assert log.operator_jobcode == admin_auth_user.auth_username
        assert log.operator_jobcode != str(admin_auth_user.auth_id)

    def test_change_status_requires_system_admin(self, api_client, asset, department):
        """废弃数据修复端点仅限系统管理员(BE-06):asset_admin 应 403,防权限面漂移"""
        from apps.authusermanagement.models import AuthUser
        from apps.usermanagement.models import Employee

        aa = AuthUser.objects.create_user(auth_username="aa_be06", password="p", auth_phone="13800000019")
        Employee.objects.create(
            employee_jobcode="aa_be06",
            employee_name="资产管理员",
            employee_department=department,
            role="asset_admin",
            employee_phone="13800000119",
        )
        manager = Employee.objects.create(
            employee_jobcode="mgr_be06",
            employee_name="部门保管人",
            employee_department=department,
            employee_phone="13800000129",
        )
        asset.asset_manager_recordcode = manager
        asset.save(update_fields=["asset_manager_recordcode"])
        api_client.force_authenticate(user=aa)
        url = reverse("assets-change-status", kwargs={"recordcode": asset.recordcode})
        resp = api_client.post(url, {"status": "in_use", "description": "越权尝试"}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_change_status_empty_description_rejected(self, admin_authenticated_client, asset):
        """【BF-108 / AUD-05】数据修复必填 description: 缺失或空串 → 400"""
        url = reverse("assets-change-status", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.post(url, {"status": "in_use"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_change_status_blank_description_rejected(self, admin_authenticated_client, asset):
        """【BF-108 / AUD-05】纯空格视为空(校验前 strip), → 400"""
        url = reverse("assets-change-status", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.post(url, {"status": "in_use", "description": "   "}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_change_status_reason_recorded_in_operation_log(self, admin_authenticated_client, asset):
        """【BF-108】description 透传至操作日志: 尾部子句含所填原因"""
        url = reverse("assets-change-status", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.post(
            url, {"status": "broken", "description": "BF-108 数据修复补录"}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        log = (
            AssetOperationLog.objects.filter(asset_code=asset.asset_code, operation_type="state_change")
            .order_by("-operation_time")
            .first()
        )
        assert log is not None
        assert log.description.endswith("原因: BF-108 数据修复补录")
        assert "触发: manual_change" in log.description

    def test_change_status_damaged_blocked_when_pending_order(self, admin_authenticated_client, damaged_asset, asset):
        """【M-11 锚】存在待审批待报废单时,damaged 出边一律 400(防孤儿单据,用户拍板全出边拦截)"""
        from apps.assetmanagement.models import DamagedAsset

        assert DamagedAsset.objects.filter(asset_recordcode=asset).count() == 1
        url = reverse("assets-change-status", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.post(
            url, {"status": "in_use", "description": "M-11 待审批单在途拦截"}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["code"] != 0
        assert response.data["data"]["error_code"] == "ACTIVE_SCRAP_ORDER_EXISTS"
        asset.refresh_from_db()
        assert asset.asset_current_status == "damaged"

    def test_change_status_damaged_to_in_use_no_child_record(self, admin_authenticated_client, damaged_asset, asset):
        """【AUD-05 副作用文档锚】damaged→in_use 业务不可达态: 200 但不建/不改子记录

        M-11 前置: 单据已闭环(驳回)后 manual 出边放行;待审批在途由上一用例拦截。
        """
        from apps.assetmanagement.models import DamagedAsset

        assert DamagedAsset.objects.filter(asset_recordcode=asset).count() == 1
        damaged_asset.approval_status = DamagedAsset.ApprovalStatus.REJECTED
        damaged_asset.save()
        original_status = DamagedAsset.objects.get(asset_recordcode=asset).original_status
        url = reverse("assets-change-status", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.post(
            url, {"status": "in_use", "description": "BF-108 修复不可达态样本"}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        asset.refresh_from_db()
        assert asset.asset_current_status == "in_use"
        assert DamagedAsset.objects.filter(asset_recordcode=asset).count() == 1
        assert DamagedAsset.objects.get(asset_recordcode=asset).original_status == original_status

    def test_change_outasset_employee(self, admin_authenticated_client, asset, employee):
        url = reverse("assets-change-outasset-employee", kwargs={"recordcode": asset.recordcode})
        # jobcode→recordcode 映射: 传 Employee.employee_jobcode, 落库 FK 应为 Employee 实例
        data = {"applicant_jobcode": employee.employee_jobcode, "manager_jobcode": employee.employee_jobcode}
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        asset.refresh_from_db()
        assert asset.asset_applicant_recordcode == employee
        assert asset.asset_manager_recordcode == employee

    def test_combined_details(self, authenticated_client, asset):
        url = reverse("assets-combined-details")
        response = authenticated_client.get(url, {"asset_code": asset.asset_code})
        assert response.status_code == status.HTTP_200_OK

    def test_contract_by_asset(self, authenticated_client, asset, contract):
        asset.asset_contract_recordcode = contract
        asset.save(update_fields=["asset_contract_recordcode"])
        url = reverse("assets-contract-by-asset", kwargs={"asset_code": asset.asset_code})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["data"]["contract_code"] == contract.contract_code

    def test_batch_create(self, admin_authenticated_client, storage, asset_type):
        url = reverse("assets-batch-create")
        data = {
            "items": [
                {
                    "asset_name": "批量资产1",
                    "asset_purchase_price": "1000.00",
                    "asset_purchase_date": "2024-01-01",
                    "asset_entry_date": "2024-01-15",
                    "asset_storage": storage.storage_code,
                    "asset_type": asset_type.type_code,
                    "asset_current_status": "in_store",
                },
            ]
        }
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["data"]["success_count"] == 1

    def test_batch_delete(self, admin_authenticated_client, asset):
        url = reverse("assets-batch-delete")
        data = {"ids": [asset.asset_code]}
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["data"]["success_count"] == 1

    def test_mark_broken(self, admin_authenticated_client, asset):
        url = reverse("assets-mark-broken", kwargs={"recordcode": asset.recordcode})
        data = {"broken_reason": "测试损坏原因", "broken_description": "测试损坏描述"}
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0

    def test_mark_lost(self, admin_authenticated_client, asset):
        url = reverse("assets-mark-lost", kwargs={"recordcode": asset.recordcode})
        data = {
            "lost_reason": "测试遗失原因",
            "last_known_location": "测试最后已知位置",
            "lost_description": "测试遗失描述",
        }
        response = admin_authenticated_client.post(url, data, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0

    def test_found_and_return(self, admin_authenticated_client, asset):
        url = reverse("assets-found-and-return", kwargs={"recordcode": asset.recordcode})
        data = {"found_location": "测试找回位置", "found_description": "测试找回描述"}
        response = admin_authenticated_client.post(url, data, format="json")
        # Asset is in_store, not lost → Service 抛 AppValidationError(NO_LOST_RECORD) → 400
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "无遗失记录" in response.data["message"]

    def test_repair(self, admin_authenticated_client, asset):
        url = reverse("assets-repair", kwargs={"recordcode": asset.recordcode})
        data = {"repair_reason": "测试维修原因", "repair_date": "2024-08-01", "repair_description": "测试维修描述"}
        response = admin_authenticated_client.post(url, data, format="json")
        # Asset is in_store, not broken — service raises AppValidationError → 400
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_repair_done(self, admin_authenticated_client, asset):
        url = reverse("assets-repair-done", kwargs={"recordcode": asset.recordcode})
        data = {"actual_return_date": "2024-08-15", "physical_grade_after": "good"}
        response = admin_authenticated_client.post(url, data, format="json")
        # Asset is in_store, not repairing — service raises AppValidationError → 400
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_repair_failed(self, admin_authenticated_client, asset):
        url = reverse("assets-repair-failed", kwargs={"recordcode": asset.recordcode})
        response = admin_authenticated_client.post(url, format="json")
        # Asset is in_store, not repairing — service raises AppValidationError → 400
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_status_log(self, authenticated_client, asset):
        url = reverse("assets-status-log", kwargs={"recordcode": asset.recordcode})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert "data" in response.json()
        assert isinstance(response.json()["data"], list)

    def test_qr_code_image(self, authenticated_client, asset):
        url = reverse("assets-qr-code-image", kwargs={"recordcode": asset.recordcode})
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == "image/png"


@pytest.mark.django_db
class TestMarkBrokenLostRBAC:
    """mark-broken / mark-lost 角色矩阵(F-P1-1):regular/auditor 403,asset_admin 200"""

    @staticmethod
    def _make_role_user(jobcode: str, role: str, department, phone: str):
        from apps.authusermanagement.models import AuthUser
        from apps.usermanagement.models import Employee
        from core.tests import TEST_PASSWORD

        AuthUser.objects.create_user(auth_username=jobcode, password=TEST_PASSWORD, auth_phone=phone[:-1] + "1")
        Employee.objects.create(
            employee_jobcode=jobcode,
            employee_name=jobcode,
            employee_department=department,
            role=role,
            employee_phone=phone,
        )
        return AuthUser.objects.get(auth_username=jobcode)

    def test_mark_broken_denied_for_regular_user(self, api_client, asset, department):
        """regular_user 对本部门资产标记损坏 → 403(矩阵 :141 regular ❌)"""
        from apps.usermanagement.models import Employee

        user = self._make_role_user("mk_ru", "regular_user", department, "13800000201")
        manager = Employee.objects.create(
            employee_jobcode="mk_ru_mgr",
            employee_name="保管人",
            employee_department=department,
            employee_phone="13800000211",
        )
        asset.asset_manager_recordcode = manager
        asset.save(update_fields=["asset_manager_recordcode"])
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-broken", kwargs={"recordcode": asset.recordcode})
        resp = api_client.post(url, {"broken_reason": "越权", "broken_description": "x"}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_mark_lost_denied_for_regular_user(self, api_client, asset, department):
        """regular_user 对本部门资产标记遗失 → 403(矩阵 :141 regular ❌)"""
        user = self._make_role_user("mk_ru2", "regular_user", department, "13800000202")
        from apps.usermanagement.models import Employee

        manager = Employee.objects.create(
            employee_jobcode="mk_ru2_mgr",
            employee_name="保管人2",
            employee_department=department,
            employee_phone="13800000212",
        )
        asset.asset_manager_recordcode = manager
        asset.save(update_fields=["asset_manager_recordcode"])
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-lost", kwargs={"recordcode": asset.recordcode})
        resp = api_client.post(
            url,
            {"lost_reason": "越权", "last_known_location": "x", "lost_description": "y"},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_mark_broken_denied_for_auditor(self, api_client, asset, department):
        """auditor 标记损坏 → 403(矩阵 :141 auditor ❌)"""
        user = self._make_role_user("mk_au", "auditor", department, "13800000203")
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-broken", kwargs={"recordcode": asset.recordcode})
        resp = api_client.post(url, {"broken_reason": "越权", "broken_description": "x"}, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_mark_lost_denied_for_auditor(self, api_client, asset, department):
        """auditor 标记遗失 → 403(矩阵 :141 auditor ❌)"""
        user = self._make_role_user("mk_au2", "auditor", department, "13800000204")
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-lost", kwargs={"recordcode": asset.recordcode})
        resp = api_client.post(
            url,
            {"lost_reason": "越权", "last_known_location": "x", "lost_description": "y"},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_mark_broken_allowed_for_asset_admin(self, api_client, asset, department):
        """asset_admin 对本部门资产标记损坏 → 200(矩阵 :141 asset_admin ✅)"""
        user = self._make_role_user("mk_aa", "asset_admin", department, "13800000205")
        from apps.usermanagement.models import Employee

        manager = Employee.objects.create(
            employee_jobcode="mk_aa_mgr",
            employee_name="保管人3",
            employee_department=department,
            employee_phone="13800000213",
        )
        asset.asset_manager_recordcode = manager
        asset.save(update_fields=["asset_manager_recordcode"])
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-broken", kwargs={"recordcode": asset.recordcode})
        resp = api_client.post(url, {"broken_reason": "正常损坏", "broken_description": "硬件故障"}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["code"] == 0

    def test_mark_lost_allowed_for_asset_admin(self, api_client, asset, department):
        """asset_admin 对本部门资产标记遗失 → 200(矩阵 :141 asset_admin ✅)"""
        user = self._make_role_user("mk_aa2", "asset_admin", department, "13800000206")
        from apps.usermanagement.models import Employee

        manager = Employee.objects.create(
            employee_jobcode="mk_aa2_mgr",
            employee_name="保管人4",
            employee_department=department,
            employee_phone="13800000214",
        )
        asset.asset_manager_recordcode = manager
        asset.save(update_fields=["asset_manager_recordcode"])
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-lost", kwargs={"recordcode": asset.recordcode})
        resp = api_client.post(
            url,
            {"lost_reason": "正常遗失", "last_known_location": "仓库", "lost_description": "丢失"},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["code"] == 0

    def test_mark_broken_passes_user_to_service(self, api_client, asset, department):
        """BF-250 发现 5: mark_broken View 调用必须透传 user=request.user(BEQ-02 行级校验)。

        补丁前 kwargs 无 user → 红; 补丁后 spy.call_args.kwargs["user"] is user → 绿。
        force_authenticate(user=user) 下 View 的 request.user 与 user 为同一实例。
        """
        user = self._make_role_user("mk_bu", "asset_admin", department, "13800000207")
        from apps.usermanagement.models import Employee

        manager = Employee.objects.create(
            employee_jobcode="mk_bu_mgr",
            employee_name="保管人5",
            employee_department=department,
            employee_phone="13800000217",
        )
        asset.asset_manager_recordcode = manager
        asset.save(update_fields=["asset_manager_recordcode"])
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-broken", kwargs={"recordcode": asset.recordcode})
        with mock.patch.object(AssetService, "mark_asset_broken", wraps=AssetService.mark_asset_broken) as spy:
            resp = api_client.post(url, {"broken_reason": "透传校验", "broken_description": "x"}, format="json")
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["code"] == 0
        assert "user" in spy.call_args.kwargs, (
            "mark_broken View 调用未透传 user —— Service 层 BEQ-02 行级校验被跳过(BF-250 发现 5)。"
        )
        assert spy.call_args.kwargs["user"] is user

    def test_mark_lost_passes_user_to_service(self, api_client, asset, department):
        """BF-250 发现 5: mark_lost View 调用必须透传 user=request.user(BEQ-02 行级校验)。"""
        user = self._make_role_user("mk_lu", "asset_admin", department, "13800000208")
        from apps.usermanagement.models import Employee

        manager = Employee.objects.create(
            employee_jobcode="mk_lu_mgr",
            employee_name="保管人6",
            employee_department=department,
            employee_phone="13800000218",
        )
        asset.asset_manager_recordcode = manager
        asset.save(update_fields=["asset_manager_recordcode"])
        api_client.force_authenticate(user=user)
        url = reverse("assets-mark-lost", kwargs={"recordcode": asset.recordcode})
        with mock.patch.object(AssetService, "mark_asset_lost", wraps=AssetService.mark_asset_lost) as spy:
            resp = api_client.post(
                url,
                {"lost_reason": "透传校验", "last_known_location": "x", "lost_description": "y"},
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert resp.data["code"] == 0
        assert "user" in spy.call_args.kwargs, (
            "mark_lost View 调用未透传 user —— Service 层 BEQ-02 行级校验被跳过(BF-250 发现 5)。"
        )
        assert spy.call_args.kwargs["user"] is user
