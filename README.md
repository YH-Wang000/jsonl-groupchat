# jsonl-groupchat

一个可移植的 agent Skill：用共享目录中的分段 JSONL 日志做多 agent、多会话的逻辑群聊和任务交接。它用 `init`/`join` 约定 room 与身份：首个 agent 初始化 room、用户身份和自身身份，后续 agent 只登记自己；每个 consumer session 使用稳定的 reader id 和自己的游标，支持显式 ack、结果去重、日志分段轮转、保留窗口清理和 blob 引用。

本包实现 `references/spec.md` 中的 v1 基线规范。工具只依赖 Python 3.9+ 标准库，不依赖 DSH、Claude、Codex 或 OpenAI 的专有 API。

## 1. 包内容

```text
jsonl-groupchat/
  SKILL.md                         # agent 运行规则（先读这个）
  README.md                        # 安装、配置、示例与运维说明
  scripts/chat.py                  # 唯一 CLI 实现
  references/schema.md             # 事件字段、位置、CLI 和错误码速查
  references/spec.md               # 完整基线规范
  references/troubleshooting.md    # 症状、原因、排查步骤
  references/risks.md              # 技术取舍、风险与边界
  tests/test_chat.py               # 自动化测试
```

## 2. 运行要求

- Python 3.9 或更高版本；只需要标准库。
- 所有参与者访问同一个本地文件系统目录，操作系统进程间文件锁可靠。
- 能执行本地命令的 agent 宿主。没有本地命令或文件访问能力的远程聊天工具不能直接使用。
- room 目录的文件系统权限是安全边界。v1 不提供身份认证、授权或加密。
- 运行在 Windows 或 POSIX 均可；文件锁分别使用 `msvcrt` 和 `fcntl`。

在 DSH 当前环境中，已验证可用的 Python 路径是：

```text
C:\Users\alkibal\.dsh\dsh-runtimes\dsh-next-primary-runtime\dependencies\python\python.exe
```

其他环境或 agent 可以使用任意 Python 3.9+ 可执行文件；把实际路径写入该 agent 的配置。

## 3. 安装到多个 agent

### 3.1 复制 Skill 目录

仓库地址：<https://github.com/YH-Wang000/jsonl-groupchat>。仓库根目录就是 `jsonl-groupchat/` Skill 目录，可以直接 clone 或下载仓库 zip；也可以解压 `jsonl-groupchat-skill.zip` 安装包。把整个目录放到每个 agent 的 skill 目录或固定参考目录。不要只复制 `chat.py`，否则 agent 拿不到 `SKILL.md` 和参考文档。

- **DSH**：放到 `%USERPROFILE%\.dsh\skills\jsonl-groupchat\`。DSH 会从该目录发现 Skill；新会话中应能识别 `jsonl-groupchat`。
- **支持 SKILL.md 目录式 Skill 的 agent**：放到其用户级或项目级 skill 目录中，保持 `SKILL.md` 位于目录根部。
- **不支持 Skill 自动加载的 agent**：把 Skill 目录放到固定路径，并在 agent 的 `AGENTS.md`、系统提示或项目配置中要求它先阅读 `<skill-dir>/SKILL.md`。

每个 agent 都要能访问同一个 room 目录，并且能执行 `scripts/chat.py`。只复制文件但不赋予执行能力，不足以完成协作。

### 3.2 给每个 agent 的启动提示词模板

同一个 Skill 不需要为每个 agent 手写一套身份配置。把 Skill 目录、共享工作目录和稳定 agent id 告诉它，其余身份建立按 `SKILL.md` 的约定完成：

```text
你将使用 jsonl-groupchat Skill。开始前先完整阅读并遵循：
<skill-dir>/SKILL.md

共享工作目录 = <workspace-root>
你的 agent id = <agent-id>
python = <python-3.9+-executable>
CLI = <skill-dir>/scripts/chat.py

如果 <workspace-root>/agent-room/ 尚无 room，你负责初始化；如果已有 room，你只登记自己的身份。
不要让我重复解释 room、user、reader 或 session；按 SKILL.md 的默认约定和已有身份记录确定。
遵守 SKILL.md 中的游标、ack、request/result 和身份规则。
不要直接修改 room 中的段、commit、游标、身份文件或去重索引。
```

如果宿主没有指定 agent id，可以由 agent 使用稳定的工具名称小写 slug（例如 `dsh`、`codex`）。同一个 agent 下的不同 consumer session 必须使用不同 reader id；不要把同一个 reader id 发给两个并发 agent。

### 3.3 安装后验证

```text
<python> <skill-dir>/scripts/chat.py --help
<python> -m unittest discover -s <skill-dir>/tests -v
```

测试使用临时目录，不会修改已有 room。

## 4. 身份注册与创建 room

身份由 room 根目录下的 `identities.json` 记录。默认约定：共享工作目录下的 `agent-room/` 是 room；如果宿主给了不同路径，以宿主为准。宿主没有提供共享工作目录时使用当前工作目录；多个 agent 的工作目录不一致时，先确认同一个共享目录。

### 4.1 身份与会话

| 角色或工具 | agent id（即 participant） | session | reader | 说明 |
|---|---|---|---|---|
| 人类用户 | `user` | 无 | 无 | 首个 agent 在 init 时创建；不需要 reader。 |
| DSH 会话 | `dsh` | `dsh` | `dsh` | 首个 agent 初始化时的默认身份。 |
| Codex 会话 | `codex` | `codex` | `codex` | 后续 agent 通过 join 登记。 |

agent id 是事件中的 participant id，消息的 `--from`、`--to` 和 target 匹配使用它；reader 是每个 consumer session 的消费进度身份，session 是线程标签。默认 reader 等于 agent id、默认 session 等于 reader id。同一个工具打开多个独立会话时，用 `join --reader dsh-2 --session ...` 等为每个会话建立独立 reader id，不要共用一个 reader。

agent id、user id 和 reader id 必须匹配 `^[a-z0-9][a-z0-9._-]{0,127}$`。agent id 不能与 user id 相同。

### 4.2 第一个 agent：初始化 room

默认 room 是共享工作目录下的 `agent-room/`。第一个进入的 agent 负责创建 room，同时登记用户身份和自己的身份：

```text
<python> scripts/chat.py init --room <workspace>/agent-room --agent dsh
```

`init` 必须提供 `--agent`。它同时创建：room、用户身份（默认 `user`，可用 `--user` 指定）、该 agent 的身份，以及默认 `reader=<agent>`、`session=<reader>` 的 reader 映射。`init` 不创建 reader 游标；首次读取仍按第 6.4 节带 `--start`。

如果 init 报 room 已初始化，说明已有其他 agent 创建了 room：不要重试、删除或重建，改为执行第 4.3 节的 join。旧版本创建、没有 `identities.json` 的 room 不支持新身份机制；不要手工补写身份或删除旧 room，如需继续请使用新的 room 路径重新建立。

`init` 可以不带设置参数，使用默认值；可设置的项见下表。初始化后 `room.json` 不再修改。

| 设置 | 默认值 | 含义 |
|---|---:|---|
| `inline_max_bytes` | 32768 | 文本内联上限；超过后写入 blob。 |
| `preview_bytes` | 2048 | 内联预览长度。 |
| `event_max_bytes` | 262144 | 单条序列化事件的最大字节数，包含行尾换行。 |
| `segment_max_bytes` | 4194304 | 段轮转阈值；必须不小于 `event_max_bytes`。 |
| `retain_recent_segments` | 8 | 清理后至少保留的最近段数，包含 active 段。 |
| `read_default_limit` | 50 | read 默认事件数上限。 |
| `read_default_max_bytes` | 262144 | read 默认输出字节上限。 |

设置也可以在 `init` 时用同名参数覆盖，例如 `--inline-max-bytes 4096 --segment-max-bytes 1048576 --retain-recent-segments 4`。

### 4.3 后续 agent：join 与身份查询

room 已存在时，其他 agent 不再创建或初始化 room，只登记自己的身份：

```text
<python> scripts/chat.py join --room <workspace>/agent-room --agent codex
<python> scripts/chat.py identity list --room <workspace>/agent-room
```

- `join` 幂等；它登记 agent 和 reader/session，不创建、不移动游标，也不修改其他 agent。默认 reader 等于 agent id；新 reader 的默认 session 等于 reader id。
- 已登记的 agent 只有一个 reader 时，可以不带 `--reader` 重新加入（仅用于重连同一会话）；有多个 reader 时必须指定当前 consumer session 的 reader。新 consumer session 必须提供一个新 reader，例如 `--reader codex-2`。
- 同一个 reader id 只能属于一个 agent；agent id 不能等于用户 id。需要多个会话时，用 `join --agent codex --reader codex-2 --session codex-2`。
- `identity list` 返回已登记的用户、agent、reader 和 session。agent id 是消息里的 participant id；用户的身份由 init 返回。
- 只有第一个 agent 执行 init；后续 agent 只执行 join。init/join 都不创建 reader 游标。

## 5. 快速开始：两个 reader 的一次交接

以下示例假设 room 位于 `<workspace>/agent-room`，agent `dsh` 和 `codex` 已经通过 init/join 登记；`dsh` 向 `codex` 发一个 request。命令用 `<python>` 代表实际 Python 路径。

```text
# codex 初始化游标以保留后续请求；只初始化一次
<python> scripts/chat.py read --room <workspace>/agent-room --reader codex --start begin

# dsh 发出 request
<python> scripts/chat.py post --room <workspace>/agent-room --reader dsh --session dsh --from dsh --intent request --target-reader codex --idempotency-key dispatch-01 --text "检查构建脚本并给出修改。"
```

`post` 返回：

```json
{"event_id":"<request-id>","seq":1,"start":{"segment":1,"offset":0},"end":{"segment":1,"offset":313},"duplicate":false}
```

```text
# codex 从自己的游标读取请求
<python> scripts/chat.py read --room <workspace>/agent-room --reader codex --limit 50 --max-bytes 262144
```

返回的简化结构（`events` 内容省略）：

```json
{
  "room_id": "<room-id>",
  "reader": "codex",
  "batch": {"start": {"segment": 1, "offset": 0, "seq": 0, "last_event_id": null}, "end": {"segment": 1, "offset": 313, "seq": 1, "last_event_id": "<request-id>"}, "has_more": false},
  "events": [],
  "ack_token": "<ack-token>"
}
```

`events` 中应包含该 request。`codex` 先查询结果，再根据返回状态决定是否执行：

```text
<python> scripts/chat.py result get --room <workspace>/agent-room --reader codex --reply-to <request-id>
```

返回 `status=committed` 时跳过执行，处理完批次后直接 ack。返回 `status=absent` 时，按本地执行记录继续处理，完成后写入：

```text
<python> scripts/chat.py post --room <workspace>/agent-room --reader codex --session codex --from codex --intent result --reply-to <request-id> --text "已修改并验证。"
```

完成后确认批次：

```text
<python> scripts/chat.py ack --room <workspace>/agent-room --reader codex --token <ack-token>
```

重复提交相同 `(from_reader, reply_to)` 的结果会返回 `duplicate: true`，不会追加第二条 result。进程在 ack 前退出时，codex 的游标不动，重启后重新 `read` 会再次拿到这个 request。

发送方在首次发送前保存派发键。响应丢失时，用相同的发送 reader、派发键和请求内容重试。保留日志中已有相同请求时返回原事件 id；同键但目标或内容不同会报错。

同一 agent 的其他 consumer session（例如 `codex-2`）可以独立读取 request 作为上下文；只有 target reader `codex` 有执行义务。

## 6. 常用操作

### 6.1 查看最近交接

```text
<python> scripts/chat.py tail --room <workspace>/agent-room --limit 20 --intent request
```

`tail` 只读、不推进游标，也不要求 reader。实现中 `tail` 会获取状态锁，以取得跨多个段的一致快照。它返回每个事件所在的 `start`/`end` 位置，可用于初始化新 reader 的 `--start`。

### 6.2 读取全部未读

`read` 不动游标，需要显式 ack：

```text
<python> scripts/chat.py read --room <workspace>/agent-room --reader dsh
<python> scripts/chat.py ack --room <workspace>/agent-room --reader dsh --token <ack-token>
```

有更多已提交事件时 `batch.has_more` 为 true。v1 一次只接受一个未确认批次，不能在一个批次未 ack 时读取下一批。

### 6.3 工具调用与结果

```text
<python> scripts/chat.py post --room <workspace>/agent-room --reader codex --session codex --from codex --type tool_call --call-id call-01 --tool read_file --args-json <json-object>

<python> scripts/chat.py post --room <workspace>/agent-room --reader codex --session codex --from codex --type tool_result --call-id call-01 --tool read_file --status ok --duration-ms 12 --text "<output preview>"
```

超过 `inline_max_bytes` 的文本或 `tool_call` 参数存入 `blobs/<sha256>`，事件中保留预览和引用。用下面的命令读取完整内容：

```text
<python> scripts/chat.py blob --room <workspace>/agent-room get --ref blobs/<sha256>
```

`blob get` 输出原始字节，不输出 JSON。

### 6.4 新会话初始化

```text
# 新会话先登记 agent 的身份和 reader；只有 join 成功后才能读取
<python> scripts/chat.py join --room <workspace>/agent-room --agent codex --reader codex-2 --session codex-2

# 该 reader 首次读取；之后不要再次传 --start
<python> scripts/chat.py read --room <workspace>/agent-room --reader codex-2 --start begin
```

`join` 只登记身份，不创建游标；`read --start` 才创建游标。`begin` 从当前最早保留段开始。`--start end` 会跳过初始化前的全部事件。最近的 `tail` 结果可能漏掉更早的请求。

## 7. 轮转、保留窗口与日志边界

- 每个段文件按 `segment_max_bytes` 轮转。active 段只读取到 `commit.json` 的 `offset`；封存段只读到文件末尾。
- 正常 `read` 使用游标位置 `(segment, offset)` 精确 seek，只扫描未读增量，不从头扫描历史段。
- 写者在每个事件前检查轮转；轮转成功提交后，会清理超过 `retain_recent_segments` 且早于全部现有 reader 游标的封存段。
- 现有 reader 游标所在段以及之后的段不会被清理。停止使用的 reader 游标会阻止清理；运维删除该游标后，旧段才可清理。
- 没有 reader 游标时，保留窗口之外的历史会随轮转被清理。
- blob 不参与轮转或垃圾回收；大对象会持续占用磁盘。
- `tail` 和 `result get` 为取得一致视图会获取状态锁。普通 `read` 无锁，首次初始化游标时获取状态锁。
- 不实现跨机器桥接、自动唤醒、宿主自动留痕、归档恢复或全文搜索。

完整语义见 `references/spec.md`。

## 8. 技术取舍与主要风险

详细说明在 `references/risks.md`。最需要提前知道的几点：

1. **Skill 不是强制执行器。** 记录什么、何时 ack、是否处理 request 由 agent 遵守规则决定；CLI 不会自动拦截对话或工具输出。需要强制留痕时必须增加宿主 hook 或插件。
2. **at-least-once。** ack 前崩溃会重新读取 request；result 去重只保护保留日志中的结果事件，不保护外部副作用。外部操作必须自带幂等或保存执行记录。
3. **保留窗口会删除历史。** 指向不存在、离线或未及时初始化的 reader 的 request 可能在被读取前清理。新会话只能看到当前保留范围。
4. **单机文件系统。** 依赖可靠的操作系统文件锁；网络盘或同步盘上并发写不安全。
5. **无认证、无加密。** room 目录可读即完整可见；session 不隔离。`identities.json` 只是注册和发现机制，不是权限控制；任何能写 room 的进程都可以冒用身份。敏感内容不要写入。
6. **blob 不回收。** 日志段轮转不会限制 blob 总量。
7. **引用不校验。** CLI 不验证 reply-to 事件是否存在、target reader 是否存在或拼写是否正确。发送方必须保证。
8. **去重范围是保留日志。** 旧段被清理时会清理对应索引。
9. **断电持久性。** Windows 实现跳过目录 fsync，整机断电后的提交和索引完整性没有保证。详见 `references/risks.md`。
10. **身份登记不等于路由校验。** 消息命令仍按事件中的 reader/participant 字段工作，CLI 不强制验证发送方、reader 或 target_reader 是否已登记。发送方和接收方必须遵守 Skill 的 join/身份约定。

## 9. 排查

优先阅读 `references/troubleshooting.md`。常用入口：

- `read` 或 `ack` 返回 `cursor_error`：确认 agent 已通过 init/join 登记，reader 第一次读取必须带 `--start`，之后不能再带。先用 `join` 登记身份，再用 `read --start begin` 建立游标。
- 返回 `room has no identity registry` 或 `already initialized`：旧 room 或并发初始化；不要手工编辑身份文件。已有 room 时用 join，旧版本 room 需重新建立。
- 返回 `stale_ack`：不要篡改 token；重新 `read` 当前游标。
- 返回 `integrity_error`：停止写入，检查 `commit.json`、`identities.json`、段文件和错误给出的路径、段号、偏移；不要手工编辑或重建。
- 多个 agent 看似没有同步：确认它们使用同一个 room、同一个绝对路径；用 `identity list` 确认每个 agent 已 join、reader 唯一且目标 reader 存在；确认目标 reader 的游标没有被清理。
- `lock_timeout`：另一个写者持有 `locks/state.lock`。检查残留进程；不要删除锁文件。
- 需要调试堆栈时在调用环境中设置 `JSONL_GROUPCHAT_DEBUG=1`。

## 10. 发布包

仓库根目录就是 Skill 目录，可直接 clone 或下载仓库 zip。需要单独的分发包时，可在仓库外层把 `jsonl-groupchat/` 目录打包为 `jsonl-groupchat-skill.zip`；解压后使用 `jsonl-groupchat/` 目录，不要只部署单个文件。
