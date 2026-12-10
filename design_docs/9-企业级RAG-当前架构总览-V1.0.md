# 《企业级 RAG》第九篇：当前架构总览 V1.0

> 前文：完整开发路线图（总施工图）→ PRD → 领域模型 → 核心业务流程 → ER 模型 → 表结构 → 系统架构设计 → API 接口设计 → 工程结构设计

## 本篇要解决的问题

设计文档 1-8 描述的是**开工前**的意图；本文描述的是 22 个阶段 + RAG 深化三波（Wave1/2/3）落地**之后**的真实架构。读者对象：想读懂当前代码的人、准备做二次开发的人、以及三个月后的自己。

> 架构与设计文档的差异都是有意为之的演进，每处差异都能对应到某次决策（代码注释与 `evals/baselines/` 留有完整推理过程）。

---

## 一、全景图

```
                          ┌─────────────────────────────────────────┐
                          │              客户端(浏览器)              │
                          │   static/index.html(演示页,fetch 流式)   │
                          └───────────────┬─────────────────────────┘
                                          │ HTTP / SSE
┌─────────────────────────────────────────▼─────────────────────────────────┐
│  Nginx 反代(生产)      │  proxy_buffering off(SSE 不攒块)           │
└─────────────────────────┬───────────────────────────────────────────────┘
                          ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                     FastAPI 进程(一个,uvicorn)                          │
│                                                                          │
│  中间件层(洋葱:后添加先执行)                                           │
│  ┌──────────────┐  ┌──────────────┐                                     │
│  │ RateLimit(429)│→ │ RequestID    │  限流最外层,超限不消耗 DB 连接     │
│  └──────────────┘  └──────┬───────┘                                     │
│                           ▼                                             │
│  ┌──────────────────────────────────────────────────────────────────┐   │
│  │ 路由层 app/api + app/modules/*/router.py                          │   │
│  │  /auth /users /conversations /chat /knowledge-bases /tickets     │   │
│  │  薄:参数解析 + 依赖注入(DbSession / CurrentUser / require_agent) │   │
│  └──────────────────────────┬───────────────────────────────────────┘   │
│                             ▼                                           │
│  ┌──────────────────────────────────────────────────────────────────┐   │
│  │ 服务层 app/modules/*/service.py —— 业务逻辑唯一入口               │   │
│  │  AuthService  ChatService  KnowledgeService  TicketService       │   │
│  │  归属校验(IDOR) / 事务边界 / 状态机 / 事件编排                   │   │
│  └────────────┬─────────────────────────┬───────────────────────────┘   │
│               ▼                         ▼                               │
│  ┌──────────────────────┐   ┌────────────────────────────────────────┐  │
│  │ Repository 层        │   │  AI 能力层 app/ai/*(独立成层)          │  │
│  │ modules/*/repository │   │  Agent 循环 · RAG 检索 · 工具 · 提示词  │  │
│  │ 唯一数据访问通道     │   │  (业务模块不 import 它,由 Service 调用) │  │
│  └──────────┬───────────┘   └──────────────┬─────────────────────────┘  │
│             ▼                              ▼                            │
│  ┌──────────────────────────────────────────────────────────────────┐   │
│  │ 基础设施层 app/infrastructure —— 外部技术细节的唯一去处           │   │
│  │  database(async engine) · redis(client/限流/缓存)                │   │
│  │  llm(OpenAI 兼容)· embedding(本地 ONNX) · milvus/storage(占位)│   │
│  └──────────────────────────────────────────────────────────────────┘   │
│                                                                          │
│  公共层(横切) app/common:exceptions / response / middleware /         │
│  security(jwt·acl) / metrics / logging                                  │
│                                                                          │
│  任务层 app/tasks:BackgroundTasks 异步索引(自管 session)              │
└───────┬────────────────┬──────────────────────┬────────────────────────┘
        ▼                ▼                      ▼
   PostgreSQL 16      Redis 7              本地推理(进程内)
   + pgvector         限流/黑名单/          embedding(bge-small 90MB)
   + pg_trgm          转人工计数/           精排(bge-reranker 570MB)
   业务数据+向量       检索缓存              LLM 走外部 API
   同库同事务          (版本号失效)
```

## 二、一条消息的完整旅程(在线链路)

用户在会话里发一句「那发票呢?」,`POST /api/v1/chat`:

```
1. Nginx → 中间件:限流检查 → RequestID
2. get_current_user:JWT 验签(校验 type=access)→ 查库确认用户
3. ChatService.chat():
   a. 会话归属校验(_require_own_conversation,IDOR 防线)
   b. 用户消息落库
   c. 状态机检查:已转人工的会话 AI 不作答,消息入库即返回
   d. LLM 可用性检查(需要 AI 作答才检查)
   e. ACL 算检索白名单 allowed_kb_ids(user)← 权限在检索之前
   f. Query Rewrite:「那发票呢?」→「退款后发票多久退回?」
      (短追问+有历史才触发;LLM 失败/截断退回原文)
   g. RAG 预注入:
      两路召回(向量+BM25,各取 20)→ RRF 粗排 →
      Cross-Encoder 精排(融合分 0~1)→ 相关性过滤(不相关按空)→
      父块展开(子块→小节)→ 降序填预算 → 拼 system prompt
      全程 Redis 缓存(数据版本失效)
   h. Agent 循环(流式 + 工具):
      模型可调 5 个工具(search_knowledge 检索同样受 ACL 约束)
      工具调用参数按 index 跨 chunk 累积;MAX_STEPS=5 超限强制收尾
   i. 隐式转人工判定:连续 3 次空检索(Redis 计数,TTL 1h)→ 转人工+建单
   j. 引用验证:[n] 超界=编造 → 剥除
   k. Trace 留痕(检索四级计数 + 引用统计)
   l. done 事件带会话最新状态
4. SSE 逐帧推送;流结束后 AI 回复落库(独立 session —— 依赖注入的
   session 在 EventSourceResponse 返回后就关了,这是 SSE 的坑)
```

关键点:步骤 e-f-g 的顺序不可交换——**权限 → 改写 → 检索**,权限是检索的前置条件而不是事后审计;改写只服务检索,发给模型的仍是原文。

## 三、一份文档的旅程(离线链路)

```
POST /knowledge-bases/{id}/documents
  → 权限校验 → 版本判重(同名同 hash 幂等;新内容旧版降级)
  → 落盘(uuid 前缀防覆盖) → 立即返回,前端轮询状态

BackgroundTasks(唯一入队口 enqueue_document):
  0. 解析(parser:PDF/DOCX/MD/TXT)
  1. Parent-Child 两级切块:父块=小节(不向量化),子块=检索单元
  2. 子块分批向量化(本地 ONNX,批 64 控内存)
  3. 每步独立 session 短事务提交(请求 session 已关,状态可轮询)
  失败 → FAILED+原因;重试 1 次;进程重启 → 启动恢复卡在中间状态的任务
  完成 → bump 缓存版本(删掉的文档 TTL 内不再可搜)
```

## 四、RAG 检索链路分层(Wave1/2/3 的主战场)

```
查询原文
  │
  ▼ query_rewrite.py     短追问指代消解(≤20字+有历史才触发)
  │                       失败/截断/输出不合形 → 退回原文
  ▼ retriever.py         两路召回:向量(pgvector HNSW) + BM25(bigram+IDF)
  │                       各取 20 候选,RRF 融合粗排
  ▼ reranker.py          Cross-Encoder 精排(本地 ONNX)
  │                       融合分 = 0.7*sigmoid(raw) + 0.3*RRF归一
  │                       sigmoid 而非 min-max:保留"都不相关"的绝对信号
  ▼ is_relevant 过滤      分数 < 阈值(α*0.5)按空处理
  │                       → 驱动拒答与隐式转人工计数
  ▼ expand_to_parents    子块 → 父块(小节级),同父去重取最强分
  │                       父块读不到(并发删除)→ 降级回子块
  ▼ build_context_block  按相关分降序填预算(MAX_CONTEXT_CHARS)
  │                       最相关证据永远完整,尾部截断
  ▼ citation.py          回答后验证 [n] 引用(超界=编造,剥除)
  │                       + trace.py 留痕(失败归因)
  ▼
```

每个环节独立降级:改写挂→原文;向量挂→纯关键词;精排挂→RRF 排序;父块挂→子块。**增强能力从不拖垮主链路**。

## 五、关键设计决策

| 决策 | 理由 |
|---|---|
| **单体,不微服务** | 单机规模;分布式事务/服务发现在这个量级是负资产。模块按业务边界切,未来按模块拆 |
| **AI 独立成 app/ai/** | Router→Agent→RAG→LLM 不混业务模块;未来可整体抽成 AI 网关服务 |
| **pgvector 不 Milvus** | 向量与业务数据同库同事务,上传=原子操作,零新容器 |
| **两级模型治理(嵌入/精排写死常量)** | 换模型=全量向量失效,做成配置项是"假灵活性"——静默垃圾比报错更难查 |
| **权限在检索之前** | 未授权 KB 从不进检索候选,更不进模型上下文;工具检索同受约束 |
| **全链路降级设计** | 见第四节。唯一硬依赖是 LLM(503) |
| **BackgroundTasks 不 MQ** | 无高并发场景;启动恢复+重试补进程死亡伤;enqueue_document 唯一接缝,换队列只改一个函数体 |
| **迁移是显式动作** | 不在容器启动自动跑(多副本重复执行);版本判重不藏在迁移里(存量重传自然升级) |
| **测试只 mock LLM** | embedding/精排/工具/PG/Redis 全真跑,mock 掉会把 RAG 测试退化为"永远命中"的假测试 |

## 六、数据模型(7 张核心表)

```
user ──< user_role >── role(customer/agent 播种)
conversation ──< message(sender: user/ai/human/system)
knowledge_base(visibility 公开/私有, created_by)
   ──< document(content_hash 版本判重, is_current)
        ──< document_chunk(parent_id 自引用: 父块=小节上下文,
                            子块=检索单元带 embedding)
ticket ──< ticket_message(人工回复双写: 工单留痕+会话消息流)
```

版本语义:同名同内容(SHA-256)幂等返回不重索引;同名新内容 → 旧版 `is_current=False`(块保留供追溯),检索层只查当前版本——旧政策不进上下文。

## 七、可观测与安全

**三层权限防线**(Wave3 收口):

```
认证层:JWT 双 token(access 短寿无状态 / refresh 可吊销轮换;
        decode 校验 type claim —— 防 refresh 冒充 access)
   ↓
归属层:_require_own_conversation —— 会话/消息/聊天/转人工全部
        校验 user_id 归属(404 不泄露存在性);匿名会话任何登录用户不可操作
   ↓
ACL 层:allowed_kb_ids(user) 检索白名单(3 个检索入口全收口);
        工单台 require_agent(403);私有库=创建者+agent
```

**观测**:`/metrics`(Prometheus 文本,进程内计数器零依赖)+ 结构化 trace 日志(`rag_trace` 检索四级计数 / `rag_answer_trace` 引用统计)+ RequestID 贯穿。

**部署**:dev compose(PG+Redis)→ prod 叠加(app+nginx);迁移解耦;镜像 latest+sha 双标签支持回滚。

## 八、一句话总结

**一个进程、五个 AI 检索步骤(改写→召回→精排→展开→验证)、三层权限防线(认证→归属→ACL)、全链路可降级** —— 复杂度都花在"单一职责的接缝"上,而不是分层架构的数量上。
