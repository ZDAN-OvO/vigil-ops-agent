"""盘点共享 PostgreSQL 17，并按维护窗口步骤生成单项备份。"""

import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

PROJECT = "windocker_middleware"
SOURCE = "postgres-17_10"
VOLUME = "paimeng-local-dev_postgres-data"
PGDATA = "/var/lib/postgresql/data"
SESSION = ["docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on"]
CATALOG = """
SELECT json_build_object(
    'server_version_num', current_setting('server_version_num')::int,
    'superuser', current_setting('is_superuser') = 'on',
    'tablespaces', (SELECT count(*) FROM pg_tablespace
                    WHERE spcname NOT IN ('pg_default', 'pg_global')),
    'databases', (
        SELECT json_agg(json_build_object(
            'name', datname, 'template', datistemplate, 'connectable', datallowconn,
            'collation', datcollate, 'stored', datcollversion,
            'actual', pg_database_collation_actual_version(oid)
        ) ORDER BY datname)
        FROM pg_database
    ),
    'extensions_available', (SELECT json_object_agg(name, default_version)
                             FROM pg_available_extensions WHERE name IN ('vector', 'pg_trgm'))
)
"""


def capture(command: list[str]) -> str:
    return subprocess.check_output(command, encoding="utf-8").strip()


def source_container(name: str) -> dict:
    container = json.loads(capture(["docker", "container", "inspect", name]))[0]
    labels = container["Config"].get("Labels") or {}
    if (
        labels.get("com.docker.compose.project") != PROJECT
        or labels.get("com.docker.compose.service") != "postgres"
        or f"PGDATA={PGDATA}" not in container["Config"].get("Env", [])
    ):
        raise ValueError("容器必须是共享 Compose 项目的 postgres 服务，且使用预期 PGDATA")
    mounts = container["Mounts"]
    if len(mounts) != 1 or not all(
        mounts[0].get(key) == value
        for key, value in {"Type": "volume", "Name": VOLUME, "Destination": PGDATA}.items()
    ):
        raise ValueError("容器必须只挂载原共享数据卷")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", container["Image"]):
        raise ValueError("无法确认源镜像的精确 ID")
    return container


def catalog(container_id: str) -> dict:
    command = [*SESSION, container_id, "psql", "-XAtw", "-v", "ON_ERROR_STOP=1"]
    data = json.loads(capture([*command, "-U", "postgres", "-d", "postgres", "-c", CATALOG]))
    if data["server_version_num"] // 10000 != 17 or not data["superuser"]:
        raise ValueError("需要 PostgreSQL 17 上的 postgres 超级用户以检查整个实例")
    if data["tablespaces"]:
        raise ValueError("发现自定义表空间，单卷备份不足")
    for database in data["databases"]:
        if not database["template"] and not database["connectable"]:
            raise ValueError(f"数据库 {database['name']} 禁止连接，逻辑备份不足")
        if database["stored"] is not None and database["stored"] != database["actual"]:
            raise ValueError(f"数据库 {database['name']} 的默认排序规则版本不一致")
    return data


def logical_command(source: dict) -> list[str]:
    if not source["State"]["Running"]:
        raise ValueError("逻辑备份需要运行中的共享 PostgreSQL")
    catalog(source["Id"])
    return [*SESSION, source["Id"], "pg_dumpall", "-w", "-U", "postgres", "-l", "postgres"]


def physical_command(source: dict) -> list[str]:
    state = source["State"]
    if state["Status"] != "exited" or state["ExitCode"] != 0:
        raise ValueError("物理备份需要正常退出的共享 PostgreSQL")
    if capture(["docker", "ps", "--filter", f"volume={VOLUME}", "--quiet"]):
        raise ValueError("仍有运行中的容器挂载共享卷")
    checks = """
        cd "$PGDATA"
        test "$(cat PG_VERSION)" = 17
        test ! -e postmaster.pid
        test ! -L pg_wal
        tablespaces=$(ls -A pg_tblspc)
        test -z "$tablespaces"
        state=$(LC_ALL=C pg_controldata .)
        printf '%s\n' "$state" | grep -Eq '^Database cluster state:[[:space:]]+shut down$'
        exec tar --numeric-owner -cf - .
    """
    return [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--mount",
        f"type=volume,source={VOLUME},target={PGDATA},readonly,volume-nocopy",
        "--entrypoint",
        "sh",
        source["Image"],
        "-euc",
        checks,
    ]


def backup(command: list[str], output: Path, source: dict, mode: str) -> None:
    descriptor, path = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".partial", dir=output.parent
    )
    partial = Path(path)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            subprocess.run(command, stdout=stream, check=True)
            stream.flush()
            if stream.tell() == 0:
                raise ValueError("备份文件为空")
            if mode == "physical":
                current = source_container(source["Id"])
                physical_command(current)
                if current["State"]["FinishedAt"] != source["State"]["FinishedAt"]:
                    raise ValueError("物理归档期间源容器曾重新启动")
            os.fsync(stream.fileno())
        os.link(partial, output)
    finally:
        partial.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("inventory", "logical", "physical"))
    parser.add_argument("--container", default=SOURCE)
    parser.add_argument("--source-image", help="盘点记录的源 sha256 镜像 ID")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--confirm-writers-stopped", action="store_true")
    parser.add_argument("--execute", action="store_true", help="实际生成备份，默认仅盘点和检查")
    args = parser.parse_args()
    try:
        if args.mode == "inventory" and (args.execute or args.output):
            raise ValueError("盘点仅输出到标准输出")
        if args.mode != "inventory" and (not args.output or not args.source_image):
            raise ValueError("备份需要指定 --output 和 --source-image")
        if args.execute and not args.confirm_writers_stopped:
            raise ValueError("先确认应用及其他共享库写入方已停写")
        if args.output and os.path.lexists(args.output):
            raise ValueError(f"输出路径已存在：{args.output}")

        source = source_container(args.container)
        if args.source_image and args.source_image != source["Image"]:
            raise ValueError("当前源镜像 ID 与盘点记录不一致")
        if args.mode == "inventory":
            if not source["State"]["Running"]:
                raise ValueError("运行中的共享 PostgreSQL 才能完成数据库盘点")
            print(
                json.dumps(
                    {
                        "container": source["Name"].lstrip("/"),
                        "image_id": source["Image"],
                        "volume": VOLUME,
                        **catalog(source["Id"]),
                    },
                    ensure_ascii=True,
                    indent=2,
                )
            )
            return

        command = logical_command(source) if args.mode == "logical" else physical_command(source)
        if args.execute:
            backup(command, args.output, source, args.mode)
            print(f"备份已写入 {args.output}，请在隔离卷实际恢复后再切换")
        else:
            print(f"dry-run: {args.mode} -> {args.output}，未生成备份")
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"停止：{exc}\n")


if __name__ == "__main__":
    main()
