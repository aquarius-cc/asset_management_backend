# d:\CodeDemo\Python\asset_management_backend\core\models.py
"""
基础模型类

提供项目所有模型的基类:
- TimestampModel: 提供创建和更新时间戳
- BaseModel: 提供软删除功能、激活状态和 recordcode 自动生成
- SoftDeleteManager: 自定义管理器,默认过滤已删除记录
"""

import logging
import uuid
from typing import Any, ClassVar, Final

from django.db import IntegrityError, connection, models, transaction
from django.utils import timezone


logger = logging.getLogger(__name__)

#: recordcode 碰撞最大尝试次数(含首次;P3-9 三重试)。
#: 仅"插入且未带 update_fields"的 recordcode 唯一约束冲突触发重试;
#: update_fields 路径(含 delete() 软删)永不重试(不重生成编码)。
RECORDCODE_MAX_ATTEMPTS = 3

# 统一软删写集（封闭不变量，D-16/W-3 收口）。三诫：
# 1) 封闭写集——本常量值恰为下述二元组，任何扩写即破坏不变量；
# 2) 禁 is_active——独立业务开关，与软删语义正交，永久禁入本写集；
# 3) 合法变更——确需扩展须走 §5.2 审批，并同步测试/护栏/账本（complete-patterns.md）。
# 护栏：scripts/check_soft_delete_invariants.py（A1 封闭性 / A2 显式红线 / B 单一真源）。
SOFT_DELETE_UPDATE_FIELDS: Final[tuple[str, ...]] = ("is_deleted", "updated_at")


def generate_recordcode_with_prefix(prefix: str = "REC") -> str:
    """
    生成唯一记录编码(可配置前缀)

    Args:
        prefix: 编码前缀,默认 'REC',OutAsset/RecycleAsset 使用 'OUT'

    Returns:
        str: 格式为 {PREFIX}-YYYYMMDD-XXXXXXXX 的唯一编码
    """
    return f"{prefix}-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"


# 向后兼容:保留原函数名,内部调用新函数
def generate_recordcode() -> str:
    """向后兼容:生成 REC 前缀的记录编码"""
    return generate_recordcode_with_prefix("REC")


def is_recordcode_conflict(exc: IntegrityError, vendor: str) -> bool:
    """判定 IntegrityError 是否为 recordcode 唯一约束冲突(P3-9 异常链判定)。

    【为何走异常链】Django 包装异常(DatabaseErrorWrapper)只复制 args 并
    raise ... from exc_value,不转发 sqlstate;原始 psycopg3 异常在 __cause__
    且 sqlstate=23505(唯一约束违例)。故对 (exc, __cause__, __context__) 链
    逐层判定,任一节点命中即成立:
      - 前提: 链上任一节点消息含 "recordcode"(非 recordcode 冲突直接 False);
      - postgresql: 链上任一节点 sqlstate/pgcode == "23505";
      - sqlite: 链上任一节点消息含 "UNIQUE constraint failed";
      - 其他 vendor: 返回 False(无专属错误码可查,保守不重试)。

    Args:
        exc: 捕获的 IntegrityError
        vendor: connection.vendor(如 "postgresql"/"sqlite")

    Returns:
        bool: 是否为 recordcode 唯一约束冲突(可安全重生成重试)
    """
    chain = [err for err in (exc, exc.__cause__, exc.__context__) if err is not None]

    if not any("recordcode" in str(err) for err in chain):
        return False

    if vendor == "postgresql":
        return any((getattr(err, "sqlstate", None) or getattr(err, "pgcode", None)) == "23505" for err in chain)

    if vendor == "sqlite":
        return any("UNIQUE constraint failed" in str(err) for err in chain)

    return False


class SoftDeleteManager(models.Manager[Any]):
    """
    软删除管理器

    默认查询不包含已软删除的记录,通过 `all_objects` 可以查询所有记录。

    Example:
        class MyModel(BaseModel):
            objects = SoftDeleteManager()

        # 默认查询(排除已删除) 【关键】默认查询时自动排除 is_deleted=True 的数据
        MyModel.objects.all()

        # 查询所有记录(包含已删除)
        MyModel.all_objects.all()
    """

    def get_queryset(self) -> models.QuerySet[Any]:
        """返回不包含已软删除记录的查询集"""
        return super().get_queryset().filter(is_deleted=False)


class TimestampModel(models.Model):
    """
    抽象基类,提供创建和更新时间戳

    所有需要记录创建和修改时间的模型都应继承此类。
    """

    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间", help_text="记录创建时间")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="更新时间", help_text="最后修改时间")

    class Meta:
        abstract = True


class BaseModel(TimestampModel):
    """
    基础模型类,包含所有模型通用的字段和方法

    提供:
    - recordcode: 后端生成的全局唯一编码,用于外键引用
    - is_active: 控制记录是否启用
    - is_deleted: 软删除标记
    - 软删除方法 delete()
    - 硬删除方法 hard_delete()
    - 恢复方法 restore()

    子类可通过覆盖 RECORDCODE_PREFIX 自定义编码前缀:
        class OutAsset(BaseModel):
            RECORDCODE_PREFIX = 'OUT'
    """

    # 子类可覆盖此属性自定义 recordcode 前缀
    RECORDCODE_PREFIX = "Asset"

    recordcode = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
        null=True,
        verbose_name="记录编码",
        help_text="后端生成的全局唯一编码,用于外键引用",
    )
    is_active = models.BooleanField(default=True, verbose_name="是否启用", help_text="控制记录是否激活")
    is_deleted = models.BooleanField(default=False, verbose_name="是否删除", help_text="软删除标记")

    # 默认管理器(过滤已删除记录)
    objects: ClassVar[models.Manager[Any]] = SoftDeleteManager()
    # 完整管理器(包含所有记录)
    all_objects: ClassVar[models.Manager[Any]] = models.Manager()

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        """
        保存时自动生成 recordcode(如未提供)

        【P3-9】recordcode 碰撞重试机制(最多尝试 3 次,含首次):
        - update_fields 存在(含 delete() 软删路径)→ 直接保存,不重试、不重生成编码;
        - 否则每次尝试包 transaction.atomic() savepoint,仅捕获 IntegrityError,
          经 is_recordcode_conflict 异常链判定为 recordcode 冲突才重生成并重试;
        - 最后一次仍冲突 → 原样抛出;
        - 日志仅记 prefix 与 attempt,不记 str(err)(OC-3 防业务值落盘)。
        """
        if not self.recordcode:
            self.recordcode = generate_recordcode_with_prefix(self.RECORDCODE_PREFIX)

        # update_fields 路径(含 delete() 软删)永不重试:不重生成 recordcode
        if kwargs.get("update_fields"):
            super().save(*args, **kwargs)
            return

        vendor = connection.vendor
        for attempt in range(1, RECORDCODE_MAX_ATTEMPTS + 1):
            try:
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError as exc:
                if not is_recordcode_conflict(exc, vendor) or attempt >= RECORDCODE_MAX_ATTEMPTS:
                    raise
                # OC-3: 日志仅记 prefix 与 attempt,不记 str(err)(防业务值落盘)
                logger.warning(
                    "recordcode 碰撞,重试生成: prefix=%s attempt=%d/%d",
                    self.RECORDCODE_PREFIX,
                    attempt,
                    RECORDCODE_MAX_ATTEMPTS,
                )
                self.recordcode = generate_recordcode_with_prefix(self.RECORDCODE_PREFIX)

    def delete(self, using: Any = None, keep_parents: bool = False) -> None:  # type: ignore[override]
        """
        软删除:将 is_deleted 设置为 True

        调用此方法不会真正删除记录,而是标记为已删除状态。
        默认查询将不再返回此记录,但可以通过 all_objects 访问。

        写集为封闭不变量(统一软删写集),禁追加 is_active;合法变更须走 §5.2 审批
        并同步测试/护栏/账本。具体字段见模块级常量(三诫见其注释)。
        """
        # [HALT] 软删除统一写集:封闭不变量,禁追加 is_active(独立业务开关,与软删正交);
        # 扩写须走 §5.2 审批并同步 scripts/check_soft_delete_invariants.py 与账本。
        self.is_deleted = True
        self.save(using=using, update_fields=list(SOFT_DELETE_UPDATE_FIELDS))

    # 批次5 M-45 批C：BaseModel.hard_delete() / restore() 删除——全仓生产与
    # 测试零调用（merge-audit-20261107 M-45⑤；role_service.py:225 的
    # all_objects.filter(...).delete() 走 queryset 删除，与本实例方法无关）。
