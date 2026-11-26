# 钉钉接入可靠性与复测

本轮只实现钉钉接收、专用 SQLite 收件箱、后台回声与独立文本发送。真实钉钉环境的当前版本仍待联调。修改前 Git 检查点为 `checkpoint/dingtalk-reliability-20261125`。

## 收件与 ACK

SDK 0.24.3 默认等待回调函数返回才发 ACK。当时的回调还要等待无显式超时的 webhook。现在继续使用 SDK 建立 Stream 连接和处理系统消息，机器人文本回调由 `XiaosuStreamClient` 单独处理。若能识别回调投递 ID，非法 JSON 返回 400，存储失败或收件箱满返回 500。有效非文本和空文本被确认后略过。 [钉钉 Stream 协议](https://open-dingtalk.github.io/developerpedia/docs/learn/stream/protocol/)

```mermaid
sequenceDiagram
    participant D as 钉钉 Stream
    participant A as XiaosuStreamClient
    participant I as SQLite inbox
    participant W as InboxWorker
    participant S as DingTalkReply
    D->>A: 文本回调
    A->>I: 校验并写入 received，提交事务
    I-->>A: 新任务或已有 request_id
    A-->>D: ACK 对应投递 ID
    A->>I: ACK 尝试结束后释放为 pending
    W->>I: 领取 pending，运行处理器
    W->>I: 保存答案和处理状态为 ready
    W->>I: 领取 ready，标记 sending
    W->>S: POST 纯文本
    W->>I: 记录外发结果或下一次尝试
```

使用应用隔离的 SQLite 文件，优先按 `msgId` 去重，缺失时回退到此次投递 ID。重复送达使用相同的 `request_id`，不会新建任务或重新调用业务。ACK 后还未释放的任务，重启恢复时会成为 `pending`。运行中若释放失败，`received` 记录达到短宽限仍会被领取。ACK 本身限时 2 秒。已落库任务即使没有成功发送 ACK，也可继续执行。成功 ACK 表示已接收，群回复以独立发送状态为准。

## 状态和重试

| 情况 | 持久记录和行为 |
| --- | --- |
| 业务成功 | `process_status=processed`，答案保存为 `ready`。重启可直接继续外发 |
| 普通业务异常 | `processing_failed`，保存可发送的友好提示。无需再跑业务 |
| 模型或处理超时 | `model_timeout`。默认单次最多 15 秒，剩余 webhook 有效期足够时隔 1 秒再尝试一次，最终发送超时提示。目前用替身验证 |
| HTTP 429 | 明确拒绝时按退避和数字型 `Retry-After` 延迟，最多 3 次发送，受 webhook 到期约束。重试只使用已保存答案 |
| 可判定失败 | 非零业务码、明确的 HTTP 拒绝或 webhook 过期记录 `send_failed`，停止自动发送 |
| 发送结果未知 | 网络或响应超时、部分 HTTP 响应、非法 JSON 或异常结构记录 `send_unknown`。进程在 `sending` 中中断也归此类，避免重复投放 |
| 结果落库暂时失败 | worker 先重试写入已得到的结果，期间不重复 POST |

钉钉 webhook 请求设置 5 秒网络操作超时。只有明确的零业务码记为 `sent`。处理状态与发送状态分开保存，所以友好提示送达仍保留原本的失败类型。回声仍支持 `ping → pong`，其他文本按原行为回复。工作线程构造函数接收异步 `processor`，输入是内部 `ChatInput`。后续在此把会话字段转换为 `ChatRequest` 并接入 `ChatService.stream`，钉钉回复地址继续留在适配层。

## 重启及边界

- 默认收件箱位于 `xiaosu/data/dingtalk/`，可用 `DINGTALK_INBOX_DIR` 选择本机持久目录。启动先获得文件锁，再恢复未派发和处理中任务。`ready` 答案保持可发送。`sending` 保留未知结果记录并清除短期回复凭证。避免同时使用同一 AppKey 配不同收件箱目录。
- 为恢复仍可发送的消息，短期 session webhook 放在专用 SQLite 的未完成任务中，结束后从逻辑记录清空。数据库文件仍应受本机 ACL 或卷权限保护，并从同步、备份和 Git 发布范围排除。ACK、发送与存储日志只记录请求 ID、状态和安全错误码，不输出正文、原始响应或凭证。
- 收件箱满、磁盘故障或程序尚未落库时，没有本地消息可恢复。钉钉机器人消息的重投行为不能依赖失败 ACK。重启后 webhook 已过期时只能记录 `send_failed`。崩溃在业务完成但保存结果之前，恢复可能重跑业务，后续有副作用的工具还需使用同一请求 ID 实现各自幂等。HTTP 外发与本地状态写入之间也无法给出端到端恰好一次保证。
- 当前是单机单 worker 的小规模实现。终态记录保留消息 ID 用于去重，长期清理策略待真实负载确认。SDK 连接票据请求与重连沿用现有实现，本轮未做真实断网、平台限流或回复地址兼容性验证。

## 真实钉钉群聊复测

1. 在本机 `xiaosu/.env` 配置两项钉钉凭证。停止旧回声进程，保留收件箱目录，只启动一个实例。从仓库根目录在 Git Bash 执行 `bash xiaosu/scripts/start.sh`。
2. 在测试群发一次 `@小苏 ping`，期望收到一条 `pong`。再主动发两条内容相同、各自独立的测试消息，期望每条各有一条回复。
3. 在 `xiaosu/logs/xiaosu.log` 核对同一个 `request_id` 的 `message_received → message_ack → message_processed → message_delivery`，正常回复应为 `sent`。若有重复投递，检查是否复用请求 ID、只发生一次业务处理。两次主动发送不能替代重复投递测试。
4. 停止并重启单个实例，确认 `inbox_recovered` 日志后再发一条新测试消息。受控验证重启中断、HTTP 429、非零业务码和非法 JSON 使用 `bash xiaosu/scripts/test.sh` 的本地替身，无需在真实群触发故障。
