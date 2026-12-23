# 识别来源与回查原始记录

先看字典、工单和文件清单，再核对表头、样例值、单位、主键与缺失含义。在 Skill 根目录使用下列命令，文件名、表名均为示例。

```sh
python -B scripts/pipeline.py scan instrument.txt --limit 20
python -B scripts/pipeline.py scan instrument.txt --encoding gb18030 --delimiter ";"
python -B scripts/pipeline.py scan readings.xlsx --inventory
python -B scripts/pipeline.py scan readings.xlsx --sheet "Batch 2"
python -B scripts/pipeline.py scan study.sqlite --inventory
python -B scripts/pipeline.py scan study.sqlite --table visits --limit 20
```

`--inventory` 列出工作表及可见性、数据库表与视图及声明结构，或文本探测结果。普通 `scan` 读所选表，检查列名、空白、可疑字符和前 3 条记录。限制行数时计数只覆盖已读记录，JSON 预览也可能遗漏后续出现的列。正式运行用完整文件。每个 sheet、表或视图在 `sources` 中独立声明一次，用不同 id 关联原始快照。同一文件可以多次引用。多表时必须指明选中的名称，单表可省略。

## 来源配置

在 [运行配置](workflow.md) 的单个来源中添加读取参数。以下为虚构的数据库来源片段。

```json
{
  "id": "v", "file": "study.sqlite", "table": "visits",
  "keys": {"person": "subject_id", "visit": "visit_code"},
  "units": {"level": "mg/L"},
  "null_semantics": {"level": "该访视未测量，见字典第 4 行"},
  "measurements": [{"metric": "level", "value": "level", "unit": "mg/L"}]
}
```

- `format` 可选 csv、tsv、txt、json、jsonl、xlsx、sqlite，默认根据文件名和文件头选择。无后缀文本指定 `format`，预览对应 `--format`。工作表用 `sheet`，数据库用 `table`。列名按原文精确匹配。
- `encoding` 默认 auto。识别 UTF-8/16/32 的 BOM，无 BOM 时先严格尝试 UTF-8，再尝试 GB18030、CP1252。候选歧义或退回 CP1252 会提示核查。核实导出设置、列名和已知标签后显式指定编码。禁止用替换字符跳过解码错误。可疑字符计数只提示检查，不自动修复。
- `delimiter` 默认比较前 32 条非空逻辑记录的列数一致性，候选有逗号、制表符、分号和竖线。单列或候选冲突时核实原文，可指定任一合法单字符，如 JSON 中的 `"\t"`。支持引号内换行，要求唯一非空表头、各记录等宽，空白物理行号单记。整行分隔符组成的记录仍计入总行数。
- `units` 和 `null_semantics` 均为原列名到字典注释的映射，只记录证据。实际换算还须在 `measurements` 明示 `unit` 或 `unit_column`，再用 [指标规则](values.md) 限定允许的单位及缺失码。逐行单位不同，保留原单位列。单位不明时留待核实。

## 定位与边界

以 `ledger.jsonl` 的 source 和 column 对应运行清单中的快照和原列。CSV 的 line_start、line_end 是含表头的物理行号。其他格式另存 locator。以下序号除 JSON Pointer 外均从 1 开始。

|来源|定位和读入规则|
|---|---|
|JSON / JSONL|JSON 接受一个扁平对象或扁平对象数组，按首次出现的顺序合并列名，保留数字词形。JSON Pointer 的 `/0` 表示数组第一项，空指针表示根对象。JSONL 每行一个对象，保留物理行号。拒绝重复键、非有限常量和嵌套值。|
|XLSX|用 openpyxl 3.1.x 只读载入，按 sheet 和 row 定位。缺包时按运行环境许可从 PyPI 安装 `python -m pip install "openpyxl>=3.1,<3.2"`，无法安装则说明限制。读取单元格存储值，日期时间按工作簿历元解释并输出 ISO 格式。数值的显示补零、百分号、尾零等样式需要对照快照核实。公式和错误保留源文本，标出 formula_fields 或 error_fields，不执行公式或用缓存值填充。合并单元格不向下填充。|
|SQLite|只读打开静态独立库。若源旁存在非空 `-wal` 或 `-journal`，停止单文件复制，改用获准的一致备份。只选择目录中存在的表或视图，不接受外部 SQL。按声明主键、可用 rowid 排序，无两者时按所有列排序。query_row 对应本次查询结果的行序，另记可用的主键和 rowid。视图要先审查 DDL，排除依赖当前时间、随机数等不可复现表达式。BLOB 需单独定义解释方式。|

`database_fields.json` 记录选中表的 DDL、实际查询、主外键与列信息。type 是声明类型，storage_counts 为查询返回的各存储类计数，pk 为复合主键序号，not_null 为 PRAGMA 标志，不能只凭其值推断是否允许空主键。null_count 是 SQL NULL 的实际计数，业务缺失还需查字典。视图没有声明约束时不继承或猜测基础表的主键。

SQL NULL、JSON null、Excel 空单元格与 JSON 缺键传给清洗器时都表示为空文本。回查 null_fields、absent_fields 可与原始空串区分。blank_counts 包含这些空值和纯空白，不能再加上 null_counts、absent_counts。若同列不同类型的空值须按不同规则处置，保留定位，先写可复跑适配代码分开编码。不可用的格式、缺列、坏表和空表要逐来源说明影响，不能把漏读记录记作零次异常。
