# 可选格式转换

CSV 直接按[原流程](workflow.md)读取。TSV 也能在原流程指定制表符。只有工单要求统一载入格式，或直接读取不适用时，才在工作目录生成中间 CSV。脚本不清洗、不改列名、不猜单位和缺失含义，不生成案例结果。

## 调用与复核

以下均为示例路径。Python 3.9 及以上。目标父目录须已存在，目标 CSV 和同名附加 `.source.jsonl` 的路径均不得已存在。只在读取 XLSX 时需要可选的 openpyxl 3.1.x。缺包时依运行环境许可从 PyPI 安装 `python -m pip install "openpyxl>=3.1,<3.2"`，无法安装则记录限制。

```sh
python -B scripts/read_any.py raw.xlsx work/a.csv --sheet "表 1"
python -B scripts/read_any.py raw.db work/b.csv --table visits
python -B scripts/read_any.py raw.jsonl work/preview.csv --limit 100
python -B scripts/read_any.py raw.tsv work/c.csv --encoding gb18030
python -B scripts/pipeline.py scan work/a.csv
```

1. 先查工单、字典与原表。多工作表或多数据表时分别给出精确名称，每次只转一张。漏选时错误信息会列出候选。多个中间文件分别设为配置中的来源，沿用原始列名和业务键。
2. 检查标准输出 JSON。完整转换返回 `status=ok`，退出码 0。预览或转换错误返回 `partial` 和 `reason`，退出码 2。正整数 `--limit` 的预览即使覆盖全表也只作预览，正式使用时去掉参数另选新路径。失败时未发布新文件，勿把旧文件当成本次结果。空表、缺列或材料不全时说明范围，禁止填造行。
3. 对照原表抽查前导零、空白、单位、哨兵和精度。以 `work/a.csv` 为例，`work/a.csv.source.jsonl` 首行记源文件名、SHA-256、列和读取设置，末行记转换状态、数据行数和 CSV 的 SHA-256。中间行用从 1 开始的 `record` 对应 v1 账本同一来源的逻辑记录。原始定位见下表。转换按记录读写，JSON 每次读 65,536 个字符并拼接跨块记录，SQLite 预览使用 SQL LIMIT。指纹核对仍需读取全文件。
4. 将正式中间 CSV 设为 `sources[].file`，使用 UTF-8 逗号分隔。保留原文件、转换参数、脚本和定位记录，按合同将允许归档的证据加入 `evidence`。工作区的预览及转换记录不自动成为最终交付物。继续用原有指标规则运行、复算和核对结果合同。

## 格式与限制

|来源|保真方式与行定位|
|---|---|
|CSV / TSV|默认严格解码 UTF-8，可含 BOM。非 UTF-8 须依据来源显式指定 `--encoding gb18030`、`--encoding cp1252` 等。CSV 仅支持标准逗号分隔，未指定编码时校验后逐字节复制，显式指定编码才转码。CSV 预览用 `pipeline.py scan --limit 100`。TSV 按制表符和标准引号解析。line_start、line_end 为物理行号，空行跳过。|
|XLSX|第一条非空行为表头，row 为原工作表行号。保留 OOXML 的原始数值词形，文本走 openpyxl。百分比、补零、日期序号等保留存储值，核对 formats、cell_types、epoch 和原表后才可解释。公式会拒绝转换，错误码保留待核。合并单元格不向下传播。|
|JSON / JSONL|仅支持平面对象、同字段对象数组或每行一个对象，按首项字段顺序排列。保留科学计数法和末尾零，布尔值输出 true 或 false。pointer 是 JSON Pointer，单个根对象为空串，数组首项为 /0。JSONL 的 line 是物理行号。嵌套、重键或字段集合不一致需显式适配。|
|SQLite|只读打开静态独立快照，选择普通表。附非空 WAL 或回滚日志、虚拟表、视图、二进制值需另行处理。保留查询和表定义，按可访问的 rowid 或主键排序，query_row 为查询序号。rowid 或 key 供原库定位。REAL 只能保留数据库实际存储的精度。|

JSON null、SQL NULL、Excel 空单元格转换为空文本，原列名记入对应行的 `null_fields`，可与空串区分。若字典要求将两者按不同口径清洗，先写有记录的适配步骤再进入 v1。未知的哨兵和单位写法交给字典规则判定。避免用会自动执行公式、改变编码或截断数值的工具重存中间表。
