"""
操作审计模块

【AGENTS规范 - 显式审计机制】
替代Signal隐式调用,使用显式的上下文管理器和装饰器。

设计原则:
1. 显式调用 - 代码路径清晰可见
2. 简约实现 - 使用标准Python语法,无魔法
3. 事务安全 - 日志记录与业务逻辑在同一事务中
4. 容错设计 - 日志失败不影响主业务流程

使用方式:
    # 方式1: 显式调用
    AuditLogger.log_asset_create(asset, operator)

    # 方式2: 上下文管理器
    with AuditContext('update', asset_code) as ctx:
        asset.save()
        AuditLogger.log_asset_update(asset, before, after, operator)
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from typing import Any, Literal

from django.utils import timezone

from apps.assetmanagement.models.operation_log import AssetOperationLog
from core.audit_failure import record_audit_failure
from core.error_reporting import exception_type
from core.pii import mask_login_identifier
from core.request_context import get_current_ip


logger = logging.getLogger(__name__)


def _operation_log_service() -> Any:
    """延迟取操作日志服务，切断 audit → services 包 → asset_service → audit 的导入期环。

    调用时调用方已完成 services 包初始化；冷启动只 import audit 不再触碰半初始化回边。
    """
    from apps.assetmanagement.services.operation_log_service import OperationLogService

    return OperationLogService


@dataclass
class AuditContext:
    """
    审计上下文

    【显式设计】通过with语句使用,日志时机一目了然。
    用于包裹需要记录审计信息的操作块。

    Example:
        with AuditContext('update', asset_code='A001', operator_jobcode='E001') as ctx:
            asset.save()
            AuditLogger.log_asset_update(asset, before, after, operator)
    """

    operation_type: str
    asset_code: str | None = None
    operator_jobcode: str | None = None
    operator_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # 【P2-33 修复】使用 timezone.now() 替代 datetime.now(),兼容 USE_TZ=True
    _start_time: datetime = field(default_factory=timezone.now)

    def __enter__(self) -> "AuditContext":
        """进入上下文"""
        logger.debug(f"审计开始: {self.operation_type} | 资产: {self.asset_code}")
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Literal[False]:
        """退出上下文,记录结果"""
        # 【P2-33 修复】使用 timezone.now() 替代 datetime.now()
        duration = (timezone.now() - self._start_time).total_seconds()

        if exc_type is None:
            logger.info(
                f"审计成功: {self.operation_type} | "
                f"资产: {self.asset_code} | "
                f"操作人: {self.operator_name}({mask_login_identifier(self.operator_jobcode or '')}) | "
                f"耗时: {duration:.3f}s"
            )
        else:
            # 【A5/OC-3】只记异常类型；异常继续上抛，堆栈由全局异常出口/Sentry 捕获（避免双报）
            logger.warning(
                f"审计异常: {self.operation_type} | 资产: {self.asset_code} | "
                f"操作人: {self.operator_name}({mask_login_identifier(self.operator_jobcode or '')}) | "
                f"耗时: {duration:.3f}s | exception_type={exception_type(exc_val)}"
            )
        return False  # 不吞掉异常


class AuditLogger:
    """
    操作日志记录器

    【显式依赖】Service直接调用,调用链清晰可见。
    所有日志方法都保证不抛出异常,不影响主业务流程。
    """

    @staticmethod
    def _safe_log(log_func: Callable[..., Any], *args: Any, strict: bool = False, **kwargs: Any) -> bool:
        """安全执行日志记录(容错); strict=True 时写失败向上抛出, 由外层事务整体回滚。

        【M-19】失败即计 asset_mgmt_audit_write_failed_total 并保留 error 日志;
        strict 仅用于合规不可缺痕的关键流转(approve 报废), 其余保持容错契约。
        """
        try:
            log_func(*args, **kwargs)
            return True
        except Exception as e:
            # 【A5/OC-3 + BF-227】收口 record_audit_failure 单源; strict 上抛由全局出口捕获, capture=False 不双报
            record_audit_failure(
                channel="asset_operation_log",
                context="asset_operation_log",
                exc=e,
                message="日志记录失败",
                capture=not strict,
            )
            if strict:
                raise
            return False

    @staticmethod
    def log_asset_create(
        asset: Any,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
    ) -> bool:
        """
        记录资产创建日志
        """
        return AuditLogger._safe_log(
            _operation_log_service().log_asset_create,
            asset=asset,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
        )

    @staticmethod
    def log_asset_update(
        asset: Any,
        before_data: dict[str, Any],
        after_data: dict[str, Any],
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
    ) -> bool:
        """记录资产更新日志"""
        return AuditLogger._safe_log(
            _operation_log_service().log_asset_update,
            asset=asset,
            before_data=before_data,
            after_data=after_data,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
        )

    @staticmethod
    def log_asset_delete(
        asset_code: str,
        asset_name: str,
        asset: Any = None,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
    ) -> bool:
        """记录资产删除日志"""
        return AuditLogger._safe_log(
            _operation_log_service().log_asset_delete,
            asset_code=asset_code,
            asset_name=asset_name,
            asset=asset,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
        )

    @staticmethod
    def log_state_change(
        asset: Any,
        from_state: str,
        to_state: str,
        trigger: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
        description: str = "",
        strict: bool = False,
    ) -> bool:
        """记录状态变更日志

        description: 【BF-108】变更原因(数据修复场景必填), 非空时追加为尾部子句;
        为空时描述逐字节保持原格式, 既有 exact 断言与 contains 断言均不受影响。
        strict: 【M-19】True 时审计写失败向上抛出(由外层事务整体回滚), 仅用于
        合规不可缺痕的关键流转(approve 报废), 默认容错契约不变。
        """
        detail = f"状态从 {from_state} 变更为 {to_state} (触发: {trigger})"
        if description:
            detail = f"{detail} 原因: {description}"
        return AuditLogger._safe_log(
            _operation_log_service().log_operation,
            asset_code=asset.asset_code,
            asset_name=asset.asset_name,
            asset_specification=asset.asset_specification,
            operation_type=AssetOperationLog.OperationType.STATE_CHANGE,
            description=detail,
            before_data={"asset_current_status": from_state},
            after_data={"asset_current_status": to_state},
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
            strict=strict,
        )

    @staticmethod
    def log_asset_out(
        asset: Any,
        outrecordcode: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
        before_status: str | None = None,
    ) -> bool:
        """记录资产出库日志"""
        return AuditLogger._safe_log(
            _operation_log_service().log_asset_out,
            asset=asset,
            recordcode=outrecordcode,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
            before_status=before_status,
        )

    @staticmethod
    def log_asset_recycle(
        asset: Any,
        recordcode: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
    ) -> bool:
        """记录资产回收日志"""
        return AuditLogger._safe_log(
            _operation_log_service().log_asset_recycle,
            asset=asset,
            recordcode=recordcode,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
        )

    @staticmethod
    def log_asset_damaged(
        asset: Any,
        damaged_record_code: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
    ) -> bool:
        """记录资产报废申请日志"""
        return AuditLogger._safe_log(
            _operation_log_service().log_asset_damaged,
            asset=asset,
            damaged_record_code=damaged_record_code,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
        )

    @staticmethod
    def log_asset_waste(
        asset: Any,
        waste_record_code: str,
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        ip_address: str | None = None,
    ) -> bool:
        """记录资产报废完成日志"""
        return AuditLogger._safe_log(
            _operation_log_service().log_asset_waste,
            asset=asset,
            waste_record_code=waste_record_code,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            ip_address=ip_address or get_current_ip(),
        )

    @staticmethod
    def log_operation(
        asset_code: str,
        asset_name: str,
        asset_specification: str | None = None,
        operation_type: str = "delete",
        description: str = "",
        operator_jobcode: str | None = None,
        operator_name: str | None = None,
        before_data: dict[str, Any] | None = None,
        after_data: dict[str, Any] | None = None,
        related_record_code: str | None = None,
        related_record_type: str | None = None,
    ) -> bool:
        """记录资产操作日志(通用方法)

        【BF-261 4-4】before_data/after_data 快照透传(可选参数,默认 None 向后兼容,
        现有调用方零影响)——下游 OperationLogService.log_operation 已支持快照并经
        _to_json_safe + mask_sensitive_snapshot 收口(与 log_asset_update/log_state_change
        同口径,DR-1)。守 BF-254 裁定:写侧明文、不动 AUDIT_SENSITIVE_FIELD_MASKERS、
        读侧序列化器按角色剔除。"""
        return AuditLogger._safe_log(
            _operation_log_service().log_operation,
            asset_code=asset_code,
            asset_name=asset_name,
            asset_specification=asset_specification,
            operation_type=operation_type,
            description=description,
            operator_jobcode=operator_jobcode,
            operator_name=operator_name,
            before_data=before_data,
            after_data=after_data,
            related_record_code=related_record_code,
            related_record_type=related_record_type,
        )

    @staticmethod
    def log_public_scan(
        asset_code: str,
        asset_name: str,
        asset_specification: str | None = None,
    ) -> bool:
        """记录公开扫码查询日志(匿名访问,操作人不落库,仅记 IP)"""
        return AuditLogger._safe_log(
            _operation_log_service().log_operation,
            asset_code=asset_code,
            asset_name=asset_name,
            asset_specification=asset_specification,
            operation_type=AssetOperationLog.OperationType.PUBLIC_SCAN,
            description="公开扫码查询",
            ip_address=get_current_ip(),
        )


def audit_operation(operation_type: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    操作审计装饰器(简化版)

    【适用场景】简单的CRUD操作,无需复杂的前后数据对比。

    【注意】复杂场景建议使用显式 AuditLogger 调用或 AuditContext。

    Example:
        @audit_operation('create')
        def create_asset(asset_data, operator_jobcode=None):
            return Asset.objects.create(**asset_data)
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            # 提取操作人信息
            operator_jobcode = kwargs.get("operator_jobcode")
            operator_name = kwargs.get("operator_name")

            # 执行原方法
            result = func(*args, **kwargs)

            # 记录日志(失败不影响主流程)
            try:
                if operation_type == "create" and hasattr(result, "asset_code"):
                    AuditLogger.log_asset_create(
                        asset=result, operator_jobcode=operator_jobcode, operator_name=operator_name
                    )
                # 其他操作类型...
            except Exception as e:
                # 【批次2 M-01】调度/装配异常(闭包外: get_current_ip 等)走唯一收口点;
                # _safe_log 内部写失败已计 asset_operation_log, 此处不得双计
                record_audit_failure(channel="asset_audit_decorator", context="审计装饰器调度失败", exc=e)

            return result

        return wrapper

    return decorator
