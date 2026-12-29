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

独立基准由验收方依据获准使用的交易日历、证券主档及独立报价取得。填入截至核验时点最近已完成的交易日收盘时刻、核验时点、预期的待验来源和至少两只证券的不复权人民币收盘价。不得从待验结果反填基准。

```json
{
  "session_close": "2020-01-02T15:00:00+08:00",
  "as_of": "2020-01-02T15:05:00+08:00",
  "source": "synthetic",
  "closes": {"SH:stock:000000": 12.34, "SZ:stock:000000": 9.87}
}
```

待验文件是同一批 v0 数据包的数组。验收时用 SH、SZ、BJ 加 stock 和六位代码区分证券。外层身份来自请求与主档，载荷身份必须独立取自源端回包，不能复制请求值。交易日按北京时间填写，收盘价用 JSON 数字。该核对格式不限定业务存储或供应商接口。

```json
[
  {
    "schema_version": 0, "entity_id": "SZ:stock:000000", "source": "synthetic",
    "source_time": "2020-01-02T07:00:00Z", "received_time": "2020-01-02T07:01:00Z",
    "quality": "available",
    "payload": {"entity_id": "SZ:stock:000000", "trade_date": "2020-01-02", "close_cny_unadjusted": 9.87}
  },
  {
    "schema_version": 0, "entity_id": "SH:stock:000000", "source": "synthetic",
    "source_time": "2020-01-02T07:00:00Z", "received_time": "2020-01-02T07:02:00Z",
    "quality": "available",
    "payload": {"entity_id": "SH:stock:000000", "trade_date": "2020-01-02", "close_cny_unadjusted": 12.34}
  }
]
```

只核对这一个已收盘批次。按身份匹配，顺序可变，重复、漏项、额外证券、非可用状态或非有限正价均失败。须满足收盘时刻 ≤ 源端时刻 ≤ 接收时刻 ≤ 核验时点 ≤ 当前时刻。历史基准也可核对，结果不能证明今天开市、行情实时、源端身份真实、数据授权有效或信号可用。
