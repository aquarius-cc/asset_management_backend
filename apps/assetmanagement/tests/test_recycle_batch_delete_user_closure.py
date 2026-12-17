"""B-14 批量删除 user 透传与校验位置收口红测(规则 B14, backend-business-rules.md:237)。

覆盖 PR1 八步的测试锚(CT-4 先红后绿):
- 签名: batch_delete_recycle_asset 的 user 为 kw-only 必填(不传/位置传均 TypeError)
- HTTP spy: destroy/cancel_recycle 透传 user=request.user(用请求者可见记录, 使请求穿过 get_object)
- 锁序: _ensure_recycle_visible 在 Asset 行锁之后执行(消除 check-then-lock 窗口)
- no-skip: 防回归护栏(传 user 时 helper 必被调用; 省去 user 由签名红测覆盖)
- 跨部门 404: 纯回归护栏(get_object 已过滤, 修复前后都 404)
- 回归四组: NOT_FOUND / 批量上限 / 审计触发词 / 成功恢复(由既有套件覆盖, 此处不重复)
"""

import inspect
from typing import Any

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.assetmanagement.models import Asset, OutAsset, RecycleAsset
from apps.assetmanagement.services import recycle_asset_service
from apps.assetmanagement.services.recycle_asset_service import RecycleAssetService
from apps.assetmanagement.views import recycle_asset_view


SERVICE_MODULE = "apps.assetmanagement.services.recycle_asset_service"


@pytest.mark.django_db
class TestBatchDeleteSignature:
    """① 签名红测: user 必须 kw-only 必填"""

    def test_user_keyword_only_required(self) -> None:
        sig = inspect.signature(RecycleAssetService.batch_delete_recycle_asset)
        user_param = sig.parameters["user"]
        assert user_param.kind == inspect.Parameter.KEYWORD_ONLY
        assert user_param.default is inspect.Parameter.empty

    def test_missing_user_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            RecycleAssetService.batch_delete_recycle_asset(["RC-X"])

    def test_positional_user_rejected(self) -> None:
        """第 4 位置传值被拒(kw-only 防位置错传)"""
        with pytest.raises(TypeError):
            RecycleAssetService.batch_delete_recycle_asset(["RC-X"], None, None, object())


@pytest.mark.django_db
class TestBatchDeleteUserPassthrough:
    """② HTTP spy 红测: 视图透传 user=request.user

    用 superuser(admin_auth_user, dept_codes=None 不过滤)+ 共享 recycle_asset
    (asset 挂 entry_person=D001, superuser 可见)——使请求穿过 get_object 抵达 _delete_one,
    spy 才能捕获 user 实参。修复前视图未透传 → user 缺失/None(红); 修复后透传(绿)。
    不可用 recycle_b+admin_a(跨部门): get_object 在到达 Service 前即 404, spy 永不触发。
    """

    def test_destroy_passes_request_user(self, api_client: APIClient, admin_auth_user, recycle_asset) -> None:
        # 共享 recycle_asset 的资产状态为 in_store(conftest:132), 置为 recycled_pending 才能过 :394 状态校验
        asset = recycle_asset.asset_recordcode
        asset.asset_current_status = "recycled_pending"
        asset.save(update_fields=["asset_current_status", "updated_at"])
        api_client.force_authenticate(user=admin_auth_user)
        url = reverse("recycle-assets-detail", kwargs={"recordcode": recycle_asset.recordcode})
        with pytest.MonkeyPatch.context() as mp:
            captured: list[Any] = []
            real = RecycleAssetService.batch_delete_recycle_asset

            def spy(*args: Any, **kwargs: Any) -> Any:
                captured.append(kwargs.get("user"))
                return real(*args, **kwargs)

            # 视图是直接导入类对象(from ...services import RecycleAssetService), 须 patch 视图模块的引用
            mp.setattr(
                recycle_asset_view,
                "RecycleAssetService",
                type("S", (), {"batch_delete_recycle_asset": staticmethod(spy)}),
            )
            resp = api_client.delete(url)
        assert resp.status_code == status.HTTP_200_OK
        assert captured and captured[0] is admin_auth_user

    def test_cancel_passes_request_user(self, api_client: APIClient, admin_auth_user, recycle_asset) -> None:
        # 共享 recycle_asset 的资产状态为 in_store(conftest:132), 置为 recycled_pending 才能过 :394 状态校验
        asset = recycle_asset.asset_recordcode
        asset.asset_current_status = "recycled_pending"
        asset.save(update_fields=["asset_current_status", "updated_at"])
        api_client.force_authenticate(user=admin_auth_user)
        url = reverse("recycle-assets-cancel-recycle", kwargs={"recordcode": recycle_asset.recordcode})
        with pytest.MonkeyPatch.context() as mp:
            captured: list[Any] = []
            real = RecycleAssetService.batch_delete_recycle_asset

            def spy(*args: Any, **kwargs: Any) -> Any:
                captured.append(kwargs.get("user"))
                return real(*args, **kwargs)

            # 视图是直接导入类对象(from ...services import RecycleAssetService), 须 patch 视图模块的引用
            mp.setattr(
                recycle_asset_view,
                "RecycleAssetService",
                type("S", (), {"batch_delete_recycle_asset": staticmethod(spy)}),
            )
            resp = api_client.post(url, format="json")
        assert resp.status_code == status.HTTP_200_OK
        assert captured and captured[0] is admin_auth_user


@pytest.mark.django_db
class TestBatchDeleteLockOrder:
    """③ 锁序红测: _ensure_recycle_visible 在 Asset 行锁之后执行

    用 _RecordingAsset 代理 patch 模块级 Asset(recycle_asset_service.py:13 导入):
    只拦 objects.select_for_update 记 events, __getattr__ 透传 Asset.AssetStatus
    防污染 :394 状态比较。勿整体 patch Asset 符号、勿 patch 共享 manager 实例。
    断言 events == ["lock", "check"](修复前 ["check", "lock"] 红; 搬移后绿)。
    """

    def test_visibility_check_after_asset_lock(self, recycle_asset, full_scope_user) -> None:
        # 共享 recycle_asset 的资产状态为 in_store(conftest:132), 置为 recycled_pending 才能过 :394 状态校验
        asset = recycle_asset.asset_recordcode
        asset.asset_current_status = "recycled_pending"
        asset.save(update_fields=["asset_current_status", "updated_at"])
        events: list[str] = []
        real_manager = Asset.objects

        class _RecordingManager:
            def __getattr__(self, name: str) -> Any:
                attr = getattr(real_manager, name)
                if name != "select_for_update":
                    return attr

                def _sw(*a: Any, **k: Any) -> Any:
                    events.append("lock")
                    return attr(*a, **k)

                return _sw

        class _RecordingAsset:
            objects = _RecordingManager()

            def __getattr__(self, name: str) -> Any:
                return getattr(Asset, name)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(recycle_asset_service, "Asset", _RecordingAsset())
            real_check = recycle_asset_service._ensure_recycle_visible

            def check_spy(*a: Any, **k: Any) -> Any:
                events.append("check")
                return real_check(*a, **k)

            mp.setattr(recycle_asset_service, "_ensure_recycle_visible", check_spy)
            result = RecycleAssetService.batch_delete_recycle_asset([recycle_asset.recordcode], user=full_scope_user)

        assert result["success_count"] == 1
        assert events == ["lock", "check"], f"校验应在 Asset 行锁之后, 实际顺序: {events}"


@pytest.mark.django_db
class TestBatchDeleteNoSkipGuard:
    """④ no-skip 防回归护栏(非红测): 传 user 时 helper 必被调用

    传入 user 时 helper 修复前后都会被调用(两边都绿); "省去 user" 的行为
    由 TestBatchDeleteSignature 的 TypeError 覆盖, 无需本组承担红测职责。
    """

    def test_helper_invoked_with_user(self, recycle_asset, full_scope_user) -> None:
        # 共享 recycle_asset 的资产状态为 in_store(conftest:132), 置为 recycled_pending 才能过 :394 状态校验
        asset = recycle_asset.asset_recordcode
        asset.asset_current_status = "recycled_pending"
        asset.save(update_fields=["asset_current_status", "updated_at"])
        calls: list[str] = []
        real_check = recycle_asset_service._ensure_recycle_visible

        def spy(*a: Any, **k: Any) -> Any:
            calls.append(a[1] if len(a) > 1 else k.get("record_code"))
            return real_check(*a, **k)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(recycle_asset_service, "_ensure_recycle_visible", spy)
            result = RecycleAssetService.batch_delete_recycle_asset([recycle_asset.recordcode], user=full_scope_user)
        assert result["success_count"] == 1
        assert calls == [recycle_asset.recordcode]


@pytest.mark.django_db
class TestCrossDeptDestroyCancel404:
    """⑤ 跨部门 404 纯回归护栏(get_object 已过滤, 修复前后都 404)

    跨部门访问 recycle_b 在 get_object() 即 404, 记录仍在。
    此组非红测(修复前后都通过), 仅作回归护栏防 get_object 作用域被误删。
    """

    @pytest.fixture
    def dept_a(self, db: Any) -> Any:
        from apps.usermanagement.models import Department

        return Department.objects.create(department_code="D-BC-A", department_name="收口部门A")

    @pytest.fixture
    def dept_b(self, db: Any) -> Any:
        from apps.usermanagement.models import Department

        return Department.objects.create(department_code="D-BC-B", department_name="收口部门B")

    @pytest.fixture
    def admin_a(self, db: Any, dept_a: Any) -> Any:
        from apps.authusermanagement.models import AuthUser
        from apps.usermanagement.models import Employee

        Employee.objects.create(
            employee_jobcode="EMP-BC-A",
            employee_name="甲",
            employee_department=dept_a,
            employee_phone="13800002201",
            role="asset_admin",
        )
        return AuthUser.objects.create_user(auth_username="EMP-BC-A", password="p", auth_phone="13800002201")

    @pytest.fixture
    def emp_b(self, db: Any, dept_b: Any) -> Any:
        from apps.usermanagement.models import Employee

        return Employee.objects.create(
            employee_jobcode="EMP-BC-B",
            employee_name="乙",
            employee_department=dept_b,
            employee_phone="13800002202",
            role="asset_admin",
        )

    @pytest.fixture
    def asset_b(self, db: Any, storage, asset_type, emp_b) -> Any:
        return Asset.objects.create(
            asset_code="A-BC-002",
            asset_name="资产-BC-002",
            asset_purchase_price=1000.0,
            asset_purchase_date="2024-01-01",
            asset_entry_date="2024-01-15",
            asset_storage_recordcode=storage,
            asset_type_recordcode=asset_type,
            asset_current_status="in_store",
            asset_manager_recordcode=emp_b,
        )

    @pytest.fixture
    def outasset_b(self, db: Any, asset_b: Any) -> Any:
        return OutAsset.objects.create(asset_recordcode=asset_b, outasset_date="2024-01-01")

    @pytest.fixture
    def recycle_b(self, db: Any, asset_b: Any, outasset_b: Any, emp_b) -> Any:
        asset_b.asset_current_status = "recycled_pending"
        asset_b.save(update_fields=["asset_current_status", "updated_at"])
        return RecycleAsset.objects.create(
            asset_recordcode=asset_b,
            outasset_recordcode=outasset_b,
            recycle_asset_date="2024-02-01",
            operator_employee=emp_b,
        )

    def test_cross_dept_destroy_404(self, api_client: APIClient, admin_a, recycle_b) -> None:
        api_client.force_authenticate(user=admin_a)
        url = reverse("recycle-assets-detail", kwargs={"recordcode": recycle_b.recordcode})
        resp = api_client.delete(url)
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert RecycleAsset.objects.filter(recordcode=recycle_b.recordcode).exists()

    def test_cross_dept_cancel_404(self, api_client: APIClient, admin_a, recycle_b) -> None:
        api_client.force_authenticate(user=admin_a)
        url = reverse("recycle-assets-cancel-recycle", kwargs={"recordcode": recycle_b.recordcode})
        resp = api_client.post(url, format="json")
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert RecycleAsset.objects.filter(recordcode=recycle_b.recordcode).exists()
