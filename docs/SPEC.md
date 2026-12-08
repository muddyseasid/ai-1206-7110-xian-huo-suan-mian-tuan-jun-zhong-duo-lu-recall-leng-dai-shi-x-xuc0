# 接口与数值契约规范 (`SPEC.md`)

## 1. 请求词法与发酵向量契约 (`starter_req_lexer`)
- 输入文本先去除 `\ufeff`、零宽字符并执行 Unicode `NFKC` 归一化，同时保留每个规范词元在原始字符串中的 `[char_start, char_end)` 字符区间。
- 目的地统一转换为大写标准编码（如 `CN-SH`, `JP-TYO`, `EU-FR`, `US-CA`, `AU-SYD`, `NZ-AKL`），所有时间戳统一解析为 UTC aware `datetime`。
- 6 维发酵曲线特征向量：
  $$\mathbf{v} = \big[\text{clip}(\tfrac{\log_{10}(\text{ratio})}{2.5}),\; \text{clip}(\tfrac{\text{hydration}-45}{85}),\; b_{\text{acetic}},\; b_{\text{lactic}},\; f_{\text{temp}},\; f_{\text{complex}}\big] \in [0, 1.5]^6$$

## 2. 三路召回与尺度不变融合契约 (`ferment_depot_recall`)
- 词项路 $s_{\text{term}}$：BM25 风格逆文档频率加权匹配分数；
- 向量路 $s_{\text{vec}}$：6 维发酵目标向量与菌种曲线向量的余弦相似度，零范数安全返回 `0.0`；
- 保活仓路 $s_{\text{depot}}$：结合活菌数对数 $\log_{10}(\text{CFU})$、批次新鲜度衰减 $\exp(-t_{\text{age}}/36)$ 与航程邻近衰减 $\exp(-t_{\text{transit}}/48)$。
- 校准融合：
  - Welford 单趟计算均值 $\mu$ 与总体标准差 $\sigma$，当 $\sigma \le 10^{-12}$ 时输出全 `0.0`；
  - 倒数秩融合 $\text{RRF}(i) = \sum_{c=1}^3 \frac{w_c}{k + r_{c}(i)}$。
  - 任意单路原始分乘以正尺度常数 $\alpha > 0$，融合后相对排序保持严格不变。

## 3. 冷链热力窗与半开检疫区间契约 (`dryice_permit_gate`)
- 干冰保温时长：$H_{\text{hold}} = \max\big(0,\, H_{\text{base}} + H_{\text{per\_kg}} \cdot m_{\text{ice}} - \max(0, T_{\text{amb}} - T_{\text{ref}}) \cdot p_T\big)$。
- 检疫窗口严格采用 UTC 半开区间 $[t_{\text{start}}, t_{\text{end}})$，满足 $t_{\text{start}} \le t_{\text{req}} < t_{\text{end}}$ 时命中；同域 `(destination_code, strain_family)` 内若存在任意两条规则满足 $a_{\text{start}} < b_{\text{end}} \land b_{\text{start}} < a_{\text{end}}$，判定重叠并拒绝载入。

## 4. IPS 纠偏与极值平移 Softmax 契约 (`yeast_ips_ranker`)
- 曝光倾向度 $p(\text{pos}) = \max(p_{\min}, \text{pos}^{-\eta})$，截断 IPS 权重 $w_{\text{ips}} = \min(w_{\max}, 1 / p(\text{pos}))$。
- 平移 LogSumExp 与 Softmax：设 $z_j = \text{logit}_j / \tau$，$m = \max_j z_j$，则
  $$\text{LSE} = m + \ln \sum_j e^{z_j - m},\quad P_j = \frac{e^{z_j - m}}{\sum_k e^{z_k - m}}$$
  对于 $\pm 500$ 量级输入，相对 80 位精度 `Decimal` 参考值最大绝对误差 `< 1e-6`。
- 批不变性约束：对任意带有 `valid_mask` 的混长短批输入，逐条严格按有效掩码切片计算，`batch=1` 与 `batch=N` 非掩码元素概率误差 `< 1e-6`。

## 5. 最大余额法配额守恒契约 (`jar_quota_alloc`)
- 使用 40 位精度 `Decimal` 计算各槽位精确份额，先满足 `min_jars` 再通过带 `max_jars` 水位重分配的 Hamilton 最大余额法分配剩余瓶数，保障 $\sum_j q_j = \min(Q_{\text{req}}, \sum_j \text{max\_jars}_j)$。

## 6. 策略乐观锁、审计链与评测分桶契约
- `starter_policy_vault`：`BEGIN IMMEDIATE` 事务核验 `expected_version == active_version`，不匹配抛出 `OptimisticVersionConflictError`（HTTP 409）。
- `crumb_audit_ledger`：每条记录计算 `SHA-256(seq_no|prev_hash|config_hash|event_type|request_id|verdict|payload_digest|recorded_at_utc)`，导出采用临时文件 `flush + os.fsync + os.replace`。
- `starter_eval_suite`：`Recall@k`、`MRR`、`NDCG@k` 显式区分 `EVALUATED`、`EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS`、`ALL_NEGATIVE_BUCKET` 四种分桶，空相关集不进入分母。

## 7. 发版联动拦截清单与切版一致性契约 (`release_interception`)
- **跨作用域冲突拒绝发版**：同一 `destination_code` 下，若存在 `strain_family="*"` 且 `verdict="QUARANTINE_EMBARGO"` 的通配禁运规则，与任一具体菌种（`strain_family != "*"`）且 `verdict="PERMIT_ALLOWED"` 的单菌放行规则满足半开区间重叠 `a.start < b.end ∧ b.start < a.end`，`validate_policy_payload` 与 `DryicePermitGateService.load_policy` 均抛出 `WildcardReleaseOverlapError`（`ValueError` 子类，HTTP 400），事务不提交、`active_version` 不变。相邻半开区间（端点相接）不冲突。
- **规则世代钉选（不得混规）**：每次召回批次在评估前取得不可变 `RulePin(epoch=policy_version, config_hash, payload)`，由该世代独立编译的 `DryicePermitGateService` 评估；清单内每个 `InterceptionItem` 必须携带相同的 `policy_version` 与 `config_hash`，`InterceptionManifest.rules_consistent` 与 `verify_manifest` 以集合大小 ≤ 1 强制校验。
- **可核对清单**：清单对规范化 JSON（`sort_keys, separators=(",",":"), ensure_ascii=False`）计算 `manifest_digest = SHA-256(...)`，每个条目另有 `item_digest`；`GET /api/interception/lists/{id}/verify` 重算摘要并报告 `MANIFEST_DIGEST_MISMATCH` / `ITEM_DIGEST_MISMATCH` / `MIXED_RULE_GENERATIONS` / `LIST_INVALIDATED_BY_LATER_POLICY_TRANSITION`。
- **在途查询裁决**：`begin_in_flight` 以当前世代登记 `InFlightQueryLease`（含目的地、菌种集合、固定 `request_time`）。每次发版/回滚广播触发 `handle_policy_transition`，对每条 `RUNNING` 租约比较钉选版本与新版本在其作用域时刻的有效投影 `(matched_rule_id, verdict)`：全部一致 → `CONTINUE_PINNED_RULES / SCOPE_UNCHANGED`，允许旧钉结果完成，清单以 `activation_mode=RETAINED_PIN_EQUIVALENT` 在当前纪元激活、`effective_at_utc=完成时刻`；任一作用域投影变化 → `RE_EVALUATE_UNDER_NEW_RULES / SCOPE_CHANGED`，旧结果不得生效，`complete_in_flight` 自动按当前世代重建清单（`REEVALUATED_AFTER_CUTOVER`）。
- **纪元失效（内容相同也失效）**：清单有效性锚定单调 `epoch`（即单调递增的策略修订版本；回滚也提交新版本，例如 v1 内容回滚为 v3 且 `config_hash` 与 v1 相同）。任何 `publish_policy` / `rollback_policy` 成功提交后的广播都会把全部 `ACTIVE` 清单置为 `INVALIDATED`，记录 `invalidated_by_epoch` 与 `invalidation_reason=POLICY_PUBLISH|POLICY_ROLLBACK`；即使恢复到与历史完全相同的规则（相同 `config_hash`），旧清单仍保持失效，新清单获得新 `list_id` 与新 `epoch`。
- **审计联动**：清单签发追加 `INTERCEPTION_MANIFEST_ISSUED` 哈希链事件，切版失效追加 `INTERCEPTION_LISTS_INVALIDATED`（含失效清单 id 与全部租约裁决）。
