# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 归因与训练批动作

- `correct-signal`：以 `expected_fingerprint`（旧载荷哈希）做比较交换来更正已入账
  驻足，随后把涉及的访客-摊位整组标记为重算。指纹过期返回 409 `fingerprint_changed`。
- `issue-training-batch`：按一组曝光决策当前的归属 basis 快照标签。批号是自然键，
  同批号重试返回原批（`inserted=false`），不新增批次；整组未封口返回 409。
  重算后再次发批会自动作废受影响的未签收批；带 `replacement_of` 时把指定的已签收
  批标记为 `superseded` 并回链新批，原件保留。
- `sign-training-batch`：签收批次，幂等；对 `void`/`superseded` 批次签收返回 409。
- `inspect-training-batch` / `list-training-batches`：回读批次当时的标签、证据事件、
  归属 basis 版本与目录/策略依据。
