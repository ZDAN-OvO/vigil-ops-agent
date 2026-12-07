# 迁移共享 PostgreSQL 和 k3s 实验环境

共享 PostgreSQL 沿用原数据卷和宿主端口。k3s 使用独立的集群卷和审计卷。分别验收数据库切换与集群切换，任一项失败就暂停该项。

## 盘点与确认维护窗口

从 Vigil 仓库根目录执行。先核对 Docker context 指向本机 Linux Docker 引擎。

```bash
docker context show
docker ps -a --filter name=postgres --filter name=k3d --filter name=k3s
docker volume inspect paimeng-local-dev_postgres-data --format '{{.Name}} {{.Driver}}'
docker network inspect windocker_middleware_default --format '{{.Name}} {{.Driver}}'
python scripts/middleware/pg_backup.py inventory
python scripts/middleware/render_monitoring.py --print-target
```

记录共享库的精确镜像 ID、数据库名、现用扩展、默认排序规则和卷名。对每个 Paimeng 库另记录表清单、各业务表的准确行数和关键只读查询结果。记录旧 `vigil-postgres`、旧 k3d 和 API 端口的状态。旧容器没有出现在 `docker ps -a` 时，再核对当前 Docker context、旧 kubeconfig 和数据卷，交由用户确认旧数据的处置路径。

Compose 补丁要求现有 `postgres-17_10` 是 PostgreSQL 17.10，且数据目录在 `paimeng-local-dev_postgres-data`。候选镜像为 PostgreSQL 17.12、pgvector 0.8.7、Debian 13。源实例也使用 Debian 13，实际排序库兼容性以恢复演练为准。先检查各库的 `datcollversion`，以及业务索引显式使用的用户定义排序规则。任何已记录版本与实际版本不一致时暂停切换。单独刷新版本号无法修复旧索引。

1. 经授权后约定共享库停写窗口。暂停 Paimeng、Vigil、定时任务和其他写入方，确认没有持续写事务。直到切换或回滚核验通过再恢复写入。
2. 为此次维护准备仅操作者可访问的目录。SQL 备份含全局角色和凭据散列，物理备份含全部库数据。Git Bash 的 `chmod` 在 Windows 上不能代替 NTFS 访问控制。
3. 归档外部 `windocker_middleware` 中的 `compose.yml` 和 `README.md` 到 `.archive/pre-vigil-YYYYMMDD/`。将盘点结果和备份保存在本地维护目录，记录镜像 ID 和校验值。

## 备份并在隔离卷恢复

以下命令需要已确认的维护窗口。先设置 `backup_dir` 为绝对备份目录、`old_image` 为盘点记录中的 `sha256:…`。在 Windows Git Bash 中，先用 `backup_dir=$(cygpath -am "$backup_dir")` 转换备份目录，再禁用参数转换。这样 Windows Python 仍能打开备份目录，Docker 收到的容器路径也保持原样。

```bash
set -euo pipefail
export MSYS2_ARG_CONV_EXCL='*'
python scripts/middleware/pg_backup.py logical --source-image "$old_image" \
  --output "$backup_dir/pg-before-pgvector.sql"
python scripts/middleware/pg_backup.py logical --source-image "$old_image" \
  --output "$backup_dir/pg-before-pgvector.sql" --confirm-writers-stopped --execute
```

1. 用原镜像在全新临时卷启动逻辑恢复容器。容器使用 `--network none`，无端口映射。初始化用户使用源实例不存在的临时超级用户，避免 `pg_dumpall` 恢复角色时冲突。下方示例中所有 rehearsal 名字每次运行取新值，先确认同名容器和卷不存在。

   ```bash
   docker volume create vigil-pg-logical-rehearsal
   docker run -d --pull never --name vigil-pg-logical-rehearsal --network none \
     -e POSTGRES_USER=vigil_restore_bootstrap -e POSTGRES_DB=postgres \
     -e POSTGRES_HOST_AUTH_METHOD=trust \
     --mount type=volume,source=vigil-pg-logical-rehearsal,target=/var/lib/postgresql/data \
     "$old_image"
   ```

   等最终 PostgreSQL 服务开始接受连接。官方镜像初始化期间的临时服务仅监听 Unix socket，可在容器日志里核对初始化完成，再检查 `pg_isready -h 127.0.0.1`。此处的环回地址属于无外部网络的临时容器。

   ```bash
   docker exec -i vigil-pg-logical-rehearsal psql -Xw -v ON_ERROR_STOP=1 \
     -U vigil_restore_bootstrap -d postgres <"$backup_dir/pg-before-pgvector.sql"
   ```

   对照源实例的角色、数据库、业务表行数和关键查询。任何恢复错误或数据差异都必须解释，才能进入停库步骤。

2. 在外部 Compose 目录执行 `docker compose stop --timeout 120 postgres`。保持其他中间件运行。
   确认正常退出，再回 Vigil 根目录生成物理归档。

   ```bash
   python scripts/middleware/pg_backup.py physical --source-image "$old_image" \
     --output "$backup_dir/pg-before-pgvector.tar"
   python scripts/middleware/pg_backup.py physical --source-image "$old_image" \
     --output "$backup_dir/pg-before-pgvector.tar" --confirm-writers-stopped --execute
   (cd "$backup_dir" && sha256sum pg-before-pgvector.sql pg-before-pgvector.tar > SHA256SUMS)
   (cd "$backup_dir" && sha256sum -c SHA256SUMS)
   ```

   工具会检查源服务、镜像和卷身份，拒绝正在运行或非正常退出的容器。物理归档命令还检查 PostgreSQL 控制文件的关闭状态，并只读挂载源卷。保持维护窗口独占，避免其他进程在检查与归档之间启库。

3. 在全新物理恢复卷解包，以原镜像实际启动。先核对卷名，确认和共享卷不同。用私有 `backup_dir` 保存演练日志和查询结果。

   ```bash
   restore_volume=vigil-pg-physical-rehearsal
   docker volume create "$restore_volume"
   docker run --rm -i --pull never --network none --entrypoint sh \
     --mount "type=volume,source=$restore_volume,target=/var/lib/postgresql/data" \
     "$old_image" -euc 'test -z "$(ls -A "$PGDATA")"; tar --numeric-owner -xpf - -C "$PGDATA"' \
     <"$backup_dir/pg-before-pgvector.tar"
   docker run -d --pull never --name vigil-pg-physical-rehearsal --network none \
     --mount "type=volume,source=$restore_volume,target=/var/lib/postgresql/data" "$old_image"
   ```

   核对已有数据目录被打开，版本和数据与源库一致。正常停止该演练容器后，再以候选镜像从同一份已验证的归档恢复到另一全新卷并启动。检查两种扩展可用、各库及显式排序规则的版本匹配、Paimeng 表行数和关键查询一致。以 pgvector 镜像启动归档副本成功后，才可在原卷上切换。

   用下列只读查询检查默认排序规则，并在各连接库检查显式规则。两项均应返回零行。

   ```sql
   SELECT datname, datcollversion, pg_database_collation_actual_version(oid)
   FROM pg_database
   WHERE datcollversion IS NOT NULL
     AND datcollversion IS DISTINCT FROM pg_database_collation_actual_version(oid);

   SELECT oid::regcollation, collversion, pg_collation_actual_version(oid)
   FROM pg_collation
   WHERE collversion IS NOT NULL
     AND collversion IS DISTINCT FROM pg_collation_actual_version(oid);
   ```

   各库基础表的准确行数可用同一组 SQL 采集。运行业务校验时使用 `psql -X -v ON_ERROR_STOP=1`，留存数据库名和查询结果。

   ```sql
   BEGIN READ ONLY;
   SELECT format('SELECT %L AS relation, count(*) FROM ONLY %I.%I',
                 schemaname || '.' || tablename, schemaname, tablename)
   FROM pg_tables
   WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
   ORDER BY schemaname, tablename
   \gexec
   COMMIT;
   ```

## 切换共享 PostgreSQL

具体 Compose 差异见 [外部 Compose 补丁](../scripts/middleware/windocker-compose.patch)。补丁包含固定摘要的 pgvector 镜像、相应的容器名及 k3s 服务引用。原 PostgreSQL 端口、外部数据卷和 Compose 服务名沿用原配置。先将 [k3s 编排](../env/compose/k3s.compose.yml) 和 [审计策略](../env/manifests/audit-policy.yaml) 放入外部项目的 `vigil/` 目录。从外部项目根目录先运行 `git apply --check <补丁绝对路径>`，确认与本机 Compose 文件匹配后再应用。

在同一目录审核并应用 [外部 README 补丁](../scripts/middleware/windocker-readme.patch)。

```bash
docker compose config --quiet
docker compose up -d --no-deps --pull never --wait postgres
docker compose exec -T postgres psql -XAtw -U postgres -d postgres -c 'SHOW server_version'
```

候选镜像在演练时已拉取并校验摘要。切换后核对容器仍挂载原卷，日志表明沿用原数据目录，并逐库复查 Paimeng 数据。看到尝试初始化、版本不符、排序规则警告或数据差异时，立即停止新 PostgreSQL，保持停写。

- 原卷仍可用时，恢复已归档的 Compose 及 README。使用临时 Compose 覆盖将 `services.postgres.image` 设为已记录的精确 `sha256:…`，用 `docker compose -f compose.yml -f <覆盖文件> up -d --no-deps --pull never --wait postgres` 恢复，然后核对运行容器的镜像 ID 与源卷。
- 原卷发生不可逆变更时，保留现场。获准恢复后把已验证的物理 tar 恢复到新命名卷，固定原镜像启动并核验，再让 Compose 指向已核验的恢复卷。物理恢复失败时采用已演练的逻辑备份。不要原地清空原卷。
- 核验 `vigil` 与 `vigil_test` 的扩展时，每库独立执行 `CREATE EXTENSION IF NOT EXISTS vector` 和 `CREATE EXTENSION IF NOT EXISTS pg_trgm`。查询 `pg_extension` 确认版本。在可回滚事务中验证 `CREATE SCHEMA IF NOT EXISTS kb` 和 `CREATE TEMP TABLE vector_smoke (embedding vector(1024))`。只在数据回滚基线通过且获准后执行这些写操作。
- 旧 `vigil-postgres` 数据处置待用户确认。选择新建空逻辑库时，在目标 `vigil` 运行 `uv run --frozen vigil admin migrate`。选择保留旧数据时，先停旧库写入，在仍可读时用匹配源主版本的 `pg_dump -Fc` 导出到私有文件，将无冲突的目标库准备好再用 `pg_restore --exit-on-error` 恢复，逐表核对业务、调查和 checkpoint 记录。两种情况都保留旧实例及卷。

## 切换实验集群

1. 将旧 `~/.kube/vigil-lab.yaml` 及当前生效的 `VIGIL_KUBECONFIG`、`VIGIL_KUBE_CONTEXT` 留作本地受限备份。记录旧告警和发布指标的监听配置，默认 kubeconfig `~/.kube/config` 保持现状。
2. 确认宿主 6443 端口占用情况。若旧 k3d 正在占用，获准后用 `k3d cluster stop vigil-lab` 释放端口并保留其数据。

   - Linux Docker 网桥可由服务进程绑定时，在 Vigil 仓库根目录设置 `monitoring_route=()`。通过 `python scripts/middleware/render_monitoring.py --print-target` 取得网关。同时用该地址监听 Vigil webhook 和发布指标 exporter。先在它们实际运行的系统用 `python -c 'import socket,sys; s=socket.socket(); s.bind((sys.argv[1],0))' "$gateway"` 验证可绑定。
   - Windows Docker Desktop 的 Compose 网桥位于 Linux 虚拟机内。本机 Windows 绑定网关返回 `WinError 10049`，容器通过 `host.docker.internal` 请求 Windows 的临时回环 HTTP 服务返回 200。准备服务与 exporter 在 Windows 宿主可见的 `127.0.0.1` 回环监听。Vigil 如运行在另一 Linux 环境，先验证该环境的监听是否也能经 Windows 回环访问。设置 `monitoring_route=(--docker-desktop)`。k3s 启动后，渲染器在节点容器内解析 Docker Desktop 的 IPv4 入口，并将数字地址写到两个 Pod 配置中。Docker 重启后重新解析。

   容器的 `extra_hosts` 只改变容器自身的 hosts 文件，Pod 使用自己的解析环境。节点容器内请求成功后，继续验证实际 Pod 的网络路径。用 Linux 容器运行 Vigil 验证时，可将容器加入共享 Compose 网络，并把 `8091`、`8092` 发布到 Windows 宿主的 `127.0.0.1`。Vigil 和 exporter 监听该验证容器在共享网络上的 IPv4 地址。在容器专用的 kubeconfig 副本中用 k3s 节点容器的网桥 IP 访问 API，并用 `tls-server-name: 127.0.0.1` 校验证书。验证容器的结果只覆盖这条连接路径。

3. 用 `docker info --format '{{.CgroupVersion}}'` 检查引擎的 cgroup 版本。Kubernetes 1.35 默认拒绝在 cgroup v1 上启动 kubelet，日志会出现 `failed to validate kubelet configuration`。本地实验若仍使用 v1，在外部 `vigil/k3s.compose.yml` 的 `services.k3s.command` 中追加 `--kubelet-arg=fail-cgroupv1=false`。该参数用于旧引擎。健康检查用 `["CMD", "kubectl", "get", "--raw=/readyz"]`，该镜像中的 `kubectl` 可直接调用。

   在已审核的外部 Compose 目录执行 `docker compose up -d --no-deps --wait k3s`。
   在权限受限的 `backup_dir` 导出独立 kubeconfig，确认 API 地址、上下文和节点状态。

   ```bash
   unset MSYS2_ARG_CONV_EXCL
   umask 077
   mkdir -p "$HOME/.kube"
   pending=$(mktemp "$backup_dir/vigil-lab.XXXXXXXX")
   MSYS2_ARG_CONV_EXCL='*' docker exec k3s-1_35 cat /etc/rancher/k3s/k3s.yaml >"$pending"
   kubectl --kubeconfig "$pending" config rename-context default vigil-lab
   test "$(kubectl --kubeconfig "$pending" config current-context)" = vigil-lab
   test "$(kubectl --kubeconfig "$pending" config view --minify -o jsonpath='{.clusters[0].cluster.server}')" = https://127.0.0.1:6443
   MSYS2_ARG_CONV_EXCL='--raw=' kubectl --kubeconfig "$pending" get --raw=/readyz
   kubectl --kubeconfig "$pending" wait --for=condition=Ready node/k3s-1-35 --timeout=180s
   ```

4. 将已核验的文件放到 `~/.kube/vigil-lab.yaml`。在 Windows 上，用 NTFS 访问控制限制该文件的读取权限，并在移动后复核。设置常驻 Vigil 的 `VIGIL_KUBECONFIG`、`VIGIL_KUBE_CONTEXT=vigil-lab` 以及已核验的监听地址，重启服务与发布指标进程。若启用了受控写入，使用新集群单独签发的 `VIGIL_ACTION_KUBECONFIG` 和上下文，按实验文档验证身份和权限。配置在 Vigil 启动时读取，Kubernetes 客户端在首次访问后缓存连接。
5. 在相同启动环境核对 `Settings().kubeconfig`、`Settings().kube_context` 与 `kubectl config current-context`。通过重新启动的常驻 Vigil 会话发起一次只读 Kubernetes 查询。例如查询 `vigil-shop` 的前端 Pod，保存工具结果和新集群 `kubectl get pods -n vigil-shop` 的 Pod 名作为证据。配合 k3s 审计日志核对实际请求。
6. 切换失败时，先停止新集群，释放 6443。恢复旧 kubeconfig 和服务的旧上下文、监听配置及凭据，启动旧集群并重启 Vigil。重复一次常驻进程只读查询，确认返回旧集群的数据。新集群容器与卷保留等待处理。

## 验收实验集群

按 [实验环境部署步骤](../env/README.md) 启动应用、监控、Vigil webhook 和发布指标 exporter。使用 `python scripts/middleware/render_monitoring.py "${monitoring_route[@]}" --print-target` 核对入口地址。渲染后的两个目标分别指向 Prometheus 发布指标 `:8092` 和 AlertManager 接收端 `:8091/webhook/alertmanager`。如果实际 Pod 访问失败，记录现象并暂停切换。

1. 查看 `/api/v1/targets` 的 `activeTargets`，按 `scrapePool` 核对 7 个基础 job 的目标均为 `up`。它们是 `prometheus`、`kube-state-metrics`、`alertmanager`、`blackbox-exporter`、`frontend-probe`、`kubelet-cadvisor` 和 `vigil-releases`。另查 `probe_success{job="frontend-probe"}` 等于 1，及 cAdvisor 返回 `vigil-shop` 的 CPU、内存样本。
2. 专项验收另外核对 6 个 job。值班入口检查 `vigil-entry-probe`，副本容量故障检查 `vigil-replica-probe` 与 `vigil-replica-state`，配置故障检查 `vigil-config-probe`、`vigil-config-business` 与 `vigil-config-state`。业务探针同时查样本，配置业务抓取会重写指标的 `job` 标签。
3. 通过获准的实验故障触发并恢复现有告警。从 Vigil webhook 接收记录核对 AlertManager 对同一告警组均发出 firing 和 resolved。保留两次接收的时间和对应会话证据。
4. 将仓库已构建的实验镜像通过 `docker save <镜像:标签> | docker exec -i k3s-1_35 ctr images import -` 导入。用 `docker exec k3s-1_35 ctr images list` 核对镜像引用。执行 `MSYS2_ARG_CONV_EXCL='*' docker exec k3s-1_35 ls -l /var/log/vigil-audit/`，从日志核对一次实际只读请求的终态。
5. 在独立终端将实验前端转发至 `127.0.0.1:18080`。请求首页应返回 HTTP 200，SearXNG 仍在 8080。按故障文档核对实际操作使用对应的实验 kubeconfig 和上下文。
