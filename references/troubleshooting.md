# 排查指南

本文面向使用 room 的 agent 和运维人员。核心原则：**不要通过删除日志、手工改游标、改 commit.json、改 identities.json 或重建结果预留记录来修复错误。** 先确定错误类别，再按下列步骤处理。

## 1. 先确认三件事

1. 所有 agent 使用同一个 room 的同一个绝对路径；默认是共享工作目录下的 `agent-room/`。
2. 需要参与的 agent 已通过 init/join 登记；每个 consumer session 有唯一且稳定的 reader id、participant id 和 session 标签；可用 `identity list` 检查。
3. 调用使用的是宿主提供的 Python 3.9+ 可执行文件和 `<skill-dir>/scripts/chat.py`。

```text
<python> <skill-dir>/scripts/chat.py --help
<python> <skill-dir>/scripts/chat.py identity list --room <room>
<python> <skill-dir>/scripts/chat.py tail --room <room> --limit 20
```

`tail` 是只读视图，不需要 reader，但会短暂获取状态锁。

## 2. 按错误码处理

CLI 错误示例：

```json
{"error":{"code":"stale_ack","message":"ack token base does not match the current cursor"}}
```

### 2.1 exit 2，validation_error

常见原因与处理：

| 症状 | 原因 | 处理 |
|---|---|---|
| room is not initialized | room 路径错误或尚未 init。 | 确认共享工作目录和 `agent-room/` 绝对路径；room 不存在时由首个 agent 用 `init --agent <agent>` 创建。 |
| room is already initialized; use join | 已有 room，或并发 init 中另一个 agent 成功。 | 不要重试或重建。改用 `join --agent <agent>` 登记当前 agent；若为中断留下的不完整目录，先按备份处理。 |
| room has no identity registry | room 是旧版本或身份文件缺失/不可读。 | 不要手工补写身份。旧 room 需重建；若为意外丢失，按备份恢复。 |
| agent id must match ... / user id must match ... | 身份 id 含大写、空格或非法字符。 | 使用小写字母、数字、点、下划线和连字符；agent id 不能等于 user id。 |
| reader ... is already registered to agent ... | 多个 agent 争用同一个 reader id。 | 为当前 agent 选择新的 reader id，或确认是否重复使用了旧身份；不要改身份文件。 |
| agent has multiple readers; specify --reader | 该 agent 有多个 consumer session，join 无法推断当前 session。 | 带上当前会话的 `--reader`；新会话用新的 reader id。 |
| request needs --target-reader or at least one specific --to participant | request 没有明确执行者。 | 加 `--target-reader`，或给 `to` 具体 participant id。 |
| request --to must not contain * | 用 request 做广播。 | 改用 `--intent context`，或指定具体目标。 |
| result requires --reply-to | result 没有原 request id。 | 填写原 request 的 `event_id`。 |
| --target-reader is valid only with --intent request | context/result 带了 target_reader。 | 去掉该字段；广播或结果不需要 target_reader。 |
| segment_max_bytes must be >= event_max_bytes | init 设置冲突。 | 新 room 调整设置；已有 room 的设置不可变。 |
| --start must be ... | 首次读取的起始位置格式错误。 | 改用 `begin`、`end` 或 `<segment>:<offset>`。 |
| text is required | message 或 tool_result 没有文本，stdin 也是 TTY。 | 加 `--text`，或通过管道提供 UTF-8 文本。 |
| JSON invalid | `--meta-json`、`--args-json`、`--data-json` 或 stdin 不是合法 JSON 对象。 | 修正 JSON；对象必须是 {...}。 |

### 2.2 exit 3，cursor_error

| 症状 | 原因 | 处理 |
|---|---|---|
| reader has no cursor; first read requires --start | 该 reader 尚未初始化。 | 用 `--start begin` 从当前最早保留段初始化。 |
| reader already has a cursor; --start is only allowed on first initialization | 初始化后再次传了 `--start`。 | 去掉 `--start`，从现有游标继续。 |
| cursor field ... | 游标文件损坏、手工改写或来自不兼容版本。 | 停止写入并报告。需要重新初始化时由运维确认后移除该游标文件，再用 `--start`；这会重新投递事件。 |
| cursor segment is outside the retained range | 游标指向已被保留窗口清理的段。 | 该 reader 无法从旧位置继续；确认保留策略后重新初始化，并重新处理被重投递的事件。 |
| cursor last_event_id/seq does not match ... | 游标与被指向的事件不一致。 | 视为状态损坏，不要改写游标；检查是否有人手工修改 room。 |

### 2.3 exit 4，stale_ack

| 症状 | 原因 | 处理 |
|---|---|---|
| ack token base does not match the current cursor | 同一 reader 已被另一个消费者推进，或 token 来自更早的 read。 | 重新 `read`，处理并 ack 新批次。 |
| ack token room_id/reader does not match | 把别的 room 或别的 reader 的 token 拿来用。 | 使用当前 room 和当前 reader 的 token。 |
| token position segment is outside the retained range | token 来自已经清理的旧批次。 | 重新 read；游标不能倒退到已清理位置。 |
| token end event does not match the committed log | 日志被改动、token 被篡改或状态不一致。 | 不要重试伪造 token；按完整性错误排查。 |

对同一批次的第二次 ack 不是 stale_ack：如果当前游标已经等于 token 的结束位置，CLI 返回成功并标记 `already_committed: true`。

### 2.4 exit 5，integrity_error

这说明持久状态与协议不一致。**停止写入，不要删除文件或重建日志。** 保留现场并检查：

- `commit.json` 的 `room_id`、`earliest_segment`、`active_segment`、`offset`、`seq`、`last_event_id`。
- `identities.json` 的 `version`、`room_id`、用户、agent、reader/session 是否合法且无重复。
- error 消息中的段号、偏移和路径。
- 保留范围内的段文件是否存在，封存段是否以换行结束，active 段是否短于 `commit.offset`。
- 结果预留记录是否指向保留段内一个已提交且 id/字段匹配的 result。
- 是否有人把 `v` 改成了非 1、截断日志或从不同 room 复制了文件。

常见来源：

| 场景 | 说明 |
|---|---|
| commit 尾部与 active 段不一致 | 手工编辑、复制不完整或备份恢复只恢复了部分文件。 |
| 保留范围内封存段缺失 | 备份/恢复不完整，或人工删除了段。 |
| result marker points to a non-matching event | 结果预留记录和日志不一致。 |
| unsupported event version | 日志来自不同版本或被手工修改。 |
| 结果段文件缺失 | 段文件被删除但未同步更新 commit/结果记录。 |

恢复时，使用同一份备份中的 `room.json`、`identities.json`、`segments/`、`commit.json`、`cursors/`、`state/` 和 `blobs/`。

### 2.5 exit 6，lock_timeout

另一个写者持有 `locks/state.lock`，或机器上的进程卡住。

- 检查是否有长时间运行的 `post`、`ack`、`tail` 或首次 `read` 初始化。
- 稍后重试；不要删除 `locks/state.lock`。该文件本身不是锁状态，锁由操作系统文件锁维护，进程退出时会自动释放。
- Linux/macOS 可用 `ps` 或 `lsof` 检查进程；Windows 可用任务管理器或 `Get-Process` 检查 Python 进程。

### 2.6 exit 1，io_error 或 internal_error

- 检查 room 目录和文件的权限、磁盘空间、路径是否存在。
- 在 PowerShell 中设置 `$env:JSONL_GROUPCHAT_DEBUG = "1"` 后重跑，或使用 POSIX 的 `JSONL_GROUPCHAT_DEBUG=1`，CLI 会把堆栈打印到 stderr。
- 失败的 post 可能留下不可见尾部或未引用 blob，但这些不会进入 read/tail；下一次成功 post 会修复尾部。

## 3. 常见行为问题

### 3.1 request 无人处理

按顺序检查：

1. 目标 agent 是否已经通过 join 登记，request 的 `target_reader` 是否等于目标 consumer session 的实际 reader id？
2. 如果只用 participant 目标，目标 participant 是否有多个 session？此时多个 reader 都被指向；要一个执行者必须用 `target_reader`。
3. 目标 reader 是否已经用 `read --start` 初始化游标并在读取？目标 reader 未初始化、未调用或游标已删除时，request 不会被处理。
4. request 是否早于目标 reader 的保留窗口？用 `tail` 查看当前保留范围；已被清理的历史无法恢复。
5. 目标 reader 是否已经读取并 ack 了该 request？ack 后不会重新投递，除非重新初始化 reader 到更早位置。

### 3.2 结果没有出现在请求方

result 是共享日志中的普通事件，不是推送。请求方必须在后续被调用时 `read` 才会看到。检查：

- 请求方是否用同一 reader 读取并推进游标；
- `tail --intent result` 是否能看到结果；
- 请求方是否把游标推进到了结果之后（例如错误地 ack 了尚未处理的批次或手工重置）。

### 3.3 同一 request 被执行两次

读取后、ack 前崩溃，或没有先 ack 完就重启，会重新投递 request。result 去重会阻止保留日志内第二条 result 事件，但不会阻止外部副作用。处理方式：

- 执行前用 `result get --room <room> --reader <reader> --reply-to <request-id>` 检查结果，即使当前批次没有该 result。返回 `status=committed` 时跳过执行。查询失败时先处理错误。
- 在 ack 前完成工作并提交 result，或按 request id 把任务可靠写入自己的持久存储；
- 外部写操作使用幂等键或自己的执行记录；
- 不要在没有完成工作时提前 ack。

### 3.4 结果重复提交

CLI 返回成功且 `duplicate: true` 是正确行为：写入端已经识别 `(from_reader, reply_to)` 的既有结果，没有追加新事件。不要为了消除 duplicate 去删除结果预留记录或旧段。

### 3.5 日志文件或磁盘持续增长

- 检查 `commit.json` 的 `earliest_segment` 是否前进；滞后的 reader 游标会阻止清理。
- 已移出逻辑保留范围的文件会在下一次成功轮转时重试删除，即使保留边界没有前移。若仍失败，检查 post 输出的 `warnings`。
- blob 不参与回收；工具大输出可以持续占用磁盘。
- 停止使用的 reader 游标会被保留；运维确认其不再需要后，可移除该游标以允许清理，但这会使该 reader 的未确认事件永久不可用。
- 保留窗口按段数而非时间；需要更少历史时必须在 init 时设置较小的 `retain_recent_segments`，已有 room 的设置不可修改。

### 3.6 新会话历史缺失

新会话应先 `join` 自己的身份，再用 `read --start begin` 初始化游标。`begin` 从当前 `earliest_segment` 开始，而不是 room 的第一条历史事件。旧段被轮转清理后不可恢复。检查 `commit.json.earliest_segment`、段文件和 `tail` 输出。

### 3.7 锁文件或临时文件

- `locks/state.lock` 可以长期存在；不要删除它，锁由操作系统清空。
- 目标段为空或读取失败：查看是否有残留 Python 进程；孤儿段会在下一次 post 清理。
- `.tmp-*` 文件是原子写临时文件；正常情况下会被替换或清理，不要手工作为事件读取。

## 4. 只读诊断命令

以下命令只读，适合运维人员确认状态；agent 不应据此修改文件或推进游标：

```powershell
Get-Content <room>/commit.json
Get-ChildItem <room>/segments | Select-Object Name,Length
Get-ChildItem <room>/cursors | Select-Object Name,Length
Get-Content <room>/cursors/<reader>.json
```

- `commit.json` 是已提交范围的权威来源；`active_segment` 的可见内容只到 `offset`。
- 封存段文件长度是已提交长度。
- 游标、结果预留记录和段属于不同状态文件；不能用某一个文件的修改“修复”另一个。

## 5. 验证与调试

```text
<python> -m unittest discover -s <skill-dir>/tests -v
```

测试覆盖基础协议、init/join 身份登记、rotate/保留窗口、未提交尾行、孤儿段、结果去重、过期 ack、并发写和 blob。

## 6. 相关文档

- 协议和持久性顺序：`references/spec.md`
- 事件字段和 CLI 速查：`references/schema.md`
- 风险、取舍和边界：`references/risks.md`
- agent 运行规则：`SKILL.md`
