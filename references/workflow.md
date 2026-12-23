# 输入、决策与运行接口

## 最小调用与示意输出

在 Skill 根目录运行。Python 3.9 及以上无需另装包，系统若以 python3 启动则替换命令名。输出目录须尚不存在。

```sh
python -B scripts/pipeline.py scan examples/fragment.csv
python -B scripts/pipeline.py run examples/plan.json ../demo-audit
python -B scripts/pipeline.py verify ../demo-audit
```

也可直接要求 Agent 使用 `$clean-research-tables`，按 [示例字典](../examples/dictionary.md) 清洗 [虚构片段](../examples/fragment.csv)，使用 [示例配置](../examples/plan.json) 并核查去向。将这三个文件替换为实际材料及据此生成的配置即可复用。

**示意输出，仅为合成示例**　输入 12 行对应 12 个指标单元，2 个重复组，排除 1 个，保留 11 个。r01 的 0.125 fraction 换为 12.500%，与 r02 等价，去向见 G00001。r03 属于另一批次，零仍是零。r04 未检出，r05 超硬限，两者均为空但原因不同。r06 保留 80 并标记。r07 的 ３．５０E２ mg 转为 0.350 g。r09 的 kg 未获示例字典授权，数值留空。r10、r11 冲突，r12 缺键，三条均保留待审。保留集 rate 缺失 1/5，mass 缺失 1/6。

## 数据入口

支持 CSV、TSV、TXT、XLSX、JSON、JSONL 和 SQLite。先用 scan --inventory 查看来源，再配置每一张业务表。[读取说明](ingest.md) 给出编码和分隔符自动识别、表选择、空值与定位规则。预览行数不是正式分母。

完整配置为严格 UTF-8 JSON。与 plan.json 同级的相对路径最便携，也可给绝对路径。所有小数参数写成字符串。程序不执行配置中的表达式。

|参数|含义|
|---|---|
|scope|默认 aggregate。仅在明确的原始观测任务中使用 observations，详见[决策矩阵](diagnostics.md)。|
|wide|默认 false。选 true 时额外还原宽表，须指定非空 keys。|
|fuzzy|可选。指定一个规范键字段和相似度阈值，列出近似候选，不改动原记录。|
|case_id、basis|原案例标识和键定义、格式选择、工单位置等可定位依据。|
|evidence|要随运行归档的文件路径数组，如字典、工单、QC 表、适配代码、原表。只归档与任务有关且允许交付的材料。|
|sources|按出现顺序列出来源。每项含唯一 id、file、keys、measurements，可有 encoding、delimiter、row_id 和 priority。后两项使用原始列名。|
|keys|规范维度名到原始列名的映射。跨表的规范维度名集合须相同。指标自动加入键。空对象关闭分组，此时省略 dedup。row_id 仅透传转录号，若它也是业务键，需在 keys 再显式声明。|
|measurements|每项的 value 指向一列。长表用 metric_column 读取指标，宽表用 metric 写固定规范指标。unit_column 读取来源单位，unit 声明固定来源单位，两者至多选一。每列只作一次 value。|
|key_rules、metric_rule|前者按规范维度名给归一规则，后者用于动态指标名。均默认保留原文。|
|metrics|规范指标名到 source、rule 与可选 diagnostics 的映射，source 指向规则出处，rule 见 [指标说明](values.md)。未知指标保留原文并标为待审。|
|dedup|同键等价值及冲突值的处置依据，没有规则时同键多条均待审。|

下例为**虚构的宽表来源配置片段**，可与长表合用，必须确保键维度、统计量和指标含义一致。计量单位必须有表头或字典依据。

```json
{
  "id": "table-b", "file": "transcript.tsv", "encoding": "utf-8-sig",
  "row_id": "line_id", "keys": {"arm": "组", "batch": "批号"},
  "measurements": [
    {"metric": "rate", "value": "比例(%)", "unit": "%"},
    {"metric": "mass", "value": "重量", "unit_column": "计量单位"}
  ]
}
```

## 识别和裁决

归一示例为 `{"steps":["NFC","strip","casefold"],"aliases":{"x-1":"x1"},"missing":["n/a"],"allowed":["x1","x2"]}`。steps 按序执行，可选 Unicode NFC、NFKC、去边空白 strip、忽略大小写 casefold、转大写 upper、转小写 lower、合并空白 spaces。先识别空白和 missing，可用 remove 字符串列出工单允许去掉的符号，如 `"remove":"- "`。再精确映射一次 aliases，复核 missing 和允许集 allowed。只配置有依据的转换，留意 NFKC 和大小写折叠可能合并不同标识。空白键、未知键、未消解的替换字符均阻断该单元的合并。严禁拼接字符串代替多列键。

等价判据以同一规则下的状态、规范值和单位为准，数值用 Decimal 精确比较。均为空时还需原值、原单位、原因相同。exact 指原始键、指标、值和单位都相同，normalized 表示规范后等价，conflict 表示其余同键冲突。这里的 exact 仅比较这些字段。若 n、误差、脚注等也影响等价性，按[整行方案](delivery.md)核实。

|dedup 选项|执行效果|
|---|---|
|equivalent、conflict|各自默认 review，保留同组成员待审。keep 表示有依据地并存。first 或 last 按配置来源顺序、表内记录顺序、指标列顺序选一条，仅在工单规定时使用。|
|priority|作为上述任一选项的值。在各来源配置 priority 列，dedup.order 用字符串从优到次排列该列的精确原文。最优并列或出现未知等级则整组待审。|
|prefer_ok|仅适用于 conflict，且仅在明确允许时使用。恰有一个状态为 ok 的候选才优先选它。|
|source|只要填写 dedup 就写明规则位置。示例为 `{"equivalent":"first","conflict":"priority","order":["final","draft"],"source":"示例工单第 4 条"}`。|

跨表误合并的常见来源是漏写来源维度。只有业务上允许对齐才放入同一键域。必要时从表头提取批次、统计类型，或分别运行并保留表级映射。若给定近似规则，可配置顶层 `"fuzzy":{"field":"arm","threshold":"0.85","source":"工单第 4 条","max_pairs":200000}`。对保留集按其他规范键和指标精确分组，比较不同 arm。相似度为 1 减去 Levenshtein 距离除以两串的最大长度。达到阈值才写入 near_duplicates.csv，并区分值等价或冲突。拒绝自动删除候选。默认最多比较 20 万对字符串、输出 20 万对单元。键长超过 256 的可比对或超出预算时标记扫描不完整，可按其他键分块并复核遗漏范围。

`wide=true` 时 wide.csv 一行对应一个规范键，value. 列按指标规范单位输出。键或指标不完整的候选不入宽表。同键同指标存在多个保留单元时该格为空。两类均在 wide_issues.csv 列明 uid。宽表包含软限标记值，必须联查长表状态。单元缺失、未测与没有对应记录应按台账区分。

## 如何核账和重跑

- `rules.json` 记录本轮指标、来源、单位、键和默认决策。`conversions.csv` 按 uid 串起有变动或标记的原文、单位、十进制指数、因子、偏移和中间值。逆运算只适用于截断或盖帽前的 converted。完整原文始终从台账和输入快照取回。
- `quality.json` 中 balance 按单元计数。input_cells + added = retained + merged + excluded_qc。当前不新增观测。若缺列导致不能展开，该表已知行数单列于 skipped_rows；未能解码的文件行数未知，查看 sources 下对应 issue，不能把已读行数当作全部原始行数。异常并集按 hard_range、soft_range、qc_flag 任一命中计一次。

- `clean.csv` 为保留的长表。使用 uid 关联，不依赖重新排序后的行号。key. 开头各列是规范键。值以十进制文本或规则规定的文本存储，空单元表示无可交付值。将标识列按文本导入，数值列按 Decimal 读。原文可能含表格公式字符，阅读原始文件时关闭自动求值。
- `ledger.jsonl` 每个来源指标单元一条，含被排除者。uid 按文件、逻辑记录、指标次序从 1 编号。source、record、物理行起止、row_id、column 可回查原表，raw_ 前缀保留原文。rule_source 与 plan.json 定位规则。details 记解析、换算或越界证据，changes 列出有差异的字段及排除动作，flags、key_issues 与 reason 解释判定。changes 包含转为空值的表示变化，不等于修复次数。
- state 指值的 ok、missing、invalid、review，decision 单独标记 keep、exclude、review。needs_review 表示任一轴待审，usable 要求状态 ok、保留且无待审。保留表可以包含不可用记录。groups.csv 记录组员和 keeper，无胜者时需查看策略与原因。
- `fields.csv` 按来源、值列、指标汇总，`quality.json` 含原表所有列空白数、指标统计、未命中规则与提示，`quality.md` 供阅读。检查 unmapped_columns，有未映射的注释、统计量或来源字段时确定其是否参与裁决或应随最终表原样交付。input 含被排除的单元，retained 只统计保留集。两者均按处理后的状态计数。原始空白数与语义缺失数分开。零分母比率为空。多表共享组不能直接相加各字段组数。
- `manifest.json` 记录原路径、快照、SHA-256、版本、时间、复跑命令与计数，无随机过程。input/ 保存原始字节、原计划与证据，plan.json 指向包内快照，scripts/ 保存实跑代码。可在该运行目录执行 `python -B scripts/pipeline.py verify .` 或 `python -B scripts/pipeline.py run plan.json ../replay`。前者验证指纹、重新对账，再从快照复算并逐文件比较所有分析产物。后者新建一次完整运行，日志时间和输入路径会变化。更新原始材料或规则后新建版本再跑，用稳定来源标识和业务键核对差异，勿按跨版本 uid 猜对应关系。

## 判定运行是否可用

run 和 verify 成功时输出 completed=true，表示步骤结束。另看 result.status 和 quality.json 的 status。缺少来源、列或数据，文本有歧义，行号异常，整指标无值，值或键待裁决，近似检查截断，宽表无法唯一定位等情形标记 partial，并在 alerts、sources、台账或问题表中给出原因。能独立读取的来源继续处理。补齐原始材料后从原计划新建运行目录。若任务要求恰是保留待审项，交付状态按原合同判定，仍要报告待审项。计划错误、输入快照不安全、权限或对账错误返回非零，能写入时保存 error.json。复跑时使用相同的 Python 和相应可选依赖版本，避免时间格式、库版本或浮点统计差异。
