# 科研数据清洗与处理 · v6 · 可选跨表审计

本版沿用 v5 的清洗引擎、读入工具与分析准备记录。原有示例、清洗规则和输出合同保持不变。见 [Skill 入口](SKILL.md) 与 [核心方法及示例](SUBMISSION.md)。引擎版本仍为 1.0.0。

## 默认运行

在本目录用 Python 3.9+ 运行，选择新的目标目录。无需安装第三方依赖。

```sh
python -B scripts/pipeline.py run examples/plan.json ../example-audit
python -B scripts/pipeline.py verify ../example-audit
```

合成示例的 12 个单元有 1 个等价重复被排除，11 个保留。日志保留所有来源与去向。示例不能代替用户材料或正式案例。

## 按工单选用

- [可选读入](references/inputs.md)处理明确的非 CSV 来源或字典指定的数据库，一次选择一张表。普通 CSV 无需转写。仅处理 XLSX 时需要 openpyxl。转换不代替指标判读，须保留原始文件、映射、中间表和调用依据。
- [跨表审计](references/cross_table.md)按字典逐个核查同一指标，比较多张表中的复合键和换算值。报告给出原始行位置、换算依据、冲突和待核项，不执行合并。普通单表清洗跳过此步。
- [只读分析准备记录](references/readiness.md)仅在明确需要且合同允许时启用。依据原清洗表和规则汇总可用单元与局限。偏度只描述可比的报告值，不作总体推断，也不反向影响清洗决策。

## 试跑三表核查

在本目录用[合成配置](examples/cross_table_plan.json)运行下列命令，检查独立的 `../example-cross/cross_table_audit.json`。示例有意包含冲突和缺失，因此报告标记为 `partial`。

```sh
python -B scripts/cross_table.py examples/cross_table_plan.json ../example-cross
```

实际核查以原始字典和工单为准。不得插补缺失或无效来源值。合同不接受的附件留在工作区。

GITHUB_URL.txt 沿用基线的项目地址。此本地版本未发布，链接不证明远端含本版文件。

