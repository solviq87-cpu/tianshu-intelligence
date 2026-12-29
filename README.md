# 天枢智策 · TIANSHU INTELLIGENCE

[Issue #2](https://github.com/solviq87-cpu/tianshu-intelligence/issues/2) 是唯一共享台账。这里说明实际入口和输入要求。

## 打开日线工作台

在仓库根目录使用 Python 3.11 或以上版本，含标准库 SQLite，无需安装依赖。

```sh
python3 -m tianshu demo
```

打开 [本机工作台](http://127.0.0.1:3000/)。样例和私有数据使用同一处理链与页面，分别留档，不混用数据库。样例的六只证券、所有日期和证据均为合成输入。服务只读取本地文件，不拉取外部行情，不发送消息，不操作交易。

点击结果分类或搜索名称、代码、板块。选中证券后展开各策略的实际数值和门槛，切换“风险审核”“行情证据”。例如合成证券 990003 五项均命中但公告风险否决，990004 缺换手率只能观察。切换“收盘留档”可按批次重开原始判定。右上角刷新只重读留档。

## 使用获准的私有快照

在受信任的个人电脑本机操作。先由使用者核实来源允许本次用途、本地计算和保存，参考[来源与字段说明](contracts/daily_eligibility.md)。不得通过复制样例、改换标签或手填不存在的授权来获得真实结果。没有被授权的行情和完整点时证据时，请只运行 demo。

```sh
python3 -m tianshu run private/snapshot.json private/reference.json private/authorization.json
python3 -m tianshu serve --port 3001
```

私有入口为 [本机 3001 端口](http://127.0.0.1:3001/)。私有服务不提供互联网登录，不开放远程监听，不要做端口转发。后续批次重复运行 run，再刷新工作台。错误批次整批拒绝，旧记录保留其原日期和用途。所有私有输入、授权记录、数据库和备份须留在受保护且不提交的目录中。

- 快照的结构见 [synthetic.json](examples/synthetic.json)，行情为 [v0 数据包](contracts/observation.md)。当日盘后用 daily，获准历史回放用 historical。来自名册、市场与日历的输入由提供方按该交易日冻结。市场分项和原策略因子按 0–100 分输入，不能用中性默认值补齐。换手率用百分点，成交额用人民币元。个股证据的 known_at 表示整条证据齐备的时刻，公告单独保留发布和首次可知时刻。风险字段 covered 表示已核对完整覆盖，blocked 表示已知硬风险。未知不能填成通过。
- 独立核对文件与 [reference.json](examples/reference.json) 同结构。使用独立日历、主档和报价填写收盘时刻、实际核验时刻、来源、批次、各证券收盘及适用前收。禁止由待验结果反填。日线当天过期或跨日，不能再按当日用途导入。
- 授权记录是本地 JSON 对象。mode、trade_date、batch_id 与批次一致，sources 是获准来源名的数组，含行情、日历、名册、市场、因子、公告。evidence_ref 填本地授权依据的非敏感索引，valid_until 为带时区的授权截止时刻，local_analysis_and_archive 仅在许可涵盖本地分析与留档时为 true。程序检查范围、时效和一致性，无法鉴定外部授权、原始数据或覆盖声明的真伪。不得放入账号或密钥。

授权文件还须包含独立于行情导出的当日日历 calendar 和名册 master，不得由待验行情反填。两者都要提供 source、trade_date 和首次可知时刻 known_at。来源分别与快照的 calendar_source 和 master_source 匹配。

- calendar 另含 is_open 和 session_close。入口仅处理已确认开市、周一至周五且北京时间 15:00 正常收盘的沪深北股票日线。特殊时段拒绝。周一至周五也可能休市，仍须从合法日历核对。
- master 另含 securities，以带市场与品种的完整证券标识为键，逐只提供当日生效的 name、sector、is_st、tradable、trade_status。须与本批范围、行情和个股证据一致。结构示例见 [隔离测试的 fixture](tests/test_workbench.py)，其中的测试许可无实际效力。

## 留档与回退

私有数据库默认为 private/tianshu.sqlite。同一日线窗口每只证券只冻结一次。重复相同内容不会增加记录，冲突不会重写旧证据。仅有效的当日入选产生待审记录，过期不恢复。没有外发实现，待审不能视为已送达。

```sh
python3 -m tianshu backup private/tianshu.sqlite private/before.sqlite
python3 -m tianshu backup private/before.sqlite private/restored.sqlite
python3 -m tianshu serve --db private/restored.sqlite --port 3002
```

以上分别备份和恢复到新路径，拒绝覆盖。恢复后在本机 3002 端口核对批次、价格、原因、风险和通知状态。确认后给 run 和 serve 同时传 `--db private/restored.sqlite`。代码回退使用原固定提交和对应备份副本，保留现用库。

## 核验入口

```sh
python3 -m unittest discover -s tests -p 'test_workbench.py' -v
python3 -m unittest discover -s tests -v
python3 tools/release_preflight.py
```

第一条在临时目录运行合成输入、命令行、本机 HTTP、重启及回退测试。第二条供固定候选完整回归。第三条必须拒绝发布并返回 1。另见[工程架构](docs/architecture.md)和[发布控制](docs/security.md)。
