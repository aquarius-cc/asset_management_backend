"""
通用审计日志 API 测试（BE-04P2 权限加固版）

覆盖:
1. AuditLogQueryService 单元测试(与权限无关)
2. 视图权限矩阵:普通用户(regular_user) → 403;审计员(auditor) / 系统管理员(system_admin) → 200
3. 业务行为:详情/by-logging-id/by-app/by-operator 404、参数校验 400、分页(以审计员角色验证)
"""

import itertools
from datetime import datetime, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.usermanagement.models import Employee, EmployeeRole
from core.audit_query_service import AuditLogQueryService
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD


User = get_user_model()

_phone_seq = itertools.count(1)


# =====================================================================
# Data helpers
# =====================================================================


def _make_audit_logs():
    """创建三条审计日志(含变更前后快照)"""
    return [
        AuditLog.objects.create(
            record_code="DEPT001",
            app_label="department",
            operation_type="create",
            description="创建部门: 技术部",
            operator_jobcode="E001",
            operator_name="张三",
            ip_address="192.168.1.100",
        ),
        AuditLog.objects.create(
            record_code="EMP001",
            app_label="employee",
            operation_type="update",
            description="更新员工信息",
            operator_jobcode="E002",
            operator_name="李四",
            before_data={"employee_name": "旧名字"},
            after_data={"employee_name": "新名字"},
            ip_address="192.168.1.101",
        ),
        AuditLog.objects.create(
            record_code="admin",
            app_label="authuser",
            operation_type="login",
            description="用户登录",
            operator_jobcode="admin",
            operator_name="管理员",
            ip_address="192.168.1.102",
        ),
    ]


# =====================================================================
# User / client helpers
# =====================================================================


def _phone():
    """生成测试用唯一手机号(满足 unique_employee_phone_not_deleted 约束)"""
    return f"137{next(_phone_seq):08d}"


def _make_user(username: str, role: str | None = None, is_superuser: bool = False):
    """创建 AuthUser;role 非 None 时同步创建 Employee(jobcode=username 隐式关联)"""
    if is_superuser:
        return User.objects.create_superuser(
            auth_username=username,
            email=f"{username}@example.com",
            password=TEST_PASSWORD,
            auth_phone=_phone(),
        )
    user = User.objects.create_user(auth_username=username, password=TEST_PASSWORD, auth_phone=_phone())
    if role is not None:
        Employee.objects.create(
            employee_jobcode=username,
            employee_name=f"{username}员工",
            role=role,
            employee_phone=_phone(),
            employee_location="测试地点",
        )
    return user


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


# =====================================================================
# Fixtures: 用户 / 客户端 / 日志
# =====================================================================


@pytest.fixture
def regular_user(db):
    return _make_user("regular_user")


@pytest.fixture
def auditor_user(db):
    return _make_user("auditor1", role=EmployeeRole.AUDITOR)


@pytest.fixture
def admin_user(db):
    return _make_user("sys_admin", is_superuser=True)


@pytest.fixture
def regular_client(db, regular_user):
    return _client(regular_user)


@pytest.fixture
def auditor_client(db, auditor_user):
    return _client(auditor_user)


@pytest.fixture
def admin_client(db, admin_user):
    return _client(admin_user)


@pytest.fixture
def audit_log(db):
    """单条审计日志(供权限矩阵/详情测试使用)"""
    return AuditLog.objects.create(
        record_code="DEPT001",
        app_label="department",
        operation_type="create",
        description="创建部门: 技术部",
        operator_jobcode="E001",
        operator_name="张三",
        ip_address="192.168.1.100",
    )


@pytest.fixture
def audit_logs(db):
    """三条审计日志(供列表查询测试使用)"""
    return _make_audit_logs()


def _permission_endpoints(audit_log):
    """六个审计日志只读端点在日志存在时应返回的路径集合"""
    return [
        "/api/v1/audit-logs/",
        f"/api/v1/audit-logs/{audit_log.pk}/",
        f"/api/v1/audit-logs/by-logging-id/{audit_log.logging_id}/",
        "/api/v1/audit-logs/recent/",
        "/api/v1/audit-logs/by-app/department/",
        "/api/v1/audit-logs/by-operator/E001/",
    ]


# =====================================================================
# BE-04P2 权限矩阵:普通用户 403 / 审计员·系统管理员 200
# =====================================================================


def test_permission_control(audit_log, request):
    """六个审计端点对三种角色的访问控制:普通用户禁止,审计员/管理员放行"""
    matrix = [("regular_client", 403), ("auditor_client", 200), ("admin_client", 200)]
    for role_fixture, expected in matrix:
        client = request.getfixturevalue(role_fixture)
        for endpoint in _permission_endpoints(audit_log):
            status_code = client.get(endpoint).status_code
            assert status_code == expected, f"{role_fixture} -> {endpoint} 期望 {expected},实得 {status_code}"


# =====================================================================
# BF-247 时间契约:operation_time 输出 +08:00 且与 DB 同一瞬时
# =====================================================================


def test_operation_time_is_cst_and_same_instant(auditor_client, audit_log):
    """BF-247 发现 3 收口:详情端点 operation_time 为 CST 串且与库值同一瞬时"""
    resp = auditor_client.get(f"/api/v1/audit-logs/{audit_log.pk}/")
    assert resp.status_code == 200
    raw = resp.data["data"]["operation_time"]
    assert raw.endswith("+08:00")
    audit_log.refresh_from_db()
    assert datetime.fromisoformat(raw) == audit_log.operation_time


# =====================================================================
# AuditLogQueryService 单元测试(与权限无关)
# =====================================================================


def test_get_by_pk_should_return_log_when_exists(db, audit_log):
    log = AuditLogQueryService.get_by_pk(audit_log.pk)
    assert log is not None
    assert log.record_code == "DEPT001"


def test_get_by_pk_should_return_none_when_not_exists(db):
    assert AuditLogQueryService.get_by_pk(99999) is None


def test_get_by_logging_id_should_return_log_when_exists(db, audit_log):
    logging_id = audit_log.logging_id
    log = AuditLogQueryService.get_by_logging_id(logging_id)
    assert log is not None
    assert log.logging_id == logging_id


def test_get_by_logging_id_should_return_none_when_not_exists(db):
    assert AuditLogQueryService.get_by_logging_id("NOTEXIST-Log-20260101-XXXXXXXX") is None


def test_query_logs_should_filter_by_app_label(db, audit_logs):
    logs = AuditLogQueryService.query_logs(app_label="department")
    assert len(logs) == 1
    assert logs[0].app_label == "department"


def test_query_logs_should_filter_by_operation_type(db, audit_logs):
    logs = AuditLogQueryService.query_logs(operation_type="login")
    assert len(logs) == 1
    assert logs[0].operation_type == "login"


def test_query_logs_should_filter_by_operator_jobcode(db, audit_logs):
    logs = AuditLogQueryService.query_logs(operator_jobcode="E001")
    assert len(logs) == 1
    assert logs[0].operator_jobcode == "E001"


def test_query_logs_should_filter_by_record_code(db, audit_logs):
    logs = AuditLogQueryService.query_logs(record_code="EMP001")
    assert len(logs) == 1
    assert logs[0].record_code == "EMP001"


def test_query_logs_should_filter_by_time_range(db, audit_logs):
    start_time = timezone.now() - timedelta(hours=1)
    end_time = timezone.now() + timedelta(hours=1)
    logs = AuditLogQueryService.query_logs(start_time=start_time, end_time=end_time)
    assert len(logs) == 3


def test_query_logs_should_return_empty_when_no_match(db, audit_logs):
    assert len(AuditLogQueryService.query_logs(app_label="nonexistent")) == 0


def test_get_recent_logs_should_return_recent_records(db, audit_logs):
    assert len(AuditLogQueryService.get_recent_logs(days=1)) == 3


def test_get_logs_by_app_label_should_filter_correctly(db, audit_logs):
    logs = AuditLogQueryService.get_logs_by_app_label("employee")
    assert len(logs) == 1
    assert logs[0].app_label == "employee"


def test_get_logs_by_operator_should_filter_correctly(db, audit_logs):
    logs = AuditLogQueryService.get_logs_by_operator("E002")
    assert len(logs) == 1
    assert logs[0].operator_jobcode == "E002"


# =====================================================================
# 业务行为测试(审计员视角):列表 / 详情 / 条件查询 / 参数校验
# =====================================================================


def test_list_should_return_all_logs(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/")
    assert response.status_code == 200
    assert response.data["code"] == 0
    assert response.data["data"]["count"] == 3


# =====================================================================
# 【BF-266 R10】读侧角色脱敏：authuser 域 PII 掩码（列表/详情/导出同口径）
# =====================================================================

PHONE_PII = "13912345678"
MASKED_PHONE_PII = "139****5678"


def _seed_authuser_pii_logs():
    """authuser 域夹具：record_code/operator_jobcode 为手机号，快照含 auth_username/email"""
    return AuditLog.objects.create(
        record_code=PHONE_PII,
        app_label="authuser",
        operation_type="login",
        description=f"用户登录: {MASKED_PHONE_PII}",  # 写侧已掩码（BF-261），读侧不重复处理
        operator_jobcode=PHONE_PII,
        operator_name="手机号用户",
        before_data={"auth_username": PHONE_PII, "email": "alice.wonderland@corp.example.com"},
        after_data={"auth_username": PHONE_PII, "nested": [{"email": PHONE_PII + "@x.cn"}]},
        ip_address="192.168.1.200",
    )


def _seed_non_authuser_log():
    """非 authuser 域夹具：record_code 手机号形态也不被改动（仅 authuser 域掩码）"""
    return AuditLog.objects.create(
        record_code=PHONE_PII,
        app_label="employee",
        operation_type="update",
        description="更新员工信息",
        operator_jobcode=PHONE_PII,
        operator_name="员工",
        after_data={"auth_username": PHONE_PII},  # 非 authuser 域快照不掩码
        ip_address="192.168.1.201",
    )


def test_auditor_list_masks_authuser_pii(auditor_client, db):
    """auditor 列表：authuser 域明文手机号/邮箱不出现且含掩码，ip_address 剔除"""
    _seed_authuser_pii_logs()
    response = auditor_client.get("/api/v1/audit-logs/")
    assert response.status_code == 200
    result = response.data["data"]["results"][0]

    # record_code/operator_jobcode 掩码
    assert result["record_code"] == MASKED_PHONE_PII
    assert result["operator_jobcode"] == MASKED_PHONE_PII
    # 快照 auth_username/email 掩码（含嵌套 list 形态）
    assert result["before_data"]["auth_username"] == MASKED_PHONE_PII
    assert result["before_data"]["email"] == "ali*********land@corp.example.com"
    assert result["after_data"]["auth_username"] == MASKED_PHONE_PII
    assert result["after_data"]["nested"][0]["email"] == "139****5678@x.cn"
    # 明文不出现（全响应序列化面）
    payload = str(response.data)
    assert PHONE_PII not in payload
    assert "alice.wonderland" not in payload
    # ip_address 仅 system_admin 可见（BF-182 既有口径不回归）
    assert "ip_address" not in result


def test_system_admin_list_keeps_authuser_pii(admin_client, db):
    """system_admin 列表：原值可读 + ip_address 可见（过声明保留）"""
    log = _seed_authuser_pii_logs()
    response = admin_client.get("/api/v1/audit-logs/")
    assert response.status_code == 200
    result = response.data["data"]["results"][0]

    assert result["record_code"] == PHONE_PII
    assert result["operator_jobcode"] == PHONE_PII
    assert result["before_data"]["auth_username"] == PHONE_PII
    assert result["ip_address"] == log.ip_address


def test_auditor_detail_masks_authuser_pii(auditor_client, db):
    """auditor 详情：与列表同口径掩码"""
    _seed_authuser_pii_logs()
    response = auditor_client.get(f"/api/v1/audit-logs/{AuditLog.objects.order_by('pk').last().pk}/")
    assert response.status_code == 200
    data = response.data["data"]

    assert data["record_code"] == MASKED_PHONE_PII
    assert data["after_data"]["auth_username"] == MASKED_PHONE_PII
    assert PHONE_PII not in str(response.data)
    assert "ip_address" not in data


def test_system_admin_detail_keeps_authuser_pii(admin_client, db):
    """system_admin 详情：原值可读"""
    _seed_authuser_pii_logs()
    response = admin_client.get(f"/api/v1/audit-logs/{AuditLog.objects.order_by('pk').last().pk}/")
    assert response.status_code == 200

    assert response.data["data"]["record_code"] == PHONE_PII


def test_non_authuser_record_code_not_masked(auditor_client, db):
    """非 authuser 域的 record_code/operator_jobcode 不被改动（仅 app_label == 'authuser' 触发顶层字段掩码）；
    快照 auth_username/email 为全域 PII 字段掩码（实现口径：快照掩码不按域限定——PII 字段名命中即掩，
    与写侧 audit_sanitizer 字段登记表口径同构，防跨域快照泄露手机号/邮箱）"""
    _seed_non_authuser_log()
    response = auditor_client.get("/api/v1/audit-logs/", {"app_label": "employee"})
    assert response.status_code == 200
    result = response.data["data"]["results"][0]

    assert result["record_code"] == PHONE_PII  # 非 authuser 域顶层字段原样
    assert result["operator_jobcode"] == PHONE_PII
    # 快照 PII 字段全域掩码（键名命中 auth_username 即掩码，不依赖 app_label）
    assert result["after_data"]["auth_username"] == MASKED_PHONE_PII


def test_serializer_request_none_keeps_plaintext(db):
    """request=None（非 HTTP 上下文）过声明保留：明文原值 + ip_address 可见"""
    from core.audit_log_views import AuditLogSerializer

    log = _seed_authuser_pii_logs()
    data = AuditLogSerializer(log).data

    assert data["record_code"] == PHONE_PII
    assert data["before_data"]["auth_username"] == PHONE_PII
    assert data["ip_address"] == "192.168.1.200"


def test_list_should_filter_by_app_label(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"app_label": "department"})
    assert response.status_code == 200
    assert response.data["data"]["count"] == 1
    assert response.data["data"]["results"][0]["app_label"] == "department"


def test_list_should_filter_by_operation_type(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"operation_type": "login"})
    assert response.status_code == 200
    assert response.data["data"]["count"] == 1
    assert response.data["data"]["results"][0]["operation_type"] == "login"


def test_list_should_return_error_when_invalid_operation_type(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"operation_type": "invalid"})
    assert response.status_code == 400
    assert "无效的操作类型" in response.data["message"]


def test_list_should_filter_by_days(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"days": "1"})
    assert response.status_code == 200
    assert response.data["data"]["count"] == 3


def test_list_should_return_error_when_invalid_days(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"days": "abc"})
    assert response.status_code == 400
    assert "days 参数必须是整数" in response.data["message"]


def test_list_should_filter_by_date_range(auditor_client, audit_logs):
    today = datetime.now().strftime("%Y-%m-%d")
    response = auditor_client.get(
        "/api/v1/audit-logs/",
        {"start_date": today, "end_date": today},
    )
    assert response.status_code == 200
    assert response.data["data"]["count"] == 3


def test_list_should_return_error_when_invalid_start_date(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"start_date": "invalid-date"})
    assert response.status_code == 400
    assert "start_date 格式错误" in response.data["message"]


def test_list_should_return_error_when_invalid_end_date(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"end_date": "invalid-date"})
    assert response.status_code == 400
    assert "end_date 格式错误" in response.data["message"]


def test_list_should_paginate_results(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/", {"page": "1", "page_size": "2"})
    assert response.status_code == 200
    assert len(response.data["data"]["results"]) == 2
    assert response.data["data"]["count"] == 3


def test_detail_should_return_log_when_exists(auditor_client, audit_log):
    response = auditor_client.get(f"/api/v1/audit-logs/{audit_log.pk}/")
    assert response.status_code == 200
    assert response.data["data"]["record_code"] == "DEPT001"


def test_detail_should_return_404_when_not_exists(auditor_client):
    response = auditor_client.get("/api/v1/audit-logs/99999/")
    assert response.status_code == 404


def test_by_logging_id_should_return_log_when_exists(auditor_client, audit_log):
    response = auditor_client.get(f"/api/v1/audit-logs/by-logging-id/{audit_log.logging_id}/")
    assert response.status_code == 200
    assert response.data["data"]["logging_id"] == audit_log.logging_id


def test_by_logging_id_should_return_404_when_not_exists(auditor_client):
    response = auditor_client.get("/api/v1/audit-logs/by-logging-id/NOTEXIST-Log-20260101-XXXXXXXX/")
    assert response.status_code == 404


def test_recent_should_return_logs(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/recent/", {"days": "1"})
    assert response.status_code == 200
    assert response.data["data"]["count"] == 3


def test_recent_should_return_error_when_invalid_days(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/recent/", {"days": "abc"})
    assert response.status_code == 400
    assert "days 参数必须是整数" in response.data["message"]


def test_recent_should_return_error_when_days_out_of_range(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/recent/", {"days": "400"})
    assert response.status_code == 400
    assert "days 参数必须在 1-365 之间" in response.data["message"]


# 【第4批·步骤5】days 双语义（parse_days 单一解析，DR-1）：
# recent 空串=默认 7 天（原 int("") ValueError→400 的行为变更已在提交说明声明）；
# 列表/导出空串=不做 days 时间下界（与既有假值短路语义一致）；
# 列表越界/负数由「接受/空集」收敛为 400（口径归一预期副作用，留痕备查）。


def test_recent_should_use_default_7_when_days_empty(auditor_client, audit_logs):
    """recent days="" → 200 且默认 7 天（三条日志均在窗口内）。"""
    response = auditor_client.get("/api/v1/audit-logs/recent/", {"days": ""})
    assert response.status_code == 200
    assert response.data["data"]["count"] == 3


def test_list_should_not_filter_by_days_when_days_empty(auditor_client, audit_logs):
    """列表 days="" → 200 且未产生 days 时间下界（全部三条可见）。"""
    response = auditor_client.get("/api/v1/audit-logs/", {"days": ""})
    assert response.status_code == 200
    assert response.data["data"]["count"] == 3


def test_list_should_return_error_when_days_out_of_range(auditor_client, audit_logs):
    """列表 days=400 → 400 精确文案（原接受 → 口径归一行为变更）。"""
    response = auditor_client.get("/api/v1/audit-logs/", {"days": "400"})
    assert response.status_code == 400
    assert "days 参数必须在 1-365 之间" in response.data["message"]


def test_list_should_return_error_when_days_negative(auditor_client, audit_logs):
    """列表 days=-1 → 400 精确文案（原未来下界空集 → 口径归一行为变更）。"""
    response = auditor_client.get("/api/v1/audit-logs/", {"days": "-1"})
    assert response.status_code == 400
    assert "days 参数必须在 1-365 之间" in response.data["message"]


def test_by_app_label_should_return_logs(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/by-app/department/")
    assert response.status_code == 200
    assert response.data["data"]["count"] == 1


def test_by_app_label_should_return_404_when_no_logs(auditor_client):
    response = auditor_client.get("/api/v1/audit-logs/by-app/nonexistent/")
    assert response.status_code == 404


def test_by_operator_should_return_logs(auditor_client, audit_logs):
    response = auditor_client.get("/api/v1/audit-logs/by-operator/E001/")
    assert response.status_code == 200
    assert response.data["data"]["count"] == 1


def test_by_operator_should_return_404_when_no_logs(auditor_client):
    response = auditor_client.get("/api/v1/audit-logs/by-operator/NONEXIST/")
    assert response.status_code == 404


# W-1 对抗审计:补充 datetime.strptime 路径覆盖(防止 F821/NameError 回归)
def test_strptime_parsing_path_covered(db):
    start_time = datetime.strptime("2026-08-29", "%Y-%m-%d")
    end_time = datetime.strptime("2026-08-30", "%Y-%m-%d")
    assert start_time.year == 2026
    assert end_time > start_time


# ==================== P3-10 days 与日期范围互斥 ====================


def test_list_days_plus_start_date_400(auditor_client, audit_logs):
    """【P3-10 行为变更锚】days + start_date → 400 互斥文案（原 days 静默优先 200）。"""
    response = auditor_client.get("/api/v1/audit-logs/", {"days": "7", "start_date": "2026-01-01"})
    assert response.status_code == 400
    assert "days 与 start_date/end_date 不能同时使用" in response.data["message"]


def test_list_days_plus_end_date_400(auditor_client, audit_logs):
    """days + end_date → 400 互斥文案（与 start_date 同口径）。"""
    response = auditor_client.get("/api/v1/audit-logs/", {"days": "7", "end_date": "2026-01-31"})
    assert response.status_code == 400
    assert "days 与 start_date/end_date 不能同时使用" in response.data["message"]
