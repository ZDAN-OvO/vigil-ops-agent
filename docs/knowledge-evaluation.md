# 运行知识库独立评测

每条 `vigil-kb eval` 命令启动自己的 Streamable HTTP MCP 服务，监听回环端口 `18095`，命令结束时关闭服务。检索和回查通过这个 HTTP 端点执行。内置管理适配器和 MCP 共用数据库连接配置，每次连接都用 PostgreSQL 的 `current_database()` 核验实际数据库名为 `vigil_kb_eval`。评测前还会通过 HTTP `/healthz` 确认 MCP 读到与管理侧一致的活跃向量集合。

## 准备评测服务

1. 在共享 PostgreSQL 实例上创建独立数据库 `vigil_kb_eval`，在该库的 `public` schema 启用 `vector` 和 `pg_trgm`。通过环境变量 `VIGIL_KB_EVAL_DATABASE_URL` 提供连接地址。该地址必须以 `/vigil_kb_eval` 指定数据库名。
2. 按知识库配置设置 `KB_EMBEDDING_*` 和 `KB_RERANK_*`。运行 PDF 烟测前配置本机 MinerU。确认回环端口 `18095` 空闲。[知识库配置](../knowledge/README.md#配置与本地运行)
3. 将 `VIGIL_CORPUS_DIR` 指向本机语料根目录，里面包含 `ground-truth/eval-questions.json` 和 `synthetic/`。将 `EVAL_TOKENS` 指向仓库外的令牌 JSON，给下表每个键设置不同的随机 Bearer 令牌。命令会用该文件建立本次评测的令牌绑定，租户固定为 `kb-eval`。

| 令牌 JSON 键 | 服务端绑定 |
| --- | --- |
| `md` | `oncall`，仅允许 `vigil-shop` |
| `pdf` | `oncall`，仅允许 `pdf-smoke` |
| `wrong_role` | `observer`，仅允许 `vigil-shop` |
| `staging` | `oncall`，仅允许 `staging` |
| `lifecycle` | `oncall`，仅允许 `lifecycle-eval` |

## 封存基线与阈值校准

从 `knowledge/` 目录安装锁定依赖并运行。首次执行 `prepare` 会迁移评测库、初始化活跃集合，并通过正式入库、审核和发布流程准备 `kb-001` 至 `kb-006` 六份 Markdown。再次执行时，命令检查原文件哈希，只补齐符合基线的草稿和缺失文档。

```bash
uv sync --locked
evaluate=(uv run --frozen vigil-kb eval)
common=(--token-config "$EVAL_TOKENS")
"${evaluate[@]}" prepare "${common[@]}" --corpus "$VIGIL_CORPUS_DIR"
"${evaluate[@]}" run "${common[@]}" --corpus "$VIGIL_CORPUS_DIR"
```

`run` 按题号检索 Top 5 并逐条重查引用。验收需要有答案题 Hit@5 至少 11/12、q12 命中术语表的开头内容且包含 `canary` 和“小流量”、无答案题 0/4 误召回、引用回查率 100%。Hit@1 和 Hit@5 分别看前 1 条和前 5 条是否含标准文档。章节命中使用评测器冻结的标题映射，q08 单独记录负责人表是否进前 5 条。检索耗时从发送工具调用计到收到工具返回。p50 取中位数，p95 取最近秩。历史 419 ms 和 549 ms 分别是重排环节的 p50 和 p95。

使用同一语料和模型运行校准。将 `EVAL_RERANK_SCORE_FLOOR` 设为所用重排模型的已知分数下界。

```bash
KB_RERANK_THRESHOLD="$EVAL_RERANK_SCORE_FLOOR" \
  "${evaluate[@]}" calibrate "${common[@]}" --corpus "$VIGIL_CORPUS_DIR" --runs 3 \
  --reranker-score-floor "$EVAL_RERANK_SCORE_FLOOR"
```

每一轮区间的下界是无答案题的最高分，阈值须严格高于该分。上界是能同时保留至少 11 道有答案题的正确命中和 q12 术语原文的最大阈值。三轮区间取交集。无交集时命令退出 1。校准报告适用当前合成语料、模型和配置。回设选中的阈值后，再运行一次 `run` 验证实际拒答表现并封存结果。

## 验证 PDF、权限和生命周期

封存 Markdown 基线后，确认 `pdf-smoke` 作用域为空，再运行 PDF 烟测。烟测以 `pdf-smoke-kb-003` 和 `pdf-smoke-kb-005` 入库，校验 PDF 原文片段和页码，并用 `md` 重查入库前记录的 Markdown 版本及块。Word 和 Excel 样本只送入拒绝格式检查。

```bash
"${evaluate[@]}" pdf-smoke "${common[@]}" --dir "$VIGIL_CORPUS_DIR/synthetic" \
  --management-timeout 900
"${evaluate[@]}" adversarial "${common[@]}"
"${evaluate[@]}" lifecycle "${common[@]}" --model "$EVAL_NEW_EMBEDDING_MODEL" \
  --dim "$EVAL_NEW_EMBEDDING_DIM"
```

权限对抗对同一已发布块先用有权令牌验证命中和回查，再用两种无权令牌验证拒答和拒绝。草稿及事故复盘先用三个令牌逐一检查不可见，再审核、发布和回查。无令牌和错误令牌的握手分别要求 HTTP 401 和 403。夹具会在评测库保留以供核查，完成对抗后运行新的纯语料基线需要重新准备干净作用域。

生命周期需要已有发布版本。目标模型的维度必须与当前活跃集合不同。如果模型使用另一端点，用 `--provider` 选择在 `KB_EMBEDDING_PROVIDERS` 中配置的提供方。

生命周期先验证发布替换和删除，再暂停新集合的首次回填向量调用并发布新文档。回填完成后，评测器让一个已固定旧集合的 MCP 请求跨过活跃集合切换，并发出使用新集合的请求。原始证据包含 PostgreSQL 中的新版本覆盖情况、两个请求实际使用的候选集合和维度、执行的并发索引 SQL，以及 PostgreSQL 返回的索引就绪状态。索引如果已存在，`CREATE INDEX CONCURRENTLY IF NOT EXISTS` 保留已有效的索引。评测库和主服务的收尾核查由部署验收流程负责。

各命令将脱敏摘要写到标准输出。检索类命令会把逐请求 JSONL 路径写到标准错误。用 `--out` 可指定仓库外的新文件，默认在系统临时目录下创建独立目录。原始文件保留合成问题、来源和正文，仅用于本机诊断。运行时使用 MCP 工具返回的拒绝码，管理入口失败、传输故障或契约错误都使评测失败。

## 使用已有外部适配器

内置适配器覆盖上述命令。已有独立评测服务和管理适配器的运行环境，可以用 `--manager <命令>` 连接外部进程，命令参数用多个 `--manager-arg` 传递。

适配器每次从标准输入读取一条 JSON 请求，执行一次操作并在标准输出返回一个 JSON 对象。评测器用独立进程启动适配器，不经 shell 展开参数。连接用评测器注入的 `KB_DATABASE_URL` 或 `VIGIL_KB_EVAL_DATABASE_URL`，每次连接用 PostgreSQL 的 `current_database()` 核验实际数据库。适配器使用正式入库和生命周期实现，跨进程的回填任务和查询观测必须由实际服务或测试控制面提供。

```json
{
  "action": "inventory",
  "database": "vigil_kb_eval",
  "endpoint": "http://127.0.0.1:18095/mcp",
  "arguments": {"environment": "vigil-shop"}
}
```

每个成功回执都有 `status: "ok"`、实际 `database` 和对应 `endpoint`。不可用或失败的操作应以非零退出码返回。管理进程的原始输出不进入评测摘要。

| 操作 | 参数及额外回执字段 |
| --- | --- |
| `inspect` | 读取评测端点实际连接的数据库 `mcp_database` 和 `active_set: {id, dimensions}`。校准还需要 `search_threshold`、`reranker_score_floor` 与 `threshold_policy`。以最高分决定整题接收用 `top_score_gte`，以每条分数过滤用 `per_hit_gte`。 |
| `inventory` | 传 `environment`。返回 `documents`，每个非删除版本带 `document_id`、`version_id`、`source` 和 `state`。已发布版本用 `published`。 |
| `ingest` | 传 `path`、`document_id`、`environment`、`knowledge_type`、`service` 和 `publish`。启用 `publish` 时等待审核发布完成。回执带目标 `document_id`、`environment`、`version_id` 和该版本内已实际存储的 `chunk_id`。 |
| `approve`、`publish` | 传 `document_id`、`environment`、`version_id`。等待对应变更提交。 |
| `delete` | 传 `document_id` 和 `environment`。等待该文档被正式删除或软删除。 |
| `reject_ingest` | 传 `path`、`document_id`、`environment`。执行正式提交并捕获特定业务错误，返回 `rejection_code` 为 `unsupported_format` 或 `parse_error`。 |
| `ingest_footprint` | 传 `document_id` 和 `environment`。读取实际关联记录数 `counts: {documents, versions, chunks, embeddings}`。 |

生命周期还需要下列观测。回填和查询闸门应绑定本次任务与探针 ID，并设超时释放。查询闸门设在服务已固定向量集合、尚未执行向量召回的位置。管理适配器根据真实数据库状态和搜索观测生成回执。

| 操作 | 参数及额外回执字段 |
| --- | --- |
| `lifecycle_capabilities` | `operations` 列出九项生命周期操作。缺任一操作时评测在写入夹具之前结束。 |
| `begin_rebuild` | 传 `model`。启动真实回填并暂停在新建集合进入 `backfilling` 后。返回 `rebuild_id` 与 `target_set: {id, model, dimensions}`。 |
| `rebuild_state` | 传 `rebuild_id`。返回 `state: "backfilling"`、`active_set_id`、`target_set_id` 和 `barrier: "held"`。 |
| `finish_backfill` | 传 `rebuild_id`。放开回填，等待目标集合可切换。返回 `missing_published_versions` 与 `covered_published_versions` 两个版本列表。 |
| `arm_search_gate`、`await_search_gate`、`release_search_gate` | 传 `probe`，其值对应 MCP 请求头 `X-Vigil-Eval-Probe`。启用闸门时还会传 `followup_probe`，标记切换后的查询。等待操作须收到旧请求实际暂停的信号，返回 `probe`、`pinned_set_id` 与 `state: "held"`。 |
| `switch` | 传 `rebuild_id` 与 `target_set_id`，执行正式切换并等待提交。 |
| `search_trace` | 传 `probe`，返回该完成请求的 `probe`、`pinned_set_id`、`embedding_set_id`、`candidate_set_ids`、`query_dimensions` 和 `candidate_dimensions`。候选集合与维度列表是本次召回实际使用值的去重列表。 |
| `build_indexes` | 执行正式并发建索引入口。返回本次执行的 `indexes`，每项带实际发出的 `sql` 以及 PostgreSQL 查询到的 `ready` 和 `valid`。 |

## 运行开发测试

从仓库根目录运行。

```bash
make kb-lint kb-test
```

单元测试与本机协议夹具验证评测逻辑。检索质量、解析效果、权限隔离和数据库并发须以评测服务的运行报告验收。
