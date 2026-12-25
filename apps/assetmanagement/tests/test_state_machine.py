"""资产状态机核心测试(CT-3: 全路径覆盖 + 审批拒绝回退路径专项)"""

import logging

import pytest

from apps.assetmanagement.models import Asset
from apps.assetmanagement.state_machine import AssetFSM, AssetState, InvalidTransitionError


def _make_asset(storage, asset_type, status="in_store", code="A_FSM"):
    return Asset.objects.create(
        asset_code=code,
        asset_name="FSM测试",
        asset_purchase_price=2000,
        asset_purchase_date="2024-01-01",
        asset_entry_date="2024-01-01",
        asset_storage_recordcode=storage,
        asset_type_recordcode=asset_type,
        asset_current_status=status,
    )


@pytest.mark.django_db
class TestRejectToOriginal:
    def _damaged_asset(self, storage, asset_type):
        return _make_asset(storage, asset_type, "damaged", "A_FSM_R")

    @pytest.mark.parametrize(
        ("original_status", "expected_status"),
        [
            ("in_use", "in_use"),
            ("recycled_pending", "recycled_pending"),
            ("broken", "broken"),
            ("lost", "lost"),
            ("repairing", "repairing"),
        ],
    )
    def test_reject_returns_to_original(self, storage, asset_type, original_status, expected_status, caplog):
        """damaged → 原状态(合法原状态逐一回退)"""
        asset = self._damaged_asset(storage, asset_type)
        with caplog.at_level(logging.WARNING):
            AssetFSM.reject_to_original(asset, original_status)
        assert asset.asset_current_status == expected_status
        # 【MA-16】合法回退不得产生兜底告警
        assert not [r for r in caplog.records if "兜底 recycled_pending" in r.message]

    @pytest.mark.parametrize("original_status", [None, "in_store", "scrapped", "unknown_x"])
    def test_reject_illegal_original_falls_back(self, storage, asset_type, original_status, caplog):
        """缺失/非法原状态兜底 recycled_pending"""
        asset = self._damaged_asset(storage, asset_type)
        with caplog.at_level(logging.WARNING):
            AssetFSM.reject_to_original(asset, original_status)
        assert asset.asset_current_status == "recycled_pending"
        # 【MA-16】静默兜底必须留日志痕迹(记录 original_status 原值)
        assert any("兜底 recycled_pending" in r.message for r in caplog.records)

    def test_reject_on_non_damaged_raises(self, storage, asset_type):
        """非 damaged 状态审批拒绝应抛 InvalidTransitionError"""
        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_E")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.reject_to_original(asset, "in_use")


@pytest.mark.django_db
class TestCancelDamaged:
    """取消报废回退路径专项: 与 reject_to_original 同构"""

    def _damaged_asset(self, storage, asset_type):
        return _make_asset(storage, asset_type, "damaged", "A_FSM_C")

    @pytest.mark.parametrize(
        ("original_status", "expected_status"),
        [
            ("in_use", "in_use"),
            ("recycled_pending", "recycled_pending"),
            ("broken", "broken"),
            ("lost", "lost"),
            ("repairing", "repairing"),
        ],
    )
    def test_cancel_returns_to_original(self, storage, asset_type, original_status, expected_status):
        """damaged → 原状态(合法原状态逐一回退,与 reject 一致)"""
        asset = self._damaged_asset(storage, asset_type)
        AssetFSM.cancel_damaged(asset, original_status)
        assert asset.asset_current_status == expected_status

    @pytest.mark.parametrize("original_status", [None, "in_store", "scrapped", "unknown_x"])
    def test_cancel_illegal_original_falls_back(self, storage, asset_type, original_status, caplog):
        """缺失/非法原状态兜底 recycled_pending"""
        asset = self._damaged_asset(storage, asset_type)
        with caplog.at_level(logging.WARNING):
            AssetFSM.cancel_damaged(asset, original_status)
        assert asset.asset_current_status == "recycled_pending"
        # 【MA-16】静默兜底必须留日志痕迹
        assert any("兜底 recycled_pending" in r.message for r in caplog.records)

    def test_cancel_on_non_damaged_raises(self, storage, asset_type):
        """非 damaged 状态取消应抛 InvalidTransitionError"""
        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_CE")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.cancel_damaged(asset, "in_use")


@pytest.mark.django_db
class TestMarkBrokenFromInUse:
    """CT-3: in_use → broken 显式路径测试"""

    def test_mark_broken_from_in_use(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_BK1")
        AssetFSM.mark_broken(asset)
        assert asset.asset_current_status == "broken"

    def test_mark_broken_from_in_use_via_service(self, storage, asset_type, user, full_scope_user):
        from apps.assetmanagement.services.asset_service import AssetService

        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_BK2")
        AssetService.mark_asset_broken(
            asset_code="A_FSM_BK2",
            broken_reason="在用时损坏",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
            user=full_scope_user,
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "broken"


@pytest.mark.django_db
class TestMarkLostFromInUse:
    """CT-3: in_use → lost 显式路径测试"""

    def test_mark_lost_from_in_use(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_LS1")
        AssetFSM.mark_lost(asset)
        assert asset.asset_current_status == "lost"

    def test_mark_lost_from_in_use_via_service(self, storage, asset_type, user, full_scope_user):
        from apps.assetmanagement.services.asset_service import AssetService

        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_LS2")
        AssetService.mark_asset_lost(
            asset_code="A_FSM_LS2",
            lost_reason="在用时遗失",
            operator_jobcode=user.employee_jobcode,
            operator_name=user.employee_name,
            user=full_scope_user,
        )
        asset.refresh_from_db()
        assert asset.asset_current_status == "lost"


@pytest.mark.django_db
class TestMarkBrokenFromRecycledPending:
    """CT-3: recycled_pending → broken 显式路径测试"""

    def test_mark_broken_from_recycled_pending(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "recycled_pending", "A_FSM_RBK")
        AssetFSM.mark_broken(asset)
        assert asset.asset_current_status == "broken"


@pytest.mark.django_db
class TestMarkLostFromRecycledPending:
    """CT-3: recycled_pending → lost 显式路径测试"""

    def test_mark_lost_from_recycled_pending(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "recycled_pending", "A_FSM_RLS")
        AssetFSM.mark_lost(asset)
        assert asset.asset_current_status == "lost"


@pytest.mark.django_db
class TestLostToDamaged:
    """CT-3: lost → damaged (to_damaged) 显式路径测试"""

    def test_lost_to_damaged(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "lost", "A_FSM_LD")
        AssetFSM.to_damaged(asset)
        assert asset.asset_current_status == "damaged"


@pytest.mark.django_db
class TestBrokenToDamaged:
    """CT-3: broken → damaged (to_damaged) 显式路径测试"""

    def test_broken_to_damaged(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "broken", "A_FSM_BD")
        AssetFSM.to_damaged(asset)
        assert asset.asset_current_status == "damaged"


@pytest.mark.django_db
class TestScrappedTerminalRejection:
    """CT-3: scrapped 终态 — 所有转出路径应被拒绝"""

    def test_scrapped_blocks_recycle(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_RC")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.recycle(asset)

    def test_scrapped_blocks_damaged(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_DM")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.to_damaged(asset)

    def test_scrapped_blocks_mark_broken(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_BK")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.mark_broken(asset)

    def test_scrapped_blocks_mark_lost(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_LS")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.mark_lost(asset)

    def test_scrapped_blocks_repair(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_RP")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.repair(asset)

    def test_scrapped_blocks_approve(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_AP")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.approve(asset)

    def test_scrapped_blocks_force_recycle(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_FR")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.force_recycle_from_any(asset)

    def test_scrapped_blocks_reject_to_original(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_SCR_RJ")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.reject_to_original(asset, "in_use")


@pytest.mark.django_db
class TestForceRecycleFromAny:
    """CT-3: force_recycle_from_any 全路径覆盖"""

    @pytest.mark.parametrize(
        "from_status",
        ["in_store", "in_use", "recycled_pending", "broken", "repairing", "lost", "damaged"],
    )
    def test_force_recycle_from_non_terminal(self, storage, asset_type, from_status):
        asset = _make_asset(storage, asset_type, from_status, f"A_FSM_FR_{from_status}")
        AssetFSM.force_recycle_from_any(asset)
        assert asset.asset_current_status == "recycled_pending"

    def test_force_recycle_from_scrapped_raises(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "scrapped", "A_FSM_FR_SCR")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.force_recycle_from_any(asset)


@pytest.mark.django_db
class TestOutAssetTransition:
    """CT-3: (in_store | recycled_pending) → in_use(outasset 显式路径)"""

    @pytest.mark.parametrize("source_status", ["in_store", "recycled_pending"])
    def test_outasset_to_in_use(self, storage, asset_type, source_status):
        asset = _make_asset(storage, asset_type, source_status, f"A_FSM_OUT_{source_status[0].upper()}")
        AssetFSM.outasset(asset)
        assert asset.asset_current_status == "in_use"


@pytest.mark.django_db
class TestCancelOutAsset:
    """CT-3: in_use → previous_status(cancel_outasset 显式路径)"""

    @pytest.mark.parametrize(
        ("previous_status", "expected_status"),
        [("in_store", "in_store"), ("recycled_pending", "recycled_pending")],
    )
    def test_cancel_outasset_returns_previous(self, storage, asset_type, previous_status, expected_status):
        asset = _make_asset(storage, asset_type, "in_use", f"A_FSM_CO_{previous_status}")
        AssetFSM.cancel_outasset(asset, previous_status)
        assert asset.asset_current_status == expected_status

    def test_cancel_outasset_illegal_previous_raises(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_COE")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.cancel_outasset(asset, "scrapped")

    def test_cancel_outasset_on_non_in_use_raises(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_CON")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.cancel_outasset(asset, "in_store")


@pytest.mark.django_db
class TestCancelRecycle:
    """CT-3: recycled_pending → in_use(cancel_recycle 显式路径)"""

    def test_cancel_recycle_to_in_use(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "recycled_pending", "A_FSM_CR")
        AssetFSM.cancel_recycle(asset)
        assert asset.asset_current_status == "in_use"

    def test_cancel_recycle_on_non_pending_raises(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_CR_E")
        with pytest.raises(InvalidTransitionError):
            AssetFSM.cancel_recycle(asset)


@pytest.mark.django_db
class TestMarkBrokenFromInStore:
    """CT-3: in_store → broken 显式路径(VALID_TRANSITIONS 声明,此前零覆盖)"""

    def test_mark_broken_from_in_store(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_BKS")
        AssetFSM.mark_broken(asset)
        assert asset.asset_current_status == "broken"


@pytest.mark.django_db
class TestMarkLostFromInStore:
    """CT-3: in_store → lost 显式路径(VALID_TRANSITIONS 声明,此前零覆盖)"""

    def test_mark_lost_from_in_store(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_LSS")
        AssetFSM.mark_lost(asset)
        assert asset.asset_current_status == "lost"


@pytest.mark.django_db
class TestRepairFailedToDamaged:
    """CT-3/F-P2-11: repairing → damaged 正向路径(repair_failed,此前零正向覆盖)"""

    def test_repair_failed_to_damaged(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "repairing", "A_FSM_RFD")
        AssetFSM.repair_failed(asset)
        assert asset.asset_current_status == "damaged"


@pytest.mark.django_db
class TestFoundAndReturnToRecycledPending:
    """CT-3/F-P2-11: lost → recycled_pending 正向路径(found_and_return,此前零正向覆盖)"""

    def test_found_and_return_to_recycled_pending(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "lost", "A_FSM_FAR")
        AssetFSM.found_and_return(asset)
        assert asset.asset_current_status == "recycled_pending"


@pytest.mark.django_db
class TestApproveToScrapped:
    """CT-3/F-P2-11: damaged → scrapped 正向路径(approve,此前零正向覆盖)"""

    def test_approve_to_scrapped(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "damaged", "A_FSM_APV")
        AssetFSM.approve(asset)
        assert asset.asset_current_status == "scrapped"


@pytest.mark.django_db
class TestRecycleToRecycledPending:
    """CT-3/F-P2-11: in_use → recycled_pending 正向路径(recycle,此前零正向覆盖)"""

    def test_recycle_to_recycled_pending(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "in_use", "A_FSM_RCL")
        AssetFSM.recycle(asset)
        assert asset.asset_current_status == "recycled_pending"


@pytest.mark.django_db
class TestBrokenToRepairing:
    """CT-3/AUD-14: broken → repairing 正向路径(repair,此前仅终态负向覆盖)"""

    def test_broken_to_repairing(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "broken", "A_FSM_RP")
        AssetFSM.repair(asset)
        assert asset.asset_current_status == "repairing"


@pytest.mark.django_db
class TestRepairingToRecycledPending:
    """CT-3/AUD-14: repairing → recycled_pending 正向路径(repair_done,此前零直调覆盖)"""

    def test_repairing_to_recycled_pending(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "repairing", "A_FSM_RD")
        AssetFSM.repair_done(asset)
        assert asset.asset_current_status == "recycled_pending"


@pytest.mark.django_db
class TestRecycledPendingToDamaged:
    """CT-3/AUD-14: recycled_pending → damaged 正向路径(to_damaged,此前仅 lost/broken 源覆盖)"""

    def test_recycled_pending_to_damaged(self, storage, asset_type):
        asset = _make_asset(storage, asset_type, "recycled_pending", "A_FSM_RPD")
        AssetFSM.to_damaged(asset)
        assert asset.asset_current_status == "damaged"


def test_state_enum_equivalence():
    """AUD-17: AssetState 与 Asset.AssetStatus 取值集合等价(防双枚举静默分叉)"""
    from apps.assetmanagement.state_machine import AssetState

    assert {state.value for state in AssetState} == {status.value for status in Asset.AssetStatus}


@pytest.mark.django_db
class TestEdgeNameValidation:
    """M-30 边名唯一化: _validate_transition/_transition 按声明边名校验(BF-142)

    旧实现仅消费转换键,表值(边名)为死数据零消费——红点: 传边名参数即 TypeError、
    传错边名不拒。REPAIRING→DAMAGED 为双入口共边(tuple): repair_failed 与
    to_damaged(维修中直接申请报废,既有合法路径)均须通过。
    """

    def test_validate_accepts_declared_edge_name(self, storage, asset_type):
        """声明边名(表值 str)通过"""
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_EN1")
        AssetFSM._validate_transition(asset, AssetState.IN_USE, "outasset")

    def test_validate_rejects_undeclared_edge_name(self, storage, asset_type):
        """未声明边名拒绝(旧签名无此参数,先红: TypeError)"""
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_EN2")
        with pytest.raises(InvalidTransitionError, match="状态转换边不合法"):
            AssetFSM._validate_transition(asset, AssetState.IN_USE, "mark_broken")

    def test_transition_rejects_wrong_edge_and_keeps_status(self, storage, asset_type):
        """_transition 边名不符: 抛错且状态不变(不产生半程转换)"""
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_EN3")
        with pytest.raises(InvalidTransitionError, match="状态转换边不合法"):
            AssetFSM._transition(asset, AssetState.IN_USE, "recycle")
        assert asset.asset_current_status == "in_store"

    def test_key_missing_keeps_classic_message_with_edge_name(self, storage, asset_type):
        """键缺失: 保持既有 "状态转换不合法" 文案(边名参数不改变键级异常口径)"""
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_EN4")
        with pytest.raises(InvalidTransitionError, match="状态转换不合法"):
            AssetFSM._validate_transition(asset, AssetState.SCRAPPED, "approve")

    def test_none_edge_name_keeps_key_only_validation(self, storage, asset_type):
        """manual 手动改状态路径: 不传边名仅键校验(2-arg 旧调用兼容)"""
        asset = _make_asset(storage, asset_type, "in_store", "A_FSM_EN5")
        AssetFSM._transition(asset, AssetState.IN_USE)
        assert asset.asset_current_status == "in_use"

    @pytest.mark.parametrize("edge", ["repair_failed", "to_damaged"])
    def test_repairing_damaged_cell_accepts_both_edges(self, storage, asset_type, edge):
        """REPAIRING→DAMAGED 双入口共边: 两个声明边名均通过"""
        asset = _make_asset(storage, asset_type, "repairing", "A_FSM_EN6")
        AssetFSM._validate_transition(asset, AssetState.DAMAGED, edge)

    def test_repairing_damaged_cell_rejects_third_edge(self, storage, asset_type):
        """双入口 cell 仍拒未声明边名(元组不等于任意放行)"""
        asset = _make_asset(storage, asset_type, "repairing", "A_FSM_EN7")
        with pytest.raises(InvalidTransitionError, match="状态转换边不合法"):
            AssetFSM._validate_transition(asset, AssetState.DAMAGED, "mark_broken")

    def test_to_damaged_from_repairing_via_mixin(self, storage, asset_type):
        """行为级: repairing 资产直接申请报废(既有合法路径,边名透传零回归)"""
        asset = _make_asset(storage, asset_type, "repairing", "A_FSM_EN8")
        AssetFSM.to_damaged(asset)
        assert asset.asset_current_status == "damaged"
