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
