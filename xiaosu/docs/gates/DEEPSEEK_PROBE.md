# DeepSeek 真实 API 最小探针

## 范围与配置

探针独立于小苏的钉钉进程。它使用 DeepSeek 官方 Chat Completions，默认模型是 `deepseek-flash`，显式关闭思考，单次输出最多 96 Token。员工记录固定在内存中，部门和办公地都是合成数据。探针只验证一次工具决定及一次结果回传，没有接入业务服务、RAG 或数据库。 [DeepSeek 快速入门](https://api-docs.deepseek.com/) · [工具调用协议](https://api-docs.deepseek.com/guides/tool_calls/)

| 变量 | 来源与用途 |
| --- | --- |
| `DEEPSEEK_API_KEY` | 本机进程环境，或由 uv 从不跟踪的 `xiaosu/.env` 加载。需有效值才能运行正常能力请求 |
| `DEEPSEEK_BASE_URL` | 可选，默认 `https://api.deepseek.com`。探针限制为官方 HTTPS 源及其 `/v1` 兼容路径，禁用重定向 |
| `DEEPSEEK_MODEL` | 可选，默认 `deepseek-flash`，亦可选 `deepseek-v4-pro` |

从 Git 根目录运行下列命令。输出只含状态、合成参数摘要、分片数、耗时、安全错误分类和供应商返回的 Token 字段。

```bash
bash xiaosu/scripts/probe-deepseek.sh
bash xiaosu/scripts/probe-deepseek.sh --negative-only
bash xiaosu/scripts/test.sh
```

完整模式返回 0 表示所有检查通过，1 表示至少一项检查失败，2 表示配置不可用。只测异常时，前六项标为未验证。标准测试脚本独立运行本地回归。

## 真实 API 结果

2026-11-25，官方 `deepseek-flash`，完整探针退出码 0。

| 项目 | 状态 | 证据 |
| --- | --- | --- |
| 普通文本 | 已验证 | 返回请求指定的探针标记 |
| 自主 Function Calling | 已验证 | 在 `tool_choice=auto` 下选择 `get_synthetic_employee` |
| 工具参数组装和解析 | 已验证 | 18 个参数分片按索引拼接，校验调用 ID、员工 ID 字符串 `001` 和 `department`、`office` 两个字段 |
| 工具结果回传 | 已验证 | 使用同一调用 ID 回传内存数据，最终答案包含两个合成值 |
| 文本流式 | 已验证 | 收到 22 个文本增量，收到正常结束和 `[DONE]`。本次合成流往返约 1,391 ms |
| 真实 Token usage | 已验证 | 普通文本输入 17、输出 7、合计 24。工具决策输入 367、输出 62、合计 429。流式合成输入 125、输出 22、合计 147 |
| 错误 Key | 已验证 | 官方 API 对固定的无效测试凭证返回 HTTP 401，探针分类为 `authentication` |
| 客户端超时 | 已验证 | 对官方地址以 1 ms 超时发起真实网络尝试，分类为 `client_timeout`。这次未收到 HTTP 响应，上游模型生成超时未验证 |

最终真实探针无失败项。真实服务主动返回 408/504、其他模型以及 Embedding 未验证。首次启动时探针未加载到 Key，因值误填在配置模板中。值已移至 Git 忽略的本地 `.env`，配置模板已恢复为空值。 [DeepSeek 错误码](https://api-docs.deepseek.com/quick_start/error_codes/)

## Mock 与本地回归

7 项 DeepSeek Mock 测试已通过，覆盖参数跨片组装、调用 ID 往返、结束事件上的用量、错误参数、截断流、缺失用量、401、超时与连接失败区分，以及阻止发送到非官方地址。现有回归和新增测试共 31 项通过。模拟的 Token 数值只用于断言。
