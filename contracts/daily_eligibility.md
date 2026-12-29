# 日线组合候选资格合同

调用 `assess_daily(facts, review, ensemble)`。主工程只计算一次各策略命中和市场调整后的分项分。此函数只判定已核对日线的组合候选资格，返回原快照键、状态和中文原因，不创建正式信号、写档或通知。实际入口还传入当时名册中的证券简称。简称含原规则规定的 ST 风险前缀或“退市”字样时，即使风险标记误填为否也会拦截。

## 输入边界

- **先核行情**。接入层核验使用权限、日历、证券、适用参考前收、价格口径、源端与接收时刻、冲突及过期，冻结快照。交易日不能代替源端时刻。只有满足行情合同才可传 `available`。历史与合成输入在上层保持其用途标识，不能进入当前信号或通知。
- **只读同一快照**。行情、策略和风险分别携带实际的市场及代码、交易日、批次、快照版本，更正必须换版本。不能将行情键复制给来历不明的证据。调用方只传当前选定版本，不能靠三份相同的旧键证明新鲜。
- **统一单位**。数字用整数或 Decimal，解析 JSON 小数用 `parse_float=Decimal`。换手率为百分点，3 表示 3%，必须来自本次原规则采用的换手口径。不得用自由流通换手或默认零替代缺值。成交额为人民币元，必须标明 CNY。接入层按已核实单位转换一次，未知或冲突不转换，不从价格和成交量倒算。风险分 0–100，不得把缺失补成 50。
- **风险依据**。当日交易状态只接受已确认成交的 `traded`。ST、停牌、不可交易、人民币成交额不足 500 万元、风险分达到 85 或任一硬风险均否决。市场、板块、公告分别传 `clear`、`unknown` 或 `block`。只在覆盖、身份与截至判断时点的证据都核实后才能填 clear。公告列表为空本身不能证明安全。保留各风险的原始触发证据。
- **简称核对**。沪市退市整理前冠“退市”，深市后冠“退”。两市风险警示前冠 ST 或 *ST。依据为上证发〔2026〕42、43 号及深证上〔2026〕549、550 号的上市规则。若导出简称在明确的警示标记前另带 XD、XR 或 DR，仍保留警示。该组合是输入防错用例，未据此推定交易所的拼接次序。单独的除权除息标记不触发否决，简称无标记仍须核实名册和风险状态。
- **组合口径**。仅适用已对照的 1.0.0 五策略组合。输入各成员独立命中及市场调整后的分项分（0–100），不传单项重算的总分。权重按趋势、动量、突破、质量、反转依次为 25、22、24、18、15 份，总分母固定 104，未命中项仍计入。至少一项命中且加权均分扣除风险分的 22% 后达到 45 才取得组合资格。分项和风险分用精确有理数比较，分数十进制指数绝对值超过 256 时仅观察，防止极端输入耗尽资源。比较发生在展示舍入前，禁止以单策略、扩展因子展示分或旧系统总通过标记代替。

| 状态 | 下游行为 |
|---|---|
| blocked | 已有硬风险。保留否决和其他缺项原因，不因高分或缺项解除 |
| observe | 缺证据、单位错误、快照不一致或组合不完整。仅观察，不计作完成后的零命中 |
| no_match | 已完整判定但未达组合条件，仍保留各独立策略的原始命中 |
| eligible | 通过本组合候选条件。信号服务仍须核对使用范围、当时有效性和其他适用硬门 |

## 合成接线样例

在仓库根目录运行。以下示例只构造合成快照，真实接入时须用各自的证据键和实际风险结论。

```python
from dataclasses import replace
from datetime import date
from decimal import Decimal

from contracts.daily_eligibility import (
    Contribution, DailyFacts, Ensemble, RiskReview, SnapshotKey, assess_daily,
)

key = SnapshotKey("SH:stock:000000", date(2020, 1, 2), "synthetic", "v1")
facts = DailyFacts(key, "available", "traded", False, True, 3, 5_000_000, "CNY", 20)
review = RiskReview(key, "clear", "clear", "clear")
scores = Ensemble(key, "1.0.0", (
    Contribution("trend", False, 0),
    Contribution("momentum", True, 100),
    Contribution("breakout", False, Decimal("27.27")),
    Contribution("quality", False, 46),
    Contribution("reversal", False, 0),
))
assert assess_daily(facts, review, scores).status == "no_match"
assert assess_daily(replace(facts, turnover_pct=None), review, scores).status == "observe"
assert assess_daily(replace(facts, amount=4_999_999), review, scores).status == "blocked"
```

定向回归用 `python3 -m unittest discover -s tests -p test_daily_eligibility.py`。对照依据见 [PR #1](https://github.com/solviq87-cpu/tianshu-intelligence/pull/1) 中固定的原动量与组合反例。合成样例不证明真实行情或原策略收益有效。

## 日线来源和字段核对

下列公开说明只用于核对接入条件。免费访问、代码许可与行情数据授权须分别确认。这里没有选定供应商或开通数据服务。

| 来源 | 可核实的用途和字段 | 接入限制 |
|---|---|---|
| [上海证券交易所](http://www.sse.com.cn)、[深圳证券交易所](http://www.szse.cn) | 两站《法律声明》第三条允许遵守声明前提下的非商业浏览、下载。上交所可查行情报表，深交所可查历史行情 | 两所 2026 年修订《交易规则》第 5.1.3 条及[上证所信息网络有限公司](http://www.sseinfo.com/)“关于我们”中的两所联合声明对使用与传播有额外限制。下载、字段对照不直接赋予策略计算、业务留档或外发权。同所不同报表不可作独立上游 |
| Tushare Pro [权限表](https://tushare.pro/document/1?doc_id=290)及 [daily](https://tushare.pro/document/2?doc_id=27) | 120 积分档可免费试用未复权日线。pre_close 是除权后的参考前收，amount 为千元，须乘 1000 转元，不含盘后成交额。停牌时没有该行，不能补零 | 交易日与入库时段不能证明逐条源时刻。[daily_basic](https://tushare.pro/document/2?doc_id=32) 的换手率至少需要 2000 积分，免费档不能补全。[数据服务协议](https://tushare.pro/document/1?doc_id=405) 限非商业个人查看，[用户协议](https://tushare.pro/document/1?doc_id=409) 限本人使用账户，不据此授权云端接入 |
| [BaoStock 作者发布页](https://pypi.org/project/baostock/0.9.4/) | 作者称免费。日线示例列有 preclose、amount、turn、tradestatus、isST。adjustflag 取 3 才是不复权，不能照抄示例中的 2 | 日线示例缺精确源时刻。软件包许可不能证明数据使用权，需核实用途、留存权限、参考前收及量额单位 |

对有权使用的私有样本，保留原始单位、交易日、源时刻、接收时间和适用范围供独立核对。缺少真实时点或授权时不能通过当前行情核验，禁止用抓取时间、公告更新时间或固定收盘钟点填补。公开代码只用合成样例。

对照沪深普通股票时注意口径。2026 年 7 月 6 日生效的交易规则中，沪市第 3.7.10 条、深市第 3.6.10 条要求盘后固定价格成交计入当日总量总额。核对日合计应先确认主表是否已包含盘后，避免漏计或双计。竞价、盘后、大宗各自保留范围和精度。报表万元数按披露精度比对，不由展示数倒推精确到元的门槛输入。两所第 5.4.1 条交易公开信息所列换手率采用无限售流通股数作分母。总股本、自由流通股本、无限售流通股本不得混用。

### 盘后市场宽度

已有同批、可追溯的原规则宽度分仍按 `market.scores.breadthScore` 传入。缺少成品分但持有获准的全市场合格统计时，可在同一 `market` 中给出 `breadth`。它是[观测包 v0](observation.md)，只用于本批日线组合，不替代个股核价、其他五项市场分数或独立风险依据。

| 字段 | 核对要求 |
|---|---|
| 外层与 payload 的 entity_id | 均为 `CN:market:A`，对应当日沪深北 A 股范围 |
| source、source_time、received_time、quality | 来源名、收盘后实际源时刻、实际接收时刻、available。来源及 payload.upstream 均须在本地授权范围内 |
| payload 中的 trade_date、batch_id、known_at、upstream、evidence_ref | 与市场证据同日同批，可知时刻不晚于市场证据齐备时刻。当日使用须先接收，历史重取须保留原判定及实际接收时间。本机索引须能核对原始分母、成分、去重和剔除明细 |
| payload 中的 universe_size、qualified_observed、qualified_up、qualified_down、qualified_flat | 整数，依次为全市场点时分母、合格观测家数及其中涨、跌、平家数。按同一适用前收区分方向，三项之和与合格家数一致 |

仅接受已核对原始明细的合格分组。按[固定原规则](https://github.com/solviq87-cpu/v6-stock-system/blob/9afcee50a5de318aa48b6bfa10e152120ec534f1/V6_BO/src/core/market-breadth.js#L18-L45)，停牌、不可交易、身份或来源冲突、互相矛盾的重复记录、撤回、过期、模拟和无效涨跌幅均不能计入。覆盖不足 80% 时不计宽度分，已有硬风险仍拦截。合格时宽度分为上涨家数占合格家数的百分比，沿用原规则两位小数。若另有成品分，冲突整批拒绝。

本入口核对数量、时点、范围及与本批报价的相容性，不能凭汇总数字验证底层成分或许可。普通新闻家数、指数成分及选股样本数不得替代全市场分母或合格观测。缺证时保留缺失。工作台「风险审核」展示本批覆盖和时点，原始证据索引仅留本机。

### 原表单位映射

个股证据可携带下列原始数值，由 `daily_measures` 在同一入口换算。保留原文件和来源许可。不要使用收盘价乘交易量估算金额，也不要将总换手率当流通换手率。

| 字段 | 使用条件 |
|---|---|
| turnover_bp | 以整数基点披露的原规则换手率。200 基点等于 2 个百分点。若同时给 turnover_pct，两者必须一致 |
| amount_parts.auction_cny、after_hours_cny | 分别为互不重叠的竞价、盘后固定价格成交金额，单位元，最多三位有效小数。amount_unit 必须为 CNY。确认无盘后成交才能填 0 |
| amount_parts.total_wan_cny | 报表明确以这两项之和四舍五入到 0.01 万元的日合计。统计范围另含其他成交或舍入方法不符时，不使用该映射 |

分项齐全才合计，另给 amount 时必须完全相等。缺分项保留缺失，冲突整批拒绝。先按原金额核对 500 万元门槛。即使报表显示 500.00 万元，4,999,999.999 元仍然拦截。合成接线反例见 [工作台测试](../tests/test_workbench.py)。
