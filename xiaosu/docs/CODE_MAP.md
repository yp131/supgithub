# 项目代码地图

路径相对于 Git 根目录。以下明确标注现有路径和拟建路径。进入开发后，每个实现提交同时核对该地图。

## 现有路径

| 路径 | 当前作用 |
| --- | --- |
| `AGENTS.md` | 改动、测试和提交规则 |
| `xiaosu/xiaosu_bot.py` | `main` 装配单实例收件箱、Stream 客户端和后台 Worker。RAG 模式在同一进程启动回环预览服务，Echo 模式可用于回滚 |
| `xiaosu/dingtalk_adapter/stream.py` | `XiaosuStreamClient.route_message` 处理机器人回调与 ACK，`XiaosuBot.accept` 校验并持久接收 |
| `xiaosu/dingtalk_adapter/inbox.py` | 钉钉专用 SQLite。`Inbox.accept/release/claim/recover` 管理幂等、派发与重启恢复。`mark_stream_started/finish_stream` 持久化卡片投递状态 |
| `xiaosu/dingtalk_adapter/worker.py` | `InboxWorker` 领取任务，调用处理器并记录发送结果。RAG 模式通过 `stream_processor` 调用 `RagReply`，Echo 模式使用 `echo_message` |
| `xiaosu/dingtalk_adapter/rag_reply.py`、`xiaosu/dingtalk_adapter/card.py` | `RagReply` 把 `ChatService` 事件转成钉钉卡片更新或文本回复。`DingTalkCards.start/write/finish` 创建、流式更新和完成卡片。已确认创建的卡片遇到流式错误时，尝试用最终答案更新同一张卡片 |
| `xiaosu/dingtalk_adapter/reply.py` | `DingTalkReply.send` 校验回复地址、有效期、HTTP 和业务码，并区分明确失败与结果未知 |
| `xiaosu/tests/test_xiaosu_bot.py`、`xiaosu/tests/test_predev_gate.py` | 跑真实 SQLite、模拟 WebSocket 和回环 HTTP 的回归，覆盖 ACK 顺序、异常及恢复；保留原模型探针测试 |
| `xiaosu/scripts/start.sh`、`xiaosu/scripts/test.sh` | 应用和测试入口。`XIAOSU_CHAT_MODE=rag` 启动检索问答，`XIAOSU_CHAT_MODE=echo` 启动 Echo |
| `xiaosu/scripts/probe-deepseek.sh`、`xiaosu/scripts/probe_deepseek.py` | 独立 DeepSeek 探针。入口为 `main`，`probe_capabilities` 验证文本、工具和流式，`read_stream` 按索引组装工具参数，`verify_failure` 验证异常分类 |
| `xiaosu/tests/test_deepseek_probe.py` | DeepSeek 离线替身用例，经 `scripts/test.sh` 执行。真实响应另见 [DeepSeek 探针报告](gates/DEEPSEEK_PROBE.md) |
| `xiaosu/pyproject.toml`、`xiaosu/uv.lock`、`xiaosu/.env.example` | 当前依赖、锁文件与配置变量名 |
| `xiaosu/app/bootstrap.py` | `load_index/load_chat` 装配本地索引、DeepSeek、会话存储和引用签名。检索阈值由 `RAG_SCORE_THRESHOLD` 配置 |
| `xiaosu/app/services/chat.py`、`xiaosu/app/services/memory.py` | `ChatService.stream` 检索证据、调用模型并发出增量及最终结果。`ConversationMemory.resolve/save` 以组织、群和用户分隔会话，在 SQLite 保存结果 |
| `xiaosu/app/rag/markdown.py`、`xiaosu/app/rag/embeddings.py`、`xiaosu/app/rag/index.py` | Markdown 切片保留原文行号。`LocalBge` 生成 512 维向量，`KnowledgeIndex.upsert/delete/search` 管理文档版本和相似度检索 |
| `xiaosu/app/providers/deepseek.py` | `ModelProvider` 定义流式接口。`DeepSeekProvider.stream` 处理 SSE、实际 Token 用量以及 API 错误 |
| `xiaosu/app/rag/citations.py`、`xiaosu/app/api/sources.py` | `SourceLinks.citation/allowed` 生成和校验绑定到配置地址的限时签名。切换地址后请重新生成引用。`source_app` 的 `/sources/{chunk_id}` 按索引定位原文 |
| `xiaosu/app/knowledge_cli.py`、`xiaosu/scripts/knowledge.sh` | Markdown 文档入库、删除和本地问答入口 |
| `xiaosu/tests/test_rag_chat.py` | Mock 模型和真实临时 SQLite 测试，覆盖检索问答、拒答、引用校验、索引替换与删除、API 失败和会话隔离 |
| `xiaosu/sample_data/员工手册.md` | 年假、报销等制度样本 |
| `xiaosu/docs/` | 架构文档。当前钉钉流程、状态和群聊复测见 [接入可靠性](gates/DINGTALK_RELIABILITY.md) |
| `xiaosu_bot_42077366.py` | 根目录原始样例，可追溯钉钉接入起点。面试入口使用 `xiaosu/` 项目版 |

## 当前 RAG 调用路径

```mermaid
flowchart LR
    Stream[钉钉 Stream] --> Inbox[SQLite 收件箱]
    Inbox -->|持久化后确认| ACK[ACK 200]
    Inbox --> Worker[InboxWorker]
    Worker --> Reply[RagReply]
    Reply --> Chat[ChatService.stream]
    Chat --> Index[KnowledgeIndex.search]
    Chat --> Model[DeepSeekProvider.stream]
    Chat --> Memory[ConversationMemory.save]
    Chat --> Sources[SourceLinks.citation]
    Reply --> DingTalk[钉钉流式卡片或文本回复]
    Sources --> Preview[签名原文预览]
```

在 Git 根目录用 `bash xiaosu/scripts/test.sh` 执行全量测试。群聊故障按同一 `request_id` 关联 `xiaosu/logs/xiaosu.log` 的接收、ACK、业务完成和投递，核对 SQLite 收件箱的 `phase` 与 `stream_started`。`card_http_error` 提供卡片调用出错的路径和 HTTP 状态，`card_finished_after_stream_error` 表示通过整卡更新完成。`send_unknown` 时保留待核实状态，避免向同一消息重复发回复。预览默认在本机回环监听，手机打开原文需要可达的 HTTPS `PUBLIC_BASE_URL`。

## 拟建后端地图

表中的简写以 `xiaosu/app/` 为前缀。现有脚本继续作为开发参考，切换启动入口须在批准后的相关阶段通过回归测试。

| 文件或目录 | 核心入口 | 从哪里调用 |
| --- | --- | --- |
| `main.py` | `create_app`、lifespan | 启动脚本进入此处，装配仓储、模型、工具、服务和适配器 |
| `core/` | `contracts.py`、`settings.py`、`logging.py`、`errors.py` | 所有入口统一类型、可验证配置和安全错误 |
| `api/documents.py`、`api/admin.py`、`api/mock_internal.py` | 文档 API、管理页面、合成数据 HTTP | 管理页调用文档与设置服务，工具走指定 Mock 路由 |
| `services/documents.py`、`services/settings.py` | `DocumentService`、`SettingsService` | 管理 API 处理文档和模型，Chat 请求读取设置快照 |
| `agent/runner.py`、`agent/prompts.py` | `Agent.run`、决策和合成提示 | Chat 调 Agent，Agent 调模型和工具 |
| `tools/registry.py`、`tools/internal.py`、`tools/time_tool.py` | `ToolRegistry`、内网查询、当前时间 | `main.py` 装配，Agent 使用统一 Schema 和执行入口 |
| `rag/parsers.py`、`rag/chunking.py`、`rag/indexing.py` | 解析、切片、`build_revision` | 上传与索引任务调用，结果写到归属版本 |
| `providers/contracts.py`、`providers/compatible.py` | `LLMProvider`、`EmbeddingProvider`、兼容客户端 | Agent 和 RAG 使用契约，真实接口细节在 Provider |
| `repositories/` | `db.py`、`schema.sql`、`documents.py`、`conversations.py`、`logs.py`、`settings.py`、`deliveries.py` | 上层通过仓储读写，SQLite 会话键与活动版本集中检查 |
| `templates/` | 文档页、日志列表、设置页、引用预览 | FastAPI 仅渲染需要的信息 |

如给 `repositories/` 增加 `__init__.py`，该目录正好 8 个文件。更多职责放子目录或与相应查询合并。测试按 `tests/unit/`、`tests/integration/` 增长，单 Python 文件控制在 500 行内。

## 修改入口速查

| 目的 | 首看 |
| --- | --- |
| 增加工具 | `tools/` 与 `main.py` 注册区 |
| 调整 RAG 回答模板 | `xiaosu/app/services/chat.py` 的 `evidence_messages` |
| 调整检索分数和片段数 | `xiaosu/app/bootstrap.py` 的阈值配置、`xiaosu/app/rag/index.py` 的 `KnowledgeIndex.search` |
| 调整会话追问范围 | `xiaosu/app/services/memory.py` 的 `ConversationMemory.resolve` |
| 调整卡片渲染 | `xiaosu/dingtalk_adapter/rag_reply.py` 的 `format_answer` |
| 增加工具审计字段 | `tools/registry.py`、`repositories/logs.py` |
| 替换模型供应商 | `providers/contracts.py`、`providers/compatible.py`、`core/settings.py` |

今后改动入口、目录、契约或日志字段时，更新本页相关路径、类名及验证方式。需要现场改动时参阅 [面试现场修改指南](INTERVIEW_MODIFICATION_GUIDE.md)。
