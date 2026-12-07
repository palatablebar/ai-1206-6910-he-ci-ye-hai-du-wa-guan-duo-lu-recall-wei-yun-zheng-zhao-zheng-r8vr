# 核磁液氦杜瓦罐多路召回与危运证照及蒸发限运联动 规格契约

## 1. 数据结构与字段契约

### 1.1 医院补液请求 (`RawDewarRequest` -> `ParsedDewarRequest`)
- `request_id`: 非空字符串，去除首尾空白及 UTF-8 BOM。
- `hospital_code`: 保留前导零的纯字符串标识（如 `"00412"`），禁止转整数。
- `volume_raw` / `volume_unit`: 支持 `"L"` / `"liter"` / `"升"` / `"m3"` / `"ml"` / `"gal"`，解析后统一折算为 `volume_liters: float`（严格 `> 0` 且有限）。
- `connector_raw`: 规范化至标准集合 `{CGA-580, KF-25, KF-40, VCR-1/2, SWG-1/4}`。
- `purity_raw`: 支持 `"5N"` (`99.999%`)、`"5.5N"` (`99.9995%`)、`"6N"` (`99.9999%`)、百分数或 `ppm`（`100.0 - ppm / 10000.0`），医院超导磁体补液下限默认为 `99.995%`。
- 空值哨兵清单：`""`, `"-"`, `"--"`, `"N/A"`, `"NA"`, `"NONE"`, `"NULL"`, `"UNKNOWN"`, `"UNSET"`, `"未知"`, `"空"`, `"无"`, `"待定"`。命中任意哨兵的必填字段不得回退为 `0`，必须转入 `RejectedDewarRequest` 并附带 `ERR_NULL_SENTINEL`。

### 1.2 杜瓦罐候选实体 (`DewarVesselSpec`)
- `dewar_id`: 唯一容器编号。
- `depot_id` / `region_code`: 所属液氦冷站与电网/区域代码。
- `thermal_vector`: 5 维绝热性能特征向量 `[vacuum_retention, mli_shield_index, neck_heat_leak_inv, valve_seal_score, hold_pressure_stability]`。
- `daily_boiloff_pct`: 日蒸发损耗率（百分比，如 `0.28` 表示 `0.28%/day`）。
- `permit_windows`: 危运证照时间段列表 `[valid_from_utc, valid_until_utc)`，支持 `Z` 与 `+HH:MM` / `-HH:MM` 时区偏移，统一转 UTC 比较。

## 2. 核心数学公式与数值容限

1. **Welford 稳健 Z-Score 与 RRF 融合**：
   - 各路方差使用单趟中心化累计 $M_2$ 计算，$\sigma_c = \sqrt{\max(M_2 / n, 0) + \varepsilon}$，其中 $\varepsilon = 10^{-12}$，当所有候选在该路分数完全一致时输出 $z = 0.0$。
   - Reciprocal Rank Fusion：$S_{\text{rrf}}(d) = \sum_{c \in \{1,2,3\}} \frac{w_c}{k_{\text{rrf}} + \text{rank}_c(d)}$，默认 $k_{\text{rrf}} = 60$。
2. **有界 IPS 逆倾向去偏**：
   - 位置倾向度 $p(\text{pos}) = \max\left(p_{\min}, \frac{1}{1 + \gamma \ln(1 + \max(0, \text{pos}-1))}\right)$，逆倾向权重 $w_{\text{ips}} = \frac{1}{p(\text{pos})}$。
3. **平移 LogSumExp 校准**：
   - 对温度缩放后的分数向量 $z_i = \text{logit}_i / T$，设 $m = \max_j z_j$，则 $\text{LSE}(z) = m + \ln \sum_j \exp(z_j - m)$，$P_i = \exp(z_i - \text{LSE}(z))$。
   - 数值容限：相对 80 位精度 `Decimal` 参考实现，最大绝对误差 `atol < 1e-9`。
4. **批不变性约束**：
   - 排序模型推理阶段固定采用预置参考均值与标准差，不从当前输入批次动态估计均值或方差；`valid_mask = False` 槽位不参与任何归约运算。
   - 单条独立推理与含任意数量填充掩码槽位的拼批推理，同一有效候选的评分绝对误差 `< 1e-12`。
5. **最大余额法配额守恒**：
   - 设可调拨总罐数为 $Q$，医院 $i$ 上限为 $U_i$，有效目标总量 $Q^* = \min(Q, \sum_i U_i)$。
   - 分配结果满足 $\sum_i a_i = Q^*$ 且对每家医院 $0 \le a_i \le U_i$。

## 3. 退化原因码表

| 原因码 | 触发模块 | 含义 |
|---|---|---|
| `ERR_NULL_SENTINEL` | `dewar_req_lexer` | 必填字段包含空值哨兵字符串 |
| `ERR_INVALID_VOLUME` | `dewar_req_lexer` | 容积非正数、溢出或格式无法解析 |
| `ERR_UNKNOWN_UNIT` | `dewar_req_lexer` | 容积单位不在受控换算表中 |
| `ERR_LOW_PURITY` | `dewar_req_lexer` | 氦气纯度低于医院超导磁体要求 |
| `PERMIT_EXPIRED_BOUNDARY` | `hazmat_permit_gate` | 核验时间等于或晚于半开区间右端点 |
| `PERMIT_NOT_YET_ACTIVE` | `hazmat_permit_gate` | 核验时间早于证照生效起始时间 |
| `PERMIT_WINDOW_OVERLAP` | `hazmat_permit_gate` | 同一容器或承运商存在重叠有效证照窗口 |
| `BOILOFF_EXCEEDED` | `hazmat_permit_gate` | 容器日蒸发率超过生效策略限运阈值 |
| `STALE_POLICY_VERSION` | `hazmat_policy_vault` | 乐观锁期望版本号与当前生效版本不一致 |
| `EMPTY_HITS` / `NO_RELEVANT_GT` / `EMPTY_BOTH` | `dewar_eval_suite` | 离线评测空检索集或零正样本切片标识 |
