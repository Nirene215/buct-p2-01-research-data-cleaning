# 科研数据清洗与处理 · 第二期参赛作品

> 按科研工单、数据字典和逐指标单位及质控规则清洗已发表汇总表的转录数据。适用于处理存储或编码错误、区分缺失与真零、校验异常、跨表识别重复、生成可追溯清洗表和质量报告，包含复跑与结果合同核查。

| 项目 | 内容 |
|---|---|
| 赛期 | 第二期 · 北化分站赛（作品提交 2026-12-14 → 12-20；评定 12-21 → 12-25） |
| 赛题 | 科研数据清洗与处理（track：数据；challenge `challenge-a0e888fa`） |
| 技能入口 | [`SKILL.md`](SKILL.md)（技能名 `clean-research-tables`） |
| 平台题面 | https://play.bohrium.com/challenge/challenge-a0e888fa/guide |
| GitHub 加分 | ✅ 有（题面：GitHub 公开作品链接为额外附加分，最高 +5 分；评审无需登录即可打开并找到作品） |

本仓库是「科研数据清洗与处理」赛题的参赛作品，**作品入口就是根目录的 [`SKILL.md`](SKILL.md)**，
脚本、参考文档与示例都在仓库内；配套说明见 [`SUBMISSION.md`](SUBMISSION.md)。

## 目录

| 路径 | 内容 |
|---|---|
| `examples/` | 3 个文件：`dictionary.md`, `fragment.csv`, `plan.json` |
| `GITHUB_URL.txt` | 74 B |
| `references/` | 3 个文件：`delivery.md`, `values.md`, `workflow.md` |
| `scripts/` | 5 个文件：`check_result.py`, `pipeline.py`, `records.py`, `report.py`, `values.py` |
| `SKILL.md` | 5814 B |
| `SUBMISSION.md` | 3890 B |
| `README.md` | 本说明 |

## 快速开始


```sh
python -B scripts/pipeline.py run examples/plan.json ../demo-audit
python -B scripts/pipeline.py verify ../demo-audit
```


## 作品说明（SUBMISSION.md）

## 好任务

一份已发表的汇总表经过多次转录，组名可能多了空格，比例可能改用百分数，哨兵也可能看起来像普通数字。按存储行号去重会把同一个报告值算两次。把所有空格和异常都改成零，又会改变原论文实际表达的结果。

本作品解决一个可核验的问题。给定转录表、字典、逐指标单位和质控规则、清洗工单，确定每个指标单元的值、状态与去向，并让复核者从报告中的数字追到原始行列。处理范围限定在汇总表，不填补缺失或无效来源值，不推断个体或总体统计量。

## 好作品

由 Agent 从 [SKILL.md](SKILL.md) 进入。可调用 `$clean-research-tables`，指定实际输入、规则和目标目录，要求执行并核账。Agent 根据真实工单生成外置配置，按原合同导出结果。官方环境中入口由平台安装到 `/skills/weekly-skill`，工作区与交付区分别为 `/app/work` 和 `/app/output`。无需联网。

1. 先确定行的含义、键、缺失原因和换算方向。用严格解码与原始字节快照保存证据。
2. 按指标用十进制数计算，在目标单位判断开闭边界。单独记录值的质控状态与该行在重复组中的去向，避免把冲突候选当成可直接使用的值。
3. 同一份逐单元记录生成清洗长表、重复组、字段计数和质量报告。重新读取输出核账，按快照复算并比较六个文件。Agent 另行核对实际任务要求的文件和 result.json，记录冲突、限制与人工确认项。

**使用示例**　从本目录运行以下命令。输入为自制虚构示例，输出目录取新路径。

```sh
python -B scripts/pipeline.py run examples/plan.json ../demo-audit
python -B scripts/pipeline.py verify ../demo-audit
```

[调用、字典模板和示意输出](references/workflow.md) 说明如何换表、切换编码、配置键和选择裁决方法。[值和单位规则](references/values.md) 解释转换和质控边界。[交付验收](references/delivery.md) 说明实际合同适配和失败处置。标准脚本处理内存可容纳的矩形 CSV、TSV 等文本，默认按指标单元裁决。非矩形来源、整行多字段裁决或专门的跨列规则须由 Agent 按工单另写适配并复核。

**依赖与维护**　包中程序、说明和示例均为本作品自带的文本资源。使用 Python 3.9+ 标准库，无需安装第三方包。scripts/ 下 pipeline.py 组织运行与指纹，records.py 管理来源和键，values.py 处理值，report.py 生成并回读报告，check_result.py 只读检查合同结构。指标字典更新时版本化保存新计划和依据，独立运行后按原始标识核对变更；引擎发生变化时更新版本号并回归示例。已归档目录使用其自带版本复算。

## 好效果

下表为**本地合成示例的规则对照**。对同一份 12 行 [fragment.csv](examples/fragment.csv)，仅改变重复识别口径，不涉及模型对照。可按所列字段直接分组，计数成员数大于 1 的组，或运行上述命令对照 groups.csv。

|方法|识别组数|涉及记录及解释|
|---|---:|---|
|原文按 arm、batch、stat、reading、unit 全等|0|值写法与单位差异掩盖了等价项|
|原文按 arm、batch、stat 分组|1|发现 r10、r11 同键，组内数值冲突|
|按示例工单规范键、换算后比较|2|另识别 r01、r02 等价，保留 r01。r10、r11 均保留待审，跨批次的 r03 仍独立|

示例实际保留 11 个单元，其中缺失 2 个、无效 1 个，5 个涉及值或键待审，3 个通过全部检查。复跑核对通过。此例说明规则对结果造成的具体差异，不能外推到其他字典。未取得组织方固定案例、基础 Agent 对照或正式评分，不主张平台增益。
