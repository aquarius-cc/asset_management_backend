"""
仪表盘 ViewSet API 测试

测试 DashboardViewSet 的5个统计端点:
- trend, department_distribution, type_distribution,
  expiring_assets, maintenance_reminders
"""

import pytest
from django.http import QueryDict
from django.urls import reverse
from rest_framework import status

from apps.assetmanagement.selectors.dashboard_selector import MAX_TREND_SPAN_DAYS
from apps.assetmanagement.views.dashboard_view import (
    DAYS_WINDOW_UPPER,
    _parse_int_param,
)


@pytest.fixture
def authenticated_client(api_client, auth_user):
    api_client.force_authenticate(user=auth_user)
    return api_client


@pytest.mark.django_db
class TestDashboardTrend:
    def test_trend_returns_list(self, authenticated_client, asset):
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert isinstance(response.data["data"], list)
        assert len(response.data["data"]) >= 30
        item = response.data["data"][0]
        assert "date" in item
        assert "new_assets" in item
        assert "distributed" in item
        assert "recovered" in item
        assert "scrapped" in item

    def test_trend_custom_days(self, authenticated_client, asset):
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"days": 7})
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["data"]) >= 7

    def test_trend_days_capped_at_365(self, authenticated_client, asset):
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"days": 999})
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["data"]) >= 300

    def test_trend_date_range(self, authenticated_client, asset):
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "2026-01-01", "end_date": "2026-01-10"})
        assert response.status_code == status.HTTP_200_OK
        assert isinstance(response.data["data"], list)
        assert len(response.data["data"]) == 10

    def test_trend_date_range_fallback_to_days(self, authenticated_client, asset):
        """不传 start_date/end_date 时回退到 days 模式"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"days": 5})
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["data"]) >= 5

    # ---- BF-247 发现 2-1/2-2:trend 日期范围严格校验(原单边传参静默回退 days) ----

    def test_trend_only_start_date_returns_400(self, authenticated_client, asset):
        """单边传参不再静默回退 days,显式 400"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "2026-01-01"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_only_end_date_returns_400(self, authenticated_client, asset):
        """单边传参(仅 end_date)显式 400"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"end_date": "2026-01-10"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_empty_date_params_return_400(self, authenticated_client, asset):
        """空串日期参数视为传参但非法 → 400(不回退 days)"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "", "end_date": ""})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_invalid_date_string_returns_400(self, authenticated_client, asset):
        """非法日期串 → 400"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "not-a-date", "end_date": "2026-01-10"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_invalid_calendar_day_returns_400(self, authenticated_client, asset):
        """2026-02-30 非法日历日(正则放行但 fromisoformat 拒) → 400"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "2026-02-30", "end_date": "2026-03-10"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_compact_date_format_returns_400(self, authenticated_client, asset):
        """20260101 紧凑格式被严格正则拒 → 400(Py3.11 fromisoformat 本会放行)"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "20260101", "end_date": "20260110"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_start_after_end_returns_400(self, authenticated_client, asset):
        """start_date > end_date → 400(原实现透传 Selector 产生空集 200)"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "2026-01-10", "end_date": "2026-01-01"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_span_367_days_returns_400(self, authenticated_client, asset):
        """跨度 367 天(2026-01-01 ~ 2027-01-03)超上限 → 400"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "2026-01-01", "end_date": "2027-01-03"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_trend_span_366_days_ok_with_367_entries(self, authenticated_client, asset):
        """跨度 366 天(2026-01-01 ~ 2027-01-02)放行,返回 367 个日条目"""
        url = reverse("dashboard-trend")
        response = authenticated_client.get(url, {"start_date": "2026-01-01", "end_date": "2027-01-02"})
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["data"]) == 367


@pytest.mark.django_db
class TestDashboardDepartmentDistribution:
    def test_returns_list(self, authenticated_client, asset, user):
        url = reverse("dashboard-department-distribution")
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert isinstance(response.data["data"], list)

    def test_item_has_required_fields(self, authenticated_client, asset, user):
        url = reverse("dashboard-department-distribution")
        response = authenticated_client.get(url)
        if response.data["data"]:
            item = response.data["data"][0]
            assert "department_name" in item
            assert "asset_count" in item
            assert "percentage" in item


@pytest.mark.django_db
class TestDashboardTypeDistribution:
    def test_returns_list(self, authenticated_client, asset, asset_type):
        url = reverse("dashboard-type-distribution")
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert isinstance(response.data["data"], list)

    def test_item_has_required_fields(self, authenticated_client, asset, asset_type):
        url = reverse("dashboard-type-distribution")
        response = authenticated_client.get(url)
        if response.data["data"]:
            item = response.data["data"][0]
            assert "type_name" in item
            assert "count" in item
            assert "percentage" in item


@pytest.mark.django_db
class TestDashboardExpiringAssets:
    def test_returns_list(self, authenticated_client, asset):
        url = reverse("dashboard-expiring-assets")
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert isinstance(response.data["data"], list)

    def test_custom_days(self, authenticated_client, asset):
        url = reverse("dashboard-expiring-assets")
        response = authenticated_client.get(url, {"days": 7})
        assert response.status_code == status.HTTP_200_OK


@pytest.mark.django_db
class TestDashboardMaintenanceReminders:
    def test_returns_list(self, authenticated_client, asset):
        url = reverse("dashboard-maintenance-reminders")
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert isinstance(response.data["data"], list)


def _create_scoped_auth(jobcode: str, name: str, dept, role: str, phone: str):
    """创建与 Employee 关联的认证用户(行隔离测试用)"""
    from apps.authusermanagement.models import AuthUser
    from apps.usermanagement.models import Employee
    from core.tests import TEST_PASSWORD

    AuthUser.objects.create_user(auth_username=jobcode, password=TEST_PASSWORD, auth_phone=phone[:-1] + "1")
    Employee.objects.create(
        employee_jobcode=jobcode,
        employee_name=name,
        employee_department=dept,
        role=role,
        employee_phone=phone,
    )
    return AuthUser.objects.get(auth_username=jobcode)


@pytest.fixture
def department_b(db):
    """第二部门(用于越权隔离验证)"""
    from apps.usermanagement.models import Department

    return Department.objects.create(department_code="D002", department_name="另一部门")


@pytest.fixture
def dept_b_employee(db, department_b):
    """乙部门员工"""
    from apps.usermanagement.models import Employee

    return Employee.objects.create(
        employee_jobcode="USR_B",
        employee_name="乙部门员工",
        employee_department=department_b,
        employee_phone="13800131881",
    )


@pytest.fixture
def owned_asset(db, asset, user):
    """由甲部门员工(user/U001,部门D001)保管的资产"""
    asset.asset_manager_recordcode = user
    asset.save(update_fields=["asset_manager_recordcode"])
    return asset


@pytest.fixture
def dept_b_asset(db, storage, asset_type, dept_b_employee):
    """由乙部门员工保管的资产(应被甲部门用户隔离)"""
    from apps.assetmanagement.models import Asset

    return Asset.objects.create(
        asset_code="A002",
        asset_name="乙部门资产",
        asset_purchase_price=500.00,
        asset_purchase_date="2024-02-01",
        asset_entry_date="2024-02-15",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_current_status="in_store",
        asset_manager_recordcode=dept_b_employee,
    )


@pytest.fixture
def dept_manager_user(db, department):
    return _create_scoped_auth("DMGR", "部门经理", department, "dept_manager", "13800131901")


@pytest.fixture
def regular_a_user(db, department):
    return _create_scoped_auth("REGA", "甲部门员工", department, "regular_user", "13800131902")


@pytest.fixture
def regular_b_user(db, department_b):
    return _create_scoped_auth("REGB", "乙部门员工", department_b, "regular_user", "13800131903")


@pytest.fixture
def empty_dept_user(db):
    from apps.usermanagement.models import Department

    empty_dept = Department.objects.create(department_code="D003", department_name="空部门")
    return _create_scoped_auth("EMPTY", "空部门员工", empty_dept, "regular_user", "13800131904")


@pytest.fixture
def auditor_user(db):
    return _create_scoped_auth("AUDT", "审计专员", None, "auditor", "13800131905")


@pytest.mark.django_db
class TestDashboardRowIsolation:
    """仪表盘行级数据隔离(CT-3 补强:跨部门越权验证)"""

    def _get_overview_total(self, api_client, auth_user):
        api_client.force_authenticate(user=auth_user)
        url = reverse("dashboard-overview")
        response = api_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        return response.data["data"]["total_assets"]

    def test_regular_user_only_sees_own_department(self, api_client, owned_asset, dept_b_asset, regular_a_user):
        """普通用户仅见本部门资产"""
        assert self._get_overview_total(api_client, regular_a_user) == 1

    def test_regular_user_of_other_department_excluded(self, api_client, owned_asset, dept_b_asset, regular_b_user):
        """乙部门普通用户仅见乙部门资产"""
        assert self._get_overview_total(api_client, regular_b_user) == 1

    def test_dept_manager_sees_own_department(self, api_client, owned_asset, dept_b_asset, dept_manager_user):
        """部门经理可见本部门(含下级)资产"""
        assert self._get_overview_total(api_client, dept_manager_user) == 1

    def test_empty_department_returns_empty_data(self, api_client, owned_asset, dept_b_asset, empty_dept_user):
        """部门级角色无本部门资产时收敛为空集"""
        assert self._get_overview_total(api_client, empty_dept_user) == 0

    def test_auditor_sees_all_departments(self, api_client, owned_asset, dept_b_asset, auditor_user):
        """审计员为全局只读角色,可见全部资产"""
        assert self._get_overview_total(api_client, auditor_user) == 2

    def test_department_distribution_does_not_leak_other_departments(
        self, api_client, owned_asset, dept_b_asset, regular_a_user
    ):
        """部门分布不泄露其他部门名称"""
        api_client.force_authenticate(user=regular_a_user)
        url = reverse("dashboard-department-distribution")
        response = api_client.get(url)
        names = [item["department_name"] for item in response.data["data"]]
        assert names == ["测试部门"]
        assert "另一部门" not in names

    def test_recent_out_assets_scoped_to_own_department(
        self, api_client, owned_asset, dept_b_asset, regular_a_user, user, dept_b_employee
    ):
        """最近出库记录按资产部门隔离(不泄露他部门出入库人与部门名)"""
        from apps.assetmanagement.models import OutAsset

        OutAsset.objects.create(
            asset_recordcode=owned_asset,
            outasset_applicant_recordcode=user,
            outasset_date="2024-03-01",
        )
        OutAsset.objects.create(
            asset_recordcode=dept_b_asset,
            outasset_applicant_recordcode=dept_b_employee,
            outasset_date="2024-03-02",
        )
        api_client.force_authenticate(user=regular_a_user)
        url = reverse("dashboard-recent-out-assets")
        response = api_client.get(url)
        data = response.data["data"]
        assert len(data) == 1
        assert data[0]["asset_code"] == "A001"


class TestParseIntParam:
    """M-28: _parse_int_param 统一解析（limit/days 同形去重）行为锚定。"""

    @staticmethod
    def _qp(raw: str) -> QueryDict:
        return QueryDict(raw)

    def test_limit_absent_returns_default(self):
        assert _parse_int_param(self._qp(""), "limit", 10, 100) == 10

    def test_limit_valid_value_passes_through(self):
        assert _parse_int_param(self._qp("limit=25"), "limit", 10, 100) == 25

    def test_limit_capped_at_upper(self):
        assert _parse_int_param(self._qp("limit=999"), "limit", 10, 100) == 100

    def test_limit_non_numeric_returns_default(self):
        assert _parse_int_param(self._qp("limit=abc"), "limit", 10, 100) == 10

    def test_limit_empty_string_returns_default(self):
        assert _parse_int_param(self._qp("limit="), "limit", 10, 100) == 10

    def test_days_absent_returns_default(self):
        assert _parse_int_param(self._qp(""), "days", 30, 365) == 30

    def test_days_capped_at_upper(self):
        assert _parse_int_param(self._qp("days=999"), "days", 30, 365) == 365

    def test_days_non_numeric_returns_default(self):
        assert _parse_int_param(self._qp("days=abc"), "days", 30, 365) == 30

    # 【M7 第4批·步骤4】下界钳位锚：负值经 Django QuerySet 切片构造即抛
    # ValueError（Negative indexing is not supported）→ 未处理异常 500；
    # 钳位 lower=1 后 limit/days 恒 ≥1（视图层主修复点，选择器不加死守卫）。
    def test_limit_negative_clamped_to_lower(self):
        assert _parse_int_param(self._qp("limit=-1"), "limit", 10, 100) == 1

    def test_limit_zero_clamped_to_lower(self):
        """行为变更：limit=0 由空集（[:0]）变 1 条（提交说明已声明）。"""
        assert _parse_int_param(self._qp("limit=0"), "limit", 10, 100) == 1

    def test_days_negative_clamped_to_lower(self):
        assert _parse_int_param(self._qp("days=-1"), "days", 30, 365) == 1

    def test_days_zero_clamped_to_lower(self):
        """行为变更：days=0 由零宽窗口变 1 天（提交说明已声明）。"""
        assert _parse_int_param(self._qp("days=0"), "days", 30, 365) == 1

    @pytest.mark.django_db
    def test_recent_out_assets_endpoint_negative_limit_ok(self, authenticated_client, asset, user):
        """端点集成（M7 回归锚）：limit=-1 钳位为 1，不再 500（原负切片 ValueError）。"""
        url = reverse("dashboard-recent-out-assets")
        response = authenticated_client.get(url, {"limit": "-1"})
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert len(response.data["data"]) <= 1

    @pytest.mark.django_db
    def test_recent_recycle_assets_endpoint_negative_limit_ok(self, authenticated_client, asset, user):
        """端点集成：recent_recycle_assets 同形钳位（:89 调用点双向覆盖）。"""
        url = reverse("dashboard-recent-recycle-assets")
        response = authenticated_client.get(url, {"limit": "-1"})
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0

    @pytest.mark.django_db
    def test_recent_out_assets_endpoint_honors_limit(self, authenticated_client, asset, user):
        """端点集成：limit 经 _parse_int_param 生效（默认返回不超上限）。"""
        url = reverse("dashboard-recent-out-assets")
        response = authenticated_client.get(url, {"limit": "1"})
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0
        assert len(response.data["data"]) <= 1

    @pytest.mark.django_db
    def test_recent_out_assets_endpoint_invalid_limit_ok(self, authenticated_client, asset, user):
        """端点集成：非法 limit 回退默认值不报 500。"""
        url = reverse("dashboard-recent-out-assets")
        response = authenticated_client.get(url, {"limit": "abc"})
        assert response.status_code == status.HTTP_200_OK
        assert response.data["code"] == 0


class TestDashboardSchemaDeclaredParameters:
    """【BF-261 5-7】trend/expiring_assets 参数声明回归锚（基线直证）。

    此前两端点 schema 零参数（api-schema-baseline.json:12017,12241），声明面失真。
    【断言依据】drf-spectacular 的 @extend_schema 不在视图方法上挂可断言属性
    （配置在装饰器闭包内，dir() 实读为空），故改以**生成态基线直证**——
    api-schema-baseline.json 是 generate_api_field_reference.py --check 的真值源
    （codesource.load_baseline 读该文件），本组断言其 trend/expiring_assets 的
    parameters 键集，回退零参数声明即红（CT-4 绿侧锁定）。
    """

    @staticmethod
    def _baseline_parameters(operation_id_fragment: str) -> list[dict[str, object]]:
        """返回基线中 operationId 含给定片段的 operation 的完整参数对象列表。

        【BF-271 R2】自 _baseline_params 拆出（DR-1）：参数名集合与描述数值锁
        共用同一次基线遍历，避免两份路径解析/遍历复制。
        """
        import json
        from pathlib import Path

        # 【BF-262 修复】路径解析改为「自 __file__ 逐级向上找 manage.py + 基线 json
        # 共现」锚定后端根，替代原 parents[3] 硬编码层数——mutmut 把源码复制到
        # mutants/ 临时目录执行时，parents[3] 会落到 mutants/ 而非后端根（基线 json
        # 不在 also_copy 集内），FileNotFoundError 经 -x 即停中断整个变异 run
        # （CI run 52109988817 实证）。双条件锚（manage.py 与基线 json 共现）：
        # 真实 mutmut 复制树无 manage.py（also_copy 集不含，setup.cfg 易错点 5 机制），
        # 搜索必达外层后端根；即便复制树含 manage.py 也不会误停（还须基线 json 共现）。
        current = Path(__file__).resolve()
        backend_root = next(
            (
                p
                for p in [current, *current.parents]
                if (p / "manage.py").exists() and (p / "api-schema-baseline.json").exists()
            ),
            None,
        )
        assert backend_root is not None, "未能从测试文件向上定位含 manage.py + api-schema-baseline.json 的后端根目录"
        baseline_path = backend_root / "api-schema-baseline.json"
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        found: list[dict[str, object]] = []

        def walk(node: object) -> None:
            if isinstance(node, dict):
                oid = str(node.get("operationId", ""))
                if operation_id_fragment in oid:
                    found.extend(p for p in node.get("parameters", []) if isinstance(p, dict) and "name" in p)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(baseline)
        return found

    @staticmethod
    def _baseline_params(operation_id_fragment: str) -> set[str]:
        """基线中该 operation 的参数名集合（_baseline_parameters 派生，DR-1）。"""
        return {
            str(p["name"]) for p in TestDashboardSchemaDeclaredParameters._baseline_parameters(operation_id_fragment)
        }

    def test_trend_declares_date_range_and_days(self) -> None:
        """trend 基线声明 start_date/end_date/days 三参数（与 _parse_trend_date_range 单源对齐）"""
        assert self._baseline_params("v1_dashboard_trend") == {"start_date", "end_date", "days"}

    def test_expiring_assets_declares_days(self) -> None:
        """expiring_assets 基线声明 days 参数（与 _parse_int_param 调用点单源对齐）"""
        assert self._baseline_params("v1_dashboard_expiring_assets") == {"days"}

    def test_zero_param_endpoints_remain_undistorted(self) -> None:
        """零参数端点（overview/type_distribution 等）仍无 parameters 键——防误注入"""
        assert self._baseline_params("v1_dashboard_overview") == set()
        assert self._baseline_params("v1_dashboard_type_distribution") == set()

    def test_trend_description_bounds_match_runtime(self) -> None:
        """【BF-271 R2】trend 参数描述边界数值与运行时钳位常量一致（基线直证，不硬编码）。

        断言源 = 运行时权威常量：MAX_TREND_SPAN_DAYS（selector，日期跨度 400 阈值
        同源）、DAYS_WINDOW_UPPER（view，_parse_int_param 钳位）。声明面若与常量
        脱节（如回退手写 365/30 字面量）即红。
        """
        by_name = {
            str(p["name"]): str(p.get("description", "")) for p in self._baseline_parameters("v1_dashboard_trend")
        }
        assert f"跨度 ≤{MAX_TREND_SPAN_DAYS} 天" in by_name["start_date"], by_name["start_date"]
        assert f"跨度 ≤{MAX_TREND_SPAN_DAYS} 天" in by_name["end_date"], by_name["end_date"]
        assert f"上限 {DAYS_WINDOW_UPPER}" in by_name["days"], by_name["days"]
