"""异常日志口径统一出口（OC-3 / M-19「只记类型」）

core/audit_failure.py 明文：formatter 会把 exc_info 的 traceback 完整落盘，
DB/Redis 凭据可随连接串泄露；IntegrityError 文本常带 `DETAIL: Key (col)=(value)`
业务字段值。故日志口径统一为：只记 exception_type，不落 exc_info / str(exc)。

三级处置口径（本模块为唯一收敛点）：
- 一级（审计写失败/通知失败/异常出口/凭证近邻）：去 exc_info，只记 exception_type
- 二级（业务异常含业务值风险：批量/CRUD 通用层 str(e)）：同上
- 三级（原样保留）：仅限无敏感面且堆栈必要的调试路径——当前生产路径零命中

审计失败日志唯一出口 = core.audit_failure.record_audit_failure（原 log_channel_failure 已删，BF-227）。
"""

from __future__ import annotations

import os
import traceback
from typing import Any

from django.conf import settings


# 【BF-261 7-3/R1】栈帧摘要最大帧数（防超长堆栈撑爆日志行；默认 20 帧足够定位）。
# 公开常量供 json_formatter 形状守卫单源引用（DR-4）。
MAX_STACK_FRAMES = 20
_MAX_STACK_FRAMES = MAX_STACK_FRAMES


def exception_type(exc: BaseException) -> str:
    """[OC-3] 日志安全口径：只取异常类型名，禁止 str(exc)/traceback 落盘"""
    return type(exc).__name__


def capture_exception_safe(exc: BaseException) -> None:
    """吞异常路径的 Sentry 捕获唯一出口（替代日志侧 exc_info 堆栈落盘）。

    懒加载 sentry_sdk：未安装/未初始化时静默 no-op（DSN 未配置属合法部署形态）；
    遥测自身故障不得放大为主流程异常。生产排障链 = Sentry 事件 + 日志 exception_type
    + X-Request-ID↔trace_id 双端互查（M-RC-11）。
    """
    try:
        import sentry_sdk

        sentry_sdk.capture_exception(exc)
    except Exception:
        pass


def _extract_stack_frames(exc: BaseException) -> list[dict[str, Any]]:
    """生成受控结构化栈帧摘要（仅相对路径/行号/函数名，无源码行/局部变量/str(exc)）。

    【A5/OC-3 硬防线保留】formatter 永不吃 exc_info（连接串/DETAIL: Key (col)=(value)
    不落盘）；本函数仅在 LOG_STACK_FRAMES=True（AR-4 default-deny）时被调用，产出帧列表
    经 extra={"stack_frames":...} 落日志，供无 Sentry 环境定位具体帧。

    【BF-261 R1 路径归一】normcase/normpath 跨平台比对 BASE_DIR：根内帧输出以 / 分隔的
    相对路径；根外帧（第三方库/stdlib/符号链接差异/Windows 大小写）统一输出
    <external>/<basename>（stdlib 帧 <stdlib>/<basename>），绝不输出绝对路径/盘符/家目录。
    异常无 __traceback__ 时返回 []；尾部至多 MAX_STACK_FRAMES 帧。
    """
    tb = getattr(exc, "__traceback__", None)
    if tb is None:
        return []
    try:
        backend_root = os.path.normcase(os.path.normpath(str(settings.BASE_DIR)))
    except AttributeError:  # pragma: no cover - settings 缺 BASE_DIR 的兜底
        backend_root = ""
    frames: list[dict[str, Any]] = []
    for frame in traceback.extract_tb(tb)[-MAX_STACK_FRAMES:]:
        filename = os.path.normcase(os.path.normpath(frame.filename)) if frame.filename else ""
        if backend_root and filename.startswith(backend_root + os.sep):
            relative = os.path.relpath(filename, backend_root).replace(os.sep, "/")
            display = relative
        elif _is_stdlib_frame(frame.filename):
            display = f"<stdlib>/{os.path.basename(frame.filename)}"
        else:
            display = f"<external>/{os.path.basename(frame.filename)}"
        frames.append({"file": display, "line": frame.lineno, "function": frame.name})
    return frames


def _is_stdlib_frame(filename: str) -> bool:
    """stdlib 帧判定：标准库安装目录前缀（sysconfig 单源，跨平台）。"""
    import sysconfig

    stdlib_root = os.path.normcase(os.path.normpath(sysconfig.get_paths()["stdlib"]))
    return bool(filename) and os.path.normcase(os.path.normpath(filename)).startswith(stdlib_root + os.sep)


def stack_frames_extra(exc: BaseException) -> dict[str, Any]:
    """【BF-261 7-3 单源门控】LOG_STACK_FRAMES 关返 {}、开返 {"stack_frames": [...]}。

    供 core/exception_handler.py 与 core/mixins.py 共用（DR-4）；default-deny（AR-4），
    formatter 仍永不吃 exc_info（A5/OC-3 硬防线保留）。
    """
    if not getattr(settings, "LOG_STACK_FRAMES", False):
        return {}
    return {"stack_frames": _extract_stack_frames(exc)}
