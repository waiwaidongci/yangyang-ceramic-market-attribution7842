# 陶器集市摊位驻足事件操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-catalog` | revision, created |
| 2 | `stage-policy` | revision |
| 3 | `publish-catalog` | generation |
| 4 | `publish-policy` | generation |
| 5 | `stage-catalog` | revision, created |
| 6 | `publish-policy` | HTTP 409 |
| 7 | `sample-stall-exposure` | count, label_until |
| 8 | `record-signal` | HTTP 422 |
| 9 | `record-signal` | inserted |
| 10 | `export-stall-training-labels` | label_status |
| 11 | `close-signal-window` | advanced |
| 12 | `record-signal` | HTTP 409 |
| 13 | `close-signal-window` | advanced |
| 14 | `export-stall-training-labels` | label_status, closed_before |
| 15 | `inspect-sample-cohort` | counts |

## 重叠窗归属与训练批生命周期

更完整的规则演示在独立夹具 `fixtures/attribution-demo.json`，运行：

```sh
python3 -m service --db state/attribution.sqlite3 \
  demo --scenario fixtures/attribution-demo.json
```

它构造同一访客在同一摊位的两个重叠曝光窗（sample-1 在 t=100、sample-2 在
t=200，窗口区间重叠），并让一个达标驻足同时落入两窗：

| 步骤 | 动作 | 说明 |
| --- | --- | --- |
| 1–4 | 目录/策略发布 | repeat_minutes 取最小以保留同摊位重叠窗 |
| 5–6 | 两次 `sample-stall-exposure` | 同访客同摊位的重叠窗进入同一归属组 |
| 7 | `record-signal` | 一个达标驻足同时落在两窗内 |
| 8–9 | 双侧 `close-signal-window` | 整组窗口全部封口后才允许匹配 |
| 10–11 | `export-stall-training-labels` | 驻足只归一个窗，平局判给较晚曝光的 sample-2 |
| 12–13 | `issue-training-batch` 同批号重试 | 第二次 `inserted=false`，不新增批次 |
| 14–15 | 再发批并 `sign-training-batch` | 得到一份已签收批 |
| 16 | `correct-signal` | 以旧指纹做比较交换，把时长降到门槛以下 |
| 17 | `issue-training-batch`（撤旧补新） | `replacement_of` 指向已签收批 |
| 18 | 检查未签收旧批 | 状态变为 `void`，标签作废 |
| 19 | 检查已签收旧批 | 状态变为 `superseded`、`replaced_by` 回链新批，原件仍可读 |
| 20–21 | 检查替代批与批次列表 | 新批按新 basis 输出全负标签 |

第 16 步的 `expected_fingerprint` 是第 7 步入账驻足的载荷指纹，可先运行到该步
之前，再用 `signal-export` 回读事件并按相同的稳定哈希（sha256，键排序的紧凑
JSON）计算。更正使整组归属升一个 basis 版本：未签收批在下次发批时自动作废，
已签收批保留签收当时的标签与依据，只通过替代批成批撤旧补新。
