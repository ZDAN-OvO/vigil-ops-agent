# ADR-0015：独立知识库 MCP 与单机共享中间件

- 状态：已采纳
- 延续 [ADR-0003](0003-postgres-pgvector.md)，取代 [ADR-0008](0008-product-scope-and-lab.md) 第 3 条的独立实验环境约束。

## 背景

Vigil 的故障调查直接读取 Prometheus 与 Kubernetes。业务资料有独立的导入、检索和审核流程，需要单独部署。单机环境已有 PostgreSQL 和容器编排，再维护一套实验数据库会增加资源占用和备份成本。

## 决定

1. 单机环境复用 `windocker_middleware` 的 PostgreSQL 17。Vigil 业务表和 checkpoint 使用 `public`，知识库拥有 `kb` schema 及其迁移。单节点实验 Kubernetes 使用该编排内的 `k3s-1_35`。
2. 知识库放在 `knowledge/`，拥有独立依赖、进程和部署入口。它通过 Streamable HTTP MCP 提供只读检索和回查，由服务端按令牌约束租户、角色及环境。
3. Vigil 用薄 MCP 客户端调用知识库。两边不互相导入。Vigil 的数据库访问限于自己的业务数据和 checkpoint。
4. 对话模型走现有模型网关。向量化和重排由知识库服务的独立端点完成。

## 后果

- PostgreSQL 实例共用，数据库维护和卷级备份会同时影响多个应用。Vigil 和知识库的表及迁移仍各自管理。
- 知识库可以独立升级。契约变更需同时验证调用方和服务方，停机时 Vigil 仍可用现场数据调查。
- 知识库内容只供参考。Vigil 按现场证据确认根因，由既有策略与审批流程处理写操作。
