# Vigil 业务知识库 MCP

知识库独立部署，保存业务知识、操作约束、运维手册与事故经验。搜索和回查只读取当前已发布、经审核、在有效期内且符合令牌权限的原文切片。返回字段 `evidence_eligible` 固定为 `false`。

## 配置与本地运行

知识库需要 Python 3.12–3.13、uv，以及已在目标数据库 `public` schema 启用 `vector` 和 `pg_trgm` 的 PostgreSQL。迁移创建 `kb` schema 和版本记录。模型客户端各自接受独立端点和鉴权配置。

| 环境变量 | 用途 |
| --- | --- |
| `KB_DATABASE_URL` | PostgreSQL 连接地址。Compose 环境中使用 `postgres:5432/vigil` |
| `KB_TOKENS` | Bearer 令牌绑定的 JSON 数组。每项包含 `token`、`tenant_id`、`acl_roles`、`allowed_environments` |
| `KB_HOST`、`KB_PORT` | 本机默认 `127.0.0.1:8095`。容器默认 `0.0.0.0:8095` |
| `KB_ALLOWED_HOSTS`、`KB_ALLOWED_ORIGINS` | JSON 数组。自定义反向代理入口时明确配置允许的 Host 和 Origin |
| `KB_EMBEDDING_BASE_URL`、`KB_EMBEDDING_MODEL`、`KB_EMBEDDING_DIM`、`KB_EMBEDDING_API_KEY` | OpenAI 兼容 Embedding 默认端点、模型、维度和认证。使用本地 Ollama 时改成其端点和所用模型 |
| `KB_EMBEDDING_PROVIDERS` | 可选 JSON 对象。以提供方名称为键，每项为 `{"base_url":"…","api_key":"…"}`。用于新旧集合同时访问不同端点 |
| `KB_RERANK_BASE_URL`、`KB_RERANK_MODEL`、`KB_RERANK_API_KEY`、`KB_RERANK_THRESHOLD` | HTTP Rerank 的端点、模型、鉴权和阈值。合成语料开发默认 `0.138`，换语料或模型后需重新校准 |
| `KB_HYBRID_SEARCH` | 设为 `true` 时用倒数排名融合合并精确向量和关键词两路候选。默认走精确余弦 |
| `KB_CHUNK_CHARS`、`KB_TABLE_CONTEXT_CHARS` | 正文切片长度和整表切片保留的前文字符数 |

本机服务从进程环境读取上述配置。令牌配置示例中各值均为格式示意，按实际租户和环境设置。

```json
[{"token":"<替换成随机令牌>","tenant_id":"kb-smoke","acl_roles":["oncall"],"allowed_environments":["test"]}]
```

```sh
cd knowledge
uv sync --locked
uv run --frozen vigil-kb migrate
uv run --frozen vigil-kb build-indexes
uv run --frozen vigil-kb rebuild-embeddings
uv run --frozen vigil-kb status
uv run --frozen vigil-kb serve
```

`GET /healthz` 检查数据库、迁移版本和活跃向量集合。全部就绪时返回 200，否则返回 503。通过 MCP 调用 `POST /mcp` 时发送 `Authorization: Bearer <令牌>`。缺少认证返回 401，非法令牌返回 403。工具列表和结构化输出见 [MCP 工具契约](src/vigil_kb/contracts/mcp_schema.json)。回查会重新生成 `retrieved_at`，并以 `0.0` 作为未执行重排的分数。

## 文档与模型管理

`ingest` 在独立管理进程解析文档，输出草稿的 `version_id`。向量化也在管理进程中执行。使用 `approve` 审核，再用 `publish` 发布。更新文档时保留同一租户和文档 ID，导入新的草稿与内容，审核后发布即可原子切换当前指针。文档的角色、环境、知识类型、服务及负责人使用首次导入时配置的值。有效期随版本设置，格式为带时区的 ISO 8601。删除会清空当前版本指针并保留历史内容。

支持 UTF-8 Markdown、纯文本与 PDF。PDF 解析使用 MinerU 4.3.0 的本地 `mineru-kit parse`，请求 Standard 档位及全部页面，校验 ZIP 内的 MiddleJson 2.0 和逐页内容。安装可选依赖时使用 `uv sync --locked --extra mineru`，或通过 `KB_MINERU_EXECUTABLE` 指向独立环境中的 `mineru-kit`。可在本机管理进程导入 PDF，服务器镜像只安装查询所需依赖。命令与产物格式见 [MinerU 迁移说明](https://opendatalab.github.io/MinerU/reference/migration_4/)。

换模型时，先在管理进程和服务进程中配置新旧集合所需的 Embedding 提供方。运行 `vigil-kb rebuild-embeddings --model <模型> --dim <维度> --preprocess-version v2 --provider <名称> --no-switch` 回填并记录集合 ID。使用 `--set-id <集合ID> --no-switch` 可恢复回填。评测完成后用 `vigil-kb switch-embedding-set <集合ID>` 检查覆盖并切换。在途查询继续读取起始集合，可见性仍以返回前的文档状态为准。

临时网络失败后可继续原回填任务。确认不再使用候选模型时，运行 `vigil-kb abort-backfill <集合ID>` 退出回填，后续文档发布不再依赖该候选。此命令不能取消当前活跃集合，也不删除历史向量。

未指定 `service` 的文档适用于整个作用域。按服务检索时，同时检索该服务的资料和全局资料，其他服务的专属文档仍被过滤。租户、角色和环境限制始终生效。

## Compose 与宿主烟测

`compose.yml` 可独立运行，加入共享的 `windocker_middleware_default` 网络，部署容器名为 `vigil-kb-0_1`。宿主机只在回环地址发布 8095 端口。把真实配置写到仓库外的文件，并用 `KB_ENV_FILE` 指定路径。把与验证作用域绑定的令牌另行注入宿主环境变量 `KB_SMOKE_TOKEN`。

从仓库根目录执行以下命令。已经有活跃向量集合时省略 `rebuild-embeddings`。测试令牌的租户、角色和环境须与导入参数匹配。

```sh
export KB_ENV_FILE=/path/to/local-kb.env
docker compose -f knowledge/compose.yml config --quiet
docker compose -f knowledge/compose.yml build
docker compose -f knowledge/compose.yml run --rm vigil-kb migrate
docker compose -f knowledge/compose.yml run --rm vigil-kb rebuild-embeddings
docker compose -f knowledge/compose.yml up -d

SMOKE_ID=kb-smoke-$(python -c 'from uuid import uuid4; print(uuid4().hex)')
VERSION_ID=$(docker compose -f knowledge/compose.yml exec -T vigil-kb vigil-kb ingest /app/fixtures/smoke_doc.md \
  --document-id "$SMOKE_ID" --tenant-id kb-smoke --environment test --role oncall \
  --knowledge-type business_knowledge --service xinghuan-payment-smoke |
  python -c 'import json, sys; print(json.load(sys.stdin)["version_id"])')
docker compose -f knowledge/compose.yml exec vigil-kb vigil-kb approve "$VERSION_ID"
docker compose -f knowledge/compose.yml exec vigil-kb vigil-kb publish "$VERSION_ID"
uv run --project knowledge --frozen python knowledge/scripts/smoke_mcp.py --document-id "$SMOKE_ID"
docker compose -f knowledge/compose.yml exec vigil-kb vigil-kb delete --tenant-id kb-smoke "$SMOKE_ID"
```

烟测脚本输出一行 JSON，包含协议版本、鉴权状态码、命中内容与回查结果，失败时以非零退出。

## 开发验证

- `make kb-lint` 检查知识库格式与 lint。
- `make kb-test` 运行解析、切片、模型客户端和本机真实 HTTP MCP 协议测试。
- `make kb-integration` 在 PostgreSQL 中验证迁移、索引、权限、发布、删除和固定交错并发。必须通过 `KB_TEST_DATABASE_URL` 提供可丢弃的 `vigil_kb_integration` 专用数据库，测试会重建其中的 `kb` schema。CI 使用带有 pgvector 的临时服务执行该组测试。
