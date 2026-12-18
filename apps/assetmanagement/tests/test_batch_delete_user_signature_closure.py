"""B-47 批删签名收口红测(规则 B14, backend-business-rules.md:237)。

覆盖 4 处 batch_delete_* 的 user kw-only 必填契约:
- 逐方法 list(sig.parameters) 正向锁(防 * 插错位置挤掉 operator_jobcode)
- operator_jobcode 为 POSITIONAL_OR_KEYWORD / user 为 KEYWORD_ONLY 且无默认值
- 缺 user 绑定失败 / 位置溢出绑定失败

全部断言基于 inspect.signature 与 Signature.bind, 不执行函数体、无 DB 依赖。
"""

import inspect
from collections.abc import Callable
from typing import Any

import pytest

from apps.assetmanagement.services.asset_lifecycle_mixin import AssetLifecycleMixin
from apps.assetmanagement.services.damaged_asset_service import DamagedAssetService
from apps.unregisteredasset.services import UnregisteredAssetService


# (方法, 期望参数顺序, 缺 user 所需位置参个数, 位置溢出所需位置参个数)
_CASES: list[tuple[Callable[..., Any], list[str], int, int]] = [
    (
        DamagedAssetService.batch_delete_asset_recordcodes,
        ["asset_recordcodes", "operator_jobcode", "operator_name", "user"],
        3,
        4,
    ),
    (
        AssetLifecycleMixin.batch_delete_lifecycle_asset,
        ["ids", "delete_service_method", "operator_jobcode", "operator_name", "user"],
        2,
        5,
    ),
    (
        AssetLifecycleMixin.batch_delete_repair_asset,
        ["ids", "operator_jobcode", "operator_name", "user"],
        1,
        4,
    ),
    (
        UnregisteredAssetService.batch_delete_unregistered,
        ["ids", "operator_jobcode", "operator_name", "user"],
        2,
        4,
    ),
]


@pytest.mark.parametrize(
    ("func", "expected_names", "required_positional", "overflow_positional"),
    _CASES,
    ids=[case[0].__name__ for case in _CASES],
)
class TestBatchDeleteUserKwOnlyRequired:
    """签名红测: user 必须 kw-only 必填, 且不得挤掉 operator_jobcode 位置参"""

    def test_parameter_order_locked(self, func, expected_names, required_positional, overflow_positional) -> None:
        """参数顺序与名称逐字锁定(防 * 插错位置导致语义漂移)"""
        assert list(inspect.signature(func).parameters) == expected_names

    def test_operator_jobcode_stays_positional(
        self, func, expected_names, required_positional, overflow_positional
    ) -> None:
        """operator_jobcode 仍是 POSITIONAL_OR_KEYWORD, 不得被挤成 kw-only"""
        params = inspect.signature(func).parameters
        assert params["operator_jobcode"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert params["user"].kind is inspect.Parameter.KEYWORD_ONLY
        assert params["user"].default is inspect.Parameter.empty

    def test_missing_user_fails_to_bind(self, func, expected_names, required_positional, overflow_positional) -> None:
        """补齐位置参但省去 user -> 绑定阶段 TypeError"""
        signature = inspect.signature(func)
        with pytest.raises(TypeError):
            signature.bind(*([object()] * required_positional))

    def test_positional_overflow_fails_to_bind(
        self, func, expected_names, required_positional, overflow_positional
    ) -> None:
        """位置参溢出 -> 绑定阶段 TypeError(证 * 边界真实存在)"""
        signature = inspect.signature(func)
        with pytest.raises(TypeError):
            signature.bind(*([object()] * overflow_positional))
