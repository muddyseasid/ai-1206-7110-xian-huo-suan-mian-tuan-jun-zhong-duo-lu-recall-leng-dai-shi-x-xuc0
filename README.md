> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 鲜活酸面团菌种多路召回与冷袋时效及检疫禁发联动引擎 (`sourdough_starter_recall`)

Python 3.11 纯标准库后端引擎，面向烘焙工坊与冷链发运调度场景，整合菌种请求词法解析、三路多模态发酵召回融合、干冰冷袋热力窗与跨境半开检疫禁发门禁、逆倾向加权（IPS）去偏批不变排序、最大余额法菌种瓶配额分配、SQLite WAL 乐观锁策略仓库、SHA-256 哈希链审计台账以及离线检索评估套件。

## 快速运行（零第三方依赖）

```bash
# 运行完整 unittest 测试套件
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行端到端标准演示与脏数据退化场景
PYTHONPATH=src python3 -m sourdough_starter_recall.cli demo
PYTHONPATH=src python3 -m sourdough_starter_recall.cli degraded

# 执行单条召回与离线评估
PYTHONPATH=src python3 -m sourdough_starter_recall.cli recall \
  --query "黑麦 酸香 100:1 水合100% 冷链48h 干冰3kg" \
  --dest CN-SH --jars 10
PYTHONPATH=src python3 -m sourdough_starter_recall.cli eval --k 3

# 发版联动多路召回，输出可核对的拦截清单（含摘要验真与在途切版裁决）
PYTHONPATH=src python3 -m sourdough_starter_recall.cli intercept \
  --batch sample_data/interception_batch.json
```

## 容器启动（Docker Compose）

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19610/healthz
curl -s http://127.0.0.1:19610/routes
```

## 模块目录结构

- `src/sourdough_starter_recall/starter_req_lexer/`：菌种风味、乳酸菌/酵母比、冷链时长、干冰克重与目的地 UTC 解析器。
- `src/sourdough_starter_recall/ferment_depot_recall/`：风味词项、发酵曲线向量与保活仓活性三路召回，Welford Z-Score 与 RRF 秩融合。
- `src/sourdough_starter_recall/dryice_permit_gate/`：干冰保温时长评估与 UTC 半开检疫有效期 `[start, end)` 重叠检查及门禁。
- `src/sourdough_starter_recall/yeast_ips_ranker/`：IPS 位置偏置纠偏、极值平移 LogSumExp/Softmax 与混长短批不变性排序。
- `src/sourdough_starter_recall/jar_quota_alloc/`：带上下限约束的 Hamilton 最大余额法菌种瓶配额分配器。
- `src/sourdough_starter_recall/starter_policy_vault/`：基于 SQLite WAL `BEGIN IMMEDIATE` 的冷链检疫策略乐观锁发版、回滚与下游缓存失效广播。
- `src/sourdough_starter_recall/release_interception/`：发版联动多路召回的拦截清单编排器——按不可变规则世代（单调 `policy_version` + `config_hash`）钉选评估，产出带 SHA-256 摘要、可独立验真的 `InterceptionManifest`；切版时逐在途查询比对新旧检疫投影，系统裁决 `CONTINUE_PINNED_RULES`（范围等价，完成即生效）或 `RE_EVALUATE_UNDER_NEW_RULES`（范围变动，按新版重建）；每次发版/回滚推进清单纪元并立即作废全部既有清单（即使恢复为同一规则内容）。发版校验同时拒绝「目的地通配禁运 `*` 与单菌放行 `PERMIT_ALLOWED` 时段重叠」。
- `src/sourdough_starter_recall/crumb_audit_ledger/`：绑定 `config_hash` 缓存的 SHA-256 哈希链审计日志与 `fsync + os.replace` 原子 JSON 导出。
- `src/sourdough_starter_recall/starter_eval_suite/`：Recall@k、MRR、NDCG@k 离线评测器（安全分桶处理空相关集与全负样本）。

## HTTP API 路由

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/healthz` | 服务存活检查与当前激活 `config_hash` |
| `GET` | `/routes` | 接口清单目录 |
| `POST` | `/api/starter/recall` | 鲜活菌种多路召回、检疫门禁、IPS 排序与配额联动 |
| `POST` | `/api/starter/permit-check` | 干冰热力窗与半开检疫有效期独立核验 |
| `POST` | `/api/starter/quota` | 最大余额法发酵罐/菌种瓶配额分配 |
| `GET` | `/api/policy/state` | 查询当前冷链检疫策略版本与缓存广播历史 |
| `POST` | `/api/policy/publish` | 乐观锁发布新策略版本（拒绝通配禁运×单菌放行时段重叠） |
| `POST` | `/api/policy/rollback` | 回滚至指定历史策略版本并广播下游缓存失效 |
| `POST` | `/api/release/interception/recall` | 多路召回按单一规则世代评估，返回带摘要的拦截清单与验真报告 |
| `POST` | `/api/release/publish-recall` | 发版后立即联动多路召回产出新版拦截清单，并返回切版裁决与清单失效明细 |
| `GET` | `/api/interception/lists` | 列出全部拦截清单及其纪元/状态 |
| `GET` | `/api/interception/lists/{list_id}` | 获取单份拦截清单与摘要/混规校验报告 |
| `GET` | `/api/interception/lists/{list_id}/verify` | 重算清单摘要并检查是否混用新旧规则 |
| `POST` | `/api/interception/queries/begin` | 登记在途召回查询并钉选规则世代 |
| `POST` | `/api/interception/queries/complete` | 按切版裁决完成在途查询（保留旧钉结果或按新版重建） |
| `POST` | `/api/interception/queries/abort` | 排空/中止在途查询，不产出清单 |
| `GET` | `/api/release/cutover/state` | 当前清单纪元、清单、在途租约与切版裁决历史 |
| `POST` | `/api/eval/suite` | 执行离线 Recall@k / MRR / NDCG@k 评测 |
| `GET` | `/api/ledger/chain` | 读取并校验证明链完整的 SHA-256 审计台账 |
