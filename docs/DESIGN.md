# 核磁液氦杜瓦罐多路召回与危运证照及蒸发限运联动 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：纯 Python 3.11 标准库与 SQLite WAL 驱动的医院 MRI 液氦杜瓦罐多路召回、危化品运输证照半开窗核验、IPS 位置去偏精排、急诊配额守恒分配与审计归档服务。
- 目标场景：医院影像科设备主管与区域低温储运调度员提交液氦补液请求后，系统从区域冷站筛出候选杜瓦罐，隔离无证、证照重叠或日蒸发率超标容器，对合规池执行去偏排序与急诊配额分配，并形成可校验的放行与禁发隔离台账。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `dewar_req_lexer` | 容积/接头/纯度解析、空值哨兵拦截与前导零保留 | `CLI parse-req` / `POST /api/lexer/parse` | `src/helium_dewar_recall/dewar_req_lexer/` | `tests/test_dewar_req_lexer.py` |
| `cryo_depot_recall` | 库存倒排/绝热向量/区域冷站三路召回、Z-Score 校准与 RRF 融合 | `POST /api/recall/search` | `src/helium_dewar_recall/cryo_depot_recall/` | `tests/test_cryo_depot_recall.py` |
| `hazmat_permit_gate` | UTC 半开窗 `[start, end)` 证照核验、重叠冲突检查与蒸发限运拦截 | `POST /api/gate/inspect` | `src/helium_dewar_recall/hazmat_permit_gate/` | `tests/test_hazmat_permit_gate.py` |
| `boiloff_ips_ranker` | 有界 IPS 逆倾向纠偏、平移 LogSumExp 校准与批不变性评分 | `POST /api/rank/ips` | `src/helium_dewar_recall/boiloff_ips_ranker/` | `tests/test_boiloff_ips_ranker.py` |
| `vessel_quota_alloc` | 急诊等级加权最大余额法供氦配额分配与总量守恒校验 | `POST /api/quota/allocate` | `src/helium_dewar_recall/vessel_quota_alloc/` | `tests/test_vessel_quota_alloc.py` |
| `hazmat_policy_vault` | 危运策略换版、SQLite WAL `BEGIN IMMEDIATE` 乐观锁与 `config_hash` 失效广播 | `CLI publish-policy` / `POST /api/policy/publish` | `src/helium_dewar_recall/hazmat_policy_vault/` | `tests/test_hazmat_policy_vault.py` |
| `helium_audit_ledger` | SHA-256 哈希链放行与隔离台账记录及 `os.replace` 原子 JSON 导出 | `CLI export-ledger` / `POST /api/ledger/export` | `src/helium_dewar_recall/helium_audit_ledger/` | `tests/test_helium_audit_ledger.py` |
| `dewar_eval_suite` | Recall@K / Precision@K / MRR / 拦截 F1 离线评测与空切片安全聚合 | `CLI eval` / `POST /api/eval/benchmark` | `src/helium_dewar_recall/dewar_eval_suite/` | `tests/test_dewar_eval_suite.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 多路原始分数尺度差异悬殊与曝光位置偏置 | 倒排得分量级压倒向量余弦分数，热门高频罐长期霸榜 | 先做 Welford 稳健 Z-Score 标准化与 RRF 秩融合，再以有界 `log1p` IPS 纠偏 | `src/helium_dewar_recall/cryo_depot_recall/service.py` | `tests/test_cryo_depot_recall.py::TestCryoDepotRecall::test_scale_invariance_under_channel_multiplier` |
| 危运证照多时区混写与边界到期时刻请求 | `<= end` 放行已过期证照或时区换算偏差导致无证发运 | 统一转换为 UTC 后执行严格左闭右开 `[start, end)` 判定并扫描区间重叠 | `src/helium_dewar_recall/hazmat_permit_gate/service.py` | `tests/test_hazmat_permit_gate.py::TestHazmatPermitGate::test_half_open_utc_boundary_and_timezone_norm` |
| 同承运商证照撞窗而候选池只召回部分罐 | 只在召回罐内查重会漏掉未召回罐上的嵌套/跨罐重叠窗口，撞窗证照被误用 | 承运商级审计覆盖全部在册罐（含未召回），撞窗证照整体停用，保留干净证照的罐仍可放行 | `src/helium_dewar_recall/hazmat_permit_gate/service.py` | `tests/test_permit_collision_disposition.py::TestPermitCollisionAuditAndDisposition::test_collision_audit_covers_non_recalled_vessels` |
| 医院急单遇撞窗，备选证照临近到期 | 一律换承运商可能白备一趟车，一律暂缓又延误急单 | 结合急诊等级与备选证照剩余有效期：紧急且余量充足才换承运商，否则暂缓并标注风险，处置与实际用证落台账 | `src/helium_dewar_recall/hazmat_permit_gate/service.py`、`src/helium_dewar_recall/service_bus.py` | `tests/test_permit_collision_disposition.py::TestPermitCollisionAuditAndDisposition::test_urgent_order_switches_to_healthy_alternative` |
| 极端蒸发率特征或超限 Logits 输入排序模型 | 直接求 `exp(x)` 引发上溢 `inf`/`nan` 或下溢全零 | 采用减局部极值平移 LogSumExp 与温度缩放，并对齐 80 位 `Decimal` 基线 | `src/helium_dewar_recall/boiloff_ips_ranker/service.py` | `tests/test_boiloff_ips_ranker.py::TestBoiloffIpsRanker::test_extreme_logits_shifted_logsumexp` |
| 单条调度请求与带填充掩码批次推理对比 | 批内动态均值方差或填充槽位污染有效候选罐得分 | 推理阶段锁定预置参考均值/标准差，严格按 `valid_mask` 隔离无效槽位 | `src/helium_dewar_recall/boiloff_ips_ranker/service.py` | `tests/test_boiloff_ips_ranker.py::TestBoiloffIpsRanker::test_batch_invariance_with_masked_padding` |
| 医院急诊补液总罐数整数配额分摊 | 各自四舍五入后总罐数超出或少于可用冷站库存 | 基于 `Decimal` 向下取整后按最大余额及急诊优先级分配余数并校验守恒 | `src/helium_dewar_recall/vessel_quota_alloc/service.py` | `tests/test_vessel_quota_alloc.py::TestVesselQuotaAlloc::test_largest_remainder_strict_conservation` |
| 危运阈值并发换版与下游缓存同步 | 陈旧版本写覆盖新策略，或下游模块继续使用旧版阈值缓存 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version`，提交后用新 `config_hash` 广播失效 | `src/helium_dewar_recall/hazmat_policy_vault/service.py` | `tests/test_hazmat_policy_vault.py::TestHazmatPolicyVault::test_stale_version_rejected_and_hash_broadcast` |
| 离线评测遇到空召回或无正样本真值查询 | 直接除以 `len(relevant)` 或 `2*tp+fp+fn` 触发除零中断 | 显式划分 `EVAL_OK` / `EMPTY_HITS` / `NO_RELEVANT_GT` / `EMPTY_BOTH` 并单独统计分母 | `src/helium_dewar_recall/dewar_eval_suite/service.py` | `tests/test_dewar_eval_suite.py::TestDewarEvalSuite::test_empty_hits_and_zero_positives_safe` |

## 4. 核心一致性与工程不变式
- **模块依赖有向无环**：8 个业务子包彼此保持物理目录隔离，仅经顶层 `service_bus.py` 编排或公开契约文件衔接，不出现循环导入或跨包穿透私有实现。
- **版本单调与配置指纹一致**：策略版本号在 SQLite WAL 中严格单调递增，`config_hash` 一旦变更，仓储同时刷新 `module_cache_epoch` 并触发 `hazmat_permit_gate`、`boiloff_ips_ranker` 与 `helium_audit_ledger` 内存缓存失效。
- **配额守恒与台账防篡改**：供氦分配总罐数严格等于可调拨供给上限与医院需求上限较小值；审计台账采用 SHA-256 前后哈希链与 `os.replace` 原子 JSON 落盘。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库单机离线实现，不依赖外部向量数据库、消息中间件或联网装包。
- 已知非目标范围：未对接实体公路危运 GPS 车载终端实时遥测与医院 HIS 实时工单回调接口，当前通过 JSON 载荷、CLI 命令与本地 HTTP API 完成端到端调度与核算。
