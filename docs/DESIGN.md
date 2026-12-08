# 鲜活酸面团菌种召回与冷链检疫联动系统设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（鲜活微生物菌种多路召回与履约安全联动）
- 工程定位：基于 Python 3.11 纯标准库构建的菌种检索排序与冷链检疫决策后端，覆盖请求解析、三路校准召回、热力与检疫门禁、IPS 去偏精排、配额守恒分配、SQLite WAL 策略版本控制及防篡改台账。
- 目标场景：烘焙工坊主厨及冷链调度员按目标风味、乳酸菌/酵母比、水合度及目的地干冰配置检索鲜活老面菌种，实时阻断超温失活或检疫禁发目的地并保证发运配额严格守恒。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `starter_req_lexer` | 请求清洗、NFKC 与字符偏移保留、比例/时效/干冰解析 | `CLI recall` / `POST /api/starter/recall` | `src/sourdough_starter_recall/starter_req_lexer/` | `tests/test_starter_req_lexer.py` |
| `ferment_depot_recall` | 风味词项/发酵曲线向量/活跃仓三路召回及 Z-Score+RRF 融合 | `POST /api/starter/recall` | `src/sourdough_starter_recall/ferment_depot_recall/` | `tests/test_ferment_depot_recall.py` |
| `dryice_permit_gate` | 干冰热力保活估算、UTC 半开检疫窗 `[start, end)` 与重叠检出 | `POST /api/starter/permit-check` | `src/sourdough_starter_recall/dryice_permit_gate/` | `tests/test_dryice_permit_gate.py` |
| `yeast_ips_ranker` | IPS 曝光纠偏、极值平移 LogSumExp/Softmax 与批不变推理 | `POST /api/starter/recall` | `src/sourdough_starter_recall/yeast_ips_ranker/` | `tests/test_yeast_ips_ranker.py` |
| `jar_quota_alloc` | 带上下限约束的 Hamilton 最大余额法菌种瓶配额分配 | `POST /api/starter/quota` | `src/sourdough_starter_recall/jar_quota_alloc/` | `tests/test_jar_quota_alloc.py` |
| `starter_policy_vault` | SQLite WAL `BEGIN IMMEDIATE` 策略发版/回滚与缓存失效广播 | `CLI policy` / `POST /api/policy/publish` | `src/sourdough_starter_recall/starter_policy_vault/` | `tests/test_starter_policy_vault.py` |
| `crumb_audit_ledger` | SHA-256 哈希链审计日志、`config_hash` 缓存与原子 JSON 导出 | `GET /api/ledger/chain` | `src/sourdough_starter_recall/crumb_audit_ledger/` | `tests/test_crumb_audit_ledger.py` |
| `starter_eval_suite` | Recall@k、MRR、NDCG@k 计算与空相关集/全负例分桶隔离 | `CLI eval` / `POST /api/eval/suite` | `src/sourdough_starter_recall/starter_eval_suite/` | `tests/test_starter_eval_suite.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 三路召回分值量纲相差数个数量级 | 直接线性求和导致单路高分垄断融合排序 | 采用 Welford 单趟 Z-Score 标准化与 RRF 秩融合，单路常数倍放缩不改相对排序 | `src/sourdough_starter_recall/ferment_depot_recall/service.py` | `tests/test_ferment_depot_recall.py` |
| 混用时区与相邻/重叠检疫生效窗口 | 边界时刻重复命中或两规则冲突结果飘忽 | 统一归一为 UTC 半开区间 `[start, end)`，载入期检测同域重叠窗并立即报错 | `src/sourdough_starter_recall/dryice_permit_gate/service.py` | `tests/test_dryice_permit_gate.py` |
| 极端大值或极小值 Logits（`±500`） | `math.exp` 直接溢出引发 `OverflowError` 或 `NaN` | 计算局部最大值 `m = max(scaled)` 平移后再指数求和，与高精度 Decimal 对齐 | `src/sourdough_starter_recall/yeast_ips_ranker/service.py` | `tests/test_yeast_ips_ranker.py` |
| 混长短候选序列拼批推理 | 补齐占位项渗入均值、极值或归一化分母 | 每条样本严格按有效掩码切片后独立完成极值平移与 Softmax，保证与单条结果一致 | `src/sourdough_starter_recall/yeast_ips_ranker/service.py` | `tests/test_yeast_ips_ranker.py` |
| 菌种瓶整数配额四舍五入尾差 | 各风味槽位取整后总瓶数多出或少于可用库存 | 使用高精度 `Decimal` 计算精确配额并执行带容量上限的 Hamilton 最大余额法 | `src/sourdough_starter_recall/jar_quota_alloc/service.py` | `tests/test_jar_quota_alloc.py` |
| 并发发版与策略变更后下游缓存陈旧 | 陈旧版本覆盖新策略或门禁/排序/台账继续读取旧规则 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version`，提交后同步广播新 `config_hash` 失效三处缓存 | `src/sourdough_starter_recall/starter_policy_vault/service.py` | `tests/test_starter_policy_vault.py` |
| 空相关文档集与全负样本评测桶 | 分母为零导致崩溃或混入平均指标失真 | 显式划入 `EMPTY_RELEVANT_SET` 与 `ALL_NEGATIVE_BUCKET` 独立统计并安全避开零分母 | `src/sourdough_starter_recall/starter_eval_suite/service.py` | `tests/test_starter_eval_suite.py` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`starter_wal_db.py` 强制所有策略变更经过 `BEGIN IMMEDIATE` 事务，拒绝不匹配 `active_version` 的提交；每次提交生成确定性 `config_hash` 并广播失效 `dryice_permit_gate`、`yeast_ips_ranker` 与 `crumb_audit_ledger` 缓存。
- **配额守恒与链式不可篡改**：任意非负瓶数分配后严格校验 `sum(allocated_jars) == effective_target_jars`；每条调度台账通过前序 `prev_hash` 与载荷摘要计算 SHA-256 链接，支持全链验真与 `fsync + os.replace` 原子导出。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方机器学习包或外部网络服务。
- 当前菌种库与保活仓拓扑由 `configs/starter_depot_seed.json` 与 `configs/coldchain_policy.json` 提供，支持通过 CLI 或 HTTP API 热更新策略版本。
