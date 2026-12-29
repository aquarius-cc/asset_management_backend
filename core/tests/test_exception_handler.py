"""全局异常处理器测试

覆盖 custom_exception_handler 对各类异常的统一响应格式。
"""

import logging

from django.db import IntegrityError
from django.http import Http404
from rest_framework import status

from core.exception_handler import custom_exception_handler
from core.exceptions import (
    AppValidationError,
    BusinessLogicError,
    NotFoundError,
    PermissionDeniedError,
    ResourceConflictError,
)


def _call_handler(exc):
    return custom_exception_handler(exc, {})


def test_app_validation_error_str_detail_returns_400():
    """AppValidationError 字符串 detail 返回 400 且 message 透传"""
    response = _call_handler(AppValidationError(detail="资产名称已存在"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == 400
    assert response.data["message"] == "资产名称已存在"
    assert response.data["data"] == {}


def test_app_validation_error_error_code_exposed_in_data():
    """AppValidationError 携带 error_code 时透传至 data.error_code(#41),根 envelope 仍只有 code/message/data"""
    response = _call_handler(AppValidationError(detail="用户不存在", error_code="USER_NOT_FOUND"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "用户不存在"
    assert set(response.data.keys()) == {"code", "message", "data"}
    assert response.data["data"] == {"error_code": "USER_NOT_FOUND"}


def test_app_validation_error_dict_detail_merges_error_code():
    """字段级 detail + error_code 时,error_code 合并进 data 载荷而非覆盖原始字段错误"""
    detail = {"field_a": ["格式错误"]}
    response = _call_handler(AppValidationError(detail=detail, error_code="FIELD_REJECTED"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "参数验证失败"
    assert response.data["data"] == {**detail, "error_code": "FIELD_REJECTED"}


def test_app_validation_error_dict_detail_returns_generic_message_with_errors():
    """AppValidationError 字段级 detail 返回通用文案且原始错误放入 data"""
    detail = {"field_a": ["格式错误"]}
    response = _call_handler(AppValidationError(detail=detail))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "参数验证失败"
    assert response.data["data"] == detail


def test_app_validation_error_list_detail_returns_first_item():
    """AppValidationError list detail 返回首条错误信息"""
    response = _call_handler(AppValidationError(detail=["错误一", "错误二"]))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "错误一"


def test_not_found_error_returns_404():
    """NotFoundError 返回 404 且 message 透传"""
    response = _call_handler(NotFoundError("用户不存在"))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.data["code"] == 404
    assert response.data["message"] == "用户不存在"


def test_business_logic_error_returns_400():
    """BusinessLogicError 返回 400 且 message 透传"""
    response = _call_handler(BusinessLogicError(detail="库存不足"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "库存不足"


def test_resource_conflict_error_returns_409():
    """ResourceConflictError 返回 409 且 message 透传"""
    response = _call_handler(ResourceConflictError("该资源已被其他用户修改"))

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data["code"] == 409
    assert response.data["message"] == "该资源已被其他用户修改"


def test_permission_denied_error_returns_403():
    """PermissionDeniedError 返回 403 且 message 透传"""
    response = _call_handler(PermissionDeniedError("您没有权限执行此操作"))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == 403
    assert response.data["message"] == "您没有权限执行此操作"


def test_http404_returns_404():
    """Http404 被转换为 404 统一格式"""
    response = _call_handler(Http404("资源不存在"))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.data["code"] == 404


def test_permission_error_returns_403():
    """Python 内置 PermissionError 返回 403 不暴露内部信息"""
    response = _call_handler(PermissionError())

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == 403


def test_permission_error_logs_only_exception_type(caplog):
    """PermissionError 兜底日志只记类型,不落 str(exc)(OC-3 / 发现 4-2 回归)."""
    raw_msg = "审计日志是只读表,禁止修改已有记录"
    with caplog.at_level(logging.WARNING, logger="core.exception_handler"):
        response = _call_handler(PermissionError(raw_msg))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["code"] == 403
    assert response.data["message"] == "权限不足,无法执行此操作"
    records = [r for r in caplog.records if r.name == "core.exception_handler" and r.levelno == logging.WARNING]
    assert len(records) == 1
    assert records[0].exc_info is None
    msg = records[0].getMessage()
    assert "exception_type=PermissionError" in msg
    assert raw_msg not in msg


def test_integrity_error_returns_400_with_keyword_message():
    """【R5/§5.2】IntegrityError 唯一约束冲突返回 400 + 可读文案（错误码归位锚）

    ResponseWrapperMixin 五方法已将 PermissionError/IntegrityError 裸 raise 至全局
    handler（不再本地吞为 500），本例锁定全局 handler 对唯一约束冲突的 400 映射，
    与 mixin 侧放行断言（test_response_wrapper_mixin）互补。
    """
    response = _call_handler(IntegrityError("duplicate key value violates unique constraint am_asset_key"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == 400
    assert response.data["message"] == "数据已存在,请勿重复提交"
    assert response.data["data"] == {}


def test_unknown_exception_returns_500_with_generic_message():
    """未知异常返回 500 且 message 为通用文案"""
    response = _call_handler(ValueError("boom"))

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.data["code"] == 500
    assert response.data["message"] == "服务器内部错误,请稍后重试"
    assert "boom" not in str(response.data["message"])


def test_drf_validation_error_field_level_returns_400():
    """DRF 序列化器字段级校验错误返回 400 且原始字段错误入 data"""
    from rest_framework.exceptions import ValidationError as DRFValidationError

    detail = {"asset_name": ["该字段是必填项。"]}
    response = _call_handler(DRFValidationError(detail=detail))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["message"] == "参数验证失败"
    assert response.data["data"] == detail


def test_resource_conflict_version_error_code_exposed_in_data():
    """VERSION_CONFLICT 是前端乐观锁合并分支的消费契约(BF-234/#41 延伸),删除透传即红。

    消费链: asset_service.py CAS 失败抛 ResourceConflictError(error_code="VERSION_CONFLICT")
    → 本 handler 透传至 data.error_code → 前端 assetUpdateMerge.ts isVersionConflict 判别
    → AssetForm.vue 专属 409 分支弹乐观锁合并弹窗。禁止以「前端零消费」为由删除透传。
    """
    response = _call_handler(ResourceConflictError(detail="资产已被其他用户修改", error_code="VERSION_CONFLICT"))

    assert response.status_code == status.HTTP_409_CONFLICT
    assert set(response.data.keys()) == {"code", "message", "data"}
    assert response.data["data"] == {"error_code": "VERSION_CONFLICT"}


# ==================== BF-261 7-3 受控栈帧摘要（LOG_STACK_FRAMES，AR-4 default-deny） ====================


def _raise_value_error_with_traceback() -> ValueError:
    """构造带真实 __traceback__ 的 ValueError（_call_handler 前须已 raise 过）"""
    try:
        raise ValueError("boom-with-traceback")
    except ValueError as exc:
        return exc


def test_stack_frames_absent_by_default(caplog):
    """【7-3 default-deny】LOG_STACK_FRAMES 未开启时日志无 stack_frames，exc_info 仍不落盘"""
    from django.conf import settings

    assert getattr(settings, "LOG_STACK_FRAMES", False) is False  # AR-4 默认关
    exc = _raise_value_error_with_traceback()
    with caplog.at_level(logging.ERROR, logger="core.exception_handler"):
        response = _call_handler(exc)

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    records = [r for r in caplog.records if r.name == "core.exception_handler" and r.levelno == logging.ERROR]
    assert len(records) == 1
    assert not hasattr(records[0], "stack_frames")  # 关态无帧摘要
    assert records[0].exc_info is None  # A5/OC-3 硬防线：formatter 永不吃 exc_info


def test_stack_frames_present_when_enabled(monkeypatch, caplog):
    """【7-3 开态】LOG_STACK_FRAMES=True 时日志附 stack_frames（仅 file/line/function 三键）"""
    from django.conf import settings

    from core.exception_handler import _extract_stack_frames

    monkeypatch.setattr(settings, "LOG_STACK_FRAMES", True, raising=False)
    exc = _raise_value_error_with_traceback()

    # 帧摘要纯函数：三键形态 + 无源码行/局部变量/str(exc)
    frames = _extract_stack_frames(exc)
    assert frames, "带 traceback 的异常须产出非空帧列表"
    for frame in frames:
        assert set(frame.keys()) == {"file", "line", "function"}
        assert "boom-with-traceback" not in str(frame)  # 异常文本不落帧

    with caplog.at_level(logging.ERROR, logger="core.exception_handler"):
        response = _call_handler(exc)

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    records = [r for r in caplog.records if r.name == "core.exception_handler" and r.levelno == logging.ERROR]
    assert len(records) == 1
    assert hasattr(records[0], "stack_frames")
    assert records[0].exc_info is None  # 开态仍不放开 exc_info（硬防线保留）


def test_extract_stack_frames_no_traceback_returns_empty():
    """无 __traceback__ 的异常（未 raise 过）帧摘要返回 []（不崩溃）"""
    from core.exception_handler import _extract_stack_frames

    assert _extract_stack_frames(ValueError("never-raised")) == []


def test_formatter_whitelist_passes_stack_frames():
    """【7-3】_EXTRA_WHITELIST 含 stack_frames（default-deny 白名单登记，漏登即红）"""
    from core.json_formatter import _EXTRA_WHITELIST

    assert "stack_frames" in _EXTRA_WHITELIST


# ==================== BF-261 R1/R2 路径归一与形状守卫（新增锚） ====================


def test_extract_stack_frames_external_path_redacted(monkeypatch):
    """【R1】BASE_DIR 外帧（第三方库/stdlib）输出 <external>/<basename>，不落绝对路径/盘符"""
    from django.conf import settings

    from core.error_reporting import _extract_stack_frames

    # 构造跨根帧：模拟第三方库帧（site-packages 路径）
    monkeypatch.setattr(settings, "BASE_DIR", "/fake/backend/root", raising=False)
    exc = _raise_value_error_with_traceback()
    frames = _extract_stack_frames(exc)

    # 所有帧的 file 值须为相对路径或 <external>/<basename> 形态，无绝对路径/盘符
    for frame in frames:
        file_value = frame["file"]
        assert not file_value.startswith(("/fake/", "C:\\", "D:/\\")), f"绝对路径泄露: {file_value}"
        assert "\\" not in file_value, f"反斜杠泄露: {file_value}"
        # 根内帧为相对路径（无 / 前缀），根外帧为 <external>/<basename> 或 <stdlib>/<basename>
        assert file_value.startswith(("<external>/", "<stdlib>/")) or not file_value.startswith("/")


def test_extract_stack_frames_windows_style_path_normalized(monkeypatch):
    """【R1】Windows 风格路径（反斜杠/盘符）normcase 后正确归一为相对路径"""
    from django.conf import settings

    from core.error_reporting import _extract_stack_frames

    # Windows 风格 BASE_DIR（反斜杠 + 盘符）
    monkeypatch.setattr(
        settings, "BASE_DIR", "D:\\CodeDemo\\AssetManagementProgram\\asset_management_backend", raising=False
    )
    exc = _raise_value_error_with_traceback()
    frames = _extract_stack_frames(exc)

    # 根内帧须为 / 分隔相对路径（无反斜杠/盘符）
    for frame in frames:
        file_value = frame["file"]
        assert "\\" not in file_value, f"Windows 反斜杠泄露: {file_value}"
        assert not file_value.startswith("D:/") and not file_value.startswith("D:\\"), f"盘符泄露: {file_value}"


def test_extract_stack_frames_max_20_frames_tail(monkeypatch):
    """【R1】超长堆栈（>20 帧）取尾部至多 20 帧（防日志行撑爆）"""
    from core.error_reporting import MAX_STACK_FRAMES, _extract_stack_frames

    # 构造 25 层递归调用栈
    def _deep_recursive(n: int) -> None:
        if n == 0:
            raise ValueError("deep-stack-test")
        _deep_recursive(n - 1)

    try:
        _deep_recursive(25)
    except ValueError as exc:
        frames = _extract_stack_frames(exc)
        assert len(frames) <= MAX_STACK_FRAMES, f"帧数超上限: {len(frames)} > {MAX_STACK_FRAMES}"
        assert len(frames) == MAX_STACK_FRAMES, f"25 层栈应取尾部 {MAX_STACK_FRAMES} 帧，实测 {len(frames)}"


def test_stack_frames_extra_gating(monkeypatch):
    """【R3】stack_frames_extra 单源门控：LOG_STACK_FRAMES 关返 {}、开返 {"stack_frames": [...]}"""
    from django.conf import settings

    from core.error_reporting import stack_frames_extra

    exc = _raise_value_error_with_traceback()

    # 关态：返空 dict（default-deny）
    monkeypatch.setattr(settings, "LOG_STACK_FRAMES", False, raising=False)
    assert stack_frames_extra(exc) == {}

    # 开态：返非空帧列表
    monkeypatch.setattr(settings, "LOG_STACK_FRAMES", True, raising=False)
    result = stack_frames_extra(exc)
    assert "stack_frames" in result
    assert isinstance(result["stack_frames"], list)
    assert len(result["stack_frames"]) > 0
