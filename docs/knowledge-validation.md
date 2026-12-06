# 独立知识库与 Vigil 接入实测

2026-12-06 在本机共享 PostgreSQL 17.12、pgvector 0.8.7 上完成验证。语料是六份合成 Markdown，PDF 使用其两份等价样本。向量模型为 `BAAI/bge-m3`，重排模型为 `BAAI/bge-reranker-v2-m3`，业务调查使用 `xhyapi-gpt/gpt-6.2-sol`。这些结果只适用于本次合成语料。

## 真实检索和解析

| 检查 | 实际结果 |
| --- | --- |
| 16 题基线 | 有答案题 Hit@1 10/12、Hit@5 12/12，无答案误召回 0/4 |
| 章节与术语 | 章节 Hit@5 11/12；q12 命中包含 `canary` 和“小流量”的 intro 原文 |
| 引用回查 | 基线 37/37，三轮校准 240/240 |
| MCP 检索延迟 | p50 544.14 ms，p95 922.57 ms，包含模型网络请求 |
| 三轮安全阈值交集 | `(0.03184486, 0.19641641]`，保留阈值 `0.138` |
| MinerU 4.3.0 Standard | 两份 PDF 均按全部页面解析、独立文档 ID 发布并回查；原 Markdown 版本、切片与正文不变 |
| 拒绝和隔离 | 三份不支持的 Office 文件与损坏 PDF 均零残留；跨角色、跨环境、草稿和未审核事故经验均按预期拒绝，发布后正向回查成功 |
| 主容器 | 共享 PG 上独立发布六份 Markdown；宿主 `/healthz` 200，无令牌 401，错误令牌 403，14 条引用回查成功 |

q08 的正确值班表在完整候选中排第 8，分数 `0.04019`，低于当前阈值。定向查询“下单主链路 checkout payment 负责角色 通知渠道”将同表排在第 1，得分 `0.93228`。文档命中达标不表示所有问题都能命中正确章节，真实业务语料仍需独立校准。

按 [评测说明](knowledge-evaluation.md) 准备受限配置和令牌后，可复跑：

```bash
cd knowledge
uv run --frozen vigil-kb eval prepare --token-config "$KB_EVAL_TOKENS" --corpus "$VIGIL_CORPUS_DIR"
uv run --frozen vigil-kb eval run --token-config "$KB_EVAL_TOKENS" --corpus "$VIGIL_CORPUS_DIR"
uv run --frozen vigil-kb eval calibrate --token-config "$KB_EVAL_TOKENS" --corpus "$VIGIL_CORPUS_DIR" --runs 3 --reranker-score-floor 0
uv run --frozen vigil-kb eval pdf-smoke --token-config "$KB_EVAL_TOKENS" --dir "$VIGIL_CORPUS_DIR/synthetic"
uv run --frozen vigil-kb eval adversarial --token-config "$KB_EVAL_TOKENS"
```

校准时仅评测进程将阈值临时设为零以读取完整分数。校准后主服务仍使用 `0.138`。

## 支付场景与页面

真实模型经正式 MCP 读取知识。唯一模拟对象是 Prometheus 的支付失败率数据，精确请求为 `payment_failure_rate{service="paymentservice"}`，窗口 900 秒、步长 30 秒，样本由 `0.002` 升至 `0.18`。

```bash
uv run --frozen python scripts/verify_payment_knowledge_e2e.py --mcp-url http://127.0.0.1:8095/mcp
```

实际账本记录一次成功的指标查询、四次知识检索和五次知识回查。报告引用 `kb-005`、`kb-001` 第 4 节与 `OC-005`，说明业务影响和交易值班通知渠道，显式保留 `conclusion=null`，动作提案数为零。账本没有将知识关联为支持或反驳根因的现场证据。重新打开会话后，CLI JSON、持久化事件和网页 DOM 的业务字段一致。

![真实 Sol、BGE 和正式 MCP 产生的历史会话报告](../tests/web/payment-report-real.png)

修改前后的页面差异另用同一合成历史事件验证。此动图证明渲染修复，不作为真实模型检索证据。

![同一历史结果事件的渲染前后](../tests/web/payment-report-before-after.gif)

## 知识库调用过程

原页面把两种 MCP 操作都显示为“只读查询”，展开后只显示 JSON。现在调查过程分别统计知识库检索和原文回查，展开显示问题、过滤条件、来源文档、章节或页码、版本和原文。历史会话未保存的问题仍明确标为未记录。

新调查 `38e77f2119774f1caefcfb02cbf5556c` 使用真实 GPT-6.2 Sol、BGE 和正式 MCP，共执行四次检索及五次原文回查。其中一次检索没有匹配知识，页面如实显示无匹配。其余调用取得业务影响、值班表及通知约束，报告根因仍为 `null`、动作提案为零。[公开工具事件](../tests/web/knowledge-call-real-trace.json)保留这九次调用的实际参数和结果。

![真实新调查的检索问题、来源与原文](../tests/web/knowledge-call-real-search.png)

![真实新调查按切片 ID 回查值班表](../tests/web/knowledge-call-real-chunk.png)

首轮调查和账本核对通过，新增网页验收因定位了错误的过程组而失败。修正后，按公开观测 ID 重新打开同一持久会话，报告、原始账本和两张调用截图的浏览器断言通过，没有重跑模型。自动回归覆盖首次无匹配、随后在另一过程组检索成功的场景，旧验证脚本失败，修复后通过。GPT-6.1 Sol 两轮独立复审后确认此项已解决，结论为 `APPROVE`。

下方录屏来自之前真实调查的公开事件回放，展示展开操作；历史问题没有补写。它与上面的新调查截图属于不同运行。

![真实历史会话展开检索和原文回查](../tests/web/knowledge-process-replay.gif)

## 回归与并发证据

- 共享实例的独占 `vigil_test` 库运行 `make check-all`：Python 592 passed，1 个跨版本条件用例因未提供旧版本工作区而跳过。普通数据库用例实际执行。网页 15 项 Vitest 和 18 项 Playwright 通过。
- `make kb-lint kb-test`：格式与 lint 通过，57 项单测、评测和真实 HTTP 协议测试通过。
- `make kb-integration`：10 项隔离 PostgreSQL 用例通过，覆盖固定交错的发布、开始回填、集合切换、在途查询、失败回填退出和全局资料过滤。
- 独立评测运行器在真实 PostgreSQL 和确定性模型接口下，完成 16 维旧集合到 18 维新集合的并发发布、跨切换查询及四个并发索引验证。该项证明生命周期行为，不代表另一真实模型的检索质量。
- 错误集合和错误维度注入在修复前均未被观测器拒绝，新增两例均失败；修复后，实际候选 SQL 携带内部来源，五项观测测试全部通过。内部字段不进入 MCP 响应。

GPT-6.1 Sol 三轮独立评审分别发现失败回填阻塞发布、候选来源观测失真，修复后最终结论为 `APPROVE`。原始逐请求结果、失败日志和数据库快照留在本机受限证据目录，仓库保留本次汇总、合成资料截图及脱敏后的合成语料调用事件。
