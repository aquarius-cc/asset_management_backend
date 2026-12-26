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
