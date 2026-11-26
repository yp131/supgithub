# 技术选型与决策

## 默认选型

| 决策 | 选择和理由 | 代价或替代条件 |
| --- | --- | --- |
| Python 与 uv | 沿用已验证的 Python 3.12 和现有锁文件。依赖统一经 uv 管理，虚拟环境使用 `.venv` | 需要在新环境安装 uv 并验证锁文件。Windows 用 Git Bash 运行脚本 |
| FastAPI、Pydantic、模板 | 一个 Python 进程提供类型化 API、少量服务端渲染页面和 Stream 生命周期，减少学习和构建成本 | 后台先用表单和表格。若将来需要复杂交互再上独立前端。FastAPI 的文件接收和生命周期均有现成机制 |
| SQLite + 私有卷 | 数据规模小、便于一条命令启动，事务可以直接保证文档版本和日志的一致性 | 单写入者，部署一个实例。若扩展多实例再迁移 Postgres，首次不引入 |
| SQLite 向量 + 精确余弦 | 首批合成资料规模约 5–10 篇，向量与有效版本同库。检索用可读的精确计算，易复现排名与问题 | 线性扫描随片段数增长。先记录延迟，出现实际瓶颈再选向量扩展或独立检索服务 |
| PDF 和 DOCX 解析 | 采用 `pypdf` 提取页面文字，`python-docx` 读段落，MD/TXT 走 UTF-8 | 复杂排版、带密码或扫描图像 PDF 给明确错误，兼容验收使用可提取文本的 PDF。无 OCR 依赖 |
| 薄模型适配 | 首版只支持一种已验证的 OpenAI 兼容请求协议，通过配置选择模型和供应商，Pydantic 契约支持工具决定、流式和用量 | 某些兼容网关会忽略 Schema 或省略用量。真实演示前验证工具调用、文字流、Token 计数与 Embedding。仅在确需时增加第二协议 |
| Python Agent 循环 | 明确编排“决定、执行、合成”，复用供应商的函数调用能力。工具由注册表控制 | 流程不依赖 Agent 框架，工具预算、错误返回和模型选择都需写测试 |
| 继续使用钉钉 Stream SDK | 保留已验证的长连接和回声接入，在适配器接入 FastAPI 生命周期 | SDK 连接状态、独立 ACK、卡片权限及客户端表现要在阶段 2 验证。卡片失败有文本兜底，必做流式仍在真实钉钉验收 |
| 保留 `unittest` | 现有测试和脚本已跑通，标准库 Mock 与异步测试够用，首版引入类型化 Fake LLM 和 Fake Embedding | pytest 的参数化体验更好。若用例和插件需求明显增长再迁移，由同一 `scripts/test.sh` 入口托管 |

官方依据包括 [uv 锁文件](https://docs.astral.sh/uv/concepts/projects/sync/)、[FastAPI 文件接收](https://fastapi.tiangolo.com/tutorial/request-files/)、[FastAPI 生命周期](https://fastapi.tiangolo.com/advanced/events/)、[PDF 文本提取](https://pypdf.readthedocs.io/en/stable/user/extract-text.html)、[DOCX 段落](https://python-docx.readthedocs.io/en/latest/user/quickstart.html)、[函数调用](https://developers.openai.com/api/docs/guides/function-calling)、[模型流式](https://developers.openai.com/api/docs/guides/streaming-responses)和[钉钉卡片示例](https://github.com/open-dingtalk/dingtalk-card-examples)。兼容供应商的具体行为仍需实测。

本阶段选择 DeepSeek 官方 Chat Completions 和 `deepseek-flash` 的非思考模式做最小探针。工具决策使用 `tool_choice=auto`，应用按流事件索引组装并验证参数后，才回传内存中的合成员工记录。DeepSeek 把 SSE 用量放在结束事件中，解析时兼容该事件携带 `choices` 的形状。探针通过 uv 运行，使用现有标准库 HTTP 工具，真实和离线结果分开记录。 [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [本轮探针证据](gates/DEEPSEEK_PROBE.md)

## 故障与恢复

| 故障 | 程序处理 | 用户或管理员反馈 |
| --- | --- | --- |
| 模型或 Embedding 超时 | 每个请求设端到端截止时间，外部调用有较短超时。尚未开始向用户发内容时最多重试一次，仍需剩余预算 | 群里收到明确的暂时不可用提示。索引失败则后台可见，保留原版本 |
| 限流 | 短退避，尊重合理的 `Retry-After`，超过剩余时间直接结束 | 显示模型繁忙，日志保留限流及重试次数 |
| 无效模型 Key | 401/403 一般直接失败并记录类型 | 群里收到模型服务不可用提示，管理员日志可按追踪 ID 找到鉴权失败 |
| 工具参数错或执行失败 | 返回结构化工具错误，由模型在预算内修正。无记录返回明确空结果，服务异常不编造数据 | 回复当前查询无法完成或没有记录，后台能看到真实执行状态 |
| 文档解析或向量化失败 | 失败记录移到 failed，保留受控错误码，临时产物可清理，原已索引版本仍有效 | 列表说明失败原因，修正后可重新上传 |
| 钉钉断连或卡片失败 | SDK 按生命周期重连，后台状态记录最近变化。首卡确定未投放时降级成文本。已开始的回复只尝试更新同一张卡片 | 客户端已接到消息时尽量给兜底。完全断连时通过后台状态发现问题 |
| 重复消息或外发结果不明 | 以业务消息 ID 做持久去重，尽快 ACK，重复送达只确认。外发未知结果记 unknown，禁止盲目补发 | 一条输入在可确认场景只生成一条回复。日志能关联同样的消息 ID 和请求 ID |

## 配置、脚本和日志

- `.env.example` 规划增加 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、模型白名单、Embedding 三项、`APP_TIMEZONE`、数据目录、`PUBLIC_BASE_URL`、管理凭证及链接签名密钥。模板只写变量名和无秘密示例。设置页支持白名单内聊天模型切换，下一个请求读取新设置。Embedding 改动需要重建索引。
- 日志统一输出时间、级别、事件名、`request_id`、通道、耗时、状态和安全错误码。轮转到 `logs/`。对话详情和 Token 在后台数据库查询。运行日志避免写入完整对话、密码、模型 Key、回复 webhook 或签名 URL。
- `scripts/start.sh` 是本地启动入口，`scripts/test.sh` 运行无外网的自动化用例，`scripts/deploy.sh` 作为后续部署入口。部署可用一个常驻容器或 VM，挂载本地持久卷并提供 HTTPS。发布前在干净目录复现。
- 管理端使用独立管理员凭证、HTTPS 和写操作防跨站校验。公开预览只返回一段合成文档。模拟 API 路由仅允许应用凭证访问，应用固定到配置的模拟服务地址。线上部署不启动第二个同 AppKey Stream 实例。

## 待确认的选择

1. 是否采用 FastAPI 服务端渲染和单实例 SQLite。
2. 哪家模型服务和哪个模型可用于真实测试，尤其是中文 Embedding、工具调用、流式和用量行为。
3. Demo 放在哪里，手机引用的 HTTPS 域名、钉钉卡片权限和面试官进群方式能否尽早验证。若采用视频交付，引用跳转仍需在真实测试环境可展示。
