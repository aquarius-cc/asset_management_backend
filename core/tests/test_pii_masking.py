"""
core/pii.py 日志标识脱敏单测（BF-261 发现 7-5）

背景：throttles.py:118,148、mixins.py:51,57,63、audit_adapter.py:26,45
的日志/description 打印 username@ip——`backends.py:44-48` 支持手机号登录
（auth_username 可为手机号），故 username 构成 PII，须掩码后落日志。

红点（对未掩码实现必红）：
- TestMaskLoginIdentifier.test_phone_login_identifier_masked —— 11 位手机号
  掩码形态断言（日志不得含完整手机号）。
- TestMaskLoginIdentifier.test_non_phone_identifier_unchanged —— 短用户名/
  工号原样透传（零误伤）。
- TestMaskLoginIdentifier.test_email_masked —— 邮箱本地部分掩码、域名保留。
"""

import pytest

from core.pii import mask_email, mask_login_identifier


class TestMaskLoginIdentifier:
    """mask_login_identifier：手机号登录标识掩码、非手机号原样"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("13812345678", "138****5678"),  # 11 位手机号 → 前3后4（复用 mask_phone_number 口径）
            ("13812345678@corp.example.com", "138****5678@corp.example.com"),  # 手机号@域名 → 仅掩码用户部分
            ("emp-001", "emp-001"),  # 工号原样
            ("lock_u1", "lock_u1"),  # 短用户名原样（测试夹具常见形态）
            ("anonymous", "anonymous"),  # 回退标识原样
            ("", ""),  # 空串原样
        ],
    )
    def test_phone_login_identifier_masked(self, raw: str, expected: str) -> None:
        assert mask_login_identifier(raw) == expected

    def test_email_masked(self) -> None:
        """邮箱本地部分掩码（前3后4，len-7 星）、@ 后域名保留（audit_adapter description 接入面）"""
        assert mask_login_identifier("alice.wonderland@corp.example.com") == "ali*********land@corp.example.com"

    def test_short_email_local_part_fully_masked(self) -> None:
        """本地部分 ≤2 字符时全掩码（防泄露短本地名）"""
        assert mask_login_identifier("ab@corp.example.com") == "**@corp.example.com"


class TestMaskEmail:
    """mask_email：邮箱掩码单函数口径"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("alice.wonderland@corp.example.com", "ali*********land@corp.example.com"),
            ("ab@corp.example.com", "**@corp.example.com"),
            ("a@b.c", "*@b.c"),
            ("", ""),
            ("not-an-email", "not-an-email"),  # 无 @ 原样
        ],
    )
    def test_mask_email(self, raw: str, expected: str) -> None:
        assert mask_email(raw) == expected


class TestMaskIp:
    """【BF-261 R6】mask_ip：IPv4/IPv6 地址掩码（前两段保留）"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("192.168.1.100", "192.168.*.*"),  # IPv4 前两段保留
            ("10.0.0.1", "10.0.*.*"),
            ("2001:db8:85a3:0:0:8a2e:370:7334", "2001:db8::****"),  # IPv6 前两组保留
            ("fe80::1%lo0", "[REDACTED]"),  # 非法 IPv6（zone ID 不被 ipaddress 解析）→ [REDACTED]
            ("", ""),  # 空串原样
            ("unknown", "unknown"),  # unknown 原样
            ("not-an-ip", "[REDACTED]"),  # 非法输入统一 [REDACTED]（不泄露任意字符串）
            ("999.999.999.999", "[REDACTED]"),  # 非法 IPv4 → [REDACTED]
        ],
    )
    def test_mask_ip(self, raw: str, expected: str) -> None:
        from core.pii import mask_ip

        assert mask_ip(raw) == expected


class TestMaskLoginIdentifierWithPrefix:
    """【BF-261 R7】mask_login_identifier：+86 前缀/空格/连字符分隔手机号识别"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("+8613812345678", "+86138****5678"),  # +86 前缀 → 保留前缀 + 前3后4
            ("138-1234-5678", "138-****-5678"),  # 连字符分隔 → 按原形态掩码
            ("138 1234 5678", "138 **** 5678"),  # 空格分隔 → 按原形态掩码
            ("+86 138 1234 5678", "+86138****5678"),  # +86 + 空格（混合形态）→ 统一前3后4（空格剥离）
            ("13812345678@corp.example.com", "138****5678@corp.example.com"),  # 邮箱本地部为手机号
            ("+8613812345678@corp.example.com", "+86138****5678@corp.example.com"),  # 邮箱本地部含 +86
            ("emp-001", "emp-001"),  # 工号原样（零误伤）
            ("anonymous", "anonymous"),  # 回退标识原样
        ],
    )
    def test_mask_phone_with_prefix_and_separators(self, raw: str, expected: str) -> None:
        assert mask_login_identifier(raw) == expected


class TestDoctestAccuracy:
    """【BF-261 R7 订正】doctest 精确值验证（9 星而非 7 星）"""

    def test_mask_email_doctest_9_stars(self) -> None:
        """mask_email doctest：alice.wonderland 本地部 16 字符 → 9 星（与 test_pii_masking.py:40,53 对齐）"""
        import doctest

        from core import pii

        doctest.run_docstring_examples(
            pii.mask_email,
            {"mask_email": pii.mask_email},
            verbose=False,
        )
        # doctest 通过即绿（无 AssertionError）；若 doctest 错误会在此抛异常

    def test_mask_login_identifier_doctest_plus_86(self) -> None:
        """mask_login_identifier doctest：+8613812345678 → +86138****5678（R7 扩展）"""
        import doctest

        from core import pii

        doctest.run_docstring_examples(
            pii.mask_login_identifier,
            {"mask_login_identifier": pii.mask_login_identifier},
            verbose=False,
        )
        # doctest 通过即绿
