# 天枢智策 · TIANSHU INTELLIGENCE

[Issue #2](https://github.com/solviq87-cpu/tianshu-intelligence/issues/2) 是唯一共享台账，交付范围、在途分工和验收结论均以该处为准。

本仓库从空白建立，不包含其他项目的代码、历史数据、账户配置或部署凭据。所有通用基础设施均可在架构定版时调整；不预设策略、行情源、存储、前端或生产运行方式。

## 工程入口

- [模块接口与原规则对照](docs/architecture.md)
- [数据契约与日线核对样例](contracts/observation.md)
- [权限隔离与发布控制](docs/security.md)
- [基础契约检查示例](contracts/observation.py) 与 [本地测试](tests/test_foundation.py)

## 交付前本地完整回归

暂用 Python 3.11+ 标准库编写可执行契约示例和测试，不代表最终技术栈，无额外依赖、无网络请求。

```sh
python3 -m unittest discover -s tests -v
python3 tools/release_preflight.py
```

第一条命令使用合成样例，不证明真实行情可用。第二条命令必须拒绝发布并返回非零退出码：正式发布路径尚未启用。不存在自动部署、自动发布或真实交易路径。

## 工程约束

- 整体架构由本人最终审定；新增模块须先说明职责、接口和验收条件。
- 不重复实现已有能力；后续只审核引入明确许可、通过安全审查及测试的有效代码。
- 数据源授权、来源时间及缺失状态必须真实可追溯，不编造数据。
- 不产生新增费用，不提交凭据、私密配置或实际交易数据。
- 本人掌控正式发布及部署权限；代码提交不等于发布授权。
