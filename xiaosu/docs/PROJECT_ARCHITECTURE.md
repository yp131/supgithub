# 小苏后端架构设计

状态为设计待确认。下文提到的模块和接口是开发目标，现有能力以资产审查为准。

## 现有项目资产审查报告

以下为架构审查时的资产快照。钉钉持久接入的当前状态见 [接入可靠性](gates/DINGTALK_RELIABILITY.md)。

| 项目 | 检查结果 | 可复用内容或缺口 |
| --- | --- | --- |
| 根目录与 Git | Git 根目录为 `E:/AI coding`，应用目录为 `xiaosu/`。审查开始时 `main` 只有提交 `e6fcf5e`，仅跟踪 `AGENTS.md` | 应用文件仍未跟踪。根目录另有钉钉客户端安装目录、原始试跑脚本和 Python 缓存，后续提交应用时需明确选择路径 |
| 协作规范 | 根目录 `AGENTS.md` 要求每次改动对应一个提交，编写或更新相关测试并在交付前验证 | 开发阶段按可验收切片提交 |
| 运行环境 | Python 3.12.13、uv 0.12.3、`xiaosu/.venv`，已有 `pyproject.toml` 和 `uv.lock` | 当前唯一直接依赖为钉钉 Stream SDK，锁定结果为 0.24.3 |
| 钉钉接入 | `xiaosu_bot.py` 从环境取凭证，注册机器人消息 topic，解析文本后通过 SDK 回复，并返回成功 ACK | 复用 SDK、topic、文本解析和回复能力。用户此前确认群里可收发。本轮通过离线测试核对回调逻辑，真实群里的重复回复修复、卡片流式和手机引用仍待复验 |
| 去重与日志 | 当前脚本按机器人消息 ID 去重，保留最近 2,048 个 ID，SDK 同步回复放到线程执行，回复结束后确认回调 | 内存去重随进程重启清空。已提供 `logs/xiaosu.log` 写入逻辑，尚无持久会话、工具日志或状态监视 |
| 配置与命令 | 已有 `.env.example`、`.gitignore`、`scripts/start.sh` 和 `scripts/test.sh`，真实凭证没有出现在跟踪文件中 | 当前模板只有钉钉配置，部署脚本和模型配置待开发 |
| 测试与资料 | 3 个 `unittest` 测试覆盖重复投递、相同内容的不同消息及失败后重投。已有一份 Markdown 员工手册 | 可复用测试样式和手册。入职指南、FAQ、其余格式样本、内部 API 假数据与 Mock LLM 待补 |
| 其他业务代码 | 工作区未发现后端 Web、文档管理、RAG、Agent、数据库、模型适配或管理后台 | 根目录原始脚本也是回声样例。后续以应用目录的项目版为唯一实现入口 |

## 推荐架构

采用 Python 模块化单体。一个 FastAPI 进程提供管理后台、引用预览与模拟 API，并在生命周期中启动一个钉钉 Stream 客户端。业务模块使用普通函数和少量明确接口。部署使用一个有本地持久卷的实例，手机访问引用需要公网 HTTPS。

```mermaid
flowchart LR
    Ding["钉钉群聊和单聊"] --> Adapter["钉钉适配器"]
    Admin["管理后台"] --> Api["FastAPI 路由与模板"]
    Adapter --> Chat["Chat Service"]
    Api --> Docs["Document Service"]
    Api --> AdminSvc["日志和设置查询"]
    Api --> Preview["引用预览"]
    Chat --> Memory["Conversation Memory"]
    Chat --> Agent["Agent"]
    Agent --> Registry["Tool Registry"]
    Agent --> Provider["LLM Provider"]
    Registry --> Rag["RAG 检索"]
    Registry --> Tools["员工、考勤、订单、时间"]
    Tools --> Mock["独立路由的只读 Mock API"]
    Docs --> Rag
    Rag --> Embedding["Embedding Provider"]
    Rag --> Repo["数据访问"]
    Memory --> Repo
    Chat --> Repo
    AdminSvc --> Repo
    Preview --> Repo
    Repo --> DB[("本地 SQLite")]
    Docs --> Disk[("私有上传目录")]
```

入口适配器负责识别发送人、确认回调、排队及显示回复。它将钉钉对象转换为 `ChatRequest`，应用服务只接收内部类型。Chat Service 负责整轮生命周期，Agent 负责模型选工具与答案合成，工具和 RAG 独立执行并返回结果。Web 后台和钉钉共享文档与日志数据。若后续增加调试聊天入口，也调用相同的 Chat Service。

## 笔试范围与扩展边界

| 范围 | 设计覆盖 |
| --- | --- |
| A · 本次必做 | 四种文档格式计划支持 MD、TXT、文本 PDF、DOCX，题面最低为三种。后台提供上传、列表、状态、删除、同名替换。RAG 提供原文引用、位置、拒答、流式和多轮。模型自主使用搜索和工具，Mock API 提供员工、考勤、订单三条路线，通用工具包含时间。钉钉支持会话隔离、引用与故障兜底。后台提供问题和答案、工具记录、Token、模型切换及 IM 状态 |
| A · 工程与交付 | 一条命令启动，环境变量及示例，文件日志，限时与错误处理，至少三项自动化测试且有 Mock LLM。中文 README 应包括截图、架构、安装、使用、技术栈和 Roadmap。另交真实过程记录的 AI_USAGE.md 和最多一页的自评，准备可启动的公开仓库，以及在线 Demo 或题面允许的 30 秒以内视频 |
| B · 现场修改 | 独立工具注册、回答风格、检索阈值、会话窗口、工具审计钩子、模型适配器。核心路径见 [代码地图](CODE_MAP.md) |
| C · 后续扩展 | 第二 IM、第二家供应商的实际接入、成本估算、MCP、外部向量库、全链路观测和独立 Web 聊天。计算器保留接口设计，先保证题面验收包含的时间工具 |

逐题验收、公开仓库检查和实际 Demo 是开发完成后的验证。现有回声程序不能据此判定为笔试功能已完成。

## 单实例运行边界

FastAPI 生命周期管理 Stream 和索引任务。部署使用一个 worker 并关闭 reload，避免同一 AppKey 出现多个 Stream 消费者。外部模型、Embedding、Mock HTTP 和卡片更新各自有超时，阻塞解析和 SQLite 扫描离开事件循环。后台入口需管理员身份，演示引用使用可过期的片段链接，上传文件和数据库留在持久卷。详见 [技术决策](TECH_DECISIONS.md)。
