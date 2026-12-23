# jsonl-groupchat

一个可移植的 agent Skill：用共享目录中的分段 JSONL 日志做多 agent、多会话的逻辑群聊和任务交接。每个 consumer session 使用稳定的 reader id 和自己的游标；支持显式 ack、结果去重、日志分段轮转、保留窗口清理和 blob 引用。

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

把下框中的值替换成该 agent 的真实配置，首次启动时交给它：

```text
你将使用 jsonl-groupchat Skill。开始前先完整阅读并遵循：
<skill-dir>/SKILL.md

你的固定配置：
room = <room-absolute-path>
reader = <reader-id>
participant = <participant-id>
session = <session-label>
python = <python-3.9+-executable>

CLI 是 <skill-dir>/scripts/chat.py。
遵守 SKILL.md 中的游标、ack、request/result 和记录规则。
不要直接修改 room 中的段、commit、游标或去重索引。
```

同一个 participant 下的不同会话必须使用不同 reader id。不要把同一个 reader id 发给两个并发 agent。

### 3.3 安装后验证

```text
<python> <skill-dir>/scripts/chat.py --help
<python> -m unittest discover -s <skill-dir>/tests -v
```

测试使用临时目录，不会修改已有 room。

## 4. 配置身份与创建 room

room 是一个普通目录；角色、会话和 reader 都不预注册，第一次出现时自然产生。

### 4.1 推荐的三角色两会话配置

| 角色或工具 | participant | session | reader | 说明 |
|---|---|---|---|---|
| 人类用户 | `me` | 无 | 无 | 人类通过 agent 录入消息，不需要 reader。 |
| DSH 会话 | `dsh` | `me-dsh` | `dsh` | 一个独立 consumer session。 |
| ChatGPT 会话 | `chatgpt` | `me-chatgpt` | `chatgpt` | 另一个独立 consumer session。 |

如果同一个工具打开两个独立会话，分别使用两个 reader id，例如 `dsh-1`、`dsh-2`，不要共用 `dsh`。

### 4.2 初始化 room

```text
<python> scripts/chat.py init --room D:/rooms/team-a --name team-a --segment-max-bytes 4194304 --retain-recent-segments 8
```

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

## 5. 快速开始：两个 reader 的一次交接

以下示例假设 room 已创建、reader `a1` 和 `b1` 的配置已下发，`a1` 向 `b1` 发一个 request。命令用 `<python>` 代表实际 Python 路径。

```text
# b1 初始化游标以保留后续请求；只初始化一次
<python> scripts/chat.py read --room D:/rooms/team-a --reader b1 --start begin

# a1 发出 request
<python> scripts/chat.py post --room D:/rooms/team-a --reader a1 --session a1 --from agent-a --intent request --target-reader b1 --idempotency-key dispatch-01 --text "检查构建脚本并给出修改。"
```

`post` 返回：

```json
{"event_id":"<request-id>","seq":1,"start":{"segment":1,"offset":0},"end":{"segment":1,"offset":313},"duplicate":false}
```

```text
# b1 从自己的游标读取请求
<python> scripts/chat.py read --room D:/rooms/team-a --reader b1 --limit 50 --max-bytes 262144
```

返回的简化结构（`events` 内容省略）：

```json
{
  "room_id": "<room-id>",
  "reader": "b1",
  "batch": {"start": {"segment": 1, "offset": 0, "seq": 0, "last_event_id": null}, "end": {"segment": 1, "offset": 313, "seq": 1, "last_event_id": "<request-id>"}, "has_more": false},
  "events": [],
  "ack_token": "<ack-token>"
}
```

`events` 中应包含该 request。`b1` 先查询结果，再根据返回状态决定是否执行：

```text
<python> scripts/chat.py result get --room D:/rooms/team-a --reader b1 --reply-to <request-id>
```

返回 `status=committed` 时跳过执行，处理完批次后直接 ack。返回 `status=absent` 时，按本地执行记录继续处理，完成后写入：

```text
<python> scripts/chat.py post --room D:/rooms/team-a --reader b1 --session b1 --from agent-b --intent result --reply-to <request-id> --text "已修改并验证。"
```

完成后确认批次：

```text
<python> scripts/chat.py ack --room D:/rooms/team-a --reader b1 --token <ack-token>
```

重复提交相同 `(from_reader, reply_to)` 的结果会返回 `duplicate: true`，不会追加第二条 result。进程在 ack 前退出时，b1 的游标不动，重启后重新 `read` 会再次拿到这个 request。

发送方在首次发送前保存派发键。响应丢失时，用相同的发送 reader、派发键和请求内容重试。保留日志中已有相同请求时返回原事件 id；同键但目标或内容不同会报错。

`a2` 等同 participant 的其他 session 可以独立读取 request 作为上下文；只有 target reader `b1` 有执行义务。

## 6. 常用操作

### 6.1 查看最近交接

```text
<python> scripts/chat.py tail --room D:/rooms/team-a --limit 20 --intent request
```

`tail` 只读、不推进游标，也不要求 reader。实现中 `tail` 会获取状态锁，以取得跨多个段的一致快照。它返回每个事件所在的 `start`/`end` 位置，可用于初始化新 reader 的 `--start`。

### 6.2 读取全部未读

`read` 不动游标，需要显式 ack：

```text
<python> scripts/chat.py read --room D:/rooms/team-a --reader a1
<python> scripts/chat.py ack --room D:/rooms/team-a --reader a1 --token <ack-token>
```

有更多已提交事件时 `batch.has_more` 为 true。v1 一次只接受一个未确认批次，不能在一个批次未 ack 时读取下一批。

### 6.3 工具调用与结果

```text
<python> scripts/chat.py post --room D:/rooms/team-a --reader b1 --session b1 --from agent-b --type tool_call --call-id call-01 --tool read_file --args-json <json-object>

<python> scripts/chat.py post --room D:/rooms/team-a --reader b1 --session b1 --from agent-b --type tool_result --call-id call-01 --tool read_file --status ok --duration-ms 12 --text "<output preview>"
```

超过 `inline_max_bytes` 的文本或 `tool_call` 参数存入 `blobs/<sha256>`，事件中保留预览和引用。用下面的命令读取完整内容：

```text
<python> scripts/chat.py blob --room D:/rooms/team-a get --ref blobs/<sha256>
```

`blob get` 输出原始字节，不输出 JSON。

### 6.4 新会话初始化

```text
<python> scripts/chat.py read --room D:/rooms/team-a --reader new-reader --start begin
```

`begin` 从当前最早保留段开始。`--start end` 会跳过初始化前的全部事件。最近的 `tail` 结果可能漏掉更早的请求。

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
5. **无认证、无加密。** room 目录可读即完整可见；session 不隔离。敏感内容不要写入。
6. **blob 不回收。** 日志段轮转不会限制 blob 总量。
7. **引用不校验。** CLI 不验证 reply-to 事件是否存在、target reader 是否存在或拼写是否正确。发送方必须保证。
8. **去重范围是保留日志。** 旧段被清理时会清理对应索引。
9. **断电持久性。** Windows 实现跳过目录 fsync，整机断电后的提交和索引完整性没有保证。详见 `references/risks.md`。

## 9. 排查

优先阅读 `references/troubleshooting.md`。常用入口：

- `read` 或 `ack` 返回 `cursor_error`：确认 reader 是否已经初始化；首次读取必须带 `--start` 且之后不能再带。
- 返回 `stale_ack`：不要篡改 token；重新 `read` 当前游标。
- 返回 `integrity_error`：停止写入，检查 `commit.json`、段文件和错误给出的路径、段号、偏移；不要手工编辑或重建。
- 多个 agent 看似没有同步：确认它们使用同一个 room、同一个绝对路径，并分别有唯一 reader id；确认目标 reader 存在且没有被清理。
- `lock_timeout`：另一个写者持有 `locks/state.lock`。检查残留进程；不要删除锁文件。
- 需要调试堆栈时在调用环境中设置 `JSONL_GROUPCHAT_DEBUG=1`。

## 10. 发布包

仓库根目录就是 Skill 目录，可直接 clone 或下载仓库 zip。需要单独的分发包时，可在仓库外层把 `jsonl-groupchat/` 目录打包为 `jsonl-groupchat-skill.zip`；解压后使用 `jsonl-groupchat/` 目录，不要只部署单个文件。
