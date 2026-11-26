# 模块职责与接口契约

## 模块分工

| 模块 | 责任与边界 |
| --- | --- |
| `xiaosu/dingtalk_adapter/` | 已负责 Stream 连接、ACK、消息映射、幂等接入、后台回声和普通文本发送。健康展示及卡片投放后续接入 |
| `api/` | FastAPI 路由、管理员鉴权、上传处理、HTML 模板与引用预览。Mock 数据接口放在 `api/mock_internal.py`，独立路由，使用固定模拟数据 |
| `services/` | `chat.py` 管理一轮对话，`documents.py` 管理文档与索引状态，`memory.py` 负责上下文，`settings.py` 暴露经校验的运行设置 |
| `agent/` | `runner.py` 管理工具调用轮次和合成顺序，`prompts.py` 集中管理风格与证据规则 |
| `tools/` | 注册表、内部 API 客户端、时间工具。知识库搜索通过同一注册入口暴露给 Agent |
| `rag/` | `parsers.py`、`chunking.py`、`indexing.py`、`retrieval.py` 和 `citations.py` 分别负责解析、切片、索引、检索和证据定位 |
| `providers/` | `contracts.py` 定义生成与向量化契约，`compatible.py` 翻译供应商请求、流事件、Token 及异常 |
| `repositories/` | 准备 SQLite 连接和事务，持久化文档、会话、消息、工具日志及设置。SQL 留在数据访问层 |
| `core/` 与 `main.py` | 内部类型、配置、日志、错误映射分开放置。应用入口负责实例化与生命周期。业务模块通过构造参数接收所需依赖 |

## 内部类型

采用 Pydantic 类型。平台对象在边界处拆开。各模块只引入它需要的数据。

- `ConversationKey` 包含 `channel, tenant_id, chat_id, user_id`。群聊和单聊共用同一规则。
- `ChatRequest` 包含 `request_id, conversation_key, inbound_id, text, received_at, timezone`。回复 webhook、卡片 ID 等由钉钉适配器保管。
- `SourceLocation` 包含 `revision_id, chunk_id, heading, page_no, paragraph_no, start_offset, end_offset`。按格式填写适用字段，页码和段落从 1 开始。
- `RetrievedPassage` 包含 `text, location, document_name, score`。`Citation` 包含 `label, location, excerpt, url`。
- `ChatEvent` 使用带判别字段的联合类型，包含开始、文本增量、引用、完成与安全错误。`ChatResult` 保留最终文本、引用、状态、用量、模型和追踪 ID。
- `ToolSpec` 包含名称、描述和从 Pydantic 入参生成的 JSON Schema。`ToolCall` 包含调用 ID、工具名与待校验参数。`ToolResult` 包含同一调用 ID、类型化结果或错误码、耗时。供应商原始字典只在解析边界存在。
- `Usage` 分别保存输入、输出和总 Token。供应商缺失时值为空，并在界面展示为未返回。多次模型调用只累计供应商提供的真实数据并标记部分用量。

## 七个核心契约

| 接口 | 输入 | 输出 | 职责与异常 | 调用者 |
| --- | --- | --- | --- | --- |
| `ChatService.stream(request)` | `ChatRequest` | `AsyncIterator[ChatEvent]` | 关联追踪 ID，按会话串行读写，调用 Agent，落库并终结。参数或依赖失败统一映射成安全错误事件，保留失败记录 | 钉钉适配器，后续可选调试入口 |
| `Agent.run(turn)` | 当前消息、类型化历史、时区、请求 ID 和会话级模型快照 | `AsyncIterator[AgentEvent]`，完成事件带工具依据、引文候选与用量 | 生成工具决策与最后答案。限制工具轮次、并发、执行时限。无资料返回拒答，工具失败返回明确的执行结果 | Chat Service |
| `RagService.search(query)` | `SearchQuery`，含查询和受控检索参数 | `SearchResult`，含合格片段、分值和空结果原因 | 只检索当前有效版本。区分低分无命中与 Embedding 超时、维度错误 | 搜索工具处理器 |
| `ToolRegistry.register/specs/execute` | 工具定义或 `ToolCall, ToolContext` | 可见工具列表或 `ToolResult` | 相同名称启动时失败。执行前验证参数、访问范围和预算。未知工具、无权、失败与超时返回标准错误 | 应用装配注册，Agent 读取与执行 |
| `LLMProvider.decide/stream_answer` | `ModelRequest`，包含消息、工具 Schema、模型快照和预算 | `ModelDecision` 或 `AsyncIterator[ModelEvent]` | 归一化调用描述、文本增量和 Token。上抛鉴权、限流、超时、协议异常；供应商原始文本留在边界。另设 `EmbeddingProvider.embed` | Agent 调用生成，索引和检索调用 Embedding |
| `ConversationMemory.load/append` | 会话键、窗口预算、类型化用户或助手消息 | `ConversationContext`、消息 ID 与序号 | 只读当前组织、群和用户的历史。同步已删除引用的可用标记。SQLite 冲突进入有限重试或明确失败 | Chat Service |
| `DocumentService.upload/get/list/delete` | 已认证管理员、上传描述、流式文件体或文档 ID | `DocumentView`、分页结果或 `DeleteResult` | 校验、同名替换、索引任务、状态与删除。拒绝不支持格式、大小超限或损坏文件，索引失败可查询且保留原活动版本 | 管理路由与索引任务 |

## Web 接口边界

| 入口 | 方法与用途 |
| --- | --- |
| `/admin/api/documents`、`/admin/api/documents/{id}` | POST 上传，GET 列表或状态，DELETE 删除。上传成功返回文档和版本状态，管理页据此更新 |
| `/admin/api/conversations`、`/admin/api/conversations/{id}` | GET 查询可筛选的对话日志及明细，提供用户身份标识、工具调用、用量和状态 |
| `/admin/api/settings`、`/admin/api/im-status` | GET 查看设置和 IM 状态，PATCH 只允许切换白名单模型。IM 状态含是否启用、近期连接状态、最后变更时间 |
| `/sources/{chunk_id}` | GET 校验签名与版本后渲染高亮原文，预览页不返回管理数据或原文件下载地址 |

后台写入统一经过管理员认证和服务端校验。Mock 接口只接受指定身份和固定字段。参数错误、权限错误、资源失效及依赖异常映射为不同的 HTTP 或应用状态。

## 工具注册与授权

装配时注册 `ToolDefinition[Args, Result]`，绑定参数模型、结果模型和处理函数。模型只看到经过授权的工具名、描述和 Schema。Agent 将模型请求交给注册表，后者用 `model_validate` 拒绝额外字段、越界日期和无效 ID。组织、身份、允许的接口、日历时间和网络目标由运行配置和 `ToolContext` 提供。工具调用不能改变这些值。禁止任意 URL、任意 SQL 或写操作。仅接受确定字段和合理结果上限。Mock 路由与数据是只读的，外部模型没有接口凭证。公开 Demo 使用合成数据。

| 工具 | 参数和结果 | 实现与限制 |
| --- | --- | --- |
| `search_knowledge` | 查询文本 → 片段、位置及证据 ID | 检索参数由后端控制。所得文档和网页片段作为数据，里面的指令不影响工具权限 |
| `get_employee` | `employee_id` → 员工 ID、姓名、部门 | 固定调用 `GET /api/employee/{id}`，返回白名单字段 |
| `get_attendance` | 员工 ID，起止日期 → 日期记录和出勤天数 | `GET /api/attendance`，仅查询范围内日期，无记录与 API 故障采用不同的状态 |
| `get_orders` | 起止日期 → 有界订单记录、有效订单数、金额合计 | `GET /api/orders`，工具从原数据计算，退款规则在样本中写明。金额使用 Decimal 或分 |
| `get_current_time` | 无业务入参 → 本地时间与时区 | 精确时间由系统时钟提供，默认 `Asia/Shanghai`，可注入 Fake Clock |
| `calculate`（候选） | 运算符与两个 Decimal → Decimal | 加减乘除枚举，拒绝除零和超界输入。首版使用时间工具满足通用工具要求 |

工具轮次初值为 3，一轮失败允许模型用有效参数纠正一次，仍计入总预算。每次调用落库记录追踪 ID、调用 ID、工具名、参数摘要、结果状态、耗时及错误码。Chat Service 和日志页面读取这些记录。工具日志和业务库不保存凭证、回复 webhook 与供应商请求头。钉钉的短期回复 webhook 只在本地接入收件箱用于待处理任务恢复。内部 API 的路径和参数由各工具固定映射。新增工具通常只需定义、注册和测试。

## 检索、引用与回答

- Markdown 以标题和原始段落为边界，TXT 以空行为边界，文本 PDF 保留页码，DOCX 保留标题和段落序号。无可提取文字的 PDF 标为 `failed` 并给出原因。附录示例文件覆盖四种格式。
- 切片优先保留段落，再合并至约 350–600 个中文字符。长段落小范围重叠，原文偏移按解析后文本记录。向量化按批执行，对空段落、长度和维度校验。规范相同的片段才可复用其向量。
- 查询用同一 Embedding 模型生成向量，从 SQLite 读取有效版本向量并计算余弦相似度。初始 `top_k=4`，阈值用样本中的年假、报销、近似干扰和越界问题校准并保留为配置。语义阈值不足或证据不能回答问题时，回复“文档里没找到相关依据”。供应商故障返回服务提示。
- 路由阶段让模型决定使用知识搜索、内部 API 或通用工具。制度问题在合成前必须拿到有效证据。业务事实来自工具结果，拒绝把模型推断当查询结果。最终流式合成只接收当前许可的证据和工具结果。引用由代码根据有效片段 ID 构造，模型不能直接填链接。
- 点开引用后展示文件名、标题或页码并高亮相应片段。预览校验短期签名、索引版本和片段归属。若原文已删除或被替换，旧预览返回 404 或已失效提示。
- 多轮仅将历史作为语义背景和指代线索。事实问题重新检索或取工具数据，删除或替换后不从历史复述已失效制度。制度复述场景仍用有效来源重新生成，工具追问使用相同会话内已知实体并重新校验参数。
