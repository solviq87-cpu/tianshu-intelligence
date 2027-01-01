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

## 沪深收盘原表

同一个 `tools.verify_daily` 数组及 `tianshu run` 的 observations 可直接使用获准的本地原表。每条提供独立名册中的 entity_id、source、batch_id、真实 received_time、quality 和原始 JSON 对象 raw_close。仅支持正常成交且已核准为 available 的记录。程序从原表独立读取证券代码、日期、源端时刻及价格，转为上述 v0 数据包。拒绝同时手填另一套价格或时刻。

- 沪市 source 为 SSE。仅支持已核对的主板 60 开头股票快照，另传实际请求的 select 列序，须与 `tools.verify_daily.SSE_COLUMNS` 完全相同。没有列序记录时不能推测。核对 date、time、交易及盘后阶段，取 last 与 prev_close，换手按整数基点转换。
- 深市 source 为 SZSE。仅支持已核对的主板 00 开头股票分时原表。使用 marketTime 的秒级时刻，另核对报文分钟、收市阶段和原表所含收市记录。now 是当日价，close 为适用前收。手数的展示精度仅用于量额合理性校验，不能反推换手率。

沪市原表给出正值涨跌停价时，日内高低价不得越界。空值和零不作为限价依据，不推算限价。沪市 chg_rate、深市 deltaPercent 有值时按百分数核对，精度为 0.01 个百分点。与涨跌额和适用前收复算结果方向相反或相差超过 0.005 个百分点时整批拒绝。策略仍使用价格复算的精确涨跌幅。

上述原表适用于 2026 年 7 月 6 日起的普通收盘日，须在北京时间 15:30 及以后确认盘后已结束。竞价和盘后固定价格成交额均按元读取。个股证据可省去重复的金额和沪市换手，重复提供时须逐项一致。缺少深市同口径换手依据时仍只能观察或拦截。合成例见 [exchange_fixture](../tests/test_workbench.py)。

原表不授予使用权。正式导入仍须核对独立上游和全部许可，原始内容只随获准快照在本地冻结。两所各自的简称、正式名、交易所代码及官网子域不能当作其独立来源。按[深交所域名配置](https://www.szse.cn/szsePath.js)，sse.org.cn 是深交所备用域名。同一主机改协议、端口、报表路径、域名分隔符或国际化域名的等价写法也不能证明来源独立。主机名含不明确的转义字符时拒绝核价。严禁把含凭据的请求地址当作来源标识。

## 从其他来源补齐日线换手率和量比

同一只股票的 evidence 可选填 measurements。只在来源允许本地分析与留档，数据口径、交易日及收盘状态均核实时使用。每个字段各用一个 v0 观测包。完整合成示例见 [measured_fixture](../tests/test_workbench.py)。下例仅示意换手率。量比用 volume_ratio 同时替换外层和 payload 中的 turnover_pct，单位为倍。

```json
{
  "turnover_pct": {
    "schema_version": 0, "entity_id": "SZ:stock:009999", "source": "synthetic-provider",
    "source_time": "2026-07-07T15:30:00+08:00", "received_time": "2026-07-07T15:31:00+08:00",
    "quality": "available",
    "payload": {
      "entity_id": "SZ:stock:009999", "trade_date": "2026-07-07", "batch_id": "test-only",
      "upstream": "synthetic-origin", "evidence_ref": "sample-row-1",
      "known_at": "2026-07-07T15:31:00+08:00", "turnover_pct": 2
    }
  }
}
```

- 外层身份取自名册，内层身份和日期来自补充记录。batch_id 是同一冻结批次，evidence_ref 在本机定位原文件、原批次和行。source 和 upstream 用无凭据的名称，两者都须列入许可 sources。分源补数不构成独立核价，不替代 benchmark。
- 源时刻不得早于收盘，首次可知时刻不得晚于个股证据齐备时刻。当日使用须先接收。历史重取仅在有原判定时刻时允许单列较晚的接收时间。日期、电脑钟、文件保存时间均不可充当源时刻。
- 换手率单位为百分点，2 表示 2%。补充值必须为正数。零占位、质量不明、口径不明时省去该包，保留缺项。若和同批直接值、基点换算值或原表有冲突则整批拒绝。原件索引、上游和原始包仅在本机冻结。
- [通达信函数说明](https://www.tdx.com.cn/products/helpfile/tdxw/chm/第三章%20%20版面和公式/3-3/3-3-2/3-3-2-16/3-3-2-16.htm)中 DYNAINFO(37) 原始比例乘 100 得百分点，屏幕已显示为百分数时不能再乘。该函数使用最近流通股本，不能倒推历史。不得改用 (36) 自由流通换手。量比 (17) 仅在已证实与原规则口径一致时使用。[富途快照](https://open.futunn.com/zh-cn/api/quote/realtime/market-snapshot)的 turnover_rate 已是百分点，volume_ratio 是倍数，两项无数据都可能返回 0。字段说明不授予使用权。

### 通达信盘后补数

用 [官方本机 HTTP](https://help.tdx.com.cn/quant/docs/markdown/mindoc-1hdhbmi50d038.html) 的 [get_more_info_batch](https://help.tdx.com.cn/quant/docs/markdown/mindoc-1ctuhthaq5qmg/mindoc-1hlnup4o0ei68.html)。它与已验证的基础价量接口不同。仅在本人确认本机版本、对应字段权限、可自动分析留档且不新增费用后，才在原私有采集计划中设置 `routes.tq_more`。格式为 `tdx-tq-more`，与本机日线路由一样只认固定回环地址、获准来源和 `tdx` 上游、实际模块版本及统一额度。每批最多 100 股。`fields` 只列获准字段名，程序另取行情日期 `HqDate`。日线主路或扶摇主路取完行情后，统一调度按当日已核名册分组补数，随原日线凭据一起防重和恢复。

| 字段 | units 口径 | 转入同股 measurements 的数值 |
| --- | --- | --- |
| Zjl_HB | wan_cny | 主力净流入 `main_inflow_cny`，万元乘 10000，保留正负 |
| Ltsz | yi_cny | 流通市值 `float_cap_cny`，亿元乘 100000000 |
| Zsz | yi_cny | 总市值 `total_cap_cny`，亿元乘 100000000 |
| fHSL | percent | 已核实的换手率百分点 `turnover_pct`，只收正值 |

只提供日期无法确认当日最终值。获准的 `daily_inputs` 可另带 `tq_more`，以证券标识为键，对应独立的 v0 发布凭据。每股来源、上游、身份、日期、批次、版本须一致，源时刻在当日 15:30 或之后，不晚于实收，可知时刻不晚于该股资料齐备时刻。payload 包括 `entity_id`、`trade_date`、`batch_id`、`upstream`、`version`、`evidence_ref`、`trading_scope=full_day`、`value_basis=exact`、已证字段到上表单位的映射 `units` 及 `row_sha256`。行摘要按仅含该股带市场后缀代码及完整原行的对象计算，使用 UTF-8、键排序、无空白的原值 JSON，见[隔离接线样例](../tests/test_closing_rows.py)。摘要核对原行，无法代替发布依据。显示精度、口径或权限不明时省去相应字段的证明，不将舍入显示声明为精确金额。

三项人民币金额各自使用原 v0 分源观测包，保留来源、时点和原件索引，payload 随数值保留上述全日范围和精确口径。主力净额还要核对相应日成交额和已有原件，流通市值不得超过总市值。缺证、未供给或额度用尽不填数，其他独立日线照常核对。如与已收原件冲突则停用该批。主买净额 `Zjl`、快照量比和厂商安全分不代入原策略。

## 独立核价

上面的最小例子仅供字段比对和合成演示。实际工作台 `run` 要求在核对文件中同时提供下列两组原始证据。完整的隔离样例见 [fixture](../tests/test_workbench.py)。

| 对象 | 字段及约束 |
|---|---|
| 顶层 source、batch_id | 待验行情来源与请求批次，须匹配每条行情。两组价格表由下方独立基准产生 |
| quote_origin | upstream 为行情的实际数据上游，evidence_ref 为这一批原始回包的本地索引 |
| benchmark | source、upstream、batch_id、evidence_ref 分别标识独立核价来源、实际数据上游、原批次及原始证据索引。另给 trade_date、source_time、received_time、known_at，按同一批真实核价记录填写 |

来源和上游使用可核实的统一标识。双方来源或上游重复、互为转发，或复用同一批次、同一证据，均不能用于独立核价。程序可识别已声明的重叠，不能识别隐瞒的转发或证明凭据真伪。先核对原件及许可再导入。只有日期的日线没有源端时刻，不接受拿同股其他文件的时钟补齐。

核价源时刻须在交易日收盘及以后，实际接收不得早于源时刻，也不能晚于核验。known_at 为基准原本可知的时刻，须在源时刻与当时判定之间。当日判断还要求先接收后判断。已有原始判定记录的历史回放可单列 decision_at 和后续实际下载时间，参见[私有入口](../README.md#使用获准的私有快照)。两侧证据索引与许可材料只保存在本地，页面仅展示来源和时刻。

## 盘前辅助观察（可选，默认关闭）

只在已获准的本地分析与留档范围内使用。工作台 → 盘中观察 → 盘前预案按北京时间 09:10 冻结。当日必须有前一大陆交易日冻结的明确次日计划。当前盘中批次与原件不符、授权过期或未提供时显示缺证。数据只供对照，不能证明 A 股市场宽度、成交能力或正式风险状态。

- 离线导入沿用 `python3 -B -m tianshu session 快照.json 使用依据.json --db private/tianshu.sqlite`。仅在当日首份 `intraday` 快照及使用依据上同时增加 `overseas`，后续不重复发送。相同原件重试不重复入库。截止后不得用早时标补录或更正。
- 已获准的自动流程可在原 `intraday.overseas` 放置同一份本地使用依据。仅首份盘前 `context` 响应可带 `overseas` 数组，来源和上游必须与原路由相符。准备时刻须早于截止并留足收包时间。回包省略 `received_time` 和 `payload.known_at`，两者均由本机按首次完整接收时刻填写。不会新增请求或发送许可字段。未获准时完全省略此项。
- 使用依据绑定大陆 `trade_date`、`batch_id`、`source`、`upstream`、`valid_from`、`valid_until`、`evidence_ref`。独立日历须有 `calendar_source`、`calendar_ref`、`calendar_known_at`。按品种键在 `instruments` 登记实际交易日 `market_date`、开市及常规时段确认 `is_open`、`ordinary_session`，另附已核准的基准源时 `reference_time` 和开市确认 `reference_open`。期货须给出月份 `contract`（YYYY-MM）和 `last_trade_date`，其他品种的 `contract` 为 null。来源与日历均须已在本地许可范围内。许可索引和日历原件不得公开。
- 每个提供的品种需两份 `available` v0 原件，`payload.role` 分别为 `value` 与 `reference`。两者各自保留正数 `value`、市场当地偏移的源时、实际到件、首知、依据和同批身份。仅显示两点之间的变化，不推定为日涨幅。现值须晚于上次大陆收盘及同口径基准。详见[成对原件及调度合成用例](../tests/test_morning_market.py)。

| 品种键 | 交易时区 | 支持的阶段与单位 |
|---|---|---|
| `US:index:SPX` | America/New_York | 常规收盘 16:00，close，point |
| `HK:index:HSI` | Asia/Hong_Kong | 常规正式收盘 16:08–16:10，close，point，不接竞价指示 |
| `SGX:future:A50` | Asia/Singapore | 当日日盘 09:00 起同合约成交，trade，point |
| `FX:spot:USDCNH` | UTC | 当日即期报价，spot，CNH/USD |
| `COMEX:future:GC` | America/Chicago | 前一自然日 17:00 起同合约晚段，按下一交易日标识，trade，USD/troy_oz |

仅支持表内常规时间子集。指数只对照此前收盘，期货与即期只对照同一交易日。周末、元旦和圣诞节的保守排除不能替代正式市场日历。其他节假日、提前收市、临时休市、到期和时区证据未核清时应省略对应品种。程序不代办授权，也不能证明供方原件真实。
