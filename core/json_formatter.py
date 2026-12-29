"""
结构化 JSON 日志格式化器

满足 OC-2 可观测性契约:日志必须结构化(JSON),至少包含 time、level、trace_id、message、module。
"""

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any


# 【BF-261 R2】栈帧上限与绝对路径特征（模块级常量；延迟导入避免 dictConfig 循环）
_MAX_STACK_FRAMES_FALLBACK = 20  # 与 core/error_reporting.MAX_STACK_FRAMES 同步
_ABSOLUTE_PATH_RE = re.compile(r"^([A-Za-z]:[/\\]|[/\\]|\.\.([/\\]|$))")

# B1: 前端错误日志白名单。default-deny: 未登记 extra 字段一律不落盘。
_EXTRA_WHITELIST = frozenset(
    {
        "client_trace_id",
        "client_time",
        "frontend_module",
        "release",
        "env",
        "route",
        "frontend_context",
        "error_type",
        "error_message",
        # 【BF-261 7-3】受控栈帧摘要(仅相对路径/行号/函数名,LOG_STACK_FRAMES 门控,
        # default-deny;A5/OC-3 硬防线保留——formatter 仍永不吃 exc_info)
        "stack_frames",
    }
)


def _sanitize_stack_frames(value: Any) -> list[dict[str, Any]] | None:
    """【BF-261 R2】stack_frames 白名单值形状守卫（default-deny 只挡键名不挡值）。

    仅接受 list、长度 ≤ MAX_STACK_FRAMES、元素为 dict 且键集恰为 {file,line,function}；
    file 为非空相对路径（拒绝对路径/盘符/..//反斜杠）；line 为 int（非 bool）或 None；
    function 为 str。任一违规丢弃整个 stack_frames（返回 None），不抛异常——白名单键
    的误传值不得突破 A5/OC-3（源码行/局部变量/绝对路径泄露面）。

    【延迟导入】MAX_STACK_FRAMES 从 core/error_reporting 延迟取（dictConfig 时序），
    失败回退模块级常量 _MAX_STACK_FRAMES_FALLBACK（20，与单源同步）。
    """
    try:
        from core.error_reporting import MAX_STACK_FRAMES
    except ImportError:  # pragma: no cover - dictConfig 早期时序兜底
        MAX_STACK_FRAMES = _MAX_STACK_FRAMES_FALLBACK
    if not isinstance(value, list) or len(value) > MAX_STACK_FRAMES:
        return None
    sanitized: list[dict[str, Any]] = []
    for frame in value:
        if not isinstance(frame, dict) or set(frame.keys()) != {"file", "line", "function"}:
            return None
        file_value, line_value, function_value = frame["file"], frame["line"], frame["function"]
        if not isinstance(file_value, str) or not file_value:
            return None
        if _ABSOLUTE_PATH_RE.match(file_value) or "\\" in file_value:
            return None
        if not isinstance(line_value, int) or isinstance(line_value, bool):
            if line_value is not None:
                return None
        if not isinstance(function_value, str):
            return None
        sanitized.append({"file": file_value, "line": line_value, "function": function_value})
    return sanitized


class StructuredJSONFormatter(logging.Formatter):
    """
    将日志记录格式化为 JSON 结构。
    字段: time, level, logger, module, message, trace_id, extra
    """

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, Any] = {
            "time": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "message": record.getMessage(),
        }

        # 透传 trace_id:漏挂 TraceIDFilter / 空值时兜底 "-",闭合 OC-2 五字段恒存在
        log_entry["trace_id"] = getattr(record, "trace_id", None) or "-"

        for extra_key in _EXTRA_WHITELIST:
            if hasattr(record, extra_key):
                raw_value = getattr(record, extra_key)
                if extra_key == "stack_frames":
                    # 【BF-261 R2】结构化栈帧须过形状守卫；违规值整组丢弃（不抛异常）
                    sanitized = _sanitize_stack_frames(raw_value)
                    if sanitized is not None:
                        log_entry[extra_key] = sanitized
                else:
                    log_entry[extra_key] = raw_value

        # 附加异常信息
        # 【A5/OC-3/BF-208】只留异常类型；message/traceback 一律不落盘（凭据/业务值泄露面）
        if record.exc_info and record.exc_info[1]:
            log_entry["exception"] = {"type": type(record.exc_info[1]).__name__}

        return json.dumps(log_entry, ensure_ascii=False, default=str)
