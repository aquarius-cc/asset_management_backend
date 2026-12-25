"""
资产管理服务

提供资产管理的核心业务逻辑,包括资产的创建、更新、删除、状态变更等操作。
"""

import json
import string
import uuid
from typing import Any

from django.db import IntegrityError, transaction

from apps.assetmanagement.audit import AuditLogger
from apps.assetmanagement.models import Asset, Contract
from apps.assetmanagement.selectors import AssetSelector, ContractSelector, DamagedAssetSelector, OutAssetSelector
from apps.assetmanagement.services.employee_fk_guard import (
    _ensure_employee_not_deleted_404,
    _ensure_employees_not_deleted,
)
from apps.assetmanagement.state_machine import AssetFSM, AssetState, InvalidTransitionError
from apps.usermanagement.selectors import EmployeeSelector
from core.batch_mixins import BatchOperationMixin
from core.exceptions import AppValidationError, NotFoundError, ResourceConflictError, match_integrity_error_rules

from .asset_lifecycle_mixin import AssetLifecycleMixin


# 不可变字段集(防御纵深,非字段白名单):
# - 标识/系统字段不可经通用更新接口修改
# - asset_current_status 的变更所有权归状态机(FSM 专用入口),保证 CT-3 全路径约束
# 字段来源唯一性由 AssetUpdateSerializer 承担(DR-1);入参必须是已校验的 validated_data
ASSET_UPDATE_IMMUTABLE_FIELDS = frozenset(
    [
        "asset_code",
        "recordcode",
        "qr_code",
        "version",
        "is_deleted",
        "created_at",
        "updated_at",
        "asset_current_status",
        # 录入倍数只在创建时生效,行实物台数恒为 1;开放改写会破坏「录入/汇总口径自洽」
        # (汇总 COUNT ≡ 录入倍数 ≡ Σ明细实物数量)。创建后即为不可变事实。
        "asset_purchase_number",
    ]
)


def _run_manual_transition(asset: Asset, target_state: AssetState) -> None:
    """手动改状态的 FSM 收口(#38)

    将 FSM 内部的 InvalidTransitionError 映射为业务校验异常,
    避免裸异常逃逸服务层导致未处理 500。
    """
    try:
        # M-30: manual 手动改状态为多入口聚合路径,传边名 None 保持仅转换键校验
        AssetFSM._transition(asset, target_state)
    except InvalidTransitionError as e:
        raise AppValidationError(detail=str(e), error_code="INVALID_STATE_TRANSITION") from None


def _ensure_contract_not_deleted(contract: Any) -> None:
    """5A:写资产合同 FK 前的锁内守卫。

    contract 为 validated_data 中已解析的 Contract 实例;None 直接放行。
    持锁读使删合同的 FOR UPDATE 与本事务严格互斥:
      先删后挂 → 读到 is_deleted=True → CONTRACT_NOT_FOUND;
      先挂后删 → 对方等本事务提交,届时 exists_by_contract 可见新资产。
    ResourceConflictError 不吞,透传全局 409。
    """
    if contract is None:
        return
    try:
        ContractSelector.get_contract_for_update_by_instance(contract)
    except Contract.DoesNotExist:
        code = getattr(contract, "contract_code", str(contract))
        raise AppValidationError(detail=f"合同 {code} 不存在或已删除", error_code="CONTRACT_NOT_FOUND") from None


def _ensure_asset_people_fk_not_deleted(asset_data: dict[str, Any]) -> None:
    """写资产三处员工 FK 前的批量锁内守卫(G2/BF-223 3-4)。

    插入序:归属→合同→员工;本函数须在 _ensure_contract_not_deleted 之后调用。
    单点传组,保 recordcode 升序锁序(防互换字段交叉死锁);batch_create_asset
    经 _create_item → create_asset 继承本实现,无需额外接线。
    入参三个值均为已解析的 Employee 实例(非 jobcode 字符串)。
    """
    _ensure_employees_not_deleted(
        [
            asset_data.get("asset_entry_person_recordcode"),
            asset_data.get("asset_applicant_recordcode"),
            asset_data.get("asset_manager_recordcode"),
        ]
    )


class AssetCodeGenerator:
    """
    资产编码生成器

    后端自动生成 asset_code,前端无需传递。
    生成格式:{类型层级路径}-{8位大写UUID}
    """

    RANDOM_CHARS = string.ascii_uppercase + string.digits
    RANDOM_LENGTH = 8
    MAX_RETRY = 3

    @classmethod
    def _generate_uuid_hex(cls) -> str:
        return uuid.uuid4().hex[:8].upper()

    @classmethod
    def _get_type_path(cls, asset_type: Any) -> str:
        """获取资产类型的层级路径,如 'IT-COMPUTER-NOTEBOOK'"""
        if not asset_type:
            return "UNKNOWN"
        path_parts = []
        current = asset_type
        max_depth = 10
        while current and max_depth > 0:
            path_parts.append(current.type_code)
            if current.parent:
                current = current.parent
            else:
                break
            max_depth -= 1
        path_parts.reverse()
        return "-".join(path_parts)

    @classmethod
    def generate(cls, asset_type: Any, purchase_number: int = 1) -> list[str]:
        if purchase_number < 1:
            raise ValueError("purchase_number 必须 >= 1")
        type_path = cls._get_type_path(asset_type)
        uuid_hex = cls._generate_uuid_hex()
        codes = []
        for i in range(1, purchase_number + 1):
            if purchase_number > 1:
                code = f"{type_path}-{uuid_hex}{i:04d}"
            else:
                code = f"{type_path}-{uuid_hex}"
            codes.append(code)
        return codes

    @classmethod
    def generate_with_unique_check(cls, asset_type: Any, purchase_number: int = 1) -> list[str]:
        for _ in range(cls.MAX_RETRY):
            codes = cls.generate(asset_type, purchase_number)
            existing = Asset.objects.filter(asset_code__in=codes).values_list("asset_code", flat=True)
            if not existing:
                return codes
        # [M-RC-06] 原 RuntimeError 未映射 → 全局 handler 兜底真 500；改业务异常映射为 400
        raise AppValidationError(
            detail=f"生成资产编码失败:连续 {cls.MAX_RETRY} 次尝试均存在唯一性冲突,请重试",
            error_code="ASSET_CODE_GENERATION_FAILED",
        )


class AssetService(AssetLifecycleMixin, BatchOperationMixin):
    """
    资产管理服务

    提供资产全生命周期管理的业务逻辑。
    CRUD 操作在此类中定义,生命周期流转方法继承自 AssetLifecycleMixin。
    """

    @staticmethod
    @transaction.atomic
    def create_asset(
        asset_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> list[Asset]:
        # BF-170 M-01:写侧越权兜底(D1/D2 拍板口径)——入口第一行校验归属范围
        from core.department_scope import ensure_asset_attribution_in_scope

        ensure_asset_attribution_in_scope(user, asset_data)
        asset_data = dict(asset_data)
        asset_data.pop("asset_code", None)
        asset_type = asset_data.get("asset_type_recordcode")
        purchase_number = asset_data.get("asset_purchase_number", 1)
        # asset_purchase_number 是「录入倍数」(瞬态,决定 fan-out 几条),不是行数据:
        # 每条落库记录的实物台数恒为 1,否则录入 N 台会显示成 N×N 台。
        # 需在 fan-out 之前覆写,单条与批量两条创建路径共用本实现(DR-1)。
        asset_data["asset_purchase_number"] = 1
        # 创建资产初始状态统一注入 in_store,禁止客户端指定(CT-3);
        # 需在防污染拷贝(dict(asset_data))之后覆写,不污染调用方原 dict。
        asset_data["asset_current_status"] = Asset.AssetStatus.IN_STORE
        # 5A:写合同 FK 前锁内守卫(防"先删后挂"孤儿引用,M-CONC-02 配对)
        _ensure_contract_not_deleted(asset_data.get("asset_contract_recordcode"))
        _ensure_asset_people_fk_not_deleted(asset_data)
        codes = AssetCodeGenerator.generate_with_unique_check(
            asset_type=asset_type,
            purchase_number=purchase_number,
        )
        created_assets = []
        for code in codes:
            single_data = {**asset_data, "asset_code": code}
            # 自动生成 qr_code 内容(JSON 格式,供前端扫码使用)
            if not single_data.get("qr_code"):
                single_data["qr_code"] = json.dumps(
                    {
                        "asset_code": code,
                        "scan_type": "asset_detail",
                    }
                )
            # [M-RC-06] 并发撞 unique_asset_code_not_deleted 兜底: 内层 atomic(savepoint)
            # 防止 IntegrityError 毁掉外层事务(镜像 storage_service BF-139 范式);
            # 全局 handler 对未命中规则的 IntegrityError 已有 400 通用兜底,
            # 此处映射换来精准文案 + error_code 结构化透传(#41)
            try:
                with transaction.atomic():
                    asset = Asset.objects.create(**single_data)
            except IntegrityError as exc:
                match_integrity_error_rules(
                    exc,
                    [("asset_code", "DUPLICATE_ASSET_CODE", f"资产编码 {code} 已存在,请重试")],
                )
            AuditLogger.log_asset_create(
                asset=asset,
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
            )
            created_assets.append(asset)
        return created_assets

    @staticmethod
    @transaction.atomic
    def update_asset(
        asset_code: str,
        update_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> Asset:
        """更新资产(入参必须是 Serializer 校验后的 validated_data)。

        字段来源唯一性由 AssetUpdateSerializer 承担(DR-1),Service 仅保留
        ASSET_UPDATE_IMMUTABLE_FIELDS 不可变集作为防御纵深:
        - 状态变更(asset_current_status)必须走 FSM 专用入口(CT-3);
        - 标识/系统字段不可经通用更新接口修改。

        validated_data 中 FK 字段为模型实例,审计快照归一委托写入收口
        OperationLogService._to_json_safe(幂等,DR-1 唯一实现),保证 OperationLog JSON 字段可序列化。

        user 必填(B12): 行级隔离,不可见与不存在同义(ASSET_NOT_FOUND)。
        """
        asset = AssetSelector.get_asset_by_code(asset_code, user=user)
        if not asset:
            raise AppValidationError(detail=f"资产 {asset_code} 不存在", error_code="ASSET_NOT_FOUND")
        asset = Asset.objects.select_for_update().get(pk=asset.pk)
        # B12 TOCTOU 兜底: 锁内重取快照后再次校验行级可见性
        AssetSelector.ensure_asset_visible(asset, user)

        # 【乐观锁】version 先取出(不参与字段更新,亦不进不可变校验/审计面),
        # 序列化器已卡必填(≥1);比对在锁内进行(见下方 VERSION_CONFLICT)
        version = update_data.pop("version", None)

        # 【乐观锁】锁内比对(compare-and-swap): 客户端载荷版本 != 库内版本 → 409 VERSION_CONFLICT
        if version != asset.version:
            raise ResourceConflictError(
                detail=f"资产 {asset_code} 已被其他用户修改,请刷新后重试",
                error_code="VERSION_CONFLICT",
            )

        for key in update_data:
            if key in ASSET_UPDATE_IMMUTABLE_FIELDS:
                raise AppValidationError(detail=f"不允许修改字段: {key}", error_code="FIELD_NOT_ALLOWED")

        # BF-170 M-01:写侧越权兜底——按"合并后状态"校验归属范围
        # (现有三 FK 实例 + update_data 覆盖项合成后判定,OR 交集语义与读面一致)
        from core.department_scope import ensure_asset_attribution_in_scope

        _ATTRIBUTION_KEYS = ("asset_manager_recordcode", "asset_entry_person_recordcode", "asset_storage_recordcode")
        merged_attribution = {key: getattr(asset, key) for key in _ATTRIBUTION_KEYS}
        for key in _ATTRIBUTION_KEYS:
            if key in update_data:
                merged_attribution[key] = update_data[key]
        ensure_asset_attribution_in_scope(user, merged_attribution)

        if "asset_contract_recordcode" in update_data:
            # 5A:改挂合同前锁内守卫(防"先删后挂"孤儿引用,M-CONC-02 配对)
            _ensure_contract_not_deleted(update_data["asset_contract_recordcode"])
        # 【G2/BF-223 3-4】改挂员工 FK 前批量锁内守卫(仅字段出现于 update_data 时;
        # 单点传组保 recordcode 升序锁序;非人员字段更新零触锁 — 防回归用例锚定)
        _ensure_employees_not_deleted(
            [
                update_data[key]
                for key in ("asset_entry_person_recordcode", "asset_applicant_recordcode", "asset_manager_recordcode")
                if key in update_data
            ]
        )
        before_data = {key: getattr(asset, key) for key in update_data}
        for key, value in update_data.items():
            setattr(asset, key, value)
        # 显式写字段集(分支3): 命中版本化字段集由 Asset.save() 自增 version;
        # 空 update_data 时仅触碰 updated_at(分支4,不自增)——无业务变更无版本推进
        asset.save(update_fields=[*update_data, "updated_at"])
        AuditLogger.log_asset_update(
            asset=asset,
            before_data=before_data,
            after_data=update_data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        return asset

    @staticmethod
    def _delete_guarded(
        asset: Asset,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
    ) -> None:
        """删除守卫 + 审计 + 软删除的唯一实现(单条/批量共用,DR-1);失败抛 AppValidationError"""
        # [HALT] 统一删除入口:状态/出库/待报废守卫 + 审计 + asset.delete()
        if asset.asset_current_status != Asset.AssetStatus.IN_STORE:
            raise AppValidationError(
                detail=f"资产当前状态为 {asset.asset_current_status},不允许删除", error_code="ASSET_IN_USE"
            )
        if OutAssetSelector.has_active_outasset(asset):
            raise AppValidationError(
                detail=f"资产 {asset.asset_code} 存在未完成的出库记录", error_code="ASSET_HAS_OUTASSET"
            )
        if DamagedAssetSelector.has_active_record(asset):
            raise AppValidationError(detail="资产存在待报废记录,不允许删除", error_code="HAS_DAMAGED_RECORDS")
        AuditLogger.log_asset_delete(
            asset_code=asset.asset_code,
            asset_name=asset.asset_name,
            asset=asset,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        asset.delete()

    @staticmethod
    @transaction.atomic
    def delete_asset(
        asset_code: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> None:
        asset = AssetSelector.get_asset_by_code(asset_code, user=user)
        if not asset:
            raise AppValidationError(detail=f"资产 {asset_code} 不存在", error_code="ASSET_NOT_FOUND")
        asset = Asset.objects.select_for_update().get(pk=asset.pk)
        # B12 TOCTOU 兜底: 锁内重取快照后再次校验行级可见性
        AssetSelector.ensure_asset_visible(asset, user)
        AssetService._delete_guarded(asset, operator_jobcode, operator_name)

    @staticmethod
    def batch_create_asset(
        asset_data_list: list[dict[str, Any]],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> dict[str, Any]:
        def _create_item(idx: int, asset_data: dict[str, Any]) -> Asset | None:
            import copy

            result = AssetService.create_asset(
                asset_data=copy.deepcopy(asset_data),
                operator_jobcode=operator_jobcode,
                operator_name=operator_name,
                user=user,
            )
            return result[0] if result else None

        return BatchOperationMixin.batch_execute(
            items=asset_data_list,
            process_fn=_create_item,
            use_transaction=False,
        )

    @staticmethod
    def batch_delete_asset(
        asset_codes: list[str],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> dict[str, Any]:
        def _delete_one(asset_code: str) -> None:
            # B12 行级隔离: 不可见/不存在统一归入 NOT_FOUND,响应结构不变。
            # 先经 scoped 查询解析(外层连接过滤不可用于 select_for_update,
            # PostgreSQL 会拒绝锁取 outer join 的可空侧),再按主键加锁 + TOCTOU 兜底。
            asset = AssetSelector.get_asset_by_code(asset_code, user=user)
            if not asset:
                raise AppValidationError(detail=f"资产 {asset_code} 不存在", error_code="NOT_FOUND")
            asset = Asset.objects.select_for_update().get(pk=asset.pk)
            try:
                AssetSelector.ensure_asset_visible(asset, user)
            except AppValidationError:
                raise AppValidationError(detail=f"资产 {asset_code} 不存在", error_code="NOT_FOUND") from None
            # 守卫须在 try 之外: ASSET_IN_USE/ASSET_HAS_OUTASSET/HAS_DAMAGED_RECORDS
            # 原样抛给 batch_delete_execute,禁止误映射为 NOT_FOUND
            AssetService._delete_guarded(asset, operator_jobcode, operator_name)

        return BatchOperationMixin.batch_delete_execute(ids=asset_codes, process_fn=_delete_one)

    @staticmethod
    @transaction.atomic
    def change_asset_status(
        asset_code: str,
        new_status: str,
        description: str = "",
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> Asset:
        valid_statuses = dict(Asset.ASSET_STATUS_CHOICES)
        if new_status not in valid_statuses:
            raise AppValidationError(detail=f"无效的资产状态: {new_status}", error_code="INVALID_ASSET_STATUS")
        asset = AssetSelector.get_asset_by_code(asset_code, user=user)
        if not asset:
            raise AppValidationError(detail=f"资产 {asset_code} 不存在", error_code="ASSET_NOT_FOUND")
        asset = Asset.objects.select_for_update().get(pk=asset.pk)
        # B12 TOCTOU 兜底: 锁内重取快照后再次校验行级可见性
        AssetSelector.ensure_asset_visible(asset, user)
        old_status = asset.asset_current_status
        # 【M-11】活跃待报废单锁内守卫: 资产处于 damaged 且存在待审批(pending+未软删)待报废单时,
        # 拦截 manual change_status 的全部出边(含 approve/reject_to_original 系边)——单据 API 闭环
        # 路径(reject/cancel)均要求资产仍为 damaged,资产被 manual 移出后单据孤儿化且 API 侧不可
        # 取消,正确闭环应走 DamagedAssetService(通过/驳回/取消);单据已闭环(rejected/软删)或从未
        # 有单据时 manual 出边维持既有语义(用户拍板: 全出边拦截, 2026-10-22)。
        if (
            old_status == AssetState.DAMAGED.value
            and new_status != old_status
            and DamagedAssetSelector.has_pending_approval(asset)
        ):
            raise AppValidationError(
                detail=f"资产 {asset_code} 存在待审批的待报废单据,请先完成报废审批(通过/驳回/取消)后再修改状态",
                error_code="ACTIVE_SCRAP_ORDER_EXISTS",
            )
        target_state = AssetState.from_string(new_status)
        _run_manual_transition(asset, target_state)
        AuditLogger.log_state_change(
            asset=asset,
            from_state=old_status,
            to_state=new_status,
            trigger="manual_change",
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            # 【BF-108】变更原因入操作日志(端点必填, 服务层缺省空串不追加子句)
            description=description,
        )
        # 显式写字段集(分支4): _run_manual_transition 仅触碰 asset_current_status,
        # 不在版本化字段集内 → 纯状态流转不自增 version(状态所有权归 FSM)
        asset.save(update_fields=["asset_current_status", "updated_at"])
        return asset

    @staticmethod
    @transaction.atomic
    def change_outasset_employee(
        asset_code: str,
        applicant_jobcode: str,
        manager_jobcode: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        *,
        user: Any,
    ) -> Asset:
        asset = AssetSelector.get_asset_by_code(asset_code, user=user)
        if not asset:
            raise AppValidationError(detail=f"资产 {asset_code} 不存在", error_code="ASSET_NOT_FOUND")
        asset = Asset.objects.select_for_update().get(pk=asset.pk)
        # B12 TOCTOU 兜底: 锁内重取快照后再次校验行级可见性
        AssetSelector.ensure_asset_visible(asset, user)
        old_applicant = asset.asset_applicant_recordcode
        old_manager = asset.asset_manager_recordcode
        # jobcode→recordcode 解析(EmployeeSelector): 员工不存在→404(NotFoundError),
        # 避免 FK 可空静默清空或 Django `Cannot assign ... must be a Employee` 500。
        # 顺序置于 ensure_asset_visible 之后: B12 行级可见性错误优先于员工解析(SPEC isolation 语义)
        applicant_employee = EmployeeSelector.get_employee_by_jobcode(applicant_jobcode)
        if applicant_employee is None:
            raise NotFoundError(detail=f"员工 {applicant_jobcode} 不存在")
        manager_employee = EmployeeSelector.get_employee_by_jobcode(manager_jobcode)
        if manager_employee is None:
            raise NotFoundError(detail=f"员工 {manager_jobcode} 不存在")
        # 【G2/BF-223 3-4】赋值前锁内复检(防"解析后并发软删"窄窗口挂孤儿)。
        # 404 口径随本入口既有契约(BF-012 拍板,账本:743,不夹带状态码变更);
        # 404 定位按 applicant→manager 入参序(锁序由单源 recordcode 升序保证,两者解耦)
        _ensure_employee_not_deleted_404(applicant_employee, applicant_jobcode)
        _ensure_employee_not_deleted_404(manager_employee, manager_jobcode)
        asset.asset_applicant_recordcode = applicant_employee
        asset.asset_manager_recordcode = manager_employee
        # BF-170 M-01:写侧越权兜底——按"变更后归属"校验(R7:View 已传 user,仅 Service 内加校验)
        from core.department_scope import ensure_asset_attribution_in_scope

        ensure_asset_attribution_in_scope(
            user,
            {
                "asset_manager_recordcode": asset.asset_manager_recordcode,
                "asset_entry_person_recordcode": asset.asset_entry_person_recordcode,
                "asset_storage_recordcode": asset.asset_storage_recordcode,
            },
        )
        AuditLogger.log_asset_update(
            asset=asset,
            before_data={"asset_applicant": str(old_applicant), "asset_manager": str(old_manager)},
            after_data={"asset_applicant": applicant_jobcode, "asset_manager": manager_jobcode},
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
        )
        # 显式写字段集(分支3): 领用人/管理人属版本化字段集 → 自增 version(归属变更需入版本)
        asset.save(
            update_fields=[
                "asset_applicant_recordcode",
                "asset_manager_recordcode",
                "updated_at",
            ]
        )
        return asset

    @staticmethod
    def get_asset_statistics(*, user: Any, can_view_purchase_price: bool) -> dict[str, Any]:
        """透传 AssetSelector.get_asset_statistics。[BF-237 口径①] 形参同款必填仅关键字,
        由 View 显式注入(生产唯一调用点 asset_view.py statistics action)。
        【B-47 后续·提交 3】user 亦改必填仅关键字,与 Selector 同款失败关闭。"""
        return AssetSelector.get_asset_statistics(user=user, can_view_purchase_price=can_view_purchase_price)

    @staticmethod
    def generate_qr_code_image(asset: Any, base_url: str) -> bytes:
        """
        生成资产二维码 PNG 图片

        Args:
            asset: 资产实例
            base_url: 基础 URL(如 http://host:port)

        Returns:
            bytes: PNG 图片数据

        Raises:
            ImportError: 缺少 qrcode 依赖
        """
        from io import BytesIO

        import qrcode

        scan_url = f"{base_url}/scan/{asset.recordcode}/"
        qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
        qr.add_data(scan_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")

        buffer = BytesIO()
        img.save(buffer, format="PNG")
        buffer.seek(0)
        return buffer.getvalue()
