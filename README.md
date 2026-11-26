# 小苏 · 钉钉知识库助手

员工可以在钉钉群里 @小苏，查询已收录的年假、报销等制度。小苏从本地知识库检索候选句子，让 DeepSeek 选择证据编号，再由应用校验编号并返回原句。回答带有可点击的出处，手机打开后可以看到高亮的原文段落。找不到依据时，小苏会明确拒答。

## 当前实现与验收

| 能力 | 实现与验证 |
| --- | --- |
| 钉钉群问答 | 钉钉 Stream 收发，SQLite 收件箱持久化后发送 ACK，支持去重和重启恢复。群问答已实测，收件箱边界由自动化测试覆盖。 |
| 流式卡片与原文引用 | 同一张钉钉卡片逐步更新。最终答复带文件名、章节、行号和限时签名链接。真实群卡片和手机 HTTPS 跳转已验收。 |
| 三格式知识库 | 自动载入合成员工手册。CLI 支持 Markdown、TXT、DOCX 导入、同名增量替换、列表和删除。三格式的检索、替换、删除和引用有效性均由自动化测试验证。 |
| 检索与会话 | 本地向量检索、证据编号校验、无依据拒答和有限的短追问。会话按组织、群聊和用户隔离，隔离及模型故障由自动化测试覆盖。 |
| DeepSeek 与运行记录 | 正式问答使用 DeepSeek 流式 API。应用将问答、状态和供应商返回的 Token 用量写入 SQLite，并输出运行日志。独立的供应商实测见 [DeepSeek 探针记录](xiaosu/docs/gates/DEEPSEEK_PROBE.md)。 |

真实群问答、流式卡片和手机 HTTPS 引用来自 `f043cf9` 基线的联调记录。本次交付工作树的三格式、状态恢复和并发变更已通过离线测试，待录制一段基于交付版本的真机演示。[联调记录](AI_USAGE.md#2-一次采纳-ai-代码的具体例子)

## 架构

```mermaid
flowchart LR
    Employee["员工 · 钉钉群"]
    DingTalk["钉钉 Stream 与卡片 API"]
    DeepSeek["DeepSeek 流式 API"]
    Mobile["手机浏览器 · 点击引用"]
    HTTPS["HTTPS 反向代理或隧道"]

    subgraph Xiaosu["小苏 · 单实例 Python 进程"]
        Receiver["Stream 接收与确认"]
        Inbox[("SQLite 收件箱")]
        Worker["InboxWorker"]
        Reply["RagReply · 卡片或文本"]
        Chat["ChatService · 检索与证据编号校验"]
        Index["本地 BGE 向量检索"]
        Data[("SQLite · 知识库与会话")]
        Preview["FastAPI · 签名原文预览"]
        Receiver -->|持久化| Inbox
        Inbox --> Worker
        Worker --> Reply
        Reply -->|提交问题| Chat
        Chat -->|已校验原文与签名引用| Reply
        Chat --> Index
        Index --> Data
        Chat -->|读取和保存会话| Data
        Preview -->|验签后读取原文| Data
    end

    Employee --> DingTalk
    DingTalk -->|消息回调| Receiver
    Receiver -->|入库后 ACK| DingTalk
    Reply -->|逐帧更新或文本回复| DingTalk
    Chat -->|问题与候选证据| DeepSeek
    DeepSeek -->|流式返回证据编号| Chat
    Mobile --> HTTPS
    HTTPS --> Preview
```

技术栈为 Python 3.12、uv、钉钉 Stream SDK、aiohttp、FastAPI/Uvicorn、SQLite 和 FastEmbed（本地 CPU 运行 `BAAI/bge-small-zh-v1.5`）。DOCX 由 python-docx 提取文本。预览由 FastAPI 返回 HTML，链接以 HMAC 签名并附过期时间。代码入口见 [代码地图](xiaosu/docs/CODE_MAP.md)。

## 安装、配置与启动

先安装 Git、Bash 和 uv。Windows 下在 Git Bash 中执行。以下命令均从仓库根目录开始，uv 会在 `xiaosu/.venv` 安装锁定依赖。

```bash
uv python install 3.12
(cd xiaosu && uv sync --locked)
cp -n xiaosu/.env.example xiaosu/.env
```

在钉钉开发者后台准备已发布的 Stream 机器人并加入测试群，然后编辑本地 `xiaosu/.env`。可填字段见 [配置模板](xiaosu/.env.example)，真实凭证仅保存在本地。

| 配置 | 用途 |
| --- | --- |
| `DINGTALK_APP_KEY`、`DINGTALK_APP_SECRET` | 钉钉机器人凭证。 |
| `DEEPSEEK_API_KEY` | 默认 RAG 模式所需。可通过 `DEEPSEEK_BASE_URL` 和 `DEEPSEEK_MODEL` 配置受支持的 DeepSeek 端点与模型。 |
| `XIAOSU_CHAT_MODE` | 默认 `rag`。设为 `echo` 可先单独排查钉钉收发。 |
| `DINGTALK_CARD_TEMPLATE_ID` | 已发布的流式卡片模板 ID。模板正文变量为 `content`，应用需有流式写入权限。留空时以文本回复。 |
| `SOURCE_PREVIEW_PORT`、`PUBLIC_BASE_URL` | 预览默认监听 `127.0.0.1:8765`。手机访问时，用 HTTPS 反向代理或隧道转发到本地端口，并将 `PUBLIC_BASE_URL` 设为实际外部 HTTPS 地址。 |
| `RAG_SCORE_THRESHOLD`、`DINGTALK_INBOX_DIR` | 可选。相似度阈值默认 `0.63`，收件箱目录默认 `xiaosu/data/dingtalk/`。 |

```bash
bash xiaosu/scripts/start.sh
```

首次启动 RAG 需要下载或读取本地 BGE 模型缓存。保持一个 Stream 实例运行。知识库、模型缓存和收件箱默认位于 `xiaosu/data/`，应用日志位于 `xiaosu/logs/xiaosu.log`。排查时先用 `@小苏 ping` 检查钉钉连接和回复，再用年假问题检查 RAG。若手机链接打不开，核对 `PUBLIC_BASE_URL` 和外部 HTTPS 转发。

## 使用与测试

从仓库根目录运行知识库 CLI。导入可使用绝对路径。文档按**含扩展名的完整文件名**识别，`入职指南.md`、`入职指南.txt` 和 `入职指南.docx` 是三份文档。重导同名文件会更新原文档，内容相同时复用现有版本和向量。

```bash
bash xiaosu/scripts/knowledge.sh upsert "/path/to/入职指南.md"
bash xiaosu/scripts/knowledge.sh upsert "/path/to/入职指南.txt"
bash xiaosu/scripts/knowledge.sh upsert "/path/to/入职指南.docx"
bash xiaosu/scripts/knowledge.sh list
bash xiaosu/scripts/knowledge.sh ask "员工每年有几天年假？"
bash xiaosu/scripts/knowledge.sh delete "入职指南.docx"
bash xiaosu/scripts/test.sh
```

`list` 以只读方式读取 SQLite，无需初始化 BGE。首次建库尚未完成时返回空列表。列表包含文件名、格式、状态、活动版本和切片数量。导入过程中状态为 `pending`，成功后为 `indexed`，失败时为 `failed` 并附错误码。替换失败时，列表仍显示可用旧版本和它的切片数量。替换成功或删除后，相应旧版本的引用失效。

下次初始化知识索引时，已中断的导入会标记为 `failed`，错误码为 `document_import_interrupted`。仍在运行的导入保持 `pending`。中断的替换会保留旧版本及其引用，可以重新导入。

Markdown 和 TXT 使用 UTF-8，兼容 BOM。DOCX 提取正文段落和普通表格文本，引用位置标为「提取文本第 N 行」。预览不还原 Word 排版与页码，也不识别图片中的文字。索引文本上限为 1 MB，DOCX 包上限为 10 MB、解压后上限为 50 MB。

测试使用 Mock LLM、Mock Embedding、模拟钉钉接口和临时 SQLite，无需真实密钥。本交付工作树运行 `bash xiaosu/scripts/test.sh`，共发现 **78 项，77 项通过，1 项跳过**。跳过的是本机 Windows 缺少建链权限的符号链接用例，大小写、末尾点和相对路径的跨进程用例均通过。[三格式测试](xiaosu/tests/test_knowledge_formats.py) · [并发建库测试](xiaosu/tests/test_knowledge_schema.py) · [RAG 测试](xiaosu/tests/test_rag_chat.py) · [钉钉卡片测试](xiaosu/tests/test_dingtalk_card.py)

## 真机演示录制脚本

公开 Demo 或视频链接待补充。录制前在手机钉钉测试群用交付版本预演一次，确认卡片权限和手机访问 HTTPS 引用正常，知识库只使用[合成员工手册](xiaosu/sample_data/员工手册.md)。

| 成片时间 | 录制内容 |
| --- | --- |
| 0–5 秒 | 在测试群发送「@小苏 员工每年有几天年假？」 |
| 5–13 秒 | 保留同一张卡片逐步更新的过程，停留在「10 个工作日带薪年假」及出处链接。 |
| 13–21 秒 | 在手机上点击出处，展示「年假」章节及高亮原文。 |
| 21–30 秒 | 返回群聊发送「2030 年的销售目标是多少？」，展示无依据拒答。 |

使用真实手机录屏，可剪掉纯等待片段，将成片控制在 30 秒以内。画面只展示测试群和合成文档，避免录入凭证、后台配置或私人群消息。

重点入口可看 [问答与证据校验](xiaosu/app/services/chat.py)、[知识索引与状态](xiaosu/app/rag/index.py)、[钉钉流式回复](xiaosu/dingtalk_adapter/rag_reply.py) 和 [签名原文预览](xiaosu/app/api/sources.py)。

## 当前限制与 Roadmap

- **文档与管理。** 当前通过 CLI 维护三格式知识库。接下来实现带鉴权的 Web 管理后台，覆盖文档状态、问答日志和运行设置。
- **会话与工具。** 短追问会重查上一问题。正式问答尚未接入工具调用，独立 DeepSeek 探针用于验证协议。后续先校验工具答复与数据来源、完善 SSE 边界，再接入只读 Mock 业务接口。
- **运行与演示。** 当前采用单实例和本地 SQLite。公开交付前还需录制交付版本真机演示或验证在线 Demo。

补充阅读 [AI 使用记录](AI_USAGE.md) 和 [自评](自评.md)。
