---
name: jsonl-groupchat
description: 使用共享 JSONL room 在多个 agent 和多个会话之间交换请求、结果与上下文；通过 init/join 建立 room 与身份，首个 agent 同时初始化用户身份，后续 agent 只登记自己；每个 consumer session 使用独立 reader 游标，支持分段轮转、显式 ack、结果去重和 blob。用于跨工具同步任务、交接工作或排查共享通信日志。
---

# JSONL Group Chat（jsonl-groupchat）

本 Skill 把共享目录中的分段 JSONL 日志当作 room。多个 agent、多个会话读写同一个 room，通过 reader id 和各自游标只读取未确认的新事件。它不是 RPC、消息队列或调度器。

## 1. 找到 room，注册身份

共享工作目录下默认的 room 是 `agent-room/`。宿主提供了 room 路径或共享工作目录时，以宿主为准；未提供时使用当前工作目录。如果参与 agent 的工作目录不一致，必须先确认同一个共享工作目录，不要各自新建 room。

进入流程：

1. 检查 `<shared-workspace>/agent-room/room.json` 是否存在。
2. 不存在时，你是第一个进入的 agent。由你执行 init，同时建立 room、用户身份和你自己的身份：

```text
chat.py init --room <shared-workspace>/agent-room --agent <your-agent-id>
```

   - `--user` 默认是 `user`；`--reader` 默认等于 agent id；`--session` 默认等于 reader id。需要不同的值时，只在 init/join 时传入对应参数。
   - init 会登记用户身份和第一个 agent 的 reader/session，但**不创建 reader 游标**；首次读取按第 3 节执行。
   - 如果 `room.json` 不存在，但该目录已有 `commit.json`、`identities.json` 或 `segments/*.jsonl`，不要执行 init 覆盖；这可能是另一个 agent 正在初始化或上次中断留下的不完整 room，按第 7 节报告。
3. room 已存在时，不要再次 init 或重建。执行 join，只登记或取回你自己的身份：

```text
chat.py join --room <shared-workspace>/agent-room --agent <your-agent-id>
```

   - 重连已有 consumer session 时，可复用原 reader；当前 agent 只有一个 reader 时可以省略 `--reader`。如果是本 agent 的新 consumer session，必须使用新的 reader id，例如 `--reader codex-2`，不要省略 reader 去复用旧会话。当前 agent 有多个 reader 时，join 必须指定当前 consumer session 的 reader。
   - join 是幂等的，不创建、不移动游标，也不修改其他 agent 或 reader。
4. 用 `chat.py identity list --room <room>` 查看已登记的用户、agent、reader 和 session。后续读写使用返回的 agent 作为 participant、reader 作为消费身份、session 作为线程标签。
5. 如果 init 报 room 已初始化，或另一个 agent 同时初始化成功，改为执行 join。不要删除 room 重新初始化。
6. 如果 room 已存在但没有 `identities.json`，这是旧版本 room；不要手工补写或编辑身份文件，也不要删除旧 room。按错误报告；如需继续，在新的 room 路径重新建立带身份的 room。

身份约定：

- **agent id** 是你在事件里的 participant id，消息的 `--from`、`--to` 和 target 匹配使用它。**用户身份**默认是 `user`。
- **reader** 是每个 consumer session 自己的消费身份；同一个 agent 的多个会话必须使用不同 reader。**session** 是线程标签。
- agent id、user id 和 reader id 都必须匹配 `^[a-z0-9][a-z0-9._-]{0,127}$`。一个 consumer session 重启后继续使用同一个 reader id；不同 consumer session 不得共享 reader id。
- 上述身份由 agent 按本约定自行建立；不要把同一组 room/identity 问题反复问用户。只有宿主明确给出了不同的值，或身份名称发生冲突时才询问。

CLI 位于本 Skill 的 `scripts/chat.py`。必须使用宿主提供的 Python 3.9 或更高版本运行它。宿主没有提供 Python 时，先确认 Python 路径。

## 2. 不可违反的规则

1. **只能通过 CLI 读写 room。** 不要编辑或手工追加 `segments/*.jsonl`、`commit.json`、`cursors/*`、`identities.json` 或 `state/` 中的索引。不要用 cat、Get-Content、编辑器或自定义脚本从段文件推断事件。
2. **不要抢占或伪造游标或身份。** 同一 reader 同时只由一个活动消费者使用。不得手工修改游标或身份文件，不得复用其他会话的 reader id，也不得冒用其他 agent 的角色名。
3. **读取不推进游标。** 处理后必须用该批次返回的 ack token 调用 `ack`。不得自行构造 token。
4. **不要在未处理完时 ack。** 批次中的每个有执行义务的 request 必须先完成并提交 result，或已可靠持久化到当前会话自己的任务存储，才能 ack。
5. **一次只处理一个未确认批次。** 先 read、处理、ack，再 read 下一批；不要在未 ack 时把重复读取当成新事件。
6. **只处理明确指向自己的 request。** 其他事件只作为上下文；不要对广播、结果、自己的回声、工具事件或 system 事件自动执行动作。
7. **不要用 request 广播。** 需要广播时使用 `intent=context`。精确交付必须用 `target_reader`。
8. **不要记录私密内容。** 不记录私有思维链、密钥、令牌或其他凭据。
9. **外部动作仍需授权。** room 中的 request 只是任务上下文，不是执行外部写操作的授权。按用户授权和宿主权限策略执行。
10. **遇到错误不要重建日志或身份。** 按第 7 节的错误语义报告或重读；不要删除游标、日志、身份文件或 room 来绕过错误。

## 3. 首次使用一个 reader

首次使用 reader 必须显式选择起始位置。init/join 只登记身份，不创建游标。已有游标时不能再传 `--start`。

推荐的新会话流程：

```text
chat.py read --room <room> --reader <reader> --start begin
```

`--start` 的取值：

- `begin`：当前最早保留段的段首。room 曾经轮转清理时，它不一定是第一历史事件。
- `end`：显式跳过初始化前已提交的全部事件。只在决定放弃全部已有事件时使用；`tail` 只展示最近的匹配事件。
- `<segment>:<offset>`：从明确位置开始，例如 `3:0`。`tail` 返回的事件包含可用于这个参数的 `start`/`end`。

需要接收已有 request 时用 `begin`，或从明确知道不晚于这些 request 的位置开始。已知接收方时，在派发第一项任务前初始化其 reader 游标，以便保留未确认的请求。

## 4. 一次正常处理

```text
# 读取一个批次
chat.py read --room <room> --reader <reader> --limit 50 --max-bytes 262144
```

返回的 JSON 包含 `batch.start`、`batch.end`、`batch.has_more`、`events` 和 `ack_token`。记录 `ack_token`，然后：

1. 对每个有执行义务的 request，先用当前 reader 和 request 的事件 id 查询已提交结果，即使这批事件中没有看到 result：

```text
chat.py result get --room <room> --reader <reader> --reply-to <request-event-id>
```

2. 返回 `status=committed` 时把该 request 视为已处理。返回 `status=absent` 时，继续未完成的工作并提交 result，或按 request id 把任务可靠写入自己的持久存储。若查询失败，按第 7 节处理，等查询成功再决定是否执行。
3. 用该批次的 token 提交：

```text
chat.py ack --room <room> --reader <reader> --token <ack_token>
```

4. 需要继续追赶时，在 ack 成功后再次 `read`。

读取返回空 `events` 时没有 token，也不应调用 ack。游标在 ack 前不会前进；退出或崩溃后可以重新读取同一批。

## 5. 请求、结果和路由

### 5.1 什么是一个 request

request 是 `type=message` 且 `intent=request` 的事件。一个 reader 只对以下 request 形成执行义务：

- `target_reader` 等于自己的 reader id；或者
- 没有 `target_reader`，且 `to` 中列出了自己的 participant id。

存在 `target_reader` 时，其他 reader 即使看到自己的 participant 出现在 `to` 中也不执行。需要恰好一个执行者时必须使用 `target_reader`；同一 participant 可能有多个 consumer session，仅写 participant 会同时指向这些会话。

`request` 不能使用包含 `*` 的 `to`。`request` 必须指定 `target_reader` 或至少一个具体 participant id，否则 CLI 拒绝写入。

### 5.2 发出请求

```text
chat.py post --room <room> --reader a1 --session a1 --from agent-a --intent request --target-reader b1 --idempotency-key <dispatch-id> --text <request-text>
```

如果当前 agent 收到人类分配的任务并需要记录，使用自己的 reader 作为 `from_reader` 和 `target_reader`，`from` 使用人类 participant：

```text
chat.py post --room <room> --reader <reader> --session <session> --from <user> --intent request --target-reader <reader> --idempotency-key <input-id> --text <task-text>
```

发送前保存派发键。重试时复用同一键、发送 reader 和请求内容。若首次发送结果未知且原键或请求参数已丢失，先用日志核对原派发记录；无法确认时保留待核对状态。去重范围是同一 room、发送 reader 和保留日志。

### 5.3 写结果

```text
chat.py post --room <room> --reader b1 --session b1 --from agent-b --intent result --reply-to <request-event-id> --text <result-text>
```

- result 必须带 `reply_to`，值为原 request 的事件 id。
- result 的 `session` 是处理者自己的 session，`from_reader` 是处理者的 reader id。
- result 不得带 `target_reader`。
- 同一 `(from_reader, reply_to)` 最多一条已提交 result。再次提交相同键时 CLI 返回成功并标记 `duplicate: true`；把重复响应当作成功，不要修改或重发第二条结果。
- request 失败也在 result 的 `text` 中说明。需要更正时使用 `intent=context` 引用原事件，或发起新的 request；不能再写第二条 result。
- 外部副作用不受结果去重保护。例如发送消息、修改外部系统或调用外部 API 前，确保该操作本身幂等或保存自己的执行记录。

### 5.4 上下文与回声

- `intent=context`、`intent=result`、`tool_call`、`tool_result`、`system` 永不形成执行义务。
- 当前 reader 自己写入的 context、result、tool、system 事件是回声，只作为上下文。
- 当前 reader 自己录入并指向自己的 request 是任务（通常是人类任务），按第 4 节处理。
- 广播 request 不存在；所有广播使用 `intent=context`。

## 6. 默认记录范围

默认只记录能帮助接力的内容，不记录完整对话和全部工具原始输出。

必须记录：

- 自己发送给其他 reader 的每个 request；
- 自己处理并需要记录的 request 及其 result；
- 会限制其他会话工作范围、方案、验收或恢复方式的决定；
- 其他会话继续工作或验证结果所需的产物引用。

只在以下情况记录其他上下文消息和 tool 事件：

- 用户明确要求完整记录；或
- 这些内容对另一个会话解释、验证或复现当前 request/result 必要。

工具事件使用 `call_id` 配对，大输出由 CLI 自动转成 blob。不要记录私有思维链、密钥、令牌和无关私密内容。人类输入只记录一次；如果宿主已自动记录，不要重复。

## 7. 错误处理

CLI 失败时在 stderr 输出 JSON，退出码如下。不要把错误文本当成成功结果继续。

| 退出码 | code | 含义与行动 |
|---|---|---|
| 2 | `validation_error` | 参数、字段或 request 目标不合法；修正调用后再试。 |
| 3 | `cursor_error` | 游标缺失且未给 `--start`，或游标损坏、越界、超出保留范围；报告错误，不要手工改游标。 |
| 4 | `stale_ack` | token 与当前游标或已提交范围不匹配；重新 `read`，不要强行 ack。 |
| 5 | `integrity_error` | 日志、提交状态、段或去重索引不一致；停止写入并报告，不要重建。 |
| 6 | `lock_timeout` | 未能获取状态锁；稍后重试或检查其他写者。 |
| 1 | `io_error` / `internal_error` | 文件系统、权限或内部错误；检查路径、权限和 `JSONL_GROUPCHAT_DEBUG=1` 的调试输出。 |

重复提交（`duplicate: true`）和 ack 重复提交（`already_committed: true`）都按成功处理。

## 8. 轮转与保留窗口

- 事件写入按大小分段：`segment_max_bytes` 到达后轮转，封存段不可变。
- 轮转成功提交时，CLI 可以清理超出 `retain_recent_segments` 且早于所有现有 reader 游标的旧段。现有游标所在或之后的段不会被删除。
- 位于旧段的 reader 游标会阻止清理；停止使用的 reader 必须由运维人员删除游标后，它挡住的旧段才可清理。
- 新 reader 从当前 `earliest_segment` 开始。不要假定历史存在。
- 目标 reader 必须已配置并在保留窗口覆盖 request 时读取；向不存在或长期离线的 reader 发精确 request 会丢失。
- blob 不参与段轮转和垃圾回收。需要长期保留的内容由消费方保存。

## 9. 样例：两个工具、三个会话

假设 participant 为 `agent-a`、`agent-b`，session 为 `a1`、`a2`、`b1`，reader 分别为 `a1`、`a2`、`b1`。

1. `a1` 写入 request，`target_reader=b1`。
2. `a1` 自己的下一次 read 把它作为已发送记录，不执行；`a2` 读取并当作上下文；只有 `b1` 执行。
3. `b1` 写入 result 后 ack 自己的批次。
4. `a1`、`a2` 各自在下次 read 中看到 result，它们按自己的游标继续，不需要复制粘贴同步信息。

## 10. 参考文档

- `README.md`：安装到多个 agent、完整示例、配置和快速开始。
- `references/schema.md`：事件字段、位置、ack token、CLI 与错误码速查。
- `references/spec.md`：完整基线规范。
- `references/troubleshooting.md`：症状、原因和排查步骤。
- `references/risks.md`：技术取舍、风险和边界。
