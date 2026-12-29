# 通用数据接口草案 v0

这是最小观测数据包，不是固定业务字段或正式 API 路径。字段语义随最终架构评审修订。

| 字段 | 语义 |
|---|---|
| schema_version | 当前草案为 0 |
| entity_id | 规范化实体标识，命名空间待定 |
| source | 数据来源标识（不含秘密） |
| source_time | 真实源端时间，带时区的 ISO 8601；无法取得时为 null |
| received_time | 实际接收时间，带时区的 ISO 8601 |
| quality | available / stale / missing / error |
| payload | 可用或明确过期的观察值对象，否则 null |

- 不以接收时间替代缺失的源端时间；对有效或明确过期的数据必须提供源端时间和非空载荷。
- 源端时间晚于接收时间的值暂拒绝；具体时钟偏差策略待审定。
- 缺失、失败与过期不可自动转成有效信号；新鲜度阈值、证券命名、字段及单位由正式接口规定。
- 当前示例只检验数据包结构与时间关系，不证明外部数据真实性、来源授权、完整性或实时性。

## 第一阶段日线核对

标识不接受首尾空白、换行或不可打印字符。两个时刻采用 ISO 8601 的明确子集，日期和时分秒齐全，以 T 分隔，秒后可有 1–6 位小数，末尾必须为 Z 或 ±HH:MM。更高精度不可静默截断。

`python3 -m tools.verify_daily private/reference.json private/observations.json` 在仓库根目录离线运行。两个文件仅在本地使用。核对一致返回 0，不一致或输入无效返回非零。以下是合成格式示例，不代表真实交易日、证券或报价。

独立基准由验收方依据获准使用的交易日历、证券主档及独立报价取得。填入截至核验时点最近已完成的交易日收盘时刻、核验时点、预期来源、请求批次和非空证券集合。closes 是不复权收盘价，reference_closes 是该日适用参考前收，均为人民币元。除权除息等情形不得直接拿上一根 K 线收盘价代替。两组价格均不得从待验结果反填。

```json
{
  "session_close": "2020-01-02T15:00:00+08:00",
  "as_of": "2020-01-02T15:05:00+08:00",
  "source": "synthetic", "batch_id": "sample-A",
  "reference_closes": {"SH:stock:000000": 12.21, "SZ:stock:000000": 10.00},
  "closes": {"SH:stock:000000": 12.34, "SZ:stock:000000": 9.87}
}
```

待验文件是同一批 v0 数据包的数组。验收时用 SH、SZ、BJ 加 stock 和六位代码区分证券。外层身份来自请求与主档，载荷身份必须独立取自源端回包，不能复制请求值。交易日按北京时间填写，两个价格都用 JSON 数字。报价所属的源端时刻须在交易日当日收盘及以后，接收可以跨日。不得把补录时间改写为行情时刻。

此处只接受已确认正常成交（traded）的完整日线。主工程从冻结批次导出下列固定字段，批次取自实际记录。遇停牌、缺项、未收盘、单位未知、冲突或过期须保留原因并拒绝或降级，不得删掉异常后标为 available。仅当整批核对成功才给出一致结论。该格式只用于离线比对，不限定业务存储或供应商接口。

```json
[
  {
    "schema_version": 0, "entity_id": "SZ:stock:000000", "source": "synthetic",
    "source_time": "2020-01-02T07:00:00Z", "received_time": "2020-01-02T07:01:00Z",
    "quality": "available",
    "payload": {
      "entity_id": "SZ:stock:000000", "trade_date": "2020-01-02",
      "batch_id": "sample-A", "trade_status": "traded",
      "reference_close_cny": 10.00, "close_cny_unadjusted": 9.87
    }
  },
  {
    "schema_version": 0, "entity_id": "SH:stock:000000", "source": "synthetic",
    "source_time": "2020-01-02T07:00:00Z", "received_time": "2020-01-02T07:02:00Z",
    "quality": "available",
    "payload": {
      "entity_id": "SH:stock:000000", "trade_date": "2020-01-02",
      "batch_id": "sample-A", "trade_status": "traded",
      "reference_close_cny": 12.21, "close_cny_unadjusted": 12.34
    }
  }
]
```

只核对这一个已收盘批次。按身份匹配，顺序可变，重复、漏项、额外证券、非可用状态或非有限正价均失败。须满足收盘时刻 ≤ 源端时刻 ≤ 接收时刻 ≤ 核验时点 ≤ 当前时刻。历史基准也可核对，结果不能证明今天开市、行情实时、源端身份真实、数据授权有效或信号可用。

## 独立核价

上面的最小例子仅供字段比对和合成演示。实际工作台 `run` 要求在核对文件中同时提供下列两组原始证据。完整的隔离样例见 [fixture](../tests/test_workbench.py)。

| 对象 | 字段及约束 |
|---|---|
| 顶层 source、batch_id | 待验行情来源与请求批次，须匹配每条行情。两组价格表由下方独立基准产生 |
| quote_origin | upstream 为行情的实际数据上游，evidence_ref 为这一批原始回包的本地索引 |
| benchmark | source、upstream、batch_id、evidence_ref 分别标识独立核价来源、实际数据上游、原批次及原始证据索引。另给 trade_date、source_time、received_time、known_at，按同一批真实核价记录填写 |

来源和上游使用可核实的统一标识。双方来源或上游重复、互为转发，或复用同一批次、同一证据，均不能用于独立核价。程序可识别已声明的重叠，不能识别隐瞒的转发或证明凭据真伪。先核对原件及许可再导入。只有日期的日线没有源端时刻，不接受拿同股其他文件的时钟补齐。

核价源时刻须在交易日收盘及以后，实际接收不得早于源时刻，也不能晚于核验。known_at 为基准原本可知的时刻，须在源时刻与当时判定之间。当日判断还要求先接收后判断。已有原始判定记录的历史回放可单列 decision_at 和后续实际下载时间，参见[私有入口](../README.md#使用获准的私有快照)。两侧证据索引与许可材料只保存在本地，页面仅展示来源和时刻。
