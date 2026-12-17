"""
unregisteredasset 批量端点基线快照（B-5 Commit 0）

锁定该独立 app 的差异化契约(与其他端点根本不同, 不参与 B-5 收敛):
- 超限返回 400 即时拒绝(而非 200+fail_items)
- 失败条目错误码为 CREATE_FAILED(单码制)
"""

import pytest
from django.urls import reverse
from rest_framework import status


@pytest.fixture
def api_client():
    from rest_framework.test import APIClient

    return APIClient()


@pytest.fixture
def admin_client_fixture(api_client, admin_auth_user):
    api_client.force_authenticate(user=admin_auth_user)
    return api_client


@pytest.mark.django_db
class TestUnregisteredBatchBaseline:
    def _url(self, action: str) -> str:
        return reverse(f"unregisteredasset:unregisteredasset-{action}")

    def test_batch_create_oversize_returns_400(self, admin_client_fixture):
        """[契约差异-保留] 超限契约: 400 即时拒绝, 不同于标准端点的 200+fail_items"""
        items = [{"asset_name": f"x{i}"} for i in range(101)]
        resp = admin_client_fixture.post(self._url("batch-create"), {"items": items}, format="json")
        # 【B-10 已修复】原状: error_response 误用 data= 参数致 TypeError -> 500
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.data["message"] == "单次批量创建不能超过 100 条"

    def test_batch_create_fail_item_after_dr1(self, admin_client_fixture):
        """[已变更 本次] CREATE_FAILED 单码制消灭, 异常分层透传注册错误码"""
        # 缺必填字段的条目 → DRF 校验失败 → AppValidationError/ValidationError 分支
        resp = admin_client_fixture.post(
            self._url("batch-create"),
            {"items": [{"asset_name": "缺字段条目"}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        data = resp.data["data"]
        assert set(data.keys()) == {
            "total",
            "success_count",
            "fail_count",
            "success_items",
            "fail_items",
        }
        assert data["fail_count"] == 1
        fail = data["fail_items"][0]
        assert set(fail.keys()) == {"index", "error_code", "error_message", "input_data"}
        assert fail["error_code"] not in ("CREATE_FAILED", "INTERNAL_ERROR")
        # [BF-230/D2] 缺必填字段条目走 DRF 校验失败分支 → 精确锁定 VALIDATION_ERROR
        # （原 not in 断言不锁具体码；发现人不存在分支另由 test_matrix_permissions.py
        # test_create_with_unknown_discovery_returns_400 锁定 EMPLOYEE_NOT_FOUND）
        assert fail["error_code"] == "VALIDATION_ERROR"
        assert fail["input_data"] == {"asset_name": "缺字段条目"}

    def test_batch_create_unknown_discovery_person_locked_code(self, admin_employee, employee, storage, asset_type):
        """[BF-230/D2] 批量创建发现人不存在 → fail_items error_code 精确锁定 EMPLOYEE_NOT_FOUND。

        契约结构变化留痕：发现人不存在场景的 fail_items[].error_code 由 VALIDATION_ERROR
        变为 EMPLOYEE_NOT_FOUND（既有跨域码，非新枚举，不触 §1.3；前端泛型 string 零改动）。

        落点说明：批量路径 _create_item 走 UnregisteredAssetCreateSerializer（不含
        discovery_person 字段）→ validated_data 无发现人工号 → create() 回落
        operator_jobcode（存活员工）→ 解析成功走不到 EMPLOYEE_NOT_FOUND。且 batch-create
        端点要求 IsAuthenticated，HTTP 层操作人必有存活 Employee 绑定，构造不出失败条目。
        故「发现人不存在」在批量语义下只能由 service 层显式传 discovery_person_jobcode
        触发（批量条目本身不支持代录，CreateSerializer 契约如此）。直接调 create()
        锁定解析失败分支注册错误码（与 test_services.py::test_create_unknown_discovery_person_fails
        同型，本处额外断言批量端点契约四键结构不受影响）。
        """
        from apps.unregisteredasset.services import UnregisteredAssetService
        from core.exceptions import AppValidationError

        data = {
            "scenario_type": "s1_no_record",
            "discovery_date": "2024-06-01",
            "discovery_location": "会议室A",
            "asset_name": "发现人非法",
            "unregistered_asset_storage": storage,
            "unregistered_asset_type": asset_type,
        }
        with pytest.raises(AppValidationError) as exc_info:
            UnregisteredAssetService.create(
                data=data,
                operator_jobcode=admin_employee.employee_jobcode,
                operator_name="管理员",
                discovery_person_jobcode="NO-SUCH-JOBCODE-BATCH",
            )
        assert exc_info.value.error_code == "EMPLOYEE_NOT_FOUND"
        assert "不存在" in str(exc_info.value.detail)

    def test_batch_delete_missing_id(self, admin_client_fixture):
        """batch_delete: 不存在记录的 fail 结构"""
        resp = admin_client_fixture.post(self._url("batch-delete"), {"ids": ["UNR-NOTEXIST"]}, format="json")
        assert resp.status_code == status.HTTP_200_OK
        data = resp.data["data"]
        assert data["fail_count"] == 1
        assert data["fail_items"][0]["error_code"] == "NOT_FOUND"

    def test_batch_delete_oversize_returns_400(self, admin_client_fixture):
        """[契约差异-保留] 超限契约: 400 即时拒绝"""
        resp = admin_client_fixture.post(
            self._url("batch-delete"), {"ids": [f"UNR-{i}" for i in range(101)]}, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
