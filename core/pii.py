"""
日志标识脱敏单源（BF-261 发现 7-5）

【为何单源】throttles.py / mixins.py / audit_adapter.py 三处日志/description
打印 username@ip——`backends.py:44-48` 支持手机号登录（auth_username 可为
手机号），username 构成 PII。三处各自内联掩码会造第二实现，收敛到本模块单源（DR-4）。

【与 audit_sanitizer 的边界】audit_sanitizer.AUDIT_SENSITIVE_FIELD_MASKERS 是
审计快照「字段名→masker」登记表（BF-254 裁定仅 employee_phone，采购单价刻意
不入）；本模块是「日志标识字符串」掩码，面向日志行/description 文本，二者职责
不同、互不替代。手机号掩码复用 utils.string_utils.mask_phone_number（前3后4）。
"""

import ipaddress
import re

from utils.string_utils import mask_phone_number


__all__ = ["mask_email", "mask_ip", "mask_login_identifier", "mask_phone_number"]


def mask_email(email: str) -> str:
    """邮箱掩码：本地部分前3后4（≤7 全掩码）、@ 后域名保留。

    复用 mask_phone_number 的前3后4 口径保持仓内一致；无 @ 或空串原样返回。

    >>> mask_email("alice.wonderland@corp.example.com")
    'ali*********land@corp.example.com'
    """
    if not email or "@" not in email:
        return email
    local, _, domain = email.rpartition("@")
    if len(local) <= 7:
        masked_local = "*" * len(local)
    else:
        masked_local = mask_phone_number(local)
    return f"{masked_local}@{domain}"


def mask_login_identifier(identifier: str) -> str:
    """登录标识掩码：手机号→前3后4，手机号@域名→仅掩码用户部分，邮箱→mask_email，其余原样。

    【BF-261 R7 扩展】识别 +86 前缀/空格/连字符分隔的 11 位手机号（如 +8613812345678、
    138-1234-5678、138 1234 5678），输出保留 +86 前缀（若原值有）+ 前3后4 掩码。
    邮箱本地部为手机号时同识别。

    throttles/mixins/audit_adapter 日志接入统一走本函数（单源 DR-4）。
    短用户名/工号/回退标识（anonymous）原样透传，零误伤。

    >>> mask_login_identifier("13812345678")
    '138****5678'
    >>> mask_login_identifier("emp-001")
    'emp-001'
    >>> mask_login_identifier("+8613812345678")
    '+86138****5678'
    >>> mask_login_identifier("138-1234-5678")
    '138-****-5678'
    """
    if not identifier:
        return identifier
    if "@" in identifier:
        user_part, _, domain = identifier.rpartition("@")
        # 邮箱本地部为手机号时同识别（+86/分隔符形态）
        masked_user = _mask_phone_with_prefix(user_part)
        if masked_user:
            return f"{masked_user}@{domain}"
        return mask_email(identifier)
    # 非邮箱：尝试识别手机号（含 +86/分隔符形态）
    masked = _mask_phone_with_prefix(identifier)
    if masked:
        return masked
    return identifier


def _mask_phone_with_prefix(value: str) -> str | None:
    """【BF-261 R7】识别并掩码手机号（含 +86 前缀/空格/连字符分隔形态）。

    返回掩码后的字符串（保留 +86 前缀若原值有），非手机号返回 None。
    识别规则：剥离 +86 前缀/空格/连字符后为 11 位数字。
    """
    if not value:
        return None
    # 剥离 +86 前缀（若原值有）
    has_plus_86 = value.startswith("+86")
    stripped = value[3:] if has_plus_86 else value
    # 剥离空格/连字符分隔符
    digits_only = re.sub(r"[\s\-]", "", stripped)
    # 识别 11 位纯数字手机号
    if digits_only.isdigit() and len(digits_only) == 11:
        masked_digits = mask_phone_number(digits_only)  # 前3后4，中间 *
        # 保留 +86 前缀（若原值有）+ 按原分隔符形态掩码
        if has_plus_86:
            return f"+86{masked_digits}"
        # 无 +86：检查原值分隔符形态，按形态掩码
        if "-" in stripped:
            # 138-1234-5678 → 138-****-5678（按原分隔符位置掩码中段）
            parts = stripped.split("-")
            if len(parts) == 3:
                return f"{parts[0]}-****-{parts[2]}"
        elif " " in stripped:
            # 138 1234 5678 → 138 **** 5678
            parts = stripped.split(" ")
            if len(parts) == 3:
                return f"{parts[0]} **** {parts[2]}"
        # 无分隔符或形态不符：直接返回前3后4
        return masked_digits
    return None


def mask_ip(ip: str) -> str:
    """【BF-261 R6】IP 地址掩码：IPv4 前两段 a.b.*.*，IPv6 前两组 xxxx:xxxx::****。

    空串/"unknown" 原样返回；非法输入统一 [REDACTED]（不回显任意字符串）。
    zone ID 形态（含 %，如 fe80::1%lo0）判为非法 → [REDACTED]（避免三冒号异常输出）。
    throttles/mixins 日志接入统一走本函数（单源 DR-4）。

    >>> mask_ip("192.168.1.100")
    '192.168.*.*'
    >>> mask_ip("2001:db8:85a3:0:0:8a2e:370:7334")
    '2001:db8::****'
    >>> mask_ip("unknown")
    'unknown'
    >>> mask_ip("fe80::1%lo0")
    '[REDACTED]'
    """
    if not ip or ip == "unknown":
        return ip
    # zone ID 形态（含 %）判为非法（避免 ipaddress 解析后按 : 分割产出三冒号）
    if "%" in ip:
        return "[REDACTED]"
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "[REDACTED]"  # 非法输入统一 [REDACTED]，不泄露任意字符串
    if isinstance(addr, ipaddress.IPv4Address):
        # IPv4：前两段保留，后两段 *.*
        parts = str(addr).split(".")
        return f"{parts[0]}.{parts[1]}.*.*"
    # IPv6：前两组保留，后接 ::****
    parts = str(addr).split(":")
    return f"{parts[0]}:{parts[1]}::****"
