"""StructuredJSONFormatter extra 字段白名单回归（B1/OC-2）。"""

import json
import logging

from core.json_formatter import StructuredJSONFormatter


def _record(**extras):
    record = logging.LogRecord(
        name="frontend.error",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="frontend log received",
        args=(),
        exc_info=None,
    )
    for key, value in extras.items():
        setattr(record, key, value)
    return record


class TestExtraWhitelist:
    def test_whitelisted_extra_fields_are_emitted(self):
        record = _record(
            client_trace_id="trace-abc",
            client_time="2026-11-16T10:00:00+08:00",
            frontend_module="AssetDetail",
            release="v1.2.3",
            env="production",
            route="/assets/",
            frontend_context={"route": "/assets/", "status": "failed"},
            error_type="TypeError",
            error_message="x is undefined",
            internal_secret="s3cr3t",
        )
        payload = json.loads(StructuredJSONFormatter().format(record))

        assert payload["client_trace_id"] == "trace-abc"
        assert payload["client_time"] == "2026-11-16T10:00:00+08:00"
        assert payload["frontend_module"] == "AssetDetail"
        assert payload["release"] == "v1.2.3"
        assert payload["env"] == "production"
        assert payload["route"] == "/assets/"
        assert payload["frontend_context"] == {"route": "/assets/", "status": "failed"}
        assert payload["error_type"] == "TypeError"
        assert payload["error_message"] == "x is undefined"
        assert "internal_secret" not in payload
        assert "s3cr3t" not in json.dumps(payload, ensure_ascii=False)

    def test_unknown_extra_fields_are_dropped(self):
        record = _record(password="s3cr3t", request_body="cookie=abc")
        payload = json.loads(StructuredJSONFormatter().format(record))

        assert "password" not in payload
        assert "request_body" not in payload
        assert "s3cr3t" not in json.dumps(payload, ensure_ascii=False)

    def test_no_extra_keeps_base_shape(self):
        record = _record()
        payload = json.loads(StructuredJSONFormatter().format(record))

        assert {"time", "level", "logger", "module", "message"} <= payload.keys()
        assert {"client_trace_id", "frontend_context", "error_message"}.isdisjoint(payload.keys())


def test_exception_payload_only_keeps_type():
    """BF-208/OC-3: exception 字段只留类型, message/traceback 一律不落盘"""
    record = logging.LogRecord(
        name="t",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="m",
        args=(),
        exc_info=(RuntimeError, RuntimeError("secret db://..."), None),
    )
    payload = json.loads(StructuredJSONFormatter().format(record))

    assert payload["exception"] == {"type": "RuntimeError"}
    assert "secret" not in json.dumps(payload, ensure_ascii=False)


class TestTraceIdAlwaysPresent:
    """OC-2 五字段恒存在：formatter 不依赖 TraceIDFilter 是否挂上"""

    def test_trace_id_absent_falls_back_to_dash(self):
        payload = json.loads(StructuredJSONFormatter().format(_record()))
        assert payload["trace_id"] == "-"
        assert {"time", "level", "trace_id", "message", "module"} <= payload.keys()

    def test_trace_id_falsy_falls_back_to_dash(self):
        for raw in ("", None):
            payload = json.loads(StructuredJSONFormatter().format(_record(trace_id=raw)))
            assert payload["trace_id"] == "-"

    def test_trace_id_present_is_preserved(self):
        payload = json.loads(StructuredJSONFormatter().format(_record(trace_id="req-abc-123")))
        assert payload["trace_id"] == "req-abc-123"


class TestStackFramesShapeGuard:
    """【BF-261 R2】stack_frames 白名单值形状守卫（违规丢弃不抛异常）"""

    def test_valid_stack_frames_pass_through(self):
        """合法帧列表（三键 + 相对路径）透传"""
        from core.error_reporting import MAX_STACK_FRAMES

        valid_frames = [
            {"file": "core/service.py", "line": 42, "function": "process"},
            {"file": "apps/views.py", "line": 100, "function": "get"},
        ]
        record = _record(stack_frames=valid_frames)
        payload = json.loads(StructuredJSONFormatter().format(record))

        assert payload["stack_frames"] == valid_frames
        assert len(payload["stack_frames"]) <= MAX_STACK_FRAMES

    def test_absolute_path_frame_dropped(self):
        """绝对路径帧（盘符/Unix 根）整组丢弃"""
        for bad_file in ("C:\\Users\\secret\\code.py", "/etc/passwd", "../relative/../escape.py"):
            record = _record(stack_frames=[{"file": bad_file, "line": 1, "function": "f"}])
            payload = json.loads(StructuredJSONFormatter().format(record))
            assert "stack_frames" not in payload, f"绝对路径未丢弃: {bad_file}"

    def test_wrong_key_set_dropped(self):
        """帧键集非恰为 {file,line,function} 整组丢弃"""
        for bad_frame in (
            {"file": "a.py", "line": 1},  # 缺 function
            {"file": "a.py", "line": 1, "function": "f", "extra": "x"},  # 多键
            {"path": "a.py", "line": 1, "function": "f"},  # 键名错误
        ):
            record = _record(stack_frames=[bad_frame])
            payload = json.loads(StructuredJSONFormatter().format(record))
            assert "stack_frames" not in payload, f"错误键集未丢弃: {bad_frame}"

    def test_over_max_frames_dropped(self):
        """超 MAX_STACK_FRAMES（20 帧）整组丢弃"""
        from core.error_reporting import MAX_STACK_FRAMES

        over_frames = [{"file": f"f{i}.py", "line": i, "function": "g"} for i in range(MAX_STACK_FRAMES + 1)]
        record = _record(stack_frames=over_frames)
        payload = json.loads(StructuredJSONFormatter().format(record))

        assert "stack_frames" not in payload, f"超 {MAX_STACK_FRAMES} 帧未丢弃"

    def test_non_list_or_non_dict_dropped(self):
        """非 list 或元素非 dict 整组丢弃（不抛异常）"""
        for bad_value in (
            "not-a-list",
            {"file": "a.py", "line": 1, "function": "f"},  # dict 非 list
            [{"file": "a.py", "line": 1, "function": "f"}, "not-a-dict"],  # 元素非 dict
            [None],
        ):
            record = _record(stack_frames=bad_value)
            payload = json.loads(StructuredJSONFormatter().format(record))
            assert "stack_frames" not in payload, f"非法规则未丢弃: {bad_value}"

    def test_line_bool_or_non_int_dropped(self):
        """line 为 bool 或非 int（且非 None）整组丢弃"""
        for bad_line in (True, False, "42", 3.14):
            record = _record(stack_frames=[{"file": "a.py", "line": bad_line, "function": "f"}])
            payload = json.loads(StructuredJSONFormatter().format(record))
            assert "stack_frames" not in payload, f"line={bad_line} 未丢弃"

    def test_line_none_passes(self):
        """line 为 None 合法（extract_tb 可能返回 None lineno）"""
        record = _record(stack_frames=[{"file": "a.py", "line": None, "function": "f"}])
        payload = json.loads(StructuredJSONFormatter().format(record))

        assert payload["stack_frames"][0]["line"] is None

    def test_drop_does_not_raise_exception(self):
        """形状守卫违规值丢弃而非抛异常（formatter 不得崩溃）"""
        # 各种非法形态不应导致 format() 抛异常
        for bad_value in (None, "string", 123, [], [{}], [{"file": ""}]):
            record = _record(stack_frames=bad_value)
            payload = json.loads(StructuredJSONFormatter().format(record))  # 不抛异常即绿
            assert "stack_frames" not in payload or payload["stack_frames"] == []
