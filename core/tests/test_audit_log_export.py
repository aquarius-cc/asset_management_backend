"""P2-04: AuditLogExportView 回归。

覆盖:
- 端到端 xlsx 导出 + 与列表共用 parse_audit_log_filters(筛选生效)
- RBAC: regular_user 403, auditor 200
- 参数非法时 400(与列表同文案)

先例: test_audit_log_api.py(用户/日志夹具) + test_operation_log_export_scope.py(xlsx 断言)。
"""

import io

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from openpyxl import load_workbook
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.usermanagement.models import Employee, EmployeeRole
from core.audit_log_views import AuditLogExportView
from core.models_audit import AuditLog
from core.tests import TEST_PASSWORD


User = get_user_model()

pytestmark = pytest.mark.django_db(transaction=True)


def _phone_seq():
    n = 0
    while True:
        n += 1
        yield f"141{n:08d}"


_phones = _phone_seq()


def _make_user(username, role):
    user = User.objects.create_user(
        auth_username=username,
        password=TEST_PASSWORD,
        auth_is_staff=(role == EmployeeRole.SYSTEM_ADMIN),
        auth_phone=next(_phones),
    )
    Employee.objects.create(
        employee_jobcode=username,
        employee_name=f"{username}员工",
        role=role,
        employee_phone=next(_phones),
    )
    return user


def _seed_logs():
    AuditLog.objects.create(
        record_code="DEPT-EXP-1",
        app_label="department",
        operation_type="create",
        description="创建部门:导出测试",
        operator_jobcode="AUD-EXP",
        operator_name="审计员",
        ip_address="10.0.0.1",
    )
    AuditLog.objects.create(
        record_code="EMP-EXP-1",
        app_label="employee",
        operation_type="update",
        description="更新员工:导出测试",
        operator_jobcode="AUD-EXP2",
        operator_name="操作人2",
        ip_address="10.0.0.2",
    )


def _export_record_codes(user, query=""):
    url = reverse("audit-log-export") + query
    request = APIRequestFactory().get(url)
    force_authenticate(request, user=user)
    response = AuditLogExportView.as_view()(request)
    assert response.status_code == 200, getattr(response, "data", response.status_code)
    try:
        payload = b"".join(response.streaming_content)
    finally:
        response.close()
    sheet = load_workbook(io.BytesIO(payload))["审计日志"]
    return {row[0] for row in sheet.iter_rows(min_row=2, max_col=1, values_only=True) if row[0] is not None}


# =====================================================================
# 【BF-266 R10】导出读侧脱敏：与列表同口径（防「列表脱敏、导出泄露」）
# =====================================================================

PHONE_PII = "13987654321"
MASKED_PHONE_PII = "139****4321"


def _export_rows(user, query=""):
    """导出并返回全部行（含表头列索引 → 值映射，多列断言用）"""
    url = reverse("audit-log-export") + query
    request = APIRequestFactory().get(url)
    force_authenticate(request, user=user)
    response = AuditLogExportView.as_view()(request)
    assert response.status_code == 200, getattr(response, "data", response.status_code)
    try:
        payload = b"".join(response.streaming_content)
    finally:
        response.close()
    sheet = load_workbook(io.BytesIO(payload))["审计日志"]
    header = [c.value for c in next(sheet.iter_rows(min_row=1, max_row=1))]
    rows = [
        dict(zip(header, row, strict=False))
        for row in sheet.iter_rows(min_row=2, values_only=True)
        if any(v is not None for v in row)
    ]
    return header, rows


def _seed_authuser_pii_export_logs():
    """authuser 域导出夹具：手机号 record_code/operator_jobcode + 快照 PII"""
    AuditLog.objects.create(
        record_code=PHONE_PII,
        app_label="authuser",
        operation_type="login",
        description=f"用户登录: {MASKED_PHONE_PII}",
        operator_jobcode=PHONE_PII,
        operator_name="手机号用户",
        before_data={"auth_username": PHONE_PII},
        after_data={"auth_username": PHONE_PII, "email": "bob.builder@corp.example.com"},
        ip_address="172.16.0.99",
    )


class TestExportReadSideMasking:
    """【BF-266 R10】导出与列表/详情同口径：非 system_admin 掩码 authuser 域 PII"""

    def test_auditor_export_masks_authuser_pii(self, db):
        """auditor 导出：authuser 行编码/操作工号掩码、快照不入列、IP 列不存在"""
        _seed_logs()
        _seed_authuser_pii_export_logs()
        user = _make_user("exp-r10-aud", EmployeeRole.AUDITOR)
        header, rows = _export_rows(user, "?app_label=authuser")

        # IP 列仍不存在（BF-182 既有口径不回归）
        assert "IP地址" not in header
        authuser_rows = [r for r in rows if r.get("记录编码")]
        assert authuser_rows, "应有 authuser 行"
        for r in authuser_rows:
            # record_code/操作工号掩码
            assert r["记录编码"] == MASKED_PHONE_PII
            assert r["操作人工号"] == MASKED_PHONE_PII
            # 描述为写侧已掩码文案（读侧不重复处理）
            assert MASKED_PHONE_PII in r["操作描述"]
        # 明文手机号不出现在任何单元格
        payload_texts = [str(v) for r in rows for v in r.values() if v is not None]
        assert not any(PHONE_PII in t for t in payload_texts)

    def test_system_admin_export_keeps_plaintext(self, db):
        """system_admin 导出：原值保留 + IP 列存在（过声明保留）"""
        _seed_logs()
        _seed_authuser_pii_export_logs()
        user = _make_user("exp-r10-sysadmin", EmployeeRole.SYSTEM_ADMIN)
        header, rows = _export_rows(user, "?app_label=authuser")

        assert "IP地址" in header
        authuser_rows = [r for r in rows if r.get("记录编码") == PHONE_PII]
        assert authuser_rows, "system_admin 应见明文 record_code"
        for r in authuser_rows:
            assert r["操作人工号"] == PHONE_PII
            assert r["IP地址"] == "172.16.0.99"

    def test_export_operation_time_format_unchanged(self, db):
        """operation_time 列格式与旧行为一致（datetime → coerce_excel_value 字符串）"""
        _seed_logs()
        user = _make_user("exp-r10-time", EmployeeRole.AUDITOR)
        header, rows = _export_rows(user)

        assert "操作时间" in header
        time_values = [r["操作时间"] for r in rows if r.get("操作时间") is not None]
        assert time_values, "应有操作时间值"
        for v in time_values:
            # coerce_excel_value 对 aware datetime 输出 "%Y-%m-%d %H:%M:%S" 字符串
            assert isinstance(v, str)
            assert len(v) == 19 and v[4] == "-" and v[10] == " "


class TestAuditLogExport:
    def test_export_all_logs(self, db):
        _seed_logs()
        user = _make_user("exp-aud-auditor", EmployeeRole.AUDITOR)
        codes = _export_record_codes(user)
        assert codes == {"DEPT-EXP-1", "EMP-EXP-1"}

    def test_export_respects_app_label_filter(self, db):
        """与列表共用 parse_audit_log_filters: app_label 筛选生效。"""
        _seed_logs()
        user = _make_user("exp-aud-filter", EmployeeRole.AUDITOR)
        codes = _export_record_codes(user, "?app_label=department")
        assert codes == {"DEPT-EXP-1"}
        assert "EMP-EXP-1" not in codes

    def test_export_invalid_operation_type_400(self, db):
        user = _make_user("exp-aud-bad", EmployeeRole.AUDITOR)
        url = reverse("audit-log-export") + "?operation_type=not_a_real_type"
        request = APIRequestFactory().get(url)
        force_authenticate(request, user=user)
        response = AuditLogExportView.as_view()(request)
        assert response.status_code == 400
        assert "无效的操作类型" in response.data["message"]

    # 【第4批·步骤5】导出 days 双语义（与列表/Recent 共用 parse_days，DR-1 单源直证）
    def test_export_days_empty_no_lower_bound(self, db):
        """导出 days="" → 200 且未产生 days 时间下界（全部两条可见）。"""
        _seed_logs()
        user = _make_user("exp-aud-days-empty", EmployeeRole.AUDITOR)
        codes = _export_record_codes(user, "?days=")
        assert codes == {"DEPT-EXP-1", "EMP-EXP-1"}

    def test_export_days_out_of_range_400(self, db):
        """导出 days=400 → 400 精确文案（原接受 → 口径归一行为变更，与列表同文案）。"""
        user = _make_user("exp-aud-days-bad", EmployeeRole.AUDITOR)
        url = reverse("audit-log-export") + "?days=400"
        request = APIRequestFactory().get(url)
        force_authenticate(request, user=user)
        response = AuditLogExportView.as_view()(request)
        assert response.status_code == 400
        assert "days 参数必须在 1-365 之间" in response.data["message"]

    def test_export_days_plus_start_date_400(self, db):
        """【P3-10 行为变更锚】导出 days + start_date → 400 互斥文案（与列表同口径）。"""
        user = _make_user("exp-aud-days-excl", EmployeeRole.AUDITOR)
        url = reverse("audit-log-export") + "?days=7&start_date=2026-01-01"
        request = APIRequestFactory().get(url)
        force_authenticate(request, user=user)
        response = AuditLogExportView.as_view()(request)
        assert response.status_code == 400
        assert "days 与 start_date/end_date 不能同时使用" in response.data["message"]

    def test_export_regular_user_403(self, db):
        _seed_logs()
        user = _make_user("exp-aud-regular", EmployeeRole.REGULAR_USER)
        url = reverse("audit-log-export")
        request = APIRequestFactory().get(url)
        force_authenticate(request, user=user)
        response = AuditLogExportView.as_view()(request)
        assert response.status_code == 403

    def test_export_system_admin_200(self, db):
        _seed_logs()
        user = _make_user("exp-aud-sysadmin", EmployeeRole.SYSTEM_ADMIN)
        codes = _export_record_codes(user)
        assert len(codes) == 2
