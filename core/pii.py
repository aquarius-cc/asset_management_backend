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

from utils.string_utils import mask_phone_number


__all__ = ["mask_email", "mask_login_identifier", "mask_phone_number"]


def mask_email(email: str) -> str:
    """邮箱掩码：本地部分前3后4（≤7 全掩码）、@ 后域名保留。

    复用 mask_phone_number 的前3后4 口径保持仓内一致；无 @ 或空串原样返回。

    >>> mask_email("alice.wonderland@corp.example.com")
    'ali*******land@corp.example.com'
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

    throttles/mixins/audit_adapter 日志接入统一走本函数（单源 DR-4）。
    短用户名/工号/回退标识（anonymous）原样透传，零误伤。

    >>> mask_login_identifier("13812345678")
    '138****5678'
    >>> mask_login_identifier("emp-001")
    'emp-001'
    """
    if not identifier:
        return identifier
    if "@" in identifier:
        user_part, _, domain = identifier.rpartition("@")
        if user_part.isdigit() and len(user_part) == 11:
            return f"{mask_phone_number(user_part)}@{domain}"
        return mask_email(identifier)
    if identifier.isdigit() and len(identifier) == 11:
        return mask_phone_number(identifier)
    return identifier
