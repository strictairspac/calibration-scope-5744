# 衡湾检测站·量具证书覆盖检索

衡湾的区域量具服务台受理跨城市计量复校，依据量程端点、证书有效日期和预计交期选实验室。证书范围与临时停单统一进入询价候选生成。

交接结果为带有效证书、统一量纲覆盖余量和交期核验的送校实验室清单。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m app replay examples/replay.json
python3 -m app replay-ledger --limit 4
python3 -m unittest
```

正常样例首条结果为 `MB-East`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 询价回放台账

`replay` 把一批历史询价按顺序流式回放，并把每份可核对结果写入 SQLite 台账（`replay_records`，批次见 `replay_batches`，`replay_ledger` 为只读视图）。输入文件支持裸 JSON 数组、`{"queries": [...]}` 对象和 JSON Lines（每行一条询价，也接受 `{"query": {...}}` 包装），`-` 表示标准输入；5 万条输入不会整体读入内存。

- **等价量程归一**：端点按规范量纲换算到基本单位（压力 Pa、力 N），并用统一的纯十进制写法消除 `0.5 kPa` 与 `500 Pa`、`"19.0"` 与 `19000` 之类的指数/尾零差异。规范化后的询价指纹是台账去重键的一部分，候选排序、排除原因计数和 `minimum_margin` 文案在等价录入之间完全一致。
- **同代次重试不新增**：台账唯一约束为 `(generation, inquiry_key)`。同一询价在同一证书代次内重复回放（包括换单位、换大小写/分隔写法或整文件重跑）只保留第一条记录，后续命中计为 `reused`；已入账的历史行永不被改写或删除。
- **追到证书代次**：每条台账记录都带 `generation` 并外键到 `releases`，同时保存规范化询价、完整结果和结果摘要。`replay-verify <record_id>` 会用该代次不可变的 `release_documents` 快照重算并比对摘要；`replay-generation <generation>` 汇总代次台账。
- **并发不混代次**：回放开始时一次性固定当前发布代次、校验快照校验和并编译该代次证书；之后即使发布并切换 `live` 到新代次，本批每条记录仍只来自固定代次的快照，新旧证书不会混用。台账写入按千条分批并在写锁竞争时重试。
- **规模**：仅依赖标准库。5 万条 Pa/kPa 混合回放在样例目录上约 3 秒内完成（90 秒预算），回放进程峰值常驻内存约 31 MiB（64 MiB 预算）；证书目录更大时编译后的整数定点评估仍保持线性吞吐。

```sh
python3 -m app replay examples/replay.json --key replay-demo
python3 -m app replay-ledger --generation 1 --limit 20
python3 -m app replay-verify <record_id>
```

HTTP 侧对应 `POST /v1/replay`（小批量，受 1 MiB 请求体限制）、`GET /v1/replays` 与 `GET /v1/replays/<record_id>`。


## 业务流程

- 受理待校设备的项目和铭牌量程。
- 按规范量纲换算端点。
- 从设备目录、方法和历史实验室召回。
- 过滤证书覆盖空档和资质暂停。
- 签发临时资质暂停。
- 为采购输出剩余候选和交期。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19802，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  replay.py          询价回放：单位归一、流式输入、代次钉选与台账去重核对
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择（含回放用编译型整数定点引擎）
    workflow.py     业务变更校验及生成记录变更
    measurements.py  查询和写入共用的业务规则（单位换算与规范小数）
tests/               unittest 业务规则、并发、发布与端到端测试（含 test_replay.py）
examples/            正常查询、异常查询、上线操作 JSON 与 Pa/kPa 回放样例
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
