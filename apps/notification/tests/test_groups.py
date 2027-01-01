"""
groups.py 单元测试 (BF-278)

覆盖:
- fast-path 三条件边界 (85/86 字符、ASCII 字符集、h_ 前缀排除)
- hash 路径输出形态 (总长 80、notifications_h_ 前缀、sha256 hex)
- fast-path 与 hash 输出不相交断言
"""

import re

import pytest

from apps.notification.groups import notification_group_name


class TestNotificationGroupNameFastPath:
    """fast-path 直拼三条件边界"""

    def test_85_chars_uses_fast_path(self):
        """14 + 85 = 99 < 100 → fast-path 直拼"""
        jobcode = "a" * 85
        result = notification_group_name(jobcode)
        assert result == f"notifications_{jobcode}"
        assert not result.startswith("notifications_h_")

    def test_86_chars_uses_hash_path(self):
        """14 + 86 = 100 不满足 < 100 → hash 路径"""
        jobcode = "a" * 86
        result = notification_group_name(jobcode)
        assert result.startswith("notifications_h_")
        assert len(result) == 80  # 14 + 2 + 64 (sha256 hex)

    def test_valid_ascii_chars_fast_path(self):
        """合法 ASCII 字符集 [A-Za-z0-9_.-]+ 走 fast-path"""
        for jobcode in ["EMP001", "EMP-B1", "ws.test.a", "user_123", "ABC.def-123"]:
            result = notification_group_name(jobcode)
            assert result == f"notifications_{jobcode}"
            assert not result.startswith("notifications_h_")

    def test_h_prefix_uses_hash_path(self):
        """h_ 前缀一律走哈希路径 (第三条件排除)"""
        for jobcode in ["h_user", "h_special", "h_123"]:
            result = notification_group_name(jobcode)
            assert result.startswith("notifications_h_")
            assert len(result) == 80

    def test_invalid_chars_use_hash_path(self):
        """非法字符 (中文、空格、特殊符号) 走哈希路径"""
        for jobcode in ["测试员", "user name", "user@123", "user#1", "user/123"]:
            result = notification_group_name(jobcode)
            assert result.startswith("notifications_h_")
            assert len(result) == 80


class TestNotificationGroupNameHashPath:
    """hash 路径输出形态"""

    def test_hash_output_length_80(self):
        """hash 输出总长 80 (notifications_h_ + 64 hex)"""
        jobcode = "h_test"
        result = notification_group_name(jobcode)
        assert len(result) == 80
        assert result.startswith("notifications_h_")

    def test_hash_output_is_hex(self):
        """hash 输出为 sha256 hex (64 字符 0-9a-f)"""
        jobcode = "h_hex_test"
        result = notification_group_name(jobcode)
        hash_part = result[len("notifications_h_"):]
        assert len(hash_part) == 64
        assert re.match(r"^[0-9a-f]{64}$", hash_part)

    def test_hash_deterministic(self):
        """同一工号多次调用输出一致 (sha256 确定性)"""
        jobcode = "h_deterministic"
        result1 = notification_group_name(jobcode)
        result2 = notification_group_name(jobcode)
        assert result1 == result2


class TestNotificationGroupNameDisjointness:
    """fast-path 与 hash 输出不相交断言"""

    def test_fast_path_never_starts_with_hash_prefix(self):
        """fast-path 输出必不以 notifications_h_ 开头 (第三条件保证)"""
        for jobcode in ["EMP001", "test.user", "abc-123", "a" * 50]:
            result = notification_group_name(jobcode)
            assert not result.startswith("notifications_h_")

    def test_hash_path_always_starts_with_hash_prefix(self):
        """hash 输出必以 notifications_h_ 开头"""
        for jobcode in ["h_x", "测试员", "user@1", "a" * 86]:
            result = notification_group_name(jobcode)
            assert result.startswith("notifications_h_")

    def test_fast_path_and_hash_outputs_never_equal(self):
        """同一工号的 fast-path 与 hash 输出形态不相交 (即使理论上碰撞)"""
        # 选取一个满足 fast-path 条件的工号
        jobcode = "safe_user_123"
        fast_result = notification_group_name(jobcode)
        
        # 构造一个会走 hash 路径的相似工号
        hash_jobcode = "h_safe_user_123"
        hash_result = notification_group_name(hash_jobcode)
        
        # 两者形态必不相交
        assert not fast_result.startswith("notifications_h_")
        assert hash_result.startswith("notifications_h_")
        assert fast_result != hash_result