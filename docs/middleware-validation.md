# 共享中间件迁移实测

2026-12-06，经授权在本机 `windocker_middleware` 执行迁移。共享 PostgreSQL 保留原卷 `paimeng-local-dev_postgres-data` 和 `127.0.0.1:5432`，镜像切换为固定摘要的 PostgreSQL 17.12、pgvector 0.8.7、Debian 13 版本。k3s 使用该 Compose 分组内的 `k3s-1_35`。

## 数据保留和回滚

完整逻辑备份恢复成功。干净停库后的物理备份分别用原精确镜像和候选镜像，在独立卷中启动并核验成功。切换后首次全库快照与源库一致，覆盖目录、角色、表行数、数据摘要和排序规则。三个 Paimeng 库合计 41 张表、315 行。认证规则文件与原归档哈希一致，没有修改旧角色密码。

两份备份的 SHA-256 为：

```text
pg-before-pgvector.tar  96de34f280b9d78006124b793df8c12f0e5af563dae05c430b4687f05a649fb0
pg-before-pgvector.sql  7b83d5b986c8b3900a04d399c5bad87b966f1ab49da7e1de5411a60b28da4dab
pg-before-pgvector.tar  96de34f280b9d78006124b793df8c12f0e5af563dae05c430b4687f05a649fb0
pg-before-pgvector.tar  96de34f280b9d78006124b793df8c12f0e5af563dae05c430b4687f05a649fb0
```

备份及演练卷保存在本机受限维护目录。切换后各应用已经可能产生新数据，不能把 Git 回退等同于数据库回滚。恢复维护窗口快照会丢失切换后的写入，操作前须重新停写并按 [迁移手册](middleware-migration.md) 核验。

## 集群、监控和告警

节点 Ready，12 个业务 Deployment 和 4 个监控 Deployment 就绪。七个基础抓取任务全部为 1，首页探针为 1。真实 Pod 到宿主 exporter 返回 HTTP 200，到无令牌 webhook 返回 HTTP 401。正式 Vigil 进程发起的 Pod 列表查询在 Kubernetes 审计中记录为 `ResponseComplete`、HTTP 200。

![七个基础监控任务的实际查询](../env/evidence/prometheus-seven-jobs.png)

通过暂时变更前端 Service 选择器并恢复，真实 AlertManager 对同一指纹分别于 `2026-12-06T13:03:04Z` 和 `13:04:04Z` 投递 firing、resolved，Vigil 会话自动关闭。该最终轮次未使用回放。此前因节点重启漏投的旧测试事件已单独补送恢复通知并保留记录。

最终前端选择器已恢复，`127.0.0.1:18080` 首页和 `127.0.0.1:8080` SearXNG 均返回 HTTP 200。实验镜像通过容器内直接 `ctr` 命令导入，审计日志可读。文档与迁移工具聚焦检查为 26 passed。

本机 Docker engine 使用 cgroup v1，因此在本机覆写中临时启用了 kubelet 兼容参数。仓库默认编排不强制该模式。Vigil 和 exporter 的验收使用本次 Linux 验证容器，未配置 Windows 常驻服务；专项故障夹具不在本次七个基础抓取任务的验收范围内。
