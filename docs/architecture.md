# 天枢智策 · 模块接口与原规则对照

[Issue #2](https://github.com/solviq87-cpu/tianshu-intelligence/issues/2) 唯一维护版本状态。这里定义新工程接口和可复现的行为差异。旧源码只作核验参考，旧接口、默认值和评分分母均不构成新产品设计要求。两个账号均可承担主工程。每批在共享台账认领文件、接口和集成负责人，经独立分支与 PR 交给 dev。单账号可直接接续未认领部分并独立复验。合入 main、发布或部署须本人批准，遵守[安全门禁](security.md)。

## 依赖方向与受控写入

下图按调用方向标出主要入口。箭头表示调用方依赖被调用方。网页只读应用输出，终端敏感操作由本人核验。函数内延迟导入也在 `tests.test_foundation.ArchitectureTests` 的循环检查范围内。

```mermaid
flowchart TD
    UI["电脑与手机共用页面"] --> API["web · 设备校验与只读查询"]
    CLI["本人终端"] --> S["scheduler · 调度和许可"]
    CLI --> Admin["身份、申报、通知与审批命令"]
    S --> R["collection.Reader · 接入、预算与原件"]
    S --> Close["auto_close · 收盘协调"]
    S --> Live["auto_session / auto_events · 盘中与事件"]
    Close --> P["pipeline · 市场与策略判定"]
    Close --> Save["archive.save · 收盘事务"]
    P --> Rules["strategy / daily_eligibility · 命中与资格"]
    Save --> Domain["选股池、跟踪、复盘及发件箱"]
    Live --> Domain
    API --> Read["行情、日线、事件及研究查询"]
    Admin --> Verify["owner · 单次授权与审计"]
    Admin --> Shadow["shadow · 候选版本与回退登记"]
    S --> Research["auto_study / study · 冻结后验"]
    Shadow --> Research
    Domain --> DB["journal / batch · 事务、锁与冻结记录"]
    Research --> DB
    Read --> DB
```

学习只生成研究报告和候选。本人确认才可写版本登记，既往信号和策略原判保持冻结。独立发布预检不由网页、调度或审批结果触发。

## 全日流程与存储

```mermaid
flowchart LR
    A["盘前核日历、名册与隔夜事件"] --> B["竞价指示与实际撮合分开"]
    B --> C["开盘复核、连续交易、异动补缺"]
    C --> D["收盘集合竞价和实收封板"]
    D --> E["日线与独立核价齐备"]
    E --> F["原判、风险、待审与复盘同事务"]
    F --> G["后续交易日成熟后评估"]
    C --> Q["session_store · 唯一盘中视图"]
    E --> Raw["原始证据域 · 首收时刻、原件与摘要"]
    Q --> Business["业务域 · 当前视图及状态"]
    F --> Business
    F --> Frozen["历史研究域 · 冻结输入与标签"]
    G --> Frozen
```

流程按获准能力运行。只有日线许可时可以直接核对交易日、收盘原件和独立价，不把未收到的盘中观测补成事实。事件沿单一更正链追加，已知风险持续生效。来源超限按预算退避，部分缺股按许可补缺，冲突暂停相关判断。已入队的通知只由派发入口复核，未知回执不重试。三域是逻辑边界，恢复业务库不得回滚当日请求额度或已经占用的发送授权。

## 日线数据流

模块化单体，呈现层只读应用输出。应用协调输入、时钟和事务，核心规则只处理显式参数，不读系统时间、不联网、不发消息。适配层提供授权数据、日历、名册、存储和版本。下表是逻辑接口，不要求增建服务、存储或另一套策略实现。

| 唯一写入方 | 消费 | 产出及失败语义 |
|---|---|---|
| 行情与事件接入 | 合法来源、有效日历与主档、当时可知事件 | 冻结快照引用，绑定市场与代码、交易日、批次、源时刻、接收时刻、来源、口径、质量和版本。迟到旧价不得覆盖新价，冲突隔离。事实与解读分离，更正追加 |
| 市场与策略 | 快照、点时板块成分、市场分母及覆盖、原规则版本 | 各策略独立记录命中、未命中或资料不足，保留因子值、单位、窗口、反证和快照引用。只在实际完成的覆盖内报告零命中 |
| 风险审核 | 同股、同日、同批的命中和市场、板块、个股及公告证据 | 独立输出否决、资料不足或通过及原因。已确认硬风险优先，其次必需证据缺失只观察，评分不抵销风险 |
| 信号服务 | 命中与资格、判定时刻、适用窗口 | 同股同窗口相容事件共享信号标识，保留每个原命中引用。冻结首次时点、入选价、理由、风险及失效条件。更正、撤回另记版本 |
| 应用与收盘记录 | 同一信号版本及报价引用 | 工作台用中文显示日期、价格、依据、风险与通知状态，区分历史、观察、未完成及真实零命中。按交易日幂等留档，重启后仍能查回原判断 |
| 通知服务 | 同事务写入的信号事件和发件箱 | 按事件版本和目标防重，发送前重核授权、有效性和时效。未授权只待审，过期不补发，受理与实收分开，送达未知不盲重试 |

[日线核对格式](../contracts/observation.md)只投影身份、时点和价格等核对字段。业务快照还须保留规则依赖的量额、换手、证券状态及证据来源。不得用收盘价推测成交额、将旧日线冒充实时或自动操作资金。

## 实际入口与边界

`python3 -m tianshu` 调用日线流程。离线入口可读获准冻结输入。自动入口由持有本库单实例锁的调度进程按许可读取已登记来源，留存逐路原件、摘要及首次收取时间，再调用同一日线流程。pipeline 核对批次及时间，按证券绑定报价、市场和风险材料。strategy 在同一快照计算原五项命中及各自贡献，daily_eligibility 唯一负责组合与资格，pipeline 按用途、证券、交易日和收盘窗口生成标识。归档保存当时输入和结论，web 只返回可展示的证据。页面不计算策略、不挑选其他报价。

当前本地实现采用标准库和 SQLite。首次判定、信号标识和待审行在一个事务冻结；相同窗口的新冲突被拒绝，不能用后到材料覆盖原判。入选不触发外部连接。历史与合成路径禁止进入待审队列。数据库选型仅适用于本地日线批次，未由此决定实时系统或发布平台。

## 原动量候选的可复现依据

只读对照[旧公开源码固定版本](https://github.com/solviq87-cpu/v6-stock-system/tree/9afcee50a5de318aa48b6bfa10e152120ec534f1/V6_BO)。下列路径相对 V6_BO。未发现覆盖这些业务文件的仓库级许可，两个包清单均标为 private。该标识只涉及包发布，不能证明复用授权。只按公开规则的数学行为独立实现与对照，不移植原源码、旧配置、数据或通道。

- 原输入见 `src/strategy/strategy-input-provenance.js:29–36` 和 `snapshot-normalizer.js:9–42`。同名评分有直接观测时优先，包括真实零。别名冲突要隔离。缺少直接评分时，动量及收盘强度分别用 50 加涨幅百分点的 6 倍及 5 倍，限制到 0–100。换手率在 2% 至 20% 闭区间得 70，否则 45。缺失默认值不作实测。涨幅须核对当日参考前收、收盘价及精度，不能从界面舍入值倒推。
- 同一版的量能评分由实测量比乘 40，上限 100。使用这条量比推导路径且趋势和相对强度齐备时，缺少的突破评分按三者均值复算。只有预制分项时不得假定其计算口径相同。流动性按 `risk-filter.js` 的严格人民币输入复算，成交额为零得 0，正数未满 1000 万元得 30，达到 1000 万元得 60，达到 5000 万元得 80。有效直接评分优先，非法值不回填，低成交额硬拦截始终独立生效。
- `strategies/a-share-strategy-pack.json:37–68` 的 1.0.0 动量候选由 `src/core/strategy-engine.js:50–89` 计算。动量、收盘强度、换手质量分别达到 60、55、50 时贡献 30、20、15 分，合计至少 50 才命中。重复条件或非法权重不能保留部分得分。
- `src/strategy/risk-filter.js:2–58` 的严格路径要求可核实的人民币成交额。4,999,999 元时宽松路径仅提示，严格路径拦截。风险分达到 85、ST、停牌或明确不可交易均否决。缺换手时旧动量仍可得 50 分，保留原命中证据，依赖该缺项的正式判断只观察。
- `src/core/multi-strategy-engine.js:21–50` 的组合分依赖其他策略、市场权重及风险扣分。原组合与单独动量的分母不同。`src/strategy/strategy-service.js:15–63` 另有扩展因子、行情校验和风险门。不得以单策略输出冒充组合通过，也不得把组合分当作最终资格。
- `src/core/market-regime.js:25–61` 的六项市场输入缺失时，旧计算可能用 50 占位，应核对真实覆盖及 observedRegime。`src/strategy/daily-sector-strength.js` 的板块研究结果不直接授予资格。`src/strategy/universe-scanner.js:20–43` 在关联公告前判定 tradable。令公告源失效、其余条件通过，该值仍可为真。须另核 `src/strategy/issuer-event-linkage.js` 对应证券的公告覆盖、发布时间、首次可知时间与更正链；无文档不能证明无风险。

### 隔离复算

[合成对照输入与预期值](../tests/fixtures/momentum_parity.json)只用于回归。每例将 patch 覆盖在 base 上。下例在已核对上述 SHA 的隔离旧源码 V6_BO 目录运行，首个参数是新仓库合成 JSON 的绝对路径。仅调用纯计算函数，不启动旧服务。主工程可对同一输入比较原始命中和硬风险，缺证据降级另验。

```sh
node - /path/to/tests/fixtures/momentum_parity.json "$(git rev-parse HEAD)" <<'JS'
const assert = require('node:assert/strict')
const f = require(process.argv[2])
assert.equal(process.argv[3], f.revision)
assert.equal(f.synthetic, true)
const {normalizeStock} = require('./src/strategy/snapshot-normalizer')
const {prepareCandidateRisk} = require('./src/strategy/risk-filter')
const {evaluateStrategy} = require('./src/core/strategy-engine')
const {evaluateMultiStrategy} = require('./src/core/multi-strategy-engine')
const {strategies} = require('./strategies/a-share-strategy-pack.json')
const momentum = strategies.find(s => s.name === 'momentum')
for (const c of f.cases) {
  const raw = {...f.base, ...c.patch}
  const stock = normalizeStock(raw)
  const rule = evaluateStrategy(stock, momentum, {retainRuleEvidence:true})
  assert.deepEqual([rule.score, rule.pass], [c.score, c.hit])
  for (const strict of [false, true]) {
    const {risk} = prepareCandidateRisk(stock, raw, {requireLiquidityEvidence:strict})
    assert.equal(risk.hardBlock, strict ? c.strictBlock : c.looseBlock)
  }
}
const e = f.baseEnsemble
for (const [list, expected] of [[strategies,e.full], [[momentum],e.momentumOnly]]) {
  const r = evaluateMultiStrategy({snapshot:normalizeStock(f.base), market:e.market, strategies:list})
  assert.equal(r.regime.observationStatus, e.observationStatus)
  assert.deepEqual({finalScore:r.finalScore, pass:r.pass}, expected)
}
JS
```

空市场输入时，原五策略组合得 31.01 分未通过，缩为动量一项得 95.60 分通过。两者的市场状态均为未知，均不能证明真实正式信号成立。
