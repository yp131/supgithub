# 数据库设计

目标是一个本地 SQLite 数据库，使用 Python `sqlite3`。应用写入单机持久盘，每个连接显式启用外键和有限忙等待。WAL 用于让后台查询和索引写入相互影响更小，写入仍然保持短事务和顺序。数据库和上传文件置于独立数据目录，区别于源码、版本控制和日志。 [SQLite WAL](https://sqlite.org/wal.html) · [SQLite 外键](https://sqlite.org/foreignkeys.html)

## 表结构

| 表 | 主键、字段与关联 | 约束及索引 |
| --- | --- | --- |
| `documents` | `id`，`name_key, display_name, active_revision_id, latest_revision_id, deleted_at, created_at`。版本指针引用本文件版本 | 对未删除文档设置规范化名称唯一索引。激活时确认版本归属。删除后可用同名创建新文档 |
| `document_revisions` | `id`，`document_id` 外键，内容哈希、格式、字节数、内部文件路径、`status`、失败码、索引配置签名、时间 | 按文件 ID、状态和时间索引。状态为 `pending/indexed/failed`。复用依据包含内容哈希、解析版本和 Embedding 配置，查询限定有效文档及版本 |
| `document_chunks` | `id`，`revision_id` 外键，顺序、文本、标题、页码、段落、文本偏移、片段哈希、维度、归一化向量 BLOB | `(revision_id, ordinal)` 唯一。向量存 float32，并验证模型签名和维度。按切片内容和模型查复用，实际检索连接活动版本 |
| `conversations` | `id`，`channel, tenant_id, chat_id, user_id, created_at, updated_at` | 四段自然键唯一，所有会话内读取先通过四段键查 ID，组织边界由真实接入身份固定 |
| `messages` | `id`，`conversation_id` 外键，`seq, request_id, role, text, status, citations_json, model, input_tokens, output_tokens, total_tokens, created_at` | 会话内序号唯一，`(request_id, role)` 唯一。管理员按时间、会话与状态筛选。引用元数据保留片段 ID 与当时位置，读引用仍需校验活动状态 |
| `tool_call_logs` | `id`，`user_message_id` 外键，`request_id, attempt_no, provider_call_id, name, safe_args_json, status, duration_ms, error_code, created_at` | 按追踪 ID 查询，调用日志不保存密钥、第三方全量响应或防护外的个人资料 |
| `system_settings` | `key`，`value_json, updated_at` | 明确白名单，当前允许聊天模型 ID。有效配置先通过模型白名单和 Pydantic 校验。供应商凭证、URL 白名单由环境管理 |
| 钉钉 `inbox`（已实现，独立 SQLite） | 以应用隔离收件箱，`message_id` 主键、`request_id` 唯一。持久保存处理、外发及可重试状态 | 优先使用业务消息 ID。后续业务库使用 `request_id` 关联，初版不增加重复的 IM 交付表 |

```mermaid
erDiagram
    DOCUMENTS ||--o{ DOCUMENT_REVISIONS : owns
    DOCUMENT_REVISIONS ||--o{ DOCUMENT_CHUNKS : contains
    CONVERSATIONS ||--o{ MESSAGES : contains
    MESSAGES ||--o{ TOOL_CALL_LOGS : triggers
    INBOX ||--o{ MESSAGES : request_id_logical_link
```

图中 IM 通过追踪 ID 与问答记录关联，实际无需给这两张表建立反向外键。每个请求通常有一条用户消息和一条助手记录。工具日志关联用户消息，因此模型失败时仍可保留已经执行的工具调用。Token 总量缺失或部分缺失时按供应商返回数据保存，便于后台区分。

## 事务与恢复

1. **上传。** 文件先按限额流写到私有临时目录，计算哈希后原子改名为内部文件名，再用短事务登记待处理版本。任务重启时扫描 pending。未登记的临时文件由清理任务按时间回收。
2. **激活。** 解析和网络向量化在事务外。写入完整切片、标记 indexed 和切换活动版本在一个事务中完成，切换时验证最新版本与删除标记。新内容失败后继续使用可用的旧活动版本，管理页同时显示失败原因。
3. **删除。** 同一事务内清空活动指针、删除相应切片并打删除标记，防止缓存或待处理任务让旧内容重新可见。保留必要的元数据以供定位，随后移除磁盘文件，失败的文件清理可再次执行。
4. **对话。** 锁只影响同一会话。先持久化用户消息和幂等状态，外部调用在事务外执行。完整、拒答、失败或部分流式答案分别记录。后台按请求查看同一会话的两条消息和工具记录。
5. **发送。** 钉钉专用收件箱临时保存短期回复 webhook，以便重启恢复未发送任务。到期不使用，进入终态时清空。进程在 POST 期间中断或响应不确定时标记 `send_unknown`。只重试明确拒绝接收的 HTTP 429，详见 [钉钉状态与恢复](gates/DINGTALK_RELIABILITY.md)。

## 存储与演进

| 位置 | 内容 |
| --- | --- |
| SQLite | 文档状态和版本、切片和向量、会话、工具日志、设置和消息去重记录 |
| 私有磁盘 `data/uploads/` | 按不可预测内部名存上传原文件和临时文件，管理和引用通过应用接口读取 |
| `logs/` | 文本或 JSON Lines 运行诊断，独立于后台的对话记录。轮转并过滤密钥、授权头和回复地址 |
| 环境变量 | 钉钉与模型凭证、管理凭证、签名密钥、模型白名单和服务 URL。真实 `.env` 留在部署环境 |

首版在 `repositories/schema.sql` 中维护首次迁移，加 `PRAGMA user_version` 和显式版本检查。后续迁移先备份 SQLite 与上传目录，并保留演示快照。持久卷必须本机可锁定。跨实例共享和外置数据库按后续实际负载决策。
