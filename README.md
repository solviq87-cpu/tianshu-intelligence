# 天枢智策 · TIANSHU INTELLIGENCE

[Issue #2](https://github.com/solviq87-cpu/tianshu-intelligence/issues/2) 是唯一共享台账。这里说明实际入口和输入要求。

## 打开日线工作台

在仓库根目录使用 Python 3.11 或以上版本，含标准库 SQLite，无需安装依赖。

```sh
python3 -m tianshu demo
```

打开 [本机工作台](http://127.0.0.1:3000/)。样例和私有数据使用同一处理链与页面，分别留档，不混用数据库。样例的六只证券、所有日期和证据均为合成输入。服务只读取本地文件，不拉取外部行情，不发送消息，不操作交易。

桌面与手机宽度共用五个入口。首页核对当批分布、市场风险、板块、盘中观测与重要情报。选股提供日线判定、四组选股池和盘中筛选。搜索可切换当前批次、全部日线留档和盘中观测，支持名称、带市场前缀的代码与板块。盘中搜索无需先导入收盘数据，点开可见原始时点和筛选理由。只有同用途、同日同批且证券资料相符，才提供同批日线详情和返回入口。关注查看持仓与通知记录，复盘查阅计划和收盘留档。手机布局可在本机浏览器窄窗口验证，私有服务仍只监听本机。

在日线判定中点击结果分类或搜索名称、代码、板块。选中证券后展开各策略的实际数值和门槛，切换“风险审核”“行情证据”。例如合成证券 990003 五项均命中但公告风险否决，990004 缺换手率只能观察。切换“收盘留档”可按批次重开原始判定。右上角刷新只重读留档。

## 使用获准的私有快照

在受信任的个人电脑本机操作。先由使用者核实来源允许本次用途、本地计算和保存，参考[来源与字段说明](contracts/daily_eligibility.md)。不得通过复制样例、改换标签或手填不存在的授权来获得真实结果。没有被授权的行情和完整点时证据时，请只运行 demo。

```sh
python3 -m tianshu owner init
python3 -m tianshu run private/snapshot.json private/reference.json private/authorization.json
python3 -m tianshu owner pair
python3 -m tianshu serve --port 3001
```

私有身份当前需支持 POSIX 文件权限的个人目录。使用自己的本机终端，数据库仅本人可读写。首次为该路径执行 owner init，新口令至少 15 个字符。恢复码仅显示一次，另行离线保管。口令、恢复码和配对码均不得上传、发送或写进命令。owner pair 生成 5 分钟内有效的一次性配对码。只在本机对应页面输入配对码。浏览器须支持回环地址的安全 Cookie。配对 12 小时内有效，设置中可主动退出。

使用 `python3 -m tianshu owner devices` 查看设备，子命令 revoke 用于撤销，recover 使用一次性恢复码更换口令并注销所有旧授权，audit 查验本机身份操作。自选路径时给各条命令传同一 `--db`。身份绑定该路径，凭据与业务备份隔离。身份文件不完整时停止访问，勿删文件重新注册。配对仅授权本机查阅，持仓与关注变更须在终端核对本人申报并输入口令，无法据此发布、交易或外发。

私有入口为 [本机 3001 端口](http://127.0.0.1:3001/)。私有服务不提供互联网登录，不开放远程监听，不要做端口转发。后续批次重复运行 run，再刷新工作台。错误批次整批拒绝，旧记录保留其原日期和用途。所有私有输入、授权记录、数据库和备份须留在受保护且不提交的目录中。

- 快照的结构见 [synthetic.json](examples/synthetic.json)，行情为 [v0 数据包](contracts/observation.md)。当日盘后用 daily，获准历史回放用 historical。来自名册、市场与日历的输入由提供方按该交易日冻结。市场分项和原策略因子按 0–100 分输入，不能用中性默认值补齐。换手率用百分点，成交额用人民币元。个股证据的 known_at 表示整条证据齐备的时刻，公告单独保留发布和首次可知时刻。风险字段 covered 表示已核对完整覆盖，blocked 表示已知硬风险。未知不能填成通过。
- 核对文件在 [reference.json](examples/reference.json) 的基础上补齐 [两侧来源证据](contracts/observation.md#独立核价)。source、batch_id 用于匹配待验行情。收盘及当日适用参考前收来自独立报价，禁止由待验结果反填。quote_origin 记录行情上游与原始凭据索引，benchmark 另列核价源、上游、原批次、凭据索引、日期及实际时刻。同所另一张表或同一上游的转发只能对照字段。
- 授权记录是本地 JSON 对象。mode、trade_date、batch_id 与批次一致，sources 是许可涵盖的来源名数组，含行情和核价双方及各自上游、日历、名册、市场、因子、公告。evidence_ref 指向覆盖全部用途及来源的本地许可材料，valid_until 须在所有适用授权期限内。local_analysis_and_archive 仅在许可涵盖本地分析与留档时为 true。程序检查范围、时效和一致性，无法鉴定许可、原始数据或覆盖声明的真伪。不得放入账号或密钥。

当日日线过期或跨日后，不能再按当日用途导入。获准历史回放如有跨日核验，快照须提供交易日当时的 decision_at。它来自原判定记录，须在当日收盘后且早于 expires_at。reference.as_of 是实际核验时刻。保留行情与核价实际接收时刻，包括事后下载时间。所有业务依据须在原判定时已可知，缺少原始时点不得用下载时间、报告日期或固定的收盘钟点替代。历史回放不进入待审队列。

已按人民币元和百分点核准的 amount、turnover_pct 可直接使用。获准的[沪深收盘原表](contracts/observation.md#沪深收盘原表)可经同一入口读取。若原表分列竞价和盘后金额，或换手率以整数基点披露，参照[原表单位映射](contracts/daily_eligibility.md#原表单位映射)。个股证据中的 volume_ratio 只接受原规则口径的实测量比，缺少时不要填 1。非法量比会导致整批拒绝，即使已提供评分也一样。

授权文件还须包含独立于行情导出的当日日历 calendar 和名册 master，不得由待验行情反填。两者都要提供 source、trade_date 和首次可知时刻 known_at。来源分别与快照的 calendar_source 和 master_source 匹配。

- calendar 另含 is_open 和 session_close。入口仅处理已确认开市、周一至周五且北京时间 15:00 正常收盘的沪深北股票日线。特殊时段拒绝。2026 和 2027 年按沪深北年度安排拦截已知休市日，其他年份不外推。依据为上证公告〔2025〕45号、深证会〔2025〕481号、上证函〔2026〕4229号、深证会〔2026〕492号，北交所安排核自《中国证券报》2025 年 12 月 23 日及 2026 年 12 月 24 日 A02 版。每个交易日仍须独立核实实际开市和临时调整。
- master 另含 securities，以带市场与品种的完整证券标识为键，逐只提供当日生效的 name、sector、is_st、tradable、trade_status。须与本批范围、行情和个股证据一致。结构示例见 [隔离测试的 fixture](tests/test_workbench.py)，其中的测试许可无实际效力。

换手率或量比来自另一份获准的盘后记录时，按[分源补数说明](contracts/observation.md#从其他来源补齐日线换手率和量比)在对应证券的 evidence 中填 measurements。工作台「行情证据」可核对每项的数值、来源和收发时刻。仍须提供独立核价，禁止用另一来源的时间补全只有日期的日线。

## 市场、板块和图表

个股详情展开「查看后续报价」或「查看后续变化」，按展开时刻从本机查同股同用途的后续收盘及当日盘中实际成交或撮合。正式日线、历史回放和演示分别显示，收盘与盘中各标明来源和时点。重新展开可重读。仅在原判入选、证券身份一致、逐日参考前收连续且未见权益变动时显示入选后不复权价格变化。它不代表可成交收益，不回填原判或历史图表。

「市场板块」只对当前冻结范围统计方向、等权涨跌、涨跌停、触板未封、成交额和风险。没有全市场分母就只显示样本。展开板块可直接打开个股图表。点击图表或使用左右键查看相应时点，默认显示不复权价格，未确认完整的区间标注缺口。分时和分钟不补缺，不从展示手数倒算股数。

以下可选输入均沿用[观测包 v0](contracts/observation.md)，须按同批来源、上游许可及可知时点核验。payload 均含 entity_id、trade_date、batch_id、upstream、evidence_ref、known_at。字段见[隔离样例](tests/test_market.py)。

- 个股 evidence.bar 为日线，按不复权人民币元提供 open、high、low、close、按股提供 volume，price_basis 为 unadjusted、currency 为 CNY、volume_unit 为 share。可另附当日 upper_limit、lower_limit、适用规则 limit_pct（百分点）、total_cap_cny、float_cap_cny。沪深原表直接取已核字段，无需二次输入。不得用当前限幅倒推历史。
- 个股 evidence.minutes 同单位，trade_status 为 traded。bars 按时间升序给出当日实际成交的分钟 end、open、high、low、close、volume、amount。end 是带时区的结束时刻。收市价、量额和交易时段不符会拒绝。
- market.context 的实体为 CN:market:A。membership_at 为点时成分生效时刻，sector_sizes 按本批板块名提供当时分母。indexes 是同日核实过的指数列表，逐项提供 name、close、prior、amount_cny，成交额未知填 null。空列表或空映射表示相应对照缺失。

- 个股 evidence.book 为连续竞价时已知的五档委托，买卖盘均按原价与股数逐档核验。evidence.adjustment 提供逐日累计因子、权益类型、基准及适用参考前收。前复权以所选判定日为基准，后复权以留档首日为基准。先调整单日价格再聚合，保留原始量额、原价和原判。因子链缺失或不一致时暂停该口径。见[五档和权益示例](tests/test_chart_evidence.py)。
- market.rotation 绑定 CN:market:A，记录已核前一交易日、指数角色、板块成分、连板、角色依据、资金净流和 ETF 量额。市场和板块独立核分母，角色冲突或并列时不推定。仅在跨期可比时计算量额变化与晋级率。成交额不作为净流，估计值标注口径。见[联合输入示例](tests/test_rotation.py)。

## 留档与回退

私有数据库默认为 private/tianshu.sqlite。同一日线窗口每只证券只冻结一次。重复相同内容不会增加记录，冲突不会重写旧证据。仅有效的当日入选产生待审记录，过期不恢复。日线入口不会发送，待审不能视为已送达。

```sh
python3 -m tianshu backup private/tianshu.sqlite private/before.sqlite
python3 -m tianshu backup private/before.sqlite private/restored.sqlite
python3 -m tianshu owner init --db private/restored.sqlite
python3 -m tianshu owner pair --db private/restored.sqlite
python3 -m tianshu serve --db private/restored.sqlite --port 3002
```

以上分别备份和恢复到新路径，拒绝覆盖。恢复后在本机 3002 端口核对批次、价格、原因、风险和通知状态。确认后给 run 和 serve 同时传 `--db private/restored.sqlite`。代码回退使用原固定提交和对应备份副本，保留现用库。

**本机升级与压缩恢复**　先用旧提交执行 backup，保留该提交、旧库和只读备份。在新提交目录用 verify 核验旧副本，另用 backup 生成工作副本。首次打开工作副本时，在同一个 SQLite 事务里把已识别的业务库从版本 0 升到 1。新增批次尝试、耗时和信号查询索引，保留原判。未知版本、陌生表和身份库会拒绝处理。回退时使用旧提交另开升级前的副本。不要将新版本库改写成旧版本号。

```sh
python3 -B -m tianshu verify --db private/before.sqlite
python3 -B -m tianshu pack private/before.sqlite private/before.tsb
python3 -B -m tianshu unpack private/before.tsb private/working.sqlite --max-bytes "$MAX_BYTES"
python3 -B -m tianshu verify --db private/working.sqlite
python3 -B -m tianshu status --db private/working.sqlite
```

先将 MAX_BYTES 设为能容纳 pack 回报的 database_bytes 且不超过本机预算的整数。压缩包未经加密，摘要仅检查损坏，私有文件须保留在本人可控的可信位置。解压不接受越界、截断、追加内容、冲突路径或附带旧身份绑定的目标。对 working.sqlite 按上文新建本人身份和一次性配对，核验后再切换。两种备份均不迁移本人身份、设备、恢复码或外部凭据。

**运行维护**　同一库只启动一个工作台。日线和盘中导入在校验原件后登记尝试，完成以业务原子留档为准。中断后用原批号、原时刻、有效许可和对应文件重新运行原命令。重试不重放过期信号，重复同一已完成批次不重复入库。可给 run、session、serve 或 status 加 `--required-bytes` 指定可用空间下限。导入前不足会中止，工作台通过「设置与维护 → 批次与本机性能」查看容量、未完成时点和实测分布，pack 与 unpack 另支持 `--reserve-bytes` 预留空间。测量缺失时显示待测。页面绘制与读取仅在本标签页内计算，不外传。近十分钟可见量只代表已核名册，不能证明持续的市场覆盖和实收频率。

## 核验入口

```sh
python3 -m unittest discover -s tests -p 'test_workbench.py' -v
python3 -m unittest discover -s tests -v
python3 tools/release_preflight.py
```

第一条在临时目录运行合成输入、命令行、本机 HTTP、重启及回退测试。第二条供固定候选完整回归。第三条必须拒绝发布并返回 1。另见[工程架构](docs/architecture.md)和[发布控制](docs/security.md)。

## 盘中观察

在本机用 `python3 -B -m tianshu session 快照.json 使用依据.json --db private/tianshu.sqlite` 载入沪深普通时段股票观测，再用同库的 `serve` 打开「盘中观察」。无需日线先入库。两份文件共同指定用途、交易日、批次。当天观测用 intraday，获准复核原时点用 historical。使用依据需逐项列出合法来源、授权索引、有效期、允许本地分析及留档、带时点的当日名册与交易阶段。请在私下核实原件和使用权，程序无法代办授权。

快照含判定时刻 as_of、冻结的 v0 observations 和可选的起始重点名单 focus、疑似异动 suspected、分组预算 refresh。字段和单位见 [合成结构示例](tests/test_session.py) 中的 session_fixture 和 packet。指示、撮合、成交、收盘、异动和加入退出按原事件时间区分。同批续传须保留此前回包。过期、冲突、阶段不符或停牌不提供现用价格，超过 15 秒不能作及时证据，涨停触及与收盘封板分开。本机页面只重读留档，显示预算、等待和退避，未向供应商发送请求，未启用正式盘中信号。

如有获准独立核对原件，可沿用同一个 `session` 输入，字段见 [proof_fixture 合成例](tests/test_session_proof.py)。例中容差和名册仅供验证结构，不可用作实际配置。

- 在使用依据的 `master.upstream` 标明本批名册上游。可另附 `market_roster`，逐一列出独立、完整的沪深或沪深京 A 股名册、范围、取证来源及上下游、交易日、批次、接收、知悉和失效时刻。程序按证券身份核对缺少和多余项。当前盘中报价只支持沪深普通交易时段，不能据此声称已覆盖北交所。
- 独立校时须在使用依据中给出 `clock_policy` 的可信来源、上游、实测获准的微秒容差和依据。快照 `clock_samples` 按时间追加原件，提供同一瞬间的本地时间与独立参考时间、首次可知时点、有效截止及有效期内的不确定度上界。收发延迟不能代替校时。以最近一份偏差和不确定度核对边界，缺证或超差时保留基础观察。
- 本机 `status` 和「设置与维护」显示测量值。十分钟覆盖仅描述当日连续竞价的当前窗口。满足 15 秒报价时效仍需独立核对原规则、事件、风险与有效窗口。程序不能证明名册完整性、授时可信性或来源授权本身。

### 盘中筛选与收盘复核

有权保留完整市场原件时，可在同一快照附一份 `screen`，结构见 [screen_fixture 虚构示例](tests/test_session_selection.py)。它是与本次原始观测相对应的 v0 市场记录，`captured_at` 等于源时刻，实收、知悉须不晚于留档。独立名册、日历与当日证券资料在筛选时已知。只传当时的字段，不含收盘封板名单。续批保留原观测，新一次价格刷新不重传旧筛选。

- `opening` 核对 09:25 至 09:30 前的实际撮合、原成交股数和金额、竞价轨迹、资金、市值以及前日封板名册。只得到开盘强势榜，不能提前认定收盘竞价共振。
- `momentum` 核对连续竞价的同股同刻成交、原行业资金、封单、原候选和真实平滑历史。每条报价附原 v0 成交回包的 `observation_id`，由本机按 `tianshu.pipeline._fingerprint` 计算。入围后只从同库取连续的此前 59 根不复权日线，再接当时已知的量价。缺原件或名册不全显示待补。

「盘中观察」显示当时的排序、首次价格和理由。新报价须重新核对，过时、风险拦截和退出单列。「复盘」保留同批盘中原判与独立收盘结果。同刻动量对账复用已冻结结果。榜单不产生正式信号、通知或交易。

### 本机刷新与恢复

在当日有效的盘中快照已有分组预算、来源许可和明确调度依据时，运行 `python3 -B -m tianshu refresh 调度依据.json 本机到件目录 --db private/tianshu.sqlite` 处理一轮。只读本机普通 JSON 文件，不请求供应商，不改源时刻，不删除原件。文件结构和异常分类见 [controls、seed 与到件示例](tests/test_refresh.py)。到件包的 received_time 与该包最后一次原始接收时间一致。超时、退避、熔断和小批试探须提供获准阈值。跨交易阶段应重新确认名册和阶段，不得自行重贴旧报价时间。

异动、重点、基础覆盖共享同一计划，后备仅补真实缺口且须不同上游。每次落盘同时提交接收进度、失败和游标；同一原件重放不重收。「盘中观察」区分最近一次实际本地到件与下一轮安排。覆盖和耗时仅限相应证据。

## 选股池与研究依据

日线 `run` 在原信号事务内冻结独立条件和池视图。选择「选股池」可查四组原池、过滤证券、核对可判与缺失原因，返回同一原判和图表。原日线组合决定正式状态，候选和研究不改分，不发送。旧档不会用今天的数据补造池结果。

- 历史窗口只接续本库同用途、同证券、同价格口径的连续收盘记录。缺交易日、价格区间或前收衔接断开时截断。适用限幅由原件给出。连续 90 根日线换手齐备时可标注获利盘模型估计。
- 个股证据可增加逐股 v0 的 pattern_inputs（同一 sector 与 values）、research 分项数组及 relay_review 原始归档，均须同股同日同批、来源及上游获准、当时可知。参见 [分项与接力示例](tests/test_pool_archive.py)、[单位及有效期](tianshu/research_rules.py)。竞价使用实际撮合价，股票金额为人民币元，涨幅与换手为百分点，成交量为股数。资金和排名不从价格推测。
- 如有授权的盘中原件，先以同批号完成 `session` 留档。只关联不晚于原判的记录。首板、接力归档还需同批收盘封板和梯队交叉印证。二进三复用二板接力记录。缺原判据、名单或模型的池暂停，部分和完整结果分开；完整仅表示已核本批。

选股按原规则独立复核。获准的 `market.frontier` 用同批、同序完整名册和此前已完成的模型统计重算全市场扫描与形态前沿。统计须与单维及交叉分档、训练时点、标签时点相符。扫描使用盘中触及阈值的次日结果，形态校准使用次日收盘结果。两者不混用。`market.system_picks` 只核原终选阶段、原分及原风险准入。`shortline` 还要核对上一交易日、短线原发布顺序与梯队。`preseal` 复核封板前事件先后。`catchup` 用同股同板块的封板、成分、资金、流通市值原件。均为 v0，缺完整范围不得排全榜。见[合成输入](tests/test_pool_input.py)与[模型计数结构](tests/test_frontier.py)。

如另获模型训练许可，可在本地运行 `python3 -B -m tianshu train private/训练许可.json private/训练结果.json --db private/tianshu.sqlite`。训练许可须列 mode（historical 或 daily）、start_date 和 end_date（首尾交易日）、targets（全市场扫描或形态前沿的数组）、authorization_refs（所涉各日授权索引）、training_ref、evidence_ref、valid_until，并明确 training_permitted 和 local_analysis_and_archive。先核对实际协议和证据，再填字段。仅处理连续且完整的同用途原件。结果只写入新文件，包含许可、批次摘要和 models。在取得使用许可且时序符合时，后续批次可将 models 放入 frontier 的 payload。不会倒填历史，不会自动启用模型。许可、统计和样本均留在本人私有目录。

同日收盘还可核对下列研究原件。结构见[跨池与跨日合成输入](tests/test_pool_states.py)。不得用收盘值填盘中空缺，不能把研究结果当作交易指令。

- `market.relay` 从当日封板原序重算一进二、连板接力，二进三沿用合榜原位。只作收盘研究，不回填原发布或赋予正式资格。需同批盘中收盘凭据、连续 25 根日线、原板块归属和主题、资金口径、当时实际读取的市场值、同目标已成熟的经验分档及模型使用记录。若原来用过形态模型，复用同批 `frontier` 的全市场模型、模型摘要及 60 根日线。证明当时未用和缺少记录分开处理。见[合成复算和缺证示例](tests/test_relay.py)。同一批选择重算或逐股 `relay_review` 原归档复核，不能混用。
- `market.reserve` 复用同批扫描模型的涨停目标，用收盘板块、成分、封板、资金、流通市值和完整连续量价核对蓄势。只支持收盘后的复核。
- `market.auction` 关联已归档的真实撮合，开盘阶段仅看当时已有的原始依据。共振排名使用收盘后已知的板块、量能及原次序。`market.momentum` 另按连续竞价时点核查当时的原涨速、完整名册、资金与部分日线。均须提供与原扫描顺序对应的实际平滑前值，起点也要有凭据。
- `evidence[].wash` 逐股区分洗盘、中继和吸筹。全量观察另用 `market.wash_pool` 的原顺序、行业资金和连续跟踪证明。只有具备起点原件的首批才能用 origin。下一交易日用 continue 和「洗盘观察 → 本批跟踪摘要」提供 previous_digest。系统自行核对前一交易日留档，不接受外填候选或重置旧跟踪。缺证时可查逐股依据，保留名单未定状态。

## 新闻、公告与后续风险

在日线入库后用 `python3 -B -m tianshu events 事件批次.json 事件许可.json --db private/tianshu.sqlite`。参见 [独立事件及更正结构](tests/test_events.py) 的 event_fixture 和 revision。批次关联原用途、交易日、批号、证券与板块。事件逐条列明来源、可公开原文链接、原件索引、发布、接收、首次可知、关联依据、重要性和影响。使用依据中分开列获准来源和官方来源。禁止放入凭据、带参数的请求地址和无权留档的原文。事件只能在本人打开原文链接时离开工作台，程序不会抓取或转发原文。

「情报」支持按证券、板块和类型筛选，可回到个股原判、查看更正、撤回及解除链。官方风险持续拦截，待核消息暂停机会，单条利好不授予资格。解除须有原官方来源更新的独立依据，同一证券的其他风险仍有效。历史仅供复核，原判和当时价格不回写。

## 关注、价格提醒与本人申报

私下准备本人确认的 JSON，用 `python3 -B -m tianshu track 本人申报.json --db private/tianshu.sqlite` 写入本机，再在「关注」查看。结构参见 [手工变更示例](tests/test_tracking.py) 的 tracking_fixture。可将 signal_id 换成 trade_date，按用途、市场证券代码、名称和交易日唯一关联。change_id 每次变更新建，重试复用原值。effective_at、known_at 要有时区，confirmed 仅在本人核实后为 true。不要填写账户、凭据、委托或资金指令。

- watch 指定 active 和上穿 above、下穿 below 的价格。未设置用 null。取消时为 false 且两个价格均为 null。独立申报不影响原持仓。
- position 指定 status（held、closed 或 unknown）、单位成本 cost、股数 quantity 和已知可卖量 sellable。未知用 null。已平仓数量须为 0。估值与盈亏以同股已核收盘价计算，集中度仅对同用途且同日、分母完整的申报计算。
- 本机记录关注后的收盘穿越、状态变化、失效和相关事件。同一关注版本的盘中价格提醒使用同日、同批、同交易阶段相邻两次已核时效的成交或撮合报价。首次有效报价只作为起点，冲突、过期、停牌或缺证后重新建立起点。只比较实际发布的观测，不追补两次到件间未经观察的穿越。重复回包或重启不重复记录。历史回放仅作隔离研究，查看不产生交易或外部消息。

如另有当日获准的 `session` 到件，「关注」会单独列出本人日线申报的盘中持仓。只使用同一数据库内申报后同股同名、当前阶段有效的实际成交或撮合价格。未核校时或报价时效不足只标基础观察。缺价、冲突、停牌或申报不全时不拿收盘价补盘中分母，跨日不沿用旧可卖量。市值和盈亏不代表可成交，未扣费用。原始收盘判定及申报独立保留。

## 私密通知记录

从工作台顶部打开「私密通知记录」。正式日线的原机会与待审项同事务记录，后续风险、更正、撤回或解除仍关联原信号。如果原公告挂在同股较早的日线上，其后续变更也会更新当日仍有效的待审版本。同股原文只留一条更正链，已过期的窗口不复活。点「查看对应事件与更正」即可对照当时依据和后续版本。演示、历史、研究及观察不外发。工作台只读，默认没有通道。实际发送和应用发布须本人另行授权。未获准前不要创建外部应用或试发。

仅在本人明确授权且核实零新增费用后，可在私有环境使用本机终端的 `python3 -B -m tianshu notice --db private/tianshu.sqlite`。以下操作名接在该命令后。只接受本人重新创建的企业自建应用、机器人身份、本应用中本人的单个 Open ID。禁止旧通道、群聊地址和转交凭据。

1. 本人先核对[官方发送条件](https://open.feishu.cn/document/server-docs/im-v1/message/create)、[自建应用令牌](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token)及[租户额度](https://open.feishu.cn/document/platform-notices/platform-updates-/custom-app-api-call-limit)。要求应用已在本人授权下启用机器人，开放范围仅本人，具备 `im:message:send_as_bot` 权限和表单方式的客户端凭证认证。公开限速无法证明剩余免费额度。须分别核实租户余量、费用、收件人身份和数据可经飞书私密转发的权限。
2. 仅在本机私有目录准备依据文件。需包含 `new_owner_only_app`、`private_delivery_allowed`、`no_added_cost` 三项真实确认，`evidence_ref` 为私有原件索引，`daily_limit` 为本人核准的每日条数上限，`valid_until` 为带时区的截止时刻。北京时间静默区间 `quiet_hours` 用起止时分组成的数组，例如 `[["22:00","08:00"]]`，明确无静默时用空数组。文件不放目标标识、应用密钥或令牌。程序不能代替本人核准。
3. `bind private/依据.json` 在交互终端核对目标并绑定。身份库只保存目标与依据的摘要以及限额等控制条件，不保存明文标识或应用密钥。绑定本身不联网。`unbind` 撤销绑定。身份恢复也会撤销绑定。业务库备份不会带走绑定。
4. 只有本人在终端执行 `send 交易日 证券身份 版本号`、按提示核对唯一正文、输入本次密钥并再次明确同意后，才会访问固定飞书端点。只允许当日未过期的最新有效版本，含原判和已核的关联风险变化。派发前检查风险、时效、静默和配额，先持久占用再尝试一次。超时、崩溃或结果不明都不重新投递。回退旧副本时不得用丢失占用记录的副本重派。
5. 本人实际收到消息后，用 `receipt 交易日 证券身份 版本号` 输入该条专有核对码并再次确认。网关受理与实收分列，存消息、回执及核对码摘要。核对时点包含人工用时，无法证明设备实际到达延迟。

## 收盘复盘与次日计划

`run` 收盘后在留档的同一事务中自动冻结复盘。打开「复盘计划」，按交易日和原批次查阅。行情分母、竞价、连板及风险按原始证据分别统计。旧档不会补造复盘，后来获悉的风险仅暂停适用，不重写过去。

可选的 market.next_session 是逐日核实到首个开市日的 v0 市场包，含 calendar 和可知的 securities 子集，参见 [跨休市日示例](tests/test_review.py)。只有当时有效且已核实次日证券身份和资格的原入选才列入复核。缺日历、停牌、风险警示、缺少身份或时点冲突时不推定可执行。原计划没有次日开盘价或交易指令。

## 后验、回测与学习日报

在私有目录准备研究设置和本地核对过的使用依据。使用 `python3 -B -m tianshu study 研究设置.json 研究许可.json --db private/tianshu.sqlite`，在「复盘 → 学习日报」按报告时点、原判日和持有期查询。控制台输出的报告摘要供本机复验使用。输入示例见 [study_fixture](tests/test_study.py)，其中的来源、价格和许可只用于隔离测试。

- 设置中的 mode 与原判一致，取 historical 或 daily。start_date 和 end_date 限定原判范围，horizons 按开市日计算。calendar 的 days 逐个自然日标明开闭市，延伸到最后一个观察日，附来源、可知时刻和证据索引。conditions 按证券和开市日提供交易、权益事件、涨跌停、买卖可执行性和当时依据。只有实际已入库且同用途的日线才能提供后续价格。
- 使用依据列出 mode、start_date、through_date、sources、evidence_ref、local_analysis_and_archive 和 valid_until，覆盖研究日历和成交条件的全部日期、来源。新增数据须先核实实际分析和留档权，不能用测试记录替代。原日线继续绑定当时已核对的名册与原件。
- costs 明确双边费用、单边滑点和额外压力滑点，单位基点。evaluation 固定原入选等权基线 eligible、训练日数、测试日数、最小组样本、最少窗口数、训练相关去重阈值和扰动分值。缺成本不推定为零。连续性、除权链或成交条件证据有缺口时保留失败分母。
- 同股前序信号上的风险更正也适用。按每条原事件链分别核对。原判时尚未解除、或原判后至模拟买入时已触发的暂停，都拦截模拟买入。持有期才发生的风险记为随后失效。正式日线取首次可知和本地入库中较晚的时刻，历史补录会推迟标签可用于训练的时间。
- 后验从原判收盘起算。模拟按下一开市日收盘买入、到期收盘退出，执行 T+1 和可成交性限制。权益事件须有同基准、当时可知且沿用适用参考前收的连续复权链，原始报价不改。滚动验证隔离持有期，训练不接纳测试开始后才可知的标签。每份报告独立，重复相同输入时复用报告，后续证据另存。研究不改正式权重和发送状态。

## 候选、前向观察与审批

「复盘 → 候选审批」按版本呈现原报告、实际记录日、复验覆盖、净增益、压力成本、逐窗稳定性和审批历史。浏览器只读。命令由本人在绑定资料库的交互终端操作，报告摘要由 study 输出。分组名、因子名和持有期从报告选取。示例中的尖括号参数要换成实际值。

```sh
python3 -B -m tianshu shadow --db private/tianshu.sqlite propose "<原报告摘要>" "<分组名>" "<因子名>" "<持有交易日数>"
python3 -B -m tianshu shadow --db private/tianshu.sqlite list
python3 -B -m tianshu shadow --db private/tianshu.sqlite verify "<候选摘要>" "<独立复验报告摘要>"
```

仅建档后逐日按时入库的正式日线有前向记录。后续用相同版本、成本和分割设定生成独立研究报告，从首个观察日开始，保留到期所需的后续价格。晋级至少需要 60 个交易日的前向复验，缺证、失败组、净增益或压力净增益不成立时拒绝批准。观察中断不补录，不改变原日线判定。历史、演示和自然日等待不能充抵。

本人核实后可在同一终端用 shadow 的 approve、reject 或 rollback 子命令加候选摘要。仅当前批准版本可回退。动作、候选和版本链绑定一次性确认，须本人核对摘要并再次输入口令。审批只变更独立版本登记，不改线上策略，不发布部署。
