"""
AssetOperationLog logging_id 功能测试

测试范围:
1. logging_id 自动生成
2. logging_id 格式正确性
3. logging_id 唯一性约束
4. 服务层根据 logging_id 查询
5. API 接口根据 logging_id 查询
"""

import re

import pytest
from django.db import IntegrityError
from rest_framework.test import APIClient

from apps.assetmanagement.models import AssetOperationLog
from apps.assetmanagement.operation_log_filters import InvalidOperationLogFilters, parse_operation_log_filters
from apps.assetmanagement.services.operation_log_service import OperationLogQueryService
from core.tests import TEST_PASSWORD


@pytest.mark.django_db
class TestLoggingIdGeneration:
    """logging_id 自动生成测试"""

    def test_logging_id_auto_generated_on_create(self):
        """创建记录时应自动生成 logging_id"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试日志")
        assert log.logging_id is not None
        assert len(log.logging_id) > 0

    def test_logging_id_starts_with_operation_type(self):
        """logging_id 应以 operation_type 开头"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="out", description="测试出库")
        assert log.logging_id.startswith("out-Log-")

    def test_logging_id_contains_date(self):
        """logging_id 应包含操作日期(YYYYMMDD 格式)"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试日期")
        date_str = log.operation_time.strftime("%Y%m%d")
        assert date_str in log.logging_id

    def test_logging_id_has_random_suffix(self):
        """logging_id 应包含8位随机字符后缀"""
        log = AssetOperationLog.objects.create(
            asset_code="TEST001", operation_type="create", description="测试随机字符"
        )
        # 格式: {operation_type}-Log-{YYYYMMDD}-{8位随机字符}
        suffix = log.logging_id.split("-")[-1]
        assert len(suffix) == 8
        assert re.match(r"^[A-Z0-9]+$", suffix)


@pytest.mark.django_db
class TestLoggingIdFormat:
    """logging_id 格式正确性测试"""

    def test_create_format(self):
        """create 操作的 logging_id 格式"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试格式")
        pattern = r"^create-Log-\d{8}-[A-Z0-9]{8}$"
        assert re.match(pattern, log.logging_id)

    def test_out_format(self):
        """out 操作的 logging_id 格式"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="out", description="测试格式")
        pattern = r"^out-Log-\d{8}-[A-Z0-9]{8}$"
        assert re.match(pattern, log.logging_id)

    def test_recycle_format(self):
        """recycle 操作的 logging_id 格式"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="recycle", description="测试格式")
        pattern = r"^recycle-Log-\d{8}-[A-Z0-9]{8}$"
        assert re.match(pattern, log.logging_id)

    def test_total_length(self):
        """logging_id 总长度应在合理范围内"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试长度")
        # create(6) + -Log-(5) + YYYYMMDD(8) + -(1) + random(8) = 28
        assert len(log.logging_id) == 28


@pytest.mark.django_db
class TestLoggingIdUniqueness:
    """logging_id 唯一性测试"""

    def test_duplicate_logging_id_raises_error(self):
        """重复的 logging_id 应抛出 IntegrityError"""
        log1 = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试1")

        with pytest.raises(IntegrityError):
            AssetOperationLog.objects.create(
                asset_code="TEST002",
                operation_type="create",
                description="测试2",
                logging_id=log1.logging_id,  # 手动设置重复值
            )

    def test_two_records_have_different_logging_ids(self):
        """两条记录应生成不同的 logging_id"""
        log1 = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试1")
        log2 = AssetOperationLog.objects.create(asset_code="TEST002", operation_type="create", description="测试2")
        assert log1.logging_id != log2.logging_id


@pytest.mark.django_db
class TestGetByLoggingIdService:
    """服务层根据 logging_id 查询测试"""

    @pytest.fixture
    def query_admin(self, db):
        """superuser:部门范围 None(不过滤,AUD-21 后无 Employee 已收紧为空集)"""
        from apps.authusermanagement.models import AuthUser

        return AuthUser.objects.create_superuser(auth_username="testuser", password=TEST_PASSWORD)

    def test_existing_logging_id(self, query_admin):
        """查询存在的 logging_id 应返回记录"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试")
        result = OperationLogQueryService.get_operation_log_by_logging_id(query_admin, log.logging_id)
        assert result is not None
        assert result.id == log.id

    def test_nonexistent_logging_id(self, query_admin):
        """查询不存在的 logging_id 应返回 None"""
        result = OperationLogQueryService.get_operation_log_by_logging_id(
            query_admin, "nonexistent-Log-20250123-A1B2C3D4"
        )
        assert result is None


@pytest.mark.django_db
class TestGetByLoggingIdAPI:
    """API 接口根据 logging_id 查询测试"""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        """创建 superuser 并强制认证(AUD-21 后无 Employee 收紧为空集,须不限制主体)"""
        from apps.authusermanagement.models import AuthUser

        self.user = AuthUser.objects.create_superuser(auth_username="testuser", password=TEST_PASSWORD)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_api_returns_record(self):
        """API 应返回匹配的记录"""
        log = AssetOperationLog.objects.create(asset_code="TEST001", operation_type="create", description="测试")
        url = f"/api/v1/assets/operation-logs/by-logging-id/{log.logging_id}/"
        response = self.client.get(url)

        assert response.status_code == 200
        assert response.data["code"] == 0
        assert response.data["data"]["logging_id"] == log.logging_id

    def test_api_returns_404_for_nonexistent(self):
        """API 对不存在的 logging_id 应返回 404"""
        url = "/api/v1/assets/operation-logs/by-logging-id/nonexistent-Log-20250123-A1B2C3D4/"
        response = self.client.get(url)

        assert response.status_code == 404
        assert response.data["code"] == 404


# ==================== P3-10 days 上下界与互斥 ====================


class TestOperationLogDaysFilter:
    """P3-10: parse_operation_log_filters days 钳位与互斥（过滤层直断言，无 DB）。

    【行为变更锚】原实现 days 无上界（int(days) 直减 → 超大值 timedelta
    OverflowError → 500）且 days 与日期范围并用时 days 静默优先（日期范围
    被忽略）。现收敛 core.audit_log_filters.parse_days（DR-1 单源）+ 互斥
    前置校验，越界/非整数/并用一律 400 精确文案。
    """

    @pytest.mark.parametrize("days", ["-1", "0", "366", "1" + "0" * 100])
    def test_days_out_of_range_raises(self, days):
        """days 越界（负/零/超上界/超大值）→ InvalidOperationLogFilters 精确文案。"""
        with pytest.raises(InvalidOperationLogFilters) as exc_info:
            parse_operation_log_filters({"days": days})
        assert "days 参数必须在 1-365 之间" in str(exc_info.value)

    def test_days_non_integer_raises(self):
        """days 非整数 → 'days 参数必须是整数'（parse_days 单源文案）。"""
        with pytest.raises(InvalidOperationLogFilters) as exc_info:
            parse_operation_log_filters({"days": "abc"})
        assert "days 参数必须是整数" in str(exc_info.value)

    def test_days_plus_start_date_raises(self):
        """days + start_date → 互斥错误（原 days 静默优先 → 400 行为变更）。"""
        with pytest.raises(InvalidOperationLogFilters) as exc_info:
            parse_operation_log_filters({"days": "7", "start_date": "2026-01-01"})
        assert "days 与 start_date/end_date 不能同时使用" in str(exc_info.value)

    def test_days_plus_end_date_raises(self):
        """days + end_date → 互斥错误。"""
        with pytest.raises(InvalidOperationLogFilters) as exc_info:
            parse_operation_log_filters({"days": "7", "end_date": "2026-01-01"})
        assert "days 与 start_date/end_date 不能同时使用" in str(exc_info.value)

    @pytest.mark.parametrize("days", ["1", "365"])
    def test_days_valid_produces_start_time_only(self, days):
        """days=1/365 → 解析成功：start_time 有值、end_time 无（days 模式下界语义）。"""
        filters = parse_operation_log_filters({"days": days})
        assert filters.start_time is not None
        assert filters.end_time is None

    def test_date_range_only_produces_both(self):
        """仅 start_date/end_date → 解析成功：两端均有值（end_date 含 23:59:59）。"""
        filters = parse_operation_log_filters({"start_date": "2026-01-01", "end_date": "2026-01-31"})
        assert filters.start_time is not None
        assert filters.end_time is not None

    def test_empty_days_no_time_bound(self):
        """days 空串 → 无时间下界（既有语义保持：不做 days 过滤）。"""
        filters = parse_operation_log_filters({"days": ""})
        assert filters.start_time is None
        assert filters.end_time is None


@pytest.mark.django_db
class TestOperationLogDaysApi:
    """P3-10: 列表端点 days 互斥/钳位 API 契约（400 响应封套锁定）。"""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        """superuser 强制认证（列表权限 IsAuthenticated；无 Employee 收窄不影响 400 断言）。"""
        from apps.authusermanagement.models import AuthUser

        self.user = AuthUser.objects.create_superuser(auth_username="p310user", password=TEST_PASSWORD)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_api_days_negative_400(self):
        """days=-1 → 400 精确文案（越界钳位映射直证）。"""
        resp = self.client.get("/api/v1/assets/operation-logs/", {"days": "-1"})
        assert resp.status_code == 400
        assert "days 参数必须在 1-365 之间" in resp.data["message"]

    def test_api_days_plus_start_date_400(self):
        """days + start_date → 400 互斥文案（行为变更：原 days 静默优先 200）。"""
        resp = self.client.get("/api/v1/assets/operation-logs/", {"days": "7", "start_date": "2026-01-01"})
        assert resp.status_code == 400
        assert "days 与 start_date/end_date 不能同时使用" in resp.data["message"]

    def test_api_days_valid_200(self):
        """days=1 → 200（happy path：解析通过进入查询，空集亦 200）。"""
        resp = self.client.get("/api/v1/assets/operation-logs/", {"days": "1"})
        assert resp.status_code == 200

    def test_api_date_range_only_200(self):
        """仅 start_date/end_date → 200（日期范围模式不受互斥影响）。"""
        resp = self.client.get("/api/v1/assets/operation-logs/", {"start_date": "2026-01-01", "end_date": "2026-01-31"})
        assert resp.status_code == 200
