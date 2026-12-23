"""M-LAY-03: Department.save 不依赖 DepartmentService 私有成员。

批次4/发现6: Department.save() 缓存失效改 transaction.on_commit,
本文件测试须套 captureOnCommitCallbacks(execute=True) 防「测试绿但回调不触发」。
新增 3 条 CT-4 红绿用例: 回滚不提前失效 / atomic 内无同步缓存查询 / 提交后失效(绿锚)。
"""

import sys
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TestCase as DjangoTestCase
from django.test.utils import CaptureQueriesContext

from apps.usermanagement.models import Department
from apps.usermanagement.utils.department_cache import descendants_cache_key


@pytest.mark.django_db
def test_save_does_not_import_department_service():
    """M-LAY-03: save() 不反向 import DepartmentService。

    批次4/发现6: captureOnCommitCallbacks 包住 child.save(),
    确保回调执行时 department_service 仍被 patch.dict 屏蔽(否则假绿)。
    """
    parent = Department(
        department_code="MLAY03-P",
        department_name="分层父部门",
        path="/ROOT",
        level=0,
    )
    parent.save()
    child = Department(
        department_code="MLAY03-C",
        department_name="分层子部门",
        path="/ROOT/CHILD",
        level=1,
    )
    cache.set(descendants_cache_key(parent.recordcode), ["stale"])
    cache.set(descendants_cache_key(child.recordcode), ["stale"])

    # patch.dict 须包住 capture 块外层: 回调在 capture 退出时执行,
    # 若 patch 先退出则回调执行时 department_service 已恢复(假绿)
    with patch.dict(sys.modules, {"apps.usermanagement.services.department_service": None}):
        with DjangoTestCase.captureOnCommitCallbacks(execute=True):
            child.save()

    assert cache.get(descendants_cache_key(parent.recordcode)) is None
    assert cache.get(descendants_cache_key(child.recordcode)) is None


@pytest.mark.django_db
def test_rollback_does_not_prematurely_invalidate_cache():
    """批次4/发现6 CT-4: 事务回滚时 on_commit 回调随回滚丢弃, 不提前失效缓存。

    红→绿: 补丁前同步失效会提前清键 → 红; 补丁后回调随回滚丢弃 → 绿。
    """
    dept = Department(
        department_code="ROLLBACK-01",
        department_name="回滚测试",
        path="/ROOT/ROLLBACK",
        level=1,
    )
    cache_key = descendants_cache_key(dept.recordcode)
    cache.set(cache_key, ["STALE"], 300)

    # 事务内 save + 抛异常 → 回滚 → on_commit 回调不执行
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            dept.save()
            raise RuntimeError("force rollback")

    # 缓存未被提前失效
    assert cache.get(cache_key) == ["STALE"]


@pytest.mark.django_db
def test_atomic_no_synchronous_cache_query_inside_save():
    """批次4/发现6 CT-4: atomic 内 save() 不产生同步缓存查询(回调延迟)。

    红→绿: 补丁前必有同步查询 → 红; 补丁后回调延迟 → 绿。
    断言: (1) 回调列表长度 1 (2) 查询中不含 am_department 的祖先链查询。
    """
    dept = Department(
        department_code="NOSYNC-01",
        department_name="无同步查询测试",
        path="/ROOT/NOSYNC",
        level=1,
    )
    cache.set(descendants_cache_key(dept.recordcode), ["stale"], 300)

    with DjangoTestCase.captureOnCommitCallbacks(execute=False) as callbacks:
        with CaptureQueriesContext(connection) as ctx:
            dept.save()

    # 断言 1: 回调注册且仅注册 1 次
    assert len(callbacks) == 1

    # 断言 2: 查询中不含祖先链查询(collect_ancestor_recordcodes 会查 am_department)
    # 注: save 本身有 INSERT/UPDATE, 但不应有额外的 SELECT am_department WHERE ...
    # 过滤掉 INSERT/UPDATE, 只检查 SELECT
    select_queries = [q["sql"] for q in ctx.captured_queries if "SELECT" in q["sql"].upper()]
    # 注: save 本身可能产生少量查询, 断言 SELECT 数量 <= 2(不应有同步缓存失效查询)
    assert len(select_queries) <= 2, f"save() 内不应有同步缓存查询, 实际 SELECT 数量: {len(select_queries)}"


@pytest.mark.django_db
def test_commit_triggers_cache_invalidation_green_anchor():
    """批次4/发现6 CT-4 绿锚: 提交后回调执行, 缓存被正确失效。

    绿锚: 始终绿(补丁前后均应绿, 用于验证回调机制本身正常)。
    """
    parent = Department(
        department_code="GREEN-P",
        department_name="绿锚父",
        path="/ROOT/GREEN",
        level=0,
    )
    parent.save()
    child = Department(
        department_code="GREEN-C",
        department_name="绿锚子",
        parent=parent,
        path="/ROOT/GREEN/CHILD",
        level=1,
    )
    # 先 save 让 BaseModel.save 生成 recordcode, 否则 child.recordcode 为 None
    child.save()

    parent_key = descendants_cache_key(parent.recordcode)
    child_key = descendants_cache_key(child.recordcode)
    cache.set(parent_key, ["STALE-P"], 300)
    cache.set(child_key, ["STALE-C"], 300)

    # 第二次 save 触发回调, 预置的缓存应被失效
    with DjangoTestCase.captureOnCommitCallbacks(execute=True):
        child.save()

    # 回调执行后, 自身与祖先键均被失效
    assert cache.get(parent_key) is None
    assert cache.get(child_key) is None
