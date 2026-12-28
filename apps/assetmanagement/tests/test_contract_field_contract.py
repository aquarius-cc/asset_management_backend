"""合同前后端字段契约护栏 (BF-258 补强2, 方案 A: 后端 pytest 真跨端比对)

DRF 对未在序列化器声明的键**静默丢弃**——3-1(P2) 的 settlemented_price/
initial_check_date/final_check_date 与 3-2(P3) 的废弃 contract_warranty_period
两族缺陷均源于此。本文件把「键集漂移」从静默变为显式红, 三层护栏:

  层1 golden 键集: ContractBatchCreateItemSerializer / ContractCreateSerializer
       字段集与显式常量精确相等(增删键即红, 漂移可见)。
  层2 废弃字段墓碑: contract_warranty_period 不得回到 Contract 模型
       (加模型字段须迁移+扩大对外响应面, 按 §1.3 [HALT] 走前端移除路径已拍板)。
  层3 跨端静态键集比对: 前端 transformToApiData / buildSubmitData 构造键集
       ⊆ 对应序列化器字段集, 且废弃键不在前端键集。

层3 解析范式沿用父仓 scripts/check_edit_form_contract.py(注释剥离+有界正则);
路径解析沿用 test_dashboard_view_api.py::_baseline_params 的 BF-262 双条件锚
(manage.py + api-schema-baseline.json 共现)→ backend_root.parent/vue-assetmanagement。
mutmut 环境下 also_copy 含 manage.py 但不含基线 json 与前端源码, 锚必续搜至
真实后端根; 前端目录缺失一律显式 fail 不 skip(CI 全 job 均 submodules: true 检出,
skip 会让护栏静默失效, fail-closed 同 B-31 缺陷族口径)。

覆盖面边界(如实声明): 层3 仅覆盖**静态对象字面量键与 submitData.<key>= 条件赋值**;
前端若引入动态键拼接(计算属性名/展开运算符合并新键), 本护栏检不出——须在该处加
显式注释锚 [BF-258-FIELD-CONTRACT] 并同步扩展本文件解析。

本文件零 django_db 依赖(纯静态), 不触发限流/DB, mutmut run 安全。
"""

import re
from pathlib import Path

import pytest

from apps.assetmanagement.models import Contract
from apps.assetmanagement.serializers import (
    ContractBatchCreateItemSerializer,
    ContractCreateSerializer,
)


# ========== 层1: golden 键集(与源码逐键核对定稿, 2026-12-28) ==========

# batch_serializers.py:28-77 ContractBatchCreateItemSerializer 全部声明键(13)
GOLDEN_BATCH_ITEM_FIELDS = frozenset(
    {
        "row_number",
        "contract_code",
        "contract_name",
        "amount_paid",
        "settlemented_price",
        "initial_check_date",
        "final_check_date",
        "contract_type",
        "contract_amount",
        "supplier_name",
        "contract_start_date",
        "contract_end_date",
        "contract_status",
    }
)

# base_model_serializers.py:144-168 ContractCreateSerializer Meta.fields(23, 含只读 recordcode)
GOLDEN_CREATE_FIELDS = frozenset(
    {
        "recordcode",
        "contract_code",
        "contract_name",
        "contract_type",
        "supplier_name",
        "contract_amount",
        "settlemented_price",
        "contract_total_quantity",
        "contract_start_date",
        "contract_end_date",
        "contract_status",
        "project_change",
        "project_change_type",
        "project_change_description",
        "receive_check_date",
        "initial_check_date",
        "final_check_date",
        "paid_record",
        "amount_paid",
        "amount_unpaid",
        "contract_description",
        "sort_order",
        "is_active",
    }
)

# 3-1 三字段: 前端一直构造、后端曾静默丢弃的键族(双向锁定成果)
SETTLEMENT_TRIO = frozenset({"settlemented_price", "initial_check_date", "final_check_date"})

DEPRECATED_FIELD = "contract_warranty_period"


class TestGoldenFieldSets:
    """层1: 序列化器键集与 golden 常量精确相等——任何增删键即红"""

    def test_batch_item_serializer_matches_golden(self):
        actual = frozenset(ContractBatchCreateItemSerializer().fields)
        assert actual == GOLDEN_BATCH_ITEM_FIELDS, (
            f"ContractBatchCreateItemSerializer 键集漂移: 新增 {sorted(actual - GOLDEN_BATCH_ITEM_FIELDS)} "
            f"/ 移除 {sorted(GOLDEN_BATCH_ITEM_FIELDS - actual)}。"
            "新增键须同步核对前端构造面与 api_field_annotations 条目; 移除键须查前端是否仍在提交。"
        )

    def test_create_serializer_matches_golden(self):
        actual = frozenset(ContractCreateSerializer().fields)
        assert actual == GOLDEN_CREATE_FIELDS, (
            f"ContractCreateSerializer 键集漂移: 新增 {sorted(actual - GOLDEN_CREATE_FIELDS)} "
            f"/ 移除 {sorted(GOLDEN_CREATE_FIELDS - actual)}。"
            "本序列化器同时是 batch_create success_items 回显面与单条 create 响应面, "
            "改动即扩大对外 API 响应面, 按 §1.3 [HALT] 呈报。"
        )


class TestDeprecatedFieldTombstone:
    """层2: 废弃字段墓碑——contract_warranty_period 不得回到模型/序列化器"""

    def test_contract_model_has_no_warranty_period(self):
        # 实证(2026-12-28, 本机 Django): Options 无 field_names 属性/get_field_names()/
        # get_all_field_names()——稳定 API 为 get_fields() 枚举(含所有已安装字段)
        assert DEPRECATED_FIELD not in {f.name for f in Contract._meta.get_fields()}, (
            "contract_warranty_period 已按 BF-258/§1.3 [HALT] 决策全链路移除(前端 90124f6)。"
            "加回模型字段须迁移并扩大对外 API 响应面, 须走 [HALT] 呈报而非顺手添加。"
            "资产域 asset_warranty_period 是另一字段, 不属本墓碑。"
        )

    def test_no_contract_serializer_declares_warranty_period(self):
        for serializer_cls in (ContractBatchCreateItemSerializer, ContractCreateSerializer):
            assert DEPRECATED_FIELD not in serializer_cls().fields, (
                f"{serializer_cls.__name__} 不得重新声明废弃键 {DEPRECATED_FIELD}"
            )


# ========== 层3: 跨端静态键集比对 ==========


def _anchor_backend_root() -> Path:
    """BF-262 双条件锚: 自本文件向上找 manage.py + api-schema-baseline.json 共现"""
    current = Path(__file__).resolve()
    parents = [current, *current.parents]
    # 候选1(BF-262 原锚): manage.py + api-schema-baseline.json 共现 —— 真实后端根。
    # 【mutmut 隐患实证 2026-12-28】本仓 setup.cfg:83 also_copy 含 manage.py 但不含
    # 基线 json, mutants/ 树会命中 manage.py 却缺 baseline → 单靠共现锚在变异环境
    # 续搜只到临时目录顶层即 assert 炸, 经 -x 中断整个变异 run(BF-262 同型故障)。
    # 候选2(mutmut 兜底): 含 vue-assetmanagement 的仓根 —— mutants/ 是仓内临时目录,
    # 向上搜索必达父仓根(CI 全 job submodules: true 检出); 命中后取其后端目录。
    backend_root = next(
        (p for p in parents if (p / "manage.py").exists() and (p / "api-schema-baseline.json").exists()),
        None,
    )
    if backend_root is None:
        repo_root = next((p for p in parents if (p / "vue-assetmanagement").exists()), None)
        assert repo_root is not None, (
            "未能定位后端根: 既无 manage.py+api-schema-baseline.json 共现锚, 也无含 "
            "vue-assetmanagement 的仓根 —— 测试文件被移动或仓库结构变更, 须同步订正本锚"
        )
        backend_root = repo_root / "asset_management_backend"
        assert (backend_root / "manage.py").exists(), (
            f"仓根兜底锚命中的 {repo_root} 下未找到 asset_management_backend/manage.py —— 目录结构变更, 须订正本锚"
        )
    return backend_root


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_line_comments(source: str) -> str:
    """剥离整行 // 与块注释 /* */(范式同父仓 scripts/check_edit_form_contract.py:36-53)"""
    out: list[str] = []
    in_block = False
    for line in source.splitlines():
        stripped = line.strip()
        if in_block:
            if "*/" in line:
                in_block = False
            continue
        if stripped.startswith("//"):
            continue
        if stripped.startswith("/*"):
            if "*/" not in line[2:]:
                in_block = True
            continue
        out.append(line)
    return "\n".join(out)


def _transform_to_api_data_keys(source: str) -> set[str]:
    """提取 contractBatchImport.config.ts transformToApiData 返回对象字面量键集。

    锚定必须紧贴声明(实证教训: 初版 {0,200}? 惰性窗口会让 `({...})` 落到文件后部
    contractHeaderExamples 的表头列定义上, 解析出 headerName/field/remark 假键集)。
    transformToApiData 声明与返回对象之间仅隔 `(row: ContractExcelRow): ContractCreateForm => ({`
    一行类型签名, 窗口收至 120 字符即不可能跨入其他对象字面量。
    动态键(计算属性名)不在行首静态键范式内——出现即按覆盖面边界处理(见模块 docstring)。
    """
    match = re.search(r"transformToApiData[\s\S]{0,120}?\(\s*\{", _strip_line_comments(source))
    assert match is not None, (
        "contractBatchImport.config.ts 未找到 transformToApiData 对象字面量——源码结构已变, 须同步订正解析"
    )
    body = source[match.end() :]
    # 收尾锚: transformToApiData 是箭头函数返回值, 收尾为「两空格缩进 }),」
    # (实证: 初版用 "\n})" 会越过本对象体落到文件后部 contractHeaderExamples
    #  表头数组的收尾处, 解析出 headerName/field/remark 假键集)
    end = body.find("\n  }),")
    assert end != -1, "transformToApiData 对象体未找到收尾「\\n  }),」——源码结构已变"
    keys = set(re.findall(r"^\s{4}([A-Za-z_][A-Za-z0-9_]*)\s*:", body[:end], re.MULTILINE))
    assert keys, "transformToApiData 键集解析为空——解析失效, 不得静默放行"
    return keys


def _build_submit_data_keys(source: str) -> set[str]:
    """提取 ContractForm.vue buildSubmitData 基础字面量键 + submitData.<key>= 条件赋值键。

    实证基线(2026-12-28, ContractForm.vue:388-412): 基础字面量 10 键 +
    条件赋值 amount_paid(非编辑态)/recordcode(编辑态)。
    """
    cleaned = _strip_line_comments(source)
    match = re.search(r"const submitData[^=]*=\s*\{", cleaned)
    assert match is not None, "ContractForm.vue 未找到 buildSubmitData 的 submitData 字面量——源码结构已变"
    body = cleaned[match.end() :]
    end = body.find("\n  }")
    assert end != -1, "submitData 字面量未找到收尾——源码结构已变"
    base_keys = set(re.findall(r"^\s{4}([A-Za-z_][A-Za-z0-9_]*)\s*:", body[:end], re.MULTILINE))
    conditional_keys = set(re.findall(r"submitData\.([A-Za-z_][A-Za-z0-9_]*)\s*=", cleaned))
    assert base_keys, "buildSubmitData 基础键集解析为空——解析失效, 不得静默放行"
    return base_keys | conditional_keys


class TestFrontendBackendKeyContract:
    """层3: 前端构造键集 ⊆ 后端序列化器字段集(fail-closed, 不 skip)"""

    @pytest.fixture(scope="class")
    def frontend_sources(self) -> tuple[str, str]:
        frontend_root = _anchor_backend_root().parent / "vue-assetmanagement"
        assert frontend_root.is_dir(), (
            f"前端子模块缺失: {frontend_root} ——CI 全 job 均 submodules: true 检出, "
            "本地缺失须 git submodule update --init; 本护栏 fail-closed 不 skip"
        )
        config_path = frontend_root / "src/components/componentsdetails/detils/contractBatchImport.config.ts"
        form_path = frontend_root / "src/components/componentsdetails/detils/ContractForm.vue"
        assert config_path.exists(), f"前端契约文件缺失: {config_path}"
        assert form_path.exists(), f"前端契约文件缺失: {form_path}"
        return _read_text(config_path), _read_text(form_path)

    def test_batch_import_keys_subset_of_batch_serializer(self, frontend_sources):
        config_src, _ = frontend_sources
        fe_keys = _transform_to_api_data_keys(config_src)
        be_fields = set(ContractBatchCreateItemSerializer().fields)
        over = fe_keys - be_fields
        assert not over, (
            f"前端 transformToApiData 构造了后端未声明的键 {sorted(over)} —— "
            "DRF 将静默丢弃(3-1 同型缺陷)。须在 ContractBatchCreateItemSerializer "
            "显式声明并过三源同步, 或从前端移除。"
        )
        assert SETTLEMENT_TRIO <= fe_keys, (
            "3-1 成果回退: transformToApiData 不再构造三字段 "
            f"{sorted(SETTLEMENT_TRIO - fe_keys)} —— 结算/验收日期列将永不落库"
        )
        assert DEPRECATED_FIELD not in fe_keys, "3-2 成果回退: 前端重新构造废弃键 contract_warranty_period"

    def test_contract_form_keys_subset_of_create_serializer(self, frontend_sources):
        _, form_src = frontend_sources
        fe_keys = _build_submit_data_keys(form_src)
        be_fields = set(ContractCreateSerializer().fields)
        over = fe_keys - be_fields
        assert not over, (
            f"前端 buildSubmitData 构造了后端未声明的键 {sorted(over)} —— "
            "DRF 将静默丢弃(3-2 同型缺陷)。须在 ContractCreateSerializer "
            "显式声明并过三源同步, 或从前端移除。"
        )
        assert SETTLEMENT_TRIO <= fe_keys, (
            "3-2 关联成果回退: buildSubmitData 不再构造三字段 "
            f"{sorted(SETTLEMENT_TRIO - fe_keys)} —— 单条表单结算/验收日期填写值将永不保存"
        )
        assert DEPRECATED_FIELD not in fe_keys, "3-2 成果回退: 表单重新提交废弃键 contract_warranty_period"
