"""
通知群组名单源 (BF-278, DR-1)

notification_group_name(jobcode) 是通知频道群组名的唯一来源:
consumer 入组、notification_service 两处 group_send 均须调用本函数,
禁止裸拼接 f"notifications_{jobcode}"。

fast-path 直拼三条件(全过才直拼):
1. 字符集 [A-Za-z0-9_.-]+(显式 ASCII, 不依赖 \\d 的 Unicode 语义);
2. len("notifications_") + len(jobcode) < 100(工号上限 85: 14+85=99<100,
   86 是首个哈希样本);
3. 不以 h_ 开头(排除与哈希输出形态相交)。

否则返回 notifications_h_<sha256(jobcode)>(总长 80)。

不相交证明: hash 输出必以 notifications_h_ 开头, 而 fast-path 第三条件
已排除该形态; 两个 hash 之间由 sha256 抗碰撞保证。

瞬态副作用: 未命中 fast-path 的既有工号(h_ 前缀、非法字符、Unicode
数字、超长)群组名会变化——channels 群组为瞬态, 重连即按新名重入组,
无持久化负担。
"""

import hashlib
import re


_PREFIX = "notifications_"
# 14 + 85 = 99 < 100; 工号 86 字符起走哈希路径
_MAX_DIRECT_LEN = 100
_SAFE_CHARS_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_HASH_PREFIX = "notifications_h_"


def notification_group_name(jobcode: str) -> str:
    """返回工号对应的通知群组名(唯一来源, DR-1)。

    fast-path 三条件全过直拼 notifications_<jobcode>;
    否则返回 notifications_h_<sha256(jobcode)>(总长 80)。
    """
    if _SAFE_CHARS_RE.match(jobcode) and len(_PREFIX) + len(jobcode) < _MAX_DIRECT_LEN and not jobcode.startswith("h_"):
        return f"{_PREFIX}{jobcode}"
    digest = hashlib.sha256(jobcode.encode("utf-8")).hexdigest()
    return f"{_HASH_PREFIX}{digest}"
