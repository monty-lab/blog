# 01 架构与选型

> **一句话**：选 OpenAI Agents SDK，不是因为它功能全，是因为它足够轻，缺的部分能自己补。系统分接入、控制、业务三层，控制层是自研核心。

---

## 1. 解决什么问题

三个决策：

1. 单 Agent 还是多 Agent？
2. 用框架还是自研？
3. 用成品 Agent 改还是自己搭？

真正的约束不是“哪个框架最好”，而是：

| 约束 | 含义 |
|---|---|
| 内网多租户 | 企业 IM 机器人，每条消息独立进程调用，会话要隔离 |
| 私有化 | 网络、模型、资产全在内网，外部 SaaS 接不进来 |
| 生产治理 | 权限、可观测、限流、状态恢复都要有 |
| 迭代速度 | 需求还在变，定制改造成本要低 |

---

## 2. 我们的实现

### 2.1 三层架构

| 层 | 职责 | 关键点 |
|---|---|---|
| 接入层 | 会话接入、身份校验、请求追踪、上下文组装 | 多租户、每条消息独立进程 |
| 控制层 | 意图识别、规划、Agent 循环、工具编排、RAG、记忆、审查评估、中断恢复、观测 | 自研核心 |
| 业务层 | 知识库构建、编译日志分析、缺陷检测、产物查询 | 场景适配 |

### 2.2 OpenAI Agents SDK 给了什么、没给什么

| SDK 提供 | 我们自己补 |
|---|---|
| agent loop 和 runner | 工具注册中心 |
| tool calls 的 schema 定义和解析 | 沙箱 |
| handoff | 租户隔离 |
| tracing | 状态持久化 |
| — | 分层记忆 |
| — | 内部知识库 |
| — | 权限中间件 |
| — | 评测体系 |

选型判断：**它给的是 Agent 执行的最小闭环，我要的是一个生产系统，中间的落差我自己补得起。**

### 2.3 选型四维

| 维度 | 看什么 |
|---|---|
| 场景匹配 | 多租户、任务隔离、内网私有化部署 |
| 迭代速度 | 开箱到什么程度；权限、可观测、限流的改造难度 |
| 运行时开销 | 依赖大小、实例化开销、延迟、资源占用 |
| 生态成熟度 | 文档、社区案例、第三方集成 |

---

## 3. 其他实现调研

### 3.1 框架光谱

| 类型 | 代表 | 给什么 | 不给什么 | 适合谁 |
|---|---|---|---|---|
| 成品 Agent | Claude Code、OpenClaw | 完整单用户助手 | 多租户、集中调度 | 个人 / 小团队 |
| 高层多 Agent 框架 | CrewAI、AutoGen AgentChat | 角色、群聊、流程 | 底层循环控制、生产治理 | 快速原型 |
| 图编排框架 | LangGraph | 状态图、checkpoint、中断恢复 | 工具治理、沙箱、评测 | 长任务 / 人工审批 |
| 轻量 Agent SDK | OpenAI Agents SDK | agent loop、tools、handoff、tracing | 注册中心、沙箱、租户、记忆 | 愿意自研补件 |
| 组件库 | LangChain | 大量集成、链式组合 | 统一运行时、生产治理 | 拼接原型 |
| 自研 harness | DeepSeek harness 思路 | 完全可控 | 开发成本 | 平台型团队 |

### 3.2 逐项对比

| 系统 | 核心抽象 | 强项 | 弱项 | 对我们的结论 |
|---|---|---|---|---|
| OpenAI Agents SDK | Agent / Runner / handoff / guardrail / session / trace | 轻、原生 agent loop、易改造 | 生态窄、RAG 和注册中心要 DIY | **选它** |
| LangGraph | StateGraph / node / edge / checkpointer / store | 图编排、持久化、interrupt、time travel | 图模型约束动态规划、学习成本 | 备选；checkpoint 思路可借鉴 |
| LangChain | Chain / Runnable / tool / retriever | 集成多、上手快 | 依赖重、实例化开销、复杂并发要自己补 | 不用 |
| AutoGen | AgentChat / Core actor / GroupChat | 多 Agent 对话、研究友好 | 生产治理要补、行为可预测性弱 | 研究参考 |
| CrewAI | Crew / role / task / Flow | 角色分工、快速搭 | 底层控制弱、复杂状态要补 | 原型参考 |
| Claude Agent SDK | subagent / filesystem / todo / skill | 单 Agent 能力强、工具生态好 | 面向单用户 / 编码场景 | 不适合多租户服务 |
| 成品 Agent | 会话 / 进程 / 工具 | 开箱即用 | 多租户、并发、状态恢复要重写 | 排除 |

### 3.3 单 Agent vs 多 Agent

| 维度 | 单 Agent | 多 Agent |
|---|---|---|
| 评测 | 只能端到端打分，自评有欺骗性 | 执行 / 审查分离，可回查证据 |
| 上下文 | 目标、日志、证据混在一起 | 按角色分配，减少污染 |
| 失败隔离 | 编造没人拦 | 审查层可拦 |
| 并行 | 串行 | 子任务可并行 |
| 成本 | 低 | token 翻倍、链路变长、调试难 |
| 适用 | 简单问答、固定流程 | 复杂诊断、多子系统取证 |

### 3.4 自研 harness 的参考

DeepSeek harness 有两个思路值得记：

- **万物皆插件**：整个 Agent 系统可组合、可替换，通过配置换模块。
- **模型可见即已记录**：提示词、注入上下文、压缩结果、工具结果都纳入可重建的记录；排查 bad case 时能看到 Agent 当时实际看到了什么。

代价是开发量大、要长期维护；适合平台型团队，不适合业务迭代优先的团队。

---

## 4. 取舍

| 决策 | 得到 | 付出 | 适用条件 / 反例 |
|---|---|---|---|
| 轻 SDK + 自研补件 | 控制力、可定制、依赖少 | 注册中心 / 沙箱 / 状态 / 记忆都要自己写 | 有平台团队、需求特殊 |
| 全家桶框架 | 开箱能力多、上手快 | 依赖重、定制受约束、升级风险 | 需求标准、团队小 |
| 多 Agent | 可评测、隔离、并行 | token、延迟、调试复杂度 | 任务可拆、证据可验证 |
| 单 Agent | 简单、快、便宜 | 自评不可信、上下文污染 | 简单问答、固定 DAG |
| 内网私有化 | 数据安全、可控 | 不能用外部 SaaS、模型选择受限 | 公司内部系统 |
| 成品 Agent 改造 | 起点高 | 多租户 / 并发 / 恢复要重写 | 单用户场景 |

**什么时候会换框架：**

- 任务大量是长流程、人工审批、断点恢复 → LangGraph 的 checkpointer / interrupt 更省事。
- 团队没有平台工程能力 → CrewAI / AutoGen 原型更快，先跑通再补治理。
- 工具生态是核心 → MCP + 轻 SDK 仍然合适，不必换全家桶。
- 需要跨服务、跨团队编排 → 考虑 Temporal 这类 durable execution，而不是 Agent 框架。

---

## 5. 面试问答

**Q：为什么选 OpenAI Agents SDK？**

A：四个维度看：场景匹配、迭代速度、运行时开销、生态。它只给 agent loop、tool schema、handoff、tracing；注册中心、沙箱、租户、状态、记忆、知识库都是我自己补的。选它是因为轻，缺的部分我能补，不是因为它功能全。

**Q：为什么不用 LangGraph？**

A：LangGraph 强在图编排和持久化，适合长任务和人工审批。我们的编排器本身就是确定性代码，DAG 校验、重规划、审查这些逻辑要自己控制，用轻 SDK 更直接。LangGraph 的 checkpointer 和 interrupt 思路我们借鉴了，但没有把整个系统搬过去。

**Q：为什么不用 Claude Code / OpenClaw 改？**

A：它们是面向单用户的个人助手，每条消息独立进程、会话隔离、状态恢复、并发限流都要大规模重写，改造成本比自研高。

**Q：单 Agent 不能做吗？**

A：能，但两个问题：自评不可信、上下文污染。拆开是为了可评测和失败隔离，代价是 token 和链路。简单任务我们仍然走两层或单层。

**Q：什么时候会换框架？**

A：如果长流程、人工审批、断点恢复成为主要矛盾，会考虑 LangGraph 或 Temporal；如果团队更小、需求更标准，会选开箱能力更多的框架。选型不是一次性的，约束变了就要重评。

---

## 6. 参考

- OpenAI Agents SDK: <https://openai.github.io/openai-agents-python/>
- LangGraph: <https://langchain-ai.github.io/langgraph/>
- AutoGen: <https://microsoft.github.io/autogen/>
- CrewAI: <https://docs.crewai.com/>
- Anthropic, Building effective agents: <https://www.anthropic.com/engineering/building-effective-agents>
- Claude Agent SDK: <https://docs.claude.com/en/api/agent-sdk/overview>
