# 速查：事件、位置、CLI 与错误

本文件是 `references/spec.md` 的速查。字段语义、轮转和确认算法的完整定义以 `references/spec.md` 与 `SKILL.md` 为准。

## 1. 身份与位置

- `room`：一个目录，一份分段日志。可见性边界。
- `session`：事件产生所在线程的标签；不构成隔离。`@room` 只用于 system 事件。
- `participant` / `from`：发言身份。
- `reader`：独立消费进度身份，匹配 `^[a-z0-9][a-z0-9._-]{0,127}$`。一个 consumer session 重启后复用同一 reader，不得共享。
- `position`：`(segment, offset)`。offset 是段内字节偏移；封存段可等于文件长度，active 段不超过 `commit.offset`。
- `from_reader`：写出事件的 consumer session 的 reader id。
- 初始位置：`begin` = `(earliest_segment, 0)`；`end` = `(active_segment, commit.offset)`；指定位置为 `<segment>:<offset>`。

### 1.1 身份注册

- `identities.json` 记录用户身份、已登记 agent 及其 reader/session。agent id 同时是事件里的 participant id；默认用户身份为 `user`。
- `init --agent <agent>` 创建 room、用户身份和第一个 agent 身份；其他 agent 用 `join --agent <agent>` 登记；`identity list` 查看身份表。
- agent id、user id 和 reader id 都匹配 `^[a-z0-9][a-z0-9._-]{0,127}$`。默认 `reader=<agent>`、`session=<reader>`；同一 agent 可用不同 reader 建立多个会话。
- `init` 和 `join` 只登记身份，不创建 reader 游标；首次读取仍需按第 7 节带 `--start`。

## 2. 事件公共字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `v` | int | 固定为 1。 |
| `seq` | int | room 内已提交事件全局序号，从 1 开始，无空洞。 |
| `id` | string | 26 字符 Crockford Base32 ULID。 |
| `ts` | string | RFC 3339，带时区偏移，毫秒精度；不用于排序。 |
| `type` | string | `message`、`tool_call`、`tool_result`、`system`。 |
| `session` | string | 产生事件的 session；消息类不得为 `@room`。 |
| `from` | string | participant id；system 可用 `system`。 |
| `from_reader` | string | 写事件的 reader id。 |
| `meta` | object | 可选，自定义元数据。 |

事件序列化后为 UTF-8 JSON 单行，带 LF；单行字节数包含 LF，不超过 `event_max_bytes`。

## 3. message

| 字段 | 必填 | 说明 |
|---|---|---|
| `intent` | 是 | `context`（默认）、`request`、`result`。 |
| `to` | 否 | participant id 数组或 `*`；request 不得包含 `*`。 |
| `target_reader` | 否 | 仅 `intent=request` 可用；指定唯一执行 reader。 |
| `reply_to` | 否 | 关联事件 id；`intent=result` 时必填。 |
| `idempotency_key` | 否 | 仅 `intent=request` 可用的可选派发键；1–128 个 ASCII 字母、数字、点、下划线、冒号或连字符。 |
| `text` | 是 | UTF-8 文本。 |
| `text_format` | 否 | `markdown`（默认）或 `plain`；实现总是存储。 |
| `text_bytes` | 否 | 完整文本 UTF-8 字节数；存在 `blob` 时必填。 |
| `blob` | 否 | 完整文本的 blob 引用。 |

路由规则：

- request 必须指定 `target_reader`，或者 `to` 至少含一个具体 participant id。
- 有 `target_reader` 时只有该 reader 有执行义务；没有时，`to` 中各 participant 对应的 reader 都有义务。
- 同一 participant 可能对应多个 reader；要求恰好一个执行者时必须用 `target_reader`。
- `intent=result` 不得带 `target_reader`；`reply_to` 必须指向原 request 的事件 id。
- 同一 `(from_reader, reply_to)` 最多提交一条 result。重复提交返回既有结果和 `duplicate: true`。
- context、result、tool、system 和当前 reader 自己的非 request 事件都不是任务（回声）。
- 当前 reader 自己录入并指向自己的 request 是任务，通常用于记录人类分配的工作。

## 4. tool 和 system

- `tool_call`：`call_id`、`tool` 必填；`args` 或 `args_blob` 二选一。
- `tool_result`：`call_id`、`tool`、`status`（`ok`/`error`/`timeout`/`cancelled`）、`text` 必填；可选 `duration_ms`、`blob`、`text_bytes`。
- `system`：`event` 必填；可选 `text`、`data`。
- 这三类事件永不是任务，只作为上下文。

## 5. 文本、blob 与大输出

- 文本超过 `inline_max_bytes` 时写入 `blobs/<sha256>`；事件中的 `text` 是 `preview_bytes` 的合法 UTF-8 前缀，并带 `text_bytes` 和 `blob`。
- 无 `blob` 时 `text` 是全文；有 `blob` 时 `text` 是预览。
- `tool_call` 参数序列化后超过上限时写入 `args_blob`，事件中省略 `args`。
- blob 内容寻址、不可变；先持久化 blob，再提交引用它的事件。
- 读取完整内容使用宿主文件读取或：

```text
<python> scripts/chat.py blob --room <room> get --ref blobs/<sha256>
```

- blob 不轮转、不回收。

## 6. 状态文件和结果去重

`commit.json`：

```json
{"room_id":"<room-id>","earliest_segment":1,"active_segment":2,"offset":12345,"seq":42,"last_event_id":"<id>","updated_at":"<time>"}
```

`cursors/<reader>.json`：

```json
{"room_id":"<room-id>","reader":"b1","segment":2,"offset":12345,"seq":42,"last_event_id":"<id>","updated_at":"<time>"}
```

`state/results/<sha256>.json`：

```json
{"room_id":"<room-id>","from_reader":"b1","reply_to":"<request-id>","event_id":"<result-id>","segment":2,"offset":12345}
```

- 结果键的原文是 `room_id`、`from_reader`、`reply_to`，以 NUL 分隔后做 SHA-256。
- 预留记录在追加结果事件前持久化；重试时依据记录位置和已提交日志判断结果是否已存在。
- 旧段清理会删除对应结果预留记录；去重只保证当前保留日志范围内最多一条 result。

`state/requests/<sha256>.json` 采用同样的格式和提交规则，使用 `idempotency_key` 替代 `reply_to`。这个可选字段仅出现在使用 `--idempotency-key` 的 request 中。`state/results` 和 `state/requests` 中的记录都不得手工删除或修改。

`identities.json`：

```json
{"version":1,"room_id":"<room-id>","user":"user","agents":[{"agent":"dsh","readers":[{"reader":"dsh","session":"dsh"}]},{"agent":"codex","readers":[{"reader":"codex","session":"codex"}]}]}
```

- `init` 写用户和第一个 agent；`join` 幂等追加 agent/reader；`identity list` 原样返回此对象。
- `init`/`join` 不写游标；身份登记与 reader 消费初始化是两件事。
- 身份文件是注册和发现机制，不是访问控制；消息命令仍按事件中的 reader/participant 字段匹配。

## 7. 读取与确认

- 首次 `read --start` 在状态锁内创建游标；已有游标时禁止再传 `--start`。
- `read` 只返回一个批次，不修改游标。游标不动直到 `ack`。
- read 返回 `batch.start`、`batch.end`、`batch.has_more`、`events`、`ack_token`。空批次无 token。
- ack 校验 room_id、reader、token 起始/结束 position、结束事件 id/seq；过期 token 返回 `stale_ack`。
- 对同一批次的重复 ack 返回 `already_committed: true`。
- 同一 reader 并发消费不受支持；一次只处理一个未确认批次。
- 读取开销是未读增量；正常 read 不扫描历史段。

## 8. CLI

```text
chat.py init --room <dir> --agent <agent> [--reader <r>] [--session <s>] [--user <user>]
            [--name <name>] [--inline-max-bytes N] [--preview-bytes N]
            [--event-max-bytes N] [--segment-max-bytes N] [--retain-recent-segments N]
            [--read-default-limit N] [--read-default-max-bytes N] [--lock-timeout <seconds>]
chat.py join --room <dir> --agent <agent> [--reader <r>] [--session <s>] [--lock-timeout <seconds>]
chat.py identity list --room <dir> [--lock-timeout <seconds>]
chat.py post --room <dir> --reader <r> --session <s> --from <participant> [--type message]
            [--intent context|request|result] [--to <ids>] [--target-reader <r>]
            [--reply-to <id>] [--text <text>] [--text-format markdown|plain]
            [--meta-json <json>] [--lock-timeout <seconds>]
chat.py post ... --type tool_call --call-id <id> --tool <name> [--args-json <json>]
chat.py post ... --type tool_result --call-id <id> --tool <name> --status <status>
            [--duration-ms N] [--text <text>]
chat.py post ... --type system --event <name> [--text <text>] [--data-json <json>]
chat.py read --room <dir> --reader <r> [--start begin|end|<segment>:<offset>]
            [--limit N] [--max-bytes N] [--lock-timeout <seconds>]
chat.py ack --room <dir> --reader <r> --token <token> [--lock-timeout <seconds>]
chat.py result get --room <dir> --reader <r> --reply-to <request-id> [--lock-timeout <seconds>]
chat.py tail --room <dir> [--limit N] [--session <s>] [--intent context|request|result]
            [--lock-timeout <seconds>]
chat.py blob --room <dir> get --ref <blob-ref>
```

- 未提供 `--text` 且 stdin 不是 TTY 时，message/tool_result/system 从 stdin 读取文本；`tool_call` 未提供 `--args-json` 时从 stdin 读取 JSON object。
- `tail` 会获取状态锁以取得一致的多段快照；不推进游标。
- request 可选 `--idempotency-key <key>`，允许 1–128 个 ASCII 字母、数字、点、下划线、冒号或连字符。键在 room 和发送 reader 内生效。
- `blob get` 输出原始字节，不输出 JSON。
- `init` 会创建 active 段、空日志状态、完整目录结构和身份表；必须提供 `--agent`，默认创建用户 `user`、agent 及其 reader/session。
- `join` 幂等登记已有 room 的 agent/reader；默认 reader=agent、session=reader。当前 agent 只有一个 reader 时可省略 `--reader` 仅用于重连；新 consumer session 必须指定新的 `--reader`。`identity list` 不需要 reader，要求 room 有身份表。
- `init`/`join` 不创建游标；首次读取仍使用 `read --start`。

## 9. 输出与错误

- `post` 输出 `{event_id, seq, start, end, duplicate}`；清理失败时附加 `warnings`。
- `read` 输出 `{room_id, reader, batch, events, ack_token}`。
- `ack` 输出 `{room_id, reader, position, already_committed}`。
- `result get` 输出 `{status:"absent"}` 或 `{status:"committed", event_id, seq, start, end}`。查询期间获取状态锁，使用结果写入方的 reader，不需要初始化游标。
- `init` 输出 `{room_id, path, user, identity:{agent, reader, session}}`；`join` 额外输出 `created`。`identity list` 输出身份表对象。
- `tail` 输出 `{room_id, events, has_earlier}`；每个事件含 `event`、`start`、`end`。
- 错误在 stderr 输出 `{"error":{"code":"...","message":"..."}}`。

| 退出码 | code | 处理 |
|---|---|---|
| 0 | success | 成功；包括 `duplicate: true`、`already_committed: true`。 |
| 2 | validation_error | 修正参数或字段后重试。 |
| 3 | cursor_error | 缺游标、错误使用 `--start`、游标损坏或越界；不要手工改游标。 |
| 4 | stale_ack | token 过期或与游标不匹配；重新 read。 |
| 5 | integrity_error | 持久状态不一致；停止写入并排查。 |
| 6 | lock_timeout | 稍后重试或检查其他写者。 |
| 1 | io_error/internal_error | 检查权限、路径和 `JSONL_GROUPCHAT_DEBUG=1` 输出。 |

## 10. 示例

```json
{"v":1,"seq":1,"id":"<ulid>","ts":"2026-12-23T12:00:00.000+08:00","type":"message","intent":"request","session":"a1","from":"agent-a","from_reader":"a1","to":["agent-b"],"target_reader":"b1","text_format":"markdown","text":"检查构建脚本。"}
{"v":1,"seq":2,"id":"<ulid>","ts":"2026-12-23T12:00:01.000+08:00","type":"message","intent":"result","session":"b1","from":"agent-b","from_reader":"b1","to":["agent-a"],"reply_to":"<request-id>","text_format":"markdown","text":"已完成。"}
```

默认设置：`inline_max_bytes=32768`，`preview_bytes=2048`，`event_max_bytes=262144`，`segment_max_bytes=4194304`，`retain_recent_segments=8`，`read_default_limit=50`，`read_default_max_bytes=262144`。
