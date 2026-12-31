# 天枢智策 · TIANSHU INTELLIGENCE

[Issue #2](https://github.com/solviq87-cpu/tianshu-intelligence/issues/2) 是唯一共享台账。这里说明实际入口和输入要求。

## 打开日线工作台

在仓库根目录使用 Python 3.11 或以上版本，含标准库 SQLite，无需安装依赖。

```sh
python3 -m tianshu demo
```

打开 [本机工作台](http://127.0.0.1:3000/)。样例和私有数据使用同一处理链与页面，分别留档，不混用数据库。样例的六只证券、所有日期和证据均为合成输入。服务只读取本地文件，不拉取外部行情，不发送消息，不操作交易。

桌面与手机宽度共用五个入口。首页核对当批分布、市场风险、板块、盘中观测与重要情报。选股提供日线判定、四组选股池和盘中筛选。搜索可切换当前批次、全部日线留档和盘中观测，支持名称、带市场前缀的代码与板块。盘中搜索无需先导入收盘数据，点开可见原始时点和筛选理由。只有同用途、同日同批且证券资料相符，才提供同批日线详情和返回入口。关注查看持仓与通知记录，复盘查阅计划和收盘留档。常规 serve 仅监听本机。需要另一台本人设备时，按下方手机入口单独核准。

在日线判定中点击结果分类或搜索名称、代码、板块。选中证券后展开各策略的实际数值和门槛，切换“风险审核”“行情证据”。例如合成证券 990003 五项均命中但公告风险否决，990004 缺换手率只能观察。切换“收盘留档”可按批次重开原始判定。右上角刷新只重读留档。

### 试用有成员的股票池

在解压后的同一目录运行下列命令。第一条从原始合成样本逐批计算并核对 22 池。第二条用现有工作台打开其中一批。浏览器访问 [本机入口](http://127.0.0.1:3000/)，选择「选股 → 选股池」，点击成员看原判。按 Ctrl+C 退出并清除临时库。

```sh
python3 -B -m tests.verify_pool_entries
python3 -B -m tests.verify_pool_entries --view 扫描
```

将「扫描」换为「前哨」「盘中」「首板」「接力」「模型」「蓄势」「风险」或「缺证」可核对其他批次。不同场景分别满足相应交易阶段、历史窗口和模型条件。普通 demo 只有单日六股。两种演示都不读取本人资料、办理授权或创建对外消息。

## 在本人可信私网使用手机

仅在本人明确批准的私网启用。电脑和手机各用不同的 RFC 1918 IPv4，电脑使用本人已核准且手机信任的有效证书链，证书的 IP SAN 须含电脑地址。私钥只留在电脑受保护目录，权限 0600 或 0400，证书和私钥均不能是符号链接。无可信证书时继续用本机入口，不能跳过证书警告。禁止公网、端口映射、中继或代理转发。

先停止同库 serve。在本人终端填写实际地址和本机证书文件，核对启动提示，输入本人口令。以下仅说明参数，示例地址不代表已有设备。

```sh
python3 -B -m tianshu mobile --host 192.168.1.10 --device 192.168.1.11 --cert private/chain.pem --key private/phone.key --port 3443 --local-port 3001
```

手机浏览器打开终端所示 HTTPS 地址，在另一终端执行 `python3 -B -m tianshu owner pair`，为手机单独生成一次性配对码，只在已核实的本人页面输入。若使用另一数据库，两条命令均指定相同的 `--db`。电脑并行访问用单独配对码，不需要电脑入口可省略 `--local-port`。手机只读同一工作台，无发信或批准权限。手机地址改变须退出后重新核对。设备遗失时执行 `owner devices` 和 `owner revoke`，Ctrl+C 可停止本次监听。

## 自动收盘、选股和复盘

使用者先在私有终端新建本人身份，核实每个来源允许自动读取、本地分析及保留证据，确认调用不增加费用。在支持 fork 的 POSIX 主机上，用本人终端口令启动一次。采集进程脱离启动终端，按北京时间跨日处理，无需打开浏览器或每天执行 run。一次核准只适用原配置和有效期。程序不安装系统服务，不发送通知。

```sh
python3 -B -m tianshu schedule private/collection.json --background --db private/tianshu.sqlite
python3 -B -m tianshu status --db private/tianshu.sqlite
```

在设置的「批次与本机性能」可核对调度状态、最近任务和下次检查时间。停止时在本人终端执行 `python3 -B -m tianshu schedule --stop --db private/tianshu.sqlite`，再用 status 确认已停止。停止请求只针对本库本次启动，正在读取时须等响应或超时。配置移除、变更或许可到期后停止继续采集。本人恢复身份后，原调度授权随之失效。在途请求仍须等待响应或超时，失效后的回包不纳入本批。请用新口令重新核准启动。异常退出后缺少进程锁会显示状态待核。重启主机或系统清退会话进程后需本人重新核准启动。不加 --background 为前台运行，Ctrl+C 停止。改用 --once 仅处理当前到期的一轮。

来源默认关闭，未内置密钥或授权。配置需放在本人私有目录，普通文件权限 0600。按 [隔离接口用例](tests/test_collection.py) 中的 `inputs` 核对格式，虚构来源及许可不能用于真实业务。

- `automated_collection`、`local_analysis_and_archive`、`no_added_cost` 必须逐项核实为真。填写 `evidence_ref`、含时区的 `valid_from` 与 `valid_until`、`sources` 全部允许的来源与上游、`batch_id` 批次名（与交易日联合定位）、`daily_at` 北京时间收盘后取数时刻、`retry_seconds` 失败退避基数、`timeout_ms` 请求时限、`max_bytes` 每份回复字节上限。
- `routes` 分别设置 context、daily、reference。每路提供 `url`、`source`、`upstream`、`daily_limit` 日请求上限、`min_interval_ms` 最短请求间隔。同上游共享额度，失败也占用。仅向已核准的 HTTPS 地址或本机 127.0.0.1 明确端口发 GET，附 trade_date、batch_id、mode=daily。不接收重定向、地址凭据、付费连接或由响应指定的下一跳。
- 来源按应用 JSON 合同返回数据。context 提供原授权格式中的 calendar 和 master，休市仅回 calendar。daily 提供 snapshot 和 quote_origin，支持原有日线快照内沪深收盘原表。独立 reference 提供原核对表的 session_close、as_of、closes、reference_closes、benchmark。各自须有真实原件、上游及接收证据。主源不能决定独立基准价格。远端不能声明本机获准。
- 日线或核价另有获准备用时，在 routes 中分别选填 `daily_fallback` 或 `reference_fallback`，字段和响应合同与对应主路相同。报价、核价和各备用的来源、上游和请求入口必须相互独立。启用封板时核价备用也须独立于封板源。主路限流、超时、网络不可达或返回 502、503、504 时仅补未收到的那一路，按实际请求扣减各自额度并检查最短间隔。只接受同批完整原件，按实际来路和首次接收时刻恢复。缺行、错时、错源、核价冲突不能靠换源放行，禁止拼接不同来源后宣称单一原件。
- 本机首次收齐时间用于当日判定。任一路缺证或冲突不出正式结果。通过后原规则、风险、选股、收盘复盘和具备依据的次日计划一同冻结。超时或限流按预算补缺，完整原件冲突暂停本批核实。当日重启沿用同一配置和原库。不要删除、替换或随业务库回滚同目录 runtime 下的私有额度和到件记录。按许可保管及到期处理原件、摘要和时刻。

有权随收盘名册接收封板原件时，另设 `closing_at`，须在北京时间 15 点起、daily_at 之前。届时只提前发出当日 context 请求，附 `closing=1`，日线时刻复用该次名册。响应可同时给出 `closing`，包含原盘中格式的收盘日历 calendar、名册 master 和 observations。日历须含当日规则版本及收盘阶段。观测只接同日同批、同来源和上游的 close，不填 received_time，本机记首次实收。若接力榜已在本机收到封板前生成，不能倒填接力依据。见[从日线回包到复盘及接力池](tests/test_relay.py)。

程序沿用已有盘中原件，将核准的收盘观测、选股与复盘一起提交。价格、适用前收、证券身份、封板成交额或限价冲突时整批拒绝。没有提供收盘原件时沿用原路径，缺封板证据的股票不会仅凭盘中触及涨停计入梯队。

### 使用已获准的原格式交付

同一 `schedule` 也能直接解析下列回包。只有供方允许机读和本地留档，且获准的交付地址接受上述 GET 参数（通达信本机按文档 POST）时才填写 `format`。未配置时仍使用原 v0 合同。程序不代登录、不内置抓取地址。来源名或封装库不同不能证明数据独立，额度、最短间隔和限流等待按实际供应方共同执行。收到 429 或带 `Retry-After` 的 503 后，重启也会保留上游等待期，日额度用尽则当日停止。盘中等待期内仅由获准的独立备用补缺，正常请求间隔不会触发切换。

- 收盘路由在原字段上加 `batch_size` 和 `format`，按 `entity_id` 分组。沪深主板盘后原表分别用 `sse-close`、`szse-close`，对应来源 `SSE`、`SZSE`，原表可单条或数组。支持日线或独立核价，保留各股原时刻。原件少股时保留已验条目，重启只补缺口。同一侧的主备均为上述原表时，沪深各只拉所覆盖的证券，两地额度独立。若同一证券有两种获准格式（如沪市原表与下述日线 CSV），仅在网络不可达或服务限额时转交未到件分组。已收件的矛盾不会换源洗掉。混合批次的 `quote_origin.origins` 或 `benchmark.origins` 以证券标识记录来源、上游和原件索引，独立核价的 `clocks` 保留逐股的源端时刻和首次接收时刻。隔离用例见 [收盘入口](tests/test_closing_rows.py)。
- `baostock-day` 用于已获准的未复权日线 CSV，实际上游为 `BaoStock`。保留日期、证券代码、开高低收、适用前收、股数、元、交易状态和复权标志，换手为空仍缺失。CSV 日期不能当源时间，不能代替独立核价。
- 另有两种只可作日线主源或补缺的日期表。均须登记实际 `version`，逐股发布原件的 payload 另含相同 `version`、`price_basis=unadjusted`、适用的 `reference_close_cny`、全日实际股数 `volume_shares` 和原表范围 `bar_scope`。只有日期、没有下述逐股证据时不能选股。批次、原表摘要及金额单位均需对应，见[接线与拒绝示例](tests/test_closing_rows.py)。
  - `akshare-day-em` 对应东财上游 `stock_zh_a_hist_em` 的已获准原列 JSON 数组。GET 增加 `period=daily`、空 `adjust`、同日 `start_date` 和 `end_date`，保留六位代码。需确认 `bar_scope=full_day` 和成交额单位为元，手数只与实际股数交叉检查，不把整手换算成精确成交。
  - `tdx-tq-day` 在同机 TQ 固定地址调用 [get_market_data](https://help.tdx.com.cn/quant/docs/markdown/mindoc-1ctuhthaq5qmg/mindoc-1h10g60jt68sc.html)。单批至多 100 股，按日取 1 根不复权 K 线，禁止补空。原表 `bar_scope=auction`，股数和万元金额均不含盘后固定价格成交。另核 `after_hours_shares` 和原合同的 `amount_parts`，`auction_amount_basis` 仅接收有依据的 `exact_wan` 或 `half_up_0.01_wan`。不从显示万元推造精确金额。
- 原格式日线须配 `daily_inputs`，返回去掉 observations 的 `snapshot`，保留市场与个股原始依据。上述日期表和 CSV 还须带逐股 `publications`，每份 v0 发布证据绑定同股、同日、同批、实际来源和上游、原件 `raw_sha256` 和 `evidence_ref`。自 2026-07-06 起还需确认 `trading_scope` 为 `full_day` 及 15:30 起的实际发布时间。禁止用下载时刻或预计收盘时间代填。
- 日线使用明确的当天最终口径。15:00 的收盘价格与盘后成交合计分开核对。交易所原表用于独立核价时，本机用同一份逐股原件复核明确披露的分项和限价，分钟图与封板共用竞价口径。盘后日总数没有分项时不倒推竞价成交额，收盘价时间也不能代替量额时间。

### 同花顺 Financial-API（可选）

适配依据为[官方接口说明](https://github.com/Hithink-Tech-Org/Financial-API/tree/cb8ea21d0a66863ab5824921a38a34d9c58e534f/docs/api)。[合成联调用例](tests/test_ths_schedule.py)只验证程序，实际许可、额度、字段质量和到件时效须另核。先核实允许自动读取、分析、留档和零新增费用，再在上述私有配置中启用。

- 加入 `financial_api`，必填 `key_file`（本人私有目录下 0600 普通文件绝对路径，单行密钥）、`valid_seconds`（按获准时效取 1 至 86400 的整数秒，原 15 秒及时性标准不变）、`auction`（只有获准竞价及盘中主路才设为 true）。密钥仅经白名单 HTTPS 请求头传送，不写入配置正文或命令行。更换密钥后重新核准启动。
- 将 `fuyao.aicubes.cn` 列入 `sources`，相应路由的 `source` 和 `upstream` 均填该域名。日线 `daily.url` 用 `https://fuyao.aicubes.cn/api/a-share/prices/historical-batch`。盘中 `primary.url` 用 `https://fuyao.aicubes.cn/api/a-share/prices/snapshot`，`intraday.refresh.batch_size` 设为 1。平台按自身协议传参。同库日线、快照与竞价共用相同的 `daily_limit` 和正数 `min_interval_ms`，请求发出前记账。请预留其他客户端用量，本库不能核算全账户余额。触发日限额或鉴权拒绝后当日停止向该平台请求。
- 收盘按同日不复权日线每批至多十只，另需逐股快照，核实北京时间 15 点起的源时刻、适用前收、开高低收、股数与人民币成交额。日线另配已授权的 `routes.daily_inputs`，返回 `snapshot`，保留市场、风险及逐股依据等原字段，省略 `observations`。自 2026-07-06 起一并提供 `trading_scope`，绑定 `trade_date`、`batch_id`、`upstream`、口径原件 `evidence_ref`。要求 `daily` 为 `full_day`，`snapshot` 为 `full_day` 或 `auction`。若快照只含竞价，须另有逐股实际盘后股数 `after_hours_shares`、个股 `amount_parts` 及带最终源时刻的日线。程序用核对后的原件填入报价和缺省的量价数据。仍需 `context` 及独立 `reference`，不可将同平台重复用作核价或备用。等候间隔或重启时复用已收原件。
- 连续竞价逐股核时。开盘竞价获准后使用同域 `/api/a-share/auction/snapshot` 的 live 与 final。组装时间不能证明交易所撮合时刻，回包只归档，不计入价格覆盖或信号。已收齐的 final 不再重取。独立备用源可按原预算填补有时标的报价。

**可选收盘补证**　仅在逐项取得自动采集、使用及留档许可后，给上述日线路由的 `financial_api` 增加 `supplements` 数组。每项由 `kind`、`params`、`evidence_ref` 组成。后一项填写本机的许可索引，严禁填密钥。只取明列的页和窗口，不自动翻页。比如交易日历使用 `{"kind":"trading-days","params":{},"evidence_ref":"本人留存的许可索引"}`。日期参数可用 `$day`（上海日期 YYYY-MM-DD）、`$compact_day`（YYYYMMDD）、`$midnight_ms`（当日上海零点毫秒）。相同查询仅登记一次，额度须涵盖当天报价、补证和重试。

| 字段映射与请求参数 | 适用范围及边界 |
|---|---|
| [ths_market](tianshu/ths_market.py) 的 ENDPOINTS、request、parse | 名册、检索、日历、指数目录、成分、快照、单个及批量日线。当前身份不能倒推历史，指数点位不能代作资金流。 |
| [ths_signals](tianshu/ths_signals.py) | 涨跌停和炸板池、连板梯队、统计、异常监控、异动分析、竞价基准与机会。按实际精度留证，分钟标签和组装时刻均不能证明逐股撮合。 |
| [ths_news](tianshu/ths_news.py) | 公告列表与解读、快讯、个股分时新闻、指定财务指标和估值。只存所需字段与摘要。原发布方、披露时刻、风险归类与更正仍须独立复核，缺失不代表安全。 |

调度用同一个 Reader、许可、额度和首收记录。补证与日线重合的同日、同股、同口径事实冲突则暂停。缺交易时刻、外部风险覆盖、独立分母、原始策略字段等仍需对应证据。补证不能替代日线核价或直接产生预警。测试中的证券、回包和许可均为合成样例。

同一批次同时取得公告清单和解读时，按序号核对标题、原文标识和收件顺序。仅有解读时不推断所属证券或风险。若同一来源的财报、指标与已独立标时的研究分项重合，还会核对证券、披露日、唯一报告期、百分数和获知时间。中断续批重新读取首收原件，不为核对再发请求。

**Market Dumps 可选读取**　仅 [导出文件](tianshu/ths_dumps.py) 需要 [PyArrow 27.0.0](https://pypi.org/project/pyarrow/27.0.0/)（Apache-2.0）。工程包不附二进制库，不自动安装。隔离验证采用官方 CPython 3.12 manylinux_2_28 x86_64 wheel，SHA-256 为 `b7c4215d1230d7af4f53c88010bd94a30d91c5b6fc75b4e2dbc49dd366e9fd69`。其他平台需另核匹配的官方文件和摘要。缺库或版本不符，签出前即停止。[合成 Parquet 联调](tests/test_parquet_chain.py)未使用供应商文件。

在本人核准的采集配置中，`financial_api.market_dumps` 限填 kinds（逐种批准的 daily-k、daily-k-10d、adjustment-factors）、evidence_ref、download_host（独立核准的对象存储域名，仅本地文件可为 null）、max_file_bytes、max_rows、max_bytes（行组未压缩总量、解码批累计及规范化容量均不能超过此值）、布尔 use_daily 和可选布尔 auto_increment。仅允许近十日预检时 kinds 只列 daily-k-10d，use_daily 为 false，省略 auto_increment。保持统一许可、本人身份、私有目录与调度锁。离线操作不读取密钥，普通调度须有私有密钥文件。

- 已有获准近十日文件时，用 `python3 -B -m tianshu schedule private/collection.json --preview-10d private/recent.parquet` 离线预检。输出每个实际交易日去重股数、起止、文件摘要，published 为 false，少于十日须核缺口。不会入正式库，不能单独证明全市场覆盖。
- 仅另获联网许可后，`--request-preview-10d` 代替上述选项与文件参数，走同一预算签出一次近十日文件，临时读取后清除。不会下载全量。签名地址只在进程内，不跨域重定向，不对对象存储发送接口密钥。
- 全量另获准后，`--import-dump daily-k private/base.parquet` 或 `--import-dump adjustment-factors private/actions.parquet` 核验私有原件。[流式读取](tianshu/ths_parquet.py)每批至多 8192 行，元数据上限 16 MiB，单行组上限 256 MiB。[私有分片](tianshu/ths_dump_store.py)按日及首次知悉时间留存，失败不发布半批。此前的原件不能用当前时点覆盖。
- use_daily 为 true 时用导出日线替代逐只历史请求。仅显式 auto_increment 为 true 且具备全量基线和许可时，收盘调度才会在缺当天原件时签出近十日增量。至少重叠三个交易日，落后超过七日停下核全量。不自动签出全量。日历日期不能充当行情源时刻，仍须核对逐股快照、适用前收、风险原件和独立核价。[权益理论值](tianshu/ths_dump_rows.py)不授予实际前收或复权连续性。历史留档不能直接取得训练授权。

## 隔夜公告和更正

仅获准持续读取关联事件时配置 routes.events 与 events。后者含起日 start_date、北京时间 start_at（含）、end_at（不含）、间隔 interval_seconds、官方来源 official_sources（空数组或仅列该路获准的官方来源）。原有日线批次名在同一来源订阅期内保持一致。阶段切换、午休和非交易日不代替公告时段。没有相应的当日或既往原判，程序不拉取该订阅。

请求只含交易日期、批次名、用途、起日和已接收的连续偏移 after，不发送持仓、价格提醒、原判或个人标识。响应含 source、upstream、batch_id、after 和按增量顺序排列的 events。使用原事件合同，省略 received_time、known_at，由本机实收时填写。更正沿首次事件关联，跨日和中断恢复先核已存原件，再续取。空页、失败和缺失均不能证明公告无风险，订阅不替代日线原始公告覆盖证据。见[关联及恢复用例](tests/test_auto_events.py)。

## 收盘后的自动学习日报

当日选股与复盘先独立冻结。缺少单独的研究许可时省略 study 和 routes.study，正常日线不等研究。本人核准后可在同一份采集配置填写 study 的 start_date、horizons、costs、evaluation 和独立 grant，格式与原 study 相同。grant 使用 daily、明确起止交易日、授权截止、实际来源、使用和留档依据。不得用虚拟成本替代实证。

routes.study 按已登记来源取回 trade_date、batch_id、source、upstream、calendar、conditions，日历从研究起日覆盖到当日，成交条件只能使用收齐时已有的材料。本机核对本日自动选股和冻结复盘后按交易日成熟、保留缺口，重复到件复用报告。研究失败不撤销当日判定。结果可在复盘中查询，不会自动批准或调整正式策略。见[连续交易日联调用例](tests/test_auto_study.py)。

日线原始名册保留全部证券。只有明确的 `suspended` 且不可交易，或收盘后有原件证明 `no_trade`、成交股数及金额均为零、明确不可交易时，才从待取价范围剔除，工作台保留原因。ST 仍须取价并受风控。校验独立分母时不以有成交的股票数代替全体。缺股、取数失败或未收到报价均不能充当停牌。

## 通达信本机行情检测（Windows）

仅在你已有通达信本机 TQ 权限且允许此项只读检测时，登录后双击 [TS-TQ-Check.cmd](tools/TS-TQ-Check.cmd)。无需安装 Python，无需输入密码。只在本机显示结果，不生成报告、不启动监听、不改变网络设置。遇到系统限制请停止，不降低安全设置。

检测用 Windows 自带 PowerShell 查询本机接口回报的 TQ 模块版本，再按约 7 秒间隔取三次上海 600000、深圳 000001 的公开报价。默认 `get_market_snapshot_batch`，不支持时仅尝试本机 `get_pricevol`。显示每只股票现价、前收、可用源时刻及两次本机接收间隔。缺源日期不计算源龄，缺时间只作观察。版本若未回报则保留待核。此文件只检测本机接口，不连接天枢服务，不授予采集、留档、跨机传送或信号资格。正式调度仍须在满足私有运行要求的环境另验。

## 盘中主动采集和候选

使用同一个 schedule 进程。没有盘中许可就不配置 intraday。仅获准盘中时省略 daily_at、routes.daily 与 routes.reference，收盘后不发日线请求。无需先运行 session 或 refresh，原有命令仍可作离线核对。

- 在 `intraday` 填写盘前北京时间 prepare_at、定时检查 tick_seconds、名册复核 context_seconds、异常退避基数 base_seconds、熔断次数 trip_after、探测上限 probe_size、起始重点证券数组 focus 和 refresh 分组预算（limits、batch_size、focus_seconds）。常规重点轮询以 30 秒为目标，按授权、额度和实测延时设置，至少 5 秒，短于基础观察窗口。按实际授权填各路额度和统一超时，可另提供获准的独立 clock_policy。
- 仅当有合适数据源和明确预算时，在 `intraday.refresh` 设 `"focus_seconds": 30, "priority_seconds": 10`。优先间隔可选 10 至 15 的整数秒，须短于常规间隔，省略时沿用原节奏。集合竞价中的重点股、有效异动及已核到原登记价量的个股共用原重点名额。新异动仍可优先补缺，未跟踪的量价待核股只用余量，同一笔最多补核一轮。退避、额度和阶段限制照常生效。
- `tick_seconds` 不得长于最短已设间隔。每轮按逐股实收检查，等待回包也会耗时。为短效补核留出余量时，可在订阅预算许可下用 1 至 3 秒检查，注意异动订阅也可能随检查发起。间隔是请求目标，不能证明源端更新。正式即时信号仍需源端 15 秒内的有效证据及独立校时。过期后立即退出有效覆盖。
- 基础市场轮转在 `intraday.refresh` 二选一。原 `market_minutes` 缺省 10 分钟，可选 10、20、30、60。按日限次时改填 `"market_at": ["09:45", "14:30"]` 或 `"market_at": ["09:45", "10:45", "14:30"]`。仅示意北京时间，两至三个时刻需递增、不重复，限定在连续竞价内。调度只执行当前时段最近一轮，分批续取，午后不追补上午。这里的近十分钟覆盖仍按原件计算。
- 每轮逐股预留主路，整表接口每轮只预留一次，独立备用仅补缺。请求失败或重启不重买这次请求。已收后过期不会再补一轮。重点、事件和其他任务仍计入各自上游总额度。轮次、HTTP 次数、供应商的按股或按条计费不同，配置前需分别核对。限次不会激活任何付费服务。
- routes 的 primary 为主源，fallback 为可选独立补缺源，moves 为可单独核准来源与上游的异动与市场筛选订阅。context 按 mode=intraday、phase 返回适用交易阶段的 calendar 和 master，可附 market_roster、clock_samples。无独立证据时不确认全市场覆盖或即时资格。程序在阶段切换时重新确认日历名册，午休停止取价。
- 报价 GET 按证券重复传 entity_id 参数。响应为 v0 数组，去掉 received_time 由本机在完整接收后填入，保留原 source_time。先接异动，按原队列分批，重点和市场重叠时合并。订阅只接异动、重点变化或独立筛选原件，不能代收普通报价。筛选只能关联发布前已实收的同股报价，不能补造缺失价格、时间、全量分母或正式信号。例见 [闭环测试](tests/test_auto_session.py)。真实许可、规模与逐笔时效须另验。

- 连续竞价的 primary、fallback 如获准接收原格式，可增设 `format` 与正整数 `valid_seconds`。支持 `eastmoney-clist` 的 JSON、`tencent-quote` 和 `sina-quote` 的纯文本，分别绑定 eastmoney、tencent、sina 上游。仅使用逐股时标，逐项核对市场代码、前收、报价与量额。字段位置及单位见[隔离样例](tests/test_quote_rows.py)。不把这些格式的普通成交当竞价原件。超过 15 秒的基础报价不能支持即时信号。盘中待审仍须实际筛选、风险、校时、名册和规则证据。

- 对没有逐股源端时间的快照，仅在已获准自动取数、个人分析、留档和零费用时，在 `routes.primary` 显式登记 `format`、实际三段式 `version`、`valid_seconds` 和原有地址、上游与配额。有效期仅限制本机显示，交易阶段结束即隐藏。工作台显示“基础观察”和本机接收时刻，不进入统一成交价、估值、盘中触发、核价或已核时覆盖。示例都是[合成回包](tests/test_basic_quotes.py)。
  - `tdx-tq-pricevol` 对应 [通达信本机 TQ](https://help.tdx.com.cn/quant/docs/markdown/mindoc-1hdhbmi50d038.html)，上游 `tdx`。要求已具备支持 TQ 的本人客户端和同机私有运行条件，只在固定 `http://127.0.0.1:17709/` 按沪深代码分组请求 [get_pricevol](https://help.tdx.com.cn/quant/docs/markdown/mindoc-1ctuhthaq5qmg/mindoc-1hce2o96aktmk.html)，现价和前收为元，总量为手。未配置不会尝试连接，不购买云端订阅。
  - `akshare-spot-em` 对应 [AKShare 1.21.3](https://pypi.org/project/akshare/1.21.3/) 的 `stock_zh_a_spot_em`，上游 `eastmoney`。只接已授权的整表导出件，GET 沿用日期、批次、模式和阶段，不传单股参数。返回原列名 JSON 对象数组，代码保留六位，成交量为手、成交额为元。原表无市场号，仅核对名册中能唯一定位的沪深标的。每个基础周期一次成功取件，逐页请求和上游额度需另核，不能同步等待全表临时抓取。研究用途或源码许可无法证明数据授权。
- 有独立带时标的 `fallback` 时，优先用其确认异动、重点及当前名册中同代码同名的本人关注和未关闭持仓，其他标的按基础结果缺口补。仅向行情路由提交代码，不附送个人申报。取消关注且持仓关闭后退出该优先队列，已有独立重点或有效异动仍按原规则参与。未配置核时来源时，基础原表不能将优先标的升级为即时信号。

### AShareAPI 的低频观察

现有 `schedule` 支持[免费报价](https://ashareapi.com/docs/endpoints/quote/)及[涨跌分布](https://ashareapi.com/docs/endpoints/changedist/)的[自动取数与本机隔离回放](tests/test_basic_quotes.py)。两路可选，默认关闭。只允许官方 `https://api.ashareapi.com/v1/quote`、`https://api.ashareapi.com/v1/changedist` 或指定端口的 127.0.0.1 回环原件。须核实个人自动分析、持续取数、留档权限及同一 IP 其他用量后，才在本人 private 采集配置中显式添加路由并启用。无需密钥，不提供提额或转发服务。直连只在现有盘中调度的重点股及本轮刷新截止前有空闲预算时尝试，最长 5 秒。不足时跳过，不能保证每轮有观察结果。
- 官方请求会遵循系统 HTTPS 网络设置。仅支持直连或无需凭据的 HTTP CONNECT 代理，保留目标域名证书校验，不随请求发送代理身份。实际可用时间受本轮、下次重点刷新、公告、轮次、交易阶段及授权截止的共同限制。写盘预留 250 毫秒，余量不足 1 秒跳过。每秒检查的配置没有此空闲窗口，不宜为了取观察数据拖慢正常采集。

- `quote_hint` 采用 `ashareapi-quote`。只在已核名册内对仍缺价的重点股补观察，单次一个市场前缀代码。最新一条必须是当日，量为手、额为元、换手为百分数，以名册适用前收计算观察涨幅。不代替有时点报价，不给估值、独立核价、策略或风险提供价格。
- `breadth_hint` 采用 `ashareapi-changedist`。只读顶层 `structured` 汇总，缺源日期明确标示。涨跌停家数含风险警示股，不等于封板池，也不作为市场分母。过期、降级、字段矛盾、错股、错日不展示。
- 两者沿用原 Reader 的同上游预算及冷却。依[指南](https://ashareapi.com/docs/guides/free-a-share-data/)及端点问答对脚本采用更严格的限制。合计间隔至少 31 秒、每次按最多 30 条预留、每日最多 66 次，同一证券或汇总至少隔 5 分钟，重启不重置。此上限仅约束同一私有库，不代表获得 2,000 条独占额度。 服务端提示限流或降级时还须遵守其等待时间。网络耗时与行情距源时长分开判断，响应快不能证明行情新。

### 同花顺扶摇、通达信与 TickFlow：统一入口和使用边界

本节属于现有 TS-0001；不新增引擎、第二份配置或正式验收计数。授权采集配置中的来源、额度、数据使用/本机保存许可证与交易日期需本人逐项核准；以下只是字段说明，不是可直接启用的授权书。

- **同花顺扶摇 Financial-API：沿用已有原生 Reader 接线。** 已实现 `financial_api.key_file`（本人私有 0600 文件）、`valid_seconds`、`auction`，以及 `routes.primary.url=https://fuyao.aicubes.cn/api/a-share/prices/snapshot`（source/upstream 同为 `fuyao.aicubes.cn`），需要盘中单股批量设置。见前文同花顺配置、[官方公开合同](https://github.com/Hithink-Tech-Org/Financial-API/tree/cb8ea21d0a66863ab5824921a38a34d9c58e534f/docs/api)及 [原调度入口测试](tests/test_ths_schedule.py)。单股回包、量额、可用时标、权限及原独立核价门槛不变。拥有密钥不等于本机已配置或实际调用成功；密钥不得填入公开配置、聊天或源码。绝不以其他同平台路径伪作独立核价。
- **通达信本机 TQ：沿用已有 `tdx-tq-pricevol` 基础观察入口。** [本机真实实测记录](https://github.com/solviq87-cpu/tianshu-intelligence/issues/2#issuecomment-8244866302) 已取得 V7.73 盘中变化及 `get_pricevol`，后者与本系统现有固定只读调用一致。按前文注册到 `routes.primary`（`source=tdx-tq`、`upstream=tdx`、`format=tdx-tq-pricevol`、`version=1.3.6` 应以实际模块版本为准，`url=http://127.0.0.1:17709/`，`valid_seconds` 仅限制展示寿命）。该路径和独立时标缺口已有 [实走 scheduler 的回环测试](tests/test_basic_quotes.py)。不得依据本机响应快或盘口时间猜测源时；无独立授权与计量单位合同的成交额不接入。当前私有库仍要求 POSIX 文件权限，自动后台调度需要 fork；Windows 客户端单机报价成功不等于整套调度已能在 Windows 运行。未核准跨机保存或转发时，不代理、不暴露端口、不把 Windows 本机原件上传云端。需要先在满足本机与私有运行条件的环境核验。
- **TickFlow：新增官方 HTTPS 单股补观察。** 在同一 `private/collection.json` 的已有配置上，增加 `sources` 中的 `TickFlow` 和 `api.tickflow.org`，添加 `"tickflow_api": {"key_file": "本人私有密钥文件的绝对路径"}`（同样 0600，不能放在仓库），在 routes 增加 `"tickflow_hint": {"url": "https://api.tickflow.org/v1/quotes", "source": "TickFlow", "upstream": "api.tickflow.org", "format": "tickflow-quotes", "daily_limit": 20, "min_interval_ms": 6000}`。20 仅示例，应按本人实际剩余免费额度设更小值或停用；单股一次、两请求结束后至少间隔 6 秒、同股至少 30 秒、每天不得超过 2400 次，此为本库上限而非账户独占额度。仅在现有重点缺价的盘中空闲窗口内尝试，最多 5 秒，不抢占主备、公告或下一轮预算。响应 429 服从退避，401/403 暂停当日源；不能经其他主机重试或转发。不需时删除配置并按原流程重新核准；旧配置完全不变。正式可用范围依 [官方报价](https://docs.tickflow.org/zh-Hans/api-reference/实时行情/查询实时行情.md) 和 [FAQ](https://docs.tickflow.org/zh-Hans/faq.md)。此处用源商报告毫秒时间戳检查同日同阶段和 60 秒内新鲜度，不能证明交易所源时；最多展示 30 秒，不能进入正式成交价、策略、持仓估值、独立核价或即时信号。手数保留为手，金额为人民币元；原件不向其他用户或第三方 API 再分发。[测试](tests/test_tickflow.py) 只用虚构行情与私有虚构密钥。

按现有 `python3 -m tianshu schedule private/collection.json --once` / 前台调度入口，先核身份与许可，再核实收结果和工作台基础观察来源；同花顺和通达信的 primary 是择一配置，不将两个 primary 冒作已配置主备；TickFlow 可以与其中任一以及 AShareAPI 低频观察共存。生产、正式即时和新费用均未授权，本节不勾选五项真实业务验收。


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

私有入口为 [本机 3001 端口](http://127.0.0.1:3001/)。serve 不提供互联网登录或远程监听，不要做端口转发。已配对且前台可见的工作台随设备核验检查新留档，默认跟随新收盘和复盘。手动选择的历史批次保留。30 秒核验周期与实际采集时效分开，网络失败时暂停显示。离线入口仍可用 run 处理获准原件。错误批次整批拒绝，旧记录保留其原日期和用途。所有私有输入、授权记录、数据库和备份须留在受保护且不提交的目录中。

- 快照的结构见 [synthetic.json](examples/synthetic.json)，行情为 [v0 数据包](contracts/observation.md)。当日盘后用 daily，获准历史回放用 historical。来自名册、市场与日历的输入由提供方按该交易日冻结。市场分项和原策略因子按 0–100 分输入，不能用中性默认值补齐。换手率用百分点，成交额用人民币元。个股证据的 known_at 表示整条证据齐备的时刻，公告单独保留发布和首次可知时刻。风险字段 covered 表示已核对完整覆盖，blocked 表示已知硬风险。未知不能填成通过。
- 核对文件在 [reference.json](examples/reference.json) 的基础上补齐 [两侧来源证据](contracts/observation.md#独立核价)。source、batch_id 用于匹配待验行情。收盘及当日适用参考前收来自独立报价，禁止由待验结果反填。quote_origin 记录行情上游与原始凭据索引，benchmark 另列核价源、上游、原批次、凭据索引、日期及实际时刻。同所另一张表或同一上游的转发只能对照字段。
- 授权记录是本地 JSON 对象。mode、trade_date、batch_id 与批次一致，sources 是许可涵盖的来源名数组，含行情和核价双方及各自上游、日历、名册、市场、因子、公告。evidence_ref 指向覆盖全部用途及来源的本地许可材料，valid_until 须在所有适用授权期限内。local_analysis_and_archive 仅在许可涵盖本地分析与留档时为 true。程序检查范围、时效和一致性，无法鉴定许可、原始数据或覆盖声明的真伪。不得放入账号或密钥。

当日日线、待审与可选通知最迟在原判 expires_at、数据许可 valid_until 或北京时间次日零点三者中最早的时刻失效。原始判定窗口保留在本地快照。旧留档缺许可期限时保留原记录，不允许据此派发。到期后不得按当日用途再次导入。

获准历史回放如有跨日核验，快照须提供交易日当时的 decision_at。它来自原判定记录，须在当日收盘后且早于 expires_at。reference.as_of 是实际核验时刻。保留行情与核价实际接收时刻，包括事后下载时间。所有业务依据须在原判定时已可知，缺少原始时点不得用下载时间、报告日期或固定的收盘钟点替代。历史回放不进入待审队列。

已按人民币元和百分点核准的 amount、turnover_pct 可直接使用。获准的[沪深收盘原表](contracts/observation.md#沪深收盘原表)可经同一入口读取。若原表分列竞价和盘后金额，或换手率以整数基点披露，参照[原表单位映射](contracts/daily_eligibility.md#原表单位映射)。个股证据中的 volume_ratio 只接受原规则口径的实测量比，缺少时不要填 1。非法量比会导致整批拒绝，即使已提供评分也一样。

同库已有连续五个交易日的同股已核日线时，`run` 和自动收盘可用当日成交股数除以前五日日均股数。核对证券名称、用途、适用前收、逐日可知时点和股数，断档、口径变化或窗口内有除权事件时不跨越计算。输入同口径实报量比时必须相符。正式评分按精确值比较，工作台「行情证据」可查窗口，研究展示沿用原精度。攻防环境及分族倍率在市场和收盘复盘共用同一原判。必要市场或个股评分缺失仍列缺项，不用默认分。

原研究项还可读取已获准的逐日收盘证据。行情原包的 `market.context` 须能唯一定位上证指数，认可原名“上证指数”“上证综指”或完整指数代码 `000001.SH`，`market.rotation.flows` 中限同股、`estimated=true` 且 `basis=vendor-order-size-estimate` 的订单大小估算净额（元）。两类均要求 `upstream=eastmoney`，`evidence_ref` 为本机留存原件的 64 位小写十六进制摘要，当日 15:10 后至原判前已收齐。未取得转用及留档许可时不要接入。五日资金连续性、对上证的二十日和六十日相对涨幅只作研究，实零会中断连续流入，不能据此认定机构买卖。

授权文件还须包含独立于行情导出的当日日历 calendar 和名册 master，不得由待验行情反填。两者都要提供 source、trade_date 和首次可知时刻 known_at。来源分别与快照的 calendar_source 和 master_source 匹配。

- calendar 另含 is_open 和 session_close。入口仅处理已确认开市、周一至周五且北京时间 15:00 正常收盘的沪深北股票日线。特殊时段拒绝。2026 和 2027 年按沪深北年度安排拦截已知休市日，其他年份不外推。依据为上证公告〔2025〕45号、深证会〔2025〕481号、上证函〔2026〕4229号、深证会〔2026〕492号，北交所安排核自《中国证券报》2025 年 12 月 23 日及 2026 年 12 月 24 日 A02 版。每个交易日仍须独立核实实际开市和临时调整。
- master 另含 securities，以带市场与品种的完整证券标识为键，逐只提供当日生效的 name、sector、is_st、tradable、trade_status。须与本批范围、行情和个股证据一致。结构示例见 [隔离测试的 fixture](tests/test_workbench.py)，其中的测试许可无实际效力。

换手率或量比来自另一份获准的盘后记录时，按[分源补数说明](contracts/observation.md#从其他来源补齐日线换手率和量比)在对应证券的 evidence 中填 measurements。工作台「行情证据」可核对每项的数值、来源和收发时刻。仍须提供独立核价，禁止用另一来源的时间补全只有日期的日线。

## 市场、板块和图表

个股详情展开「查看后续报价」或「查看后续变化」，从本机查询同股同用途的后续收盘及当日盘中实际成交或撮合。已配对页面展开日线对照后，会随设备核验更新本机已接收的数据并按服务端核对时刻撤下失效报价，不直接请求行情源。正式日线、历史回放和演示分别显示，收盘与盘中各标明来源和时点。重新展开可重读。仅在原判入选、证券身份一致、逐日参考前收连续且未见权益变动时显示入选后不复权价格变化。它不代表可成交收益，不回填原判或历史图表。

「市场板块」只对当前冻结范围统计方向、等权涨跌、涨跌停、触板未封、成交额和风险。没有全市场分母就只显示样本。展开板块可直接打开个股图表。点击图表或使用左右键查看相应时点，默认显示不复权价格，未确认完整的区间标注缺口。跨周末及已核公告休市日不补柱、不误断均线。其他工作日缺少记录时，区间仍标不完整，均线重新累计。代码相同但名称变化、无法核实身份延续时，仅展示截至所选判定最近连续同名的图表、复权因子和原判标记。更名前的记录可从当日留档查看。分时和分钟不补缺，不从展示手数倒算股数。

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

快照含判定时刻 as_of、冻结的 v0 observations 和可选的起始重点名单 focus、疑似异动 suspected、分组预算 refresh。字段和单位见 [合成结构示例](tests/test_session.py) 中的 session_fixture 和 packet。指示、撮合、成交、收盘、异动和加入退出按原事件时间区分。同批续传须保留此前回包。同日盘中跨批按同股的源时刻核对。迟到旧价不进入本批判定，前批较新报价只在原许可和价格仍有效、证券口径相符时单列对照。相同时点的矛盾报价隔离，重传不能延长有效期。当日盘中观察优先于历史回放。过期、冲突、阶段不符或停牌不提供现用价格，超过 15 秒不能作及时证据，涨停触及与收盘封板分开。本机页面只重读留档，显示预算、等待和退避。页面刷新不请求供应商。仅当原件、规则与风险均核齐时，私有当日批次可在本机形成待审记录。

如有获准独立核对原件，可沿用同一个 `session` 输入，字段见 [proof_fixture 合成例](tests/test_session_proof.py)。例中容差和名册仅供验证结构，不可用作实际配置。

- 在使用依据的 `master.upstream` 标明本批名册上游。可另附 `market_roster`，逐一列出独立、完整的沪深或沪深京 A 股名册、范围、取证来源及上下游、交易日、批次、接收、知悉和失效时刻。程序按证券身份核对缺少和多余项。当前盘中报价只支持沪深普通交易时段，不能据此声称已覆盖北交所。
- 独立校时须在使用依据中给出 `clock_policy` 的可信来源、上游、实测获准的微秒容差和依据。快照 `clock_samples` 按时间追加原件，提供同一瞬间的本地时间与独立参考时间、首次可知时点、有效截止及有效期内的不确定度上界。收发延迟不能代替校时。以最近一份偏差和不确定度核对边界，缺证或超差时保留基础观察。
- 本机 `status` 和「设置与维护」显示测量值。十分钟覆盖仅描述当日连续竞价的当前窗口。满足 15 秒报价时效仍需独立核对原规则、事件、风险与有效窗口。程序不能证明名册完整性、授时可信性或来源授权本身。

### 盘中筛选与收盘复核

有权保留完整市场原件时，可在同一快照附一份 `screen`，结构见 [screen_fixture 虚构示例](tests/test_session_selection.py)。它是与本次原始观测相对应的 v0 市场记录，`captured_at` 等于源时刻，实收、知悉须不晚于留档。独立名册、日历与当日证券资料在筛选时已知。只传当时的字段，不含收盘封板名单。续批保留原观测，新一次价格刷新不重传旧筛选。

- `opening` 核对 09:25 至 09:30 前的实际撮合、原成交股数和金额、竞价轨迹、资金、市值以及前日封板名册。开盘强势仍需后述独立条件才能触发。收盘竞价共振另核。
- `momentum` 核对连续竞价同股成交、板块资金、封单和原平滑前态。每条报价附原 v0 成交回包的 `observation_id`，由本机按 `tianshu.facts._fingerprint` 计算。技术调整取本库此前 59 根日线和当时已知量价。无并列时 `stages` 和 `candidates` 可均为 null。需要同分项时，可用 [candidates.raw_scan](tests/test_momentum.py) 提供当日有序名册、上市日、三日资金和有据的冷启动状态，按此前 94 根日线和当时的部分日线复算。同分依据不足时待补。归档阶段与候选仅供对照。
- `preseal` 使用[按帧到件示例](tests/test_session_signals.py)的原始报价、涨速、大单净额和交易状态。连续竞价首帧须有 `cold-continuous` 依据，此后为 `continue`。只从本机同日同批的已核前帧取得冷却和首次触发。仅出现封板不生成提前预警。收盘按全序列核对每一帧，沿用初判、价格和否决时点。

在「选股 → 盘中筛选」查看原始排序，点证券看首次价格、量价门槛、风险、失效条件和当前版本。「关注」可查本机待审记录。「复盘」保留同批的判断和独立收盘结论。同刻动量对账复用已冻结的排序。

盘中资格用下列两类独立材料。见[本机规则及风险结构](tests/test_session_signals.py)和[定时入口](tests/test_auto_session.py)，示例数值只供合成核验。

- 本机首次授权文件的 `signal_policy` 或定时计划的 `intraday.signal_policy` 载明交易日、批次、来源、版本、依据、知悉与到期时刻。`levels` 按筛选类型和证券列出原触发价、同日最低累计股数和下方失效价。触发前已知，同批禁止补设和修改。动量另需同股有效异动原件，开盘只认实际撮合。
- `screen.payload.confirmation` 载明同日同批的来源、上游、依据、知悉与到期时刻、市场风险及逐股实报时点、板块、个股风险分和公告覆盖。开盘另给实测换手率。身份、名册、时钟、价格、累计成交和来源均需核对。任何必要行情在校时上界已超过 15 秒，该次只能观察。价格和股数须同时满足，成交额、风险警示、交易状态及市场、板块、个股、公告风险共用日线硬门。

同股同窗口相容命中只入一次本机待审，各自保留证据。报价跌破失效位、风险变化及收盘复核沿原编号追加版本。失效后重入须有事先实测的 `reentry`（版本、凭据、测量时刻、冷却秒数、迟滞价差），从最后一次回撤核对源时刻与本机时刻，动量还要有新异动。缺依据不重入。盘中待审记录没有外发通道。模拟和历史用途不产生可操作信号。

### 本机刷新与恢复

在当日有效的盘中快照已有分组预算、来源许可和明确调度依据时，运行 `python3 -B -m tianshu refresh 调度依据.json 本机到件目录 --db private/tianshu.sqlite` 处理一轮。只读本机普通 JSON 文件，不请求供应商，不改源时刻，不删除原件。文件结构和异常分类见 [controls、seed 与到件示例](tests/test_refresh.py)。到件包的 received_time 与该包最后一次原始接收时间一致。超时、退避、熔断和小批试探须提供获准阈值。跨交易阶段应重新确认名册和阶段，不得自行重贴旧报价时间。

异动、重点、基础覆盖共享同一计划，后备仅补真实缺口且须不同上游。每次落盘同时提交接收进度、失败和游标；同一原件重放不重收。「盘中观察」区分最近一次实际本地到件与下一轮安排。覆盖和耗时仅限相应证据。

## 选股池与研究依据

日线 `run` 在原信号事务内冻结独立条件和池视图。选择「选股池」可查四组原池、过滤证券、核对可判与缺失原因，返回同一原判和图表。原日线组合决定正式状态，候选和研究不改分，不发送。旧档不会用今天的数据补造池结果。

- 历史窗口只接续本库同用途、同证券、同价格口径的连续收盘记录。遇同码异名、缺交易日、价格区间或前收衔接断开时截断。全市场扫描与形态前沿训练要求完整序列，异名时拒绝该次训练，不能将另一名称的价格用作次日标签。适用限幅由原件给出。连续 90 根日线换手齐备时可标注获利盘模型估计。
- 「量化发现」的三连阳换手前百按完整市场今昨两日平均换手排名，先排全体再判个股门槛。缺历史、分母不全或百名边界并列无法核对原序时，受影响的名次待核。板块放量守六十日线复用当日接力榜的封板原件和主线前五，板块归属、涨停数矛盾时不认定命中。两项均只影响候选，旧档不回填。
- 个股证据可增加逐股 v0 的 pattern_inputs（同一 sector 与 values）、research 分项数组及 relay_review 原始归档，均须同股同日同批、来源及上游获准、当时可知。参见 [分项与接力示例](tests/test_pool_archive.py)、[单位及有效期](tianshu/research_rules.py)。竞价使用实际撮合价，股票金额为人民币元，涨幅与换手为百分点，成交量为股数。资金和排名不从价格推测。
- 如有授权的盘中原件，先以同批号完成 `session` 留档。只关联不晚于原判的记录。首板、接力归档还需同批收盘封板和梯队交叉印证。二进三复用二板接力记录。缺原判据、名单或模型的池暂停，部分和完整结果分开；完整仅表示已核本批。

十四条件分两种范围。提供同批 `raw_scan.flow_gate`（当时的大单门槛、时点、凭据及完整板块净额）时，先按涨停、补涨、大单、趋势顺序去重取前 120，再按命中数、命中率和代码取前 12。原件缺失时不放宽范围。未请求四池联算时只核传入范围的逐股条件，不能当作原全市场终榜。见[原始条件](tests/test_fourteen_scope.py)。

选股按原规则独立复核。获准的 `market.frontier` 用同批、同序完整名册和此前已完成的模型统计重算全市场扫描与形态前沿。统计须与单维及交叉分档、训练时点、标签时点相符。扫描使用盘中触及阈值的次日结果，形态校准使用次日收盘结果。两者不混用。`market.system_picks` 可核原归档，或用 [raw_scan 原始名册与三日资金](tests/test_scan_raw.py) 走同批 95 日价量初筛。选择原始扫描时，趋势轨道共用同股、同期的流通市值和三日主力净额。逐日核实交易日期、成交额和上市日，当天净入不能抵消三日净流出。缺少对应成交额时，趋势和依赖这组资金的同分排序均待核。明确冷启动用 cold，仅有已核涨幅模型用 up3-only。两者均不套用历史路径修正。重点跟踪沿发布候选聚焦顺序，个人关注另在盘中保留。`shortline` 核上一交易日、终选顺序与梯队。终选为空且已有预选时，只复核获准的同批早期原件，不从收盘倒推。初始无预选必须有明确依据。`preseal` 接[按时点原始快照](tests/test_preseal_raw.py)，与归档事件互斥。异动轨迹按连续四个可比收盘价计算三交易日涨幅，另列已核盘中事件。`catchup` 用同股同板块的封板、成分、资金、流通市值原件。均为 v0，缺完整范围不得排全榜。见[合成输入](tests/test_pool_input.py)与[模型计数结构](tests/test_frontier.py)。

如另获模型训练许可，可在本地运行 `python3 -B -m tianshu train private/训练许可.json private/训练结果.json --db private/tianshu.sqlite`。训练许可须列 mode（historical 或 daily）、start_date 和 end_date（首尾交易日）、targets（全市场扫描或形态前沿的数组）、authorization_refs（所涉各日授权索引）、training_ref、evidence_ref、valid_until，并明确 training_permitted 和 local_analysis_and_archive。先核对实际协议和证据，再填字段。仅处理连续且完整的同用途原件。结果只写入新文件，包含许可、批次摘要和 models。在取得使用许可且时序符合时，后续批次可将 models 放入 frontier 的 payload。不会倒填历史，不会自动启用模型。许可、统计和样本均留在本人私有目录。

同日收盘还可核对下列研究原件。结构见[跨池与跨日合成输入](tests/test_pool_states.py)。不得用收盘值填盘中空缺，不能把研究结果当作交易指令。

封板梯队按已证板次和成交额核对。龙头、龙二同高同额，或其余中军候选最大成交额并列时，不能按输入顺序指定角色。依赖角色加分的竞价和接力榜显示待核，补涨仍可按已知高度复算，保留龙头待核提示。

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
- position 指定 status（held、closed 或 unknown）、单位成本 cost、股数 quantity 和已知可卖量 sellable。未知用 null。已平仓数量须为 0。估值与盈亏以同股已核收盘价计算，集中度仅对同用途且同日、分母完整的申报计算。申报名称与收盘名册不一致时，对应价格提醒或持仓估值暂停。核实变更后分别更新关注和持仓，一项申报不会替另一项确认新名称。
- 本机记录关注后的收盘穿越、状态变化、失效和相关事件。同一关注版本的盘中价格提醒使用同日、同批、同交易阶段相邻两次已核时效的成交或撮合报价。首次有效报价只作为起点，冲突、过期、停牌或缺证后重新建立起点。只比较实际发布的观测，不追补两次到件间未经观察的穿越。重复回包或重启不重复记录。同向价格再次穿越须通过关注申报内的实测 `reentry` 冷却和迟滞条件。缺实测依据时不重复记录同向穿越，反向穿越仍独立核对。历史回放仅作隔离研究，查看不产生交易或外部消息。

如另有当日获准的 `session` 到件，「关注」会单独列出本人日线申报的盘中持仓。只使用同一数据库内申报后同股同名、当前阶段有效的实际成交或撮合价格。未核校时或报价时效不足只标基础观察。缺价、冲突、停牌或申报不全时不拿收盘价补盘中分母，跨日不沿用旧可卖量。市值和盈亏不代表可成交，未扣费用。原始收盘判定及申报独立保留。

## 私密通知记录

从工作台顶部打开「私密通知记录」。正式日线的原机会与待审项同事务记录，后续风险、更正、撤回或解除仍关联原信号。如果原公告挂在同股较早的日线上，其后续变更也会更新当日仍有效的待审版本。同股原文只留一条更正链。关联变更按该版公告许可与原日线窗口中较早的时间截止。到期拒绝后，即使时钟回拨也不会恢复该版待审资格。公告许可到期不解除风险，也不替后续版本续期。点「查看对应事件与更正」即可对照当时依据和后续版本。演示、历史、研究及观察不外发。工作台只读，默认没有通道。实际发送和应用发布须本人另行授权。未获准前不要创建外部应用或试发。

仅在本人明确授权且核实零新增费用后，可在私有环境使用本机终端的 `python3 -B -m tianshu notice --db private/tianshu.sqlite`。以下操作名接在该命令后。只接受本人重新创建的企业自建应用、机器人身份、本应用中本人的单个 Open ID。禁止旧通道、群聊地址和转交凭据。

1. 本人先核对[官方发送条件](https://open.feishu.cn/document/server-docs/im-v1/message/create)、[自建应用令牌](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token)及[租户额度](https://open.feishu.cn/document/platform-notices/platform-updates-/custom-app-api-call-limit)。要求应用已在本人授权下启用机器人，开放范围仅本人，具备 `im:message:send_as_bot` 权限和表单方式的客户端凭证认证。公开限速无法证明剩余免费额度。须分别核实租户余量、费用、收件人身份和数据可经飞书私密转发的权限。
2. 仅在本机私有目录准备依据文件。需包含 `new_owner_only_app`、`private_delivery_allowed`、`no_added_cost` 三项真实确认，`evidence_ref` 为私有原件索引，`daily_limit` 为本人核准的每日条数上限，`valid_until` 为带时区的截止时刻。北京时间静默区间 `quiet_hours` 用起止时分组成的数组，例如 `[["22:00","08:00"]]`，明确无静默时用空数组。文件不放目标标识、应用密钥或令牌。程序不能代替本人核准。
3. `bind private/依据.json` 在交互终端核对目标并绑定。身份库只保存目标与依据的摘要以及限额等控制条件，不保存明文标识或应用密钥。绑定本身不联网。`unbind` 撤销绑定。身份恢复也会撤销绑定。业务库备份不会带走绑定。
4. 默认采用逐条授权。本人在终端执行 `send 交易日 证券身份 版本号`、按提示核对唯一正文、输入本次密钥并再次明确同意后，才会访问固定飞书端点。只允许当日未过期的最新有效版本，含原判和已核的关联风险变化。派发前检查风险、时效、静默和配额，先持久占用再尝试一次。超时、崩溃或结果不明都不重新投递。回退旧副本时不得用丢失占用记录的副本重派。
5. 本人实际收到消息后，用 `receipt 交易日 证券身份 版本号` 输入该条专有核对码并再次确认。网关受理与实收分列，存消息、回执及核对码摘要。核对时点包含人工用时，无法证明设备实际到达延迟。

可选摘要默认关闭。仅在本人另已核准对应内容允许私密转发时，绑定依据可加 `topics` 数组，从 `official`（官方重要公告）、`closing`（收盘复盘）、`plan`（次日观察）、`learning`（学习日报）中逐项选择。只对绑定后新到的同日有效记录生成待审项。没有入选也可复盘。次日观察须有交易日和可复核对象，风险变化后旧计划不可派发。公告同一版本已有正式风险通知时不重复生成摘要。学习日报仅汇总有当日日线且已有成熟标签的进度，模拟收益和研究推荐只留在本机。

在「私密通知记录」可打开对应原件。可选摘要使用折叠项内的本人终端核对编号替代上述命令中的证券身份，按原版本号逐条核对。订阅本身不会发送消息，默认仍须本人单独批准。可选摘要和正式入选共用静默时段、当日额度、派发占用和实收校验。改订先撤销再绑定，原订阅的未发送项失效。首次产生摘要时会在同一事务内升级旧通知关联，请事先保留原程序与配套业务备份。旧程序回退至对应备份副本，保留独立的本人占用审计。

**本次前台调度的受控派发**　默认关闭，须另获本人明确授权并已核对转发许可、费用和新通道。仅在本人私有终端为持续前台 `schedule` 追加 `--notice-auto private/派发许可.json`。授权文件和绑定都不能自行启动派发。还需在终端核对目标、范围和截止时间，输入本次凭据并按提示再次确认。后台、单次采集、预检、盘中待审、历史和演示均不适用。

私有文件只含以下字段，禁止放入账号、标识或凭据。

- `automatic_delivery_allowed`、`private_delivery_allowed`、`no_added_cost` 均须本人逐项核实为真，`evidence_ref` 为私有依据索引。
- `valid_until` 为带时区的截止时刻，不晚于采集及通道许可。最多到北京时间本日结束。正整数 `limit` 不超过绑定日限额，与手动派发共用当日额度及静默时段。
- `kinds` 为明确、非空且不重复的类型数组。原判入选用 `selection`。有公告增量许可才能包含 `risk`、`correction`、`withdrawal`、`recovery`。摘要还须事先订阅，官方摘要须有公告许可，学习日报须有学习许可。

仅处理本次核准后在本批新到且仍有效的正式记录，不补发积压项。配置了增量公告时须有有效回包，公告失败、撤走许可文件、撤销绑定、身份恢复、终端断开、调度停止或派发结果未知都会终止后续自动派发。重启须重新授权。已发出的请求无法追回，未知结果不得重派。看到网关受理后仍须本人对照实际收件并单独确认。

## 收盘复盘与次日计划

`run` 收盘后在留档的同一事务中自动冻结复盘。打开「复盘计划」，按交易日和原批次查阅。行情分母、竞价、连板及风险按原始证据分别统计。原判时已入库且未解除的同股关联风险或待核事件会阻止列入次日复核，即使办理留档前已收到解除也保留当时决定。旧档不会补造复盘，后来获悉的风险仅暂停适用，不重写过去。

可选的 market.next_session 是逐日核实到首个开市日的 v0 市场包，含 calendar 和可知的 securities 子集，参见 [跨休市日示例](tests/test_review.py)。只有当时有效且已核实次日证券身份和资格的原入选才列入复核。缺日历、停牌、风险警示、缺少身份或时点冲突时不推定可执行。原计划没有次日开盘价或交易指令。

## 后验、回测与学习日报

在私有目录准备研究设置和本地核对过的使用依据。使用 `python3 -B -m tianshu study 研究设置.json 研究许可.json --db private/tianshu.sqlite`，在「复盘 → 学习日报」按报告时点、原判日和持有期查询。控制台输出的报告摘要供本机复验使用。输入示例见 [study_fixture](tests/test_study.py)，其中的来源、价格和许可只用于隔离测试。

- 设置中的 mode 与原判一致，取 historical 或 daily。start_date 和 end_date 限定原判范围，horizons 按开市日计算。calendar 的 days 逐个自然日标明开闭市，延伸到最后一个观察日，附来源、可知时刻和证据索引。conditions 按证券和开市日提供交易、权益事件、涨跌停、买卖可执行性和当时依据。只有实际已入库且同用途的日线才能提供后续价格。
- 使用依据列出 mode、start_date、through_date、sources、evidence_ref、local_analysis_and_archive 和 valid_until，覆盖研究日历和成交条件的全部日期、来源。新增数据须先核实实际分析和留档权，不能用测试记录替代。原日线继续绑定当时已核对的名册与原件。
- costs 明确双边费用、单边滑点和额外压力滑点，单位基点。evaluation 固定原入选等权基线 eligible、训练日数、测试日数、最小组样本、最少窗口数、训练相关去重阈值和扰动分值。缺成本不推定为零。连续性、除权链或成交条件证据有缺口时保留失败分母。
- 同股前序信号上的风险更正也适用。按每条原事件链分别核对。原判时尚未解除、或原判后至模拟买入时已触发的暂停，都拦截模拟买入。持有期才发生的风险记为随后失效。正式日线取首次可知和本地入库中较晚的时刻，历史补录会推迟标签可用于训练的时间。
- 后验从原判收盘起算。同码证券名称缺失或变更时中断价格链，后续恢复原名也不推断身份延续。保留原样本、已核实风险和已知时点，缺证收益不计为零。模拟按下一开市日收盘买入、到期收盘退出，执行 T+1 和可成交性限制。权益事件须有同基准、当时可知且沿用适用参考前收的连续复权链，原始报价不改。滚动验证隔离持有期，训练不接纳测试开始后才可知的标签。每份报告独立，重复相同输入时复用报告，后续证据另存。研究不改正式权重和发送状态。

## 候选、前向观察与审批

「复盘 → 候选审批」按版本呈现原报告、实际记录日、复验覆盖、净增益、压力成本、逐窗稳定性和审批历史。浏览器只读。命令由本人在绑定资料库的交互终端操作，报告摘要由 study 输出。分组名、因子名和持有期从报告选取。示例中的尖括号参数要换成实际值。

```sh
python3 -B -m tianshu shadow --db private/tianshu.sqlite propose "<原报告摘要>" "<分组名>" "<因子名>" "<持有交易日数>"
python3 -B -m tianshu shadow --db private/tianshu.sqlite list
python3 -B -m tianshu shadow --db private/tianshu.sqlite verify "<候选摘要>" "<独立复验报告摘要>"
```

仅建档后逐日按时入库的正式日线有前向记录。后续用相同版本、成本和分割设定生成独立研究报告，从首个观察日开始，保留到期所需的后续价格。晋级至少需要 60 个交易日的前向复验，缺证、失败组、净增益或压力净增益不成立时拒绝批准。展示待审批资格、核对审批目标及确认批准时，都会按原记录时点复算原研究与前向复验。任何一方无法复现即暂停审批，报告和历史决定仍保留。观察中断不补录，不改变原日线判定。历史、演示和自然日等待不能充抵。

本人核实后可在同一终端用 shadow 的 approve、reject 或 rollback 子命令加候选摘要。仅当前批准版本可回退。动作、候选和版本链绑定一次性确认，须本人核对摘要并再次输入口令。审批只变更独立版本登记，不改线上策略，不发布部署。
