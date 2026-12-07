import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
TOOLS = ROOT / "scripts/middleware"
IMAGE = "sha256:" + "a" * 64
BASE = {
    "prometheus",
    "kube-state-metrics",
    "alertmanager",
    "blackbox-exporter",
    "frontend-probe",
    "kubelet-cadvisor",
    "vigil-releases",
}
FIXTURES = {
    "vigil-entry-probe",
    "vigil-replica-probe",
    "vigil-replica-state",
    "vigil-config-probe",
    "vigil-config-business",
    "vigil-config-state",
}


def load(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = load("render_monitoring")
pg = load("pg_backup")


@pytest.mark.parametrize(
    ("host", "webhook_port", "exporter_port"),
    [("172.18.0.1", 8091, 8092), ("172.19.0.1", 18091, 18092)],
)
def test_render_real_manifest(host, webhook_port, exporter_port):
    result = subprocess.check_output(
        [
            sys.executable,
            str(TOOLS / "render_monitoring.py"),
            "--gateway",
            host,
            "--webhook-port",
            str(webhook_port),
            "--exporter-port",
            str(exporter_port),
        ],
        encoding="utf-8",
    )
    assert "__VIGIL_LAB_" not in result
    assert "host.k3d.internal" not in result
    assert "172.20.0.1" not in result
    configs = {
        obj["metadata"]["name"]: obj["data"]
        for obj in yaml.safe_load_all(result)
        if obj["kind"] == "ConfigMap"
    }
    jobs = yaml.safe_load(configs["prometheus-config"]["prometheus.yml"])["scrape_configs"]
    assert len(jobs) == 13
    by_name = {job["job_name"]: job for job in jobs}
    assert set(by_name) == BASE | FIXTURES
    assert by_name["vigil-releases"]["static_configs"] == [{"targets": [f"{host}:{exporter_port}"]}]

    receivers = yaml.safe_load(configs["alertmanager-config"]["alertmanager.yml"])["receivers"]
    webhook = next(item for item in receivers if item["name"] == "vigil-webhook")["webhook_configs"]
    assert webhook[0]["url"] == f"http://{host}:{webhook_port}/webhook/alertmanager"
    assert webhook[0]["send_resolved"] is True


@pytest.mark.parametrize("bad", ["127.0.0.1", "0.0.0.0", "8.8.8.8", "not-an-ip", "fd00::1"])
def test_invalid_gateway_yields_no_manifest(bad):
    run = subprocess.run(
        [sys.executable, str(TOOLS / "render_monitoring.py"), "--gateway", bad], capture_output=True
    )
    assert run.returncode == 1
    assert run.stdout == b""


def test_gateway_requires_one_ipv4(monkeypatch):
    monkeypatch.setattr(
        render.subprocess,
        "check_output",
        lambda *args, **kwargs: '[{"Gateway":"172.18.0.1"},{"Gateway":"fd00::1"}]',
    )
    assert render.inspect_gateway(render.NETWORK) == "172.18.0.1"
    monkeypatch.setattr(
        render.subprocess,
        "check_output",
        lambda *args, **kwargs: '[{"Gateway":"172.18.0.1"},{"Gateway":"172.19.0.1"}]',
    )
    with pytest.raises(ValueError, match="恰有一个"):
        render.inspect_gateway(render.NETWORK)


@pytest.mark.parametrize("answers", ["", "Address: 192.168.65.254\nAddress: 192.168.65.253\n"])
def test_desktop_resolution_rejects_ambiguous_or_empty_answers(monkeypatch, answers):
    output = "Server: 127.0.0.11\nAddress: 127.0.0.11:53\nName: host.docker.internal\n"
    monkeypatch.setattr(render.subprocess, "check_output", lambda *a, **kw: output + answers)
    with pytest.raises(ValueError, match="恰有一个"):
        render.desktop_host()


def test_desktop_resolution_ignores_dns_server_address(monkeypatch, capsys):
    def resolve(command, **kwargs):
        assert command == ["docker", "exec", "k3s-1_35", "nslookup", "-type=A", render.DESKTOP_HOST]
        return (
            "Server: 127.0.0.11\nAddress: 127.0.0.11:53\n\n"
            "Non-authoritative answer:\nName: host.docker.internal\nAddress: 192.168.65.254\n"
        )

    monkeypatch.setattr(render.subprocess, "check_output", resolve)
    monkeypatch.setattr(sys, "argv", ["render_monitoring.py", "--docker-desktop"])
    render.main()
    rendered = capsys.readouterr().out
    assert "192.168.65.254:8092" in rendered
    assert "http://192.168.65.254:8091/webhook/alertmanager" in rendered
    assert "host.docker.internal" not in rendered


def shared_source(running):
    return {
        "Id": "container-id",
        "Image": IMAGE,
        "Config": {
            "Labels": {
                "com.docker.compose.project": pg.PROJECT,
                "com.docker.compose.service": "postgres",
            },
            "Env": [f"PGDATA={pg.PGDATA}"],
        },
        "Mounts": [{"Type": "volume", "Name": pg.VOLUME, "Destination": pg.PGDATA}],
        "State": {"Status": "running" if running else "exited", "Running": running, "ExitCode": 0},
    }


def setup_cli(monkeypatch, tmp_path, mode):
    output = tmp_path / "backup"
    monkeypatch.setattr(
        sys,
        "argv",
        ["pg_backup.py", mode, "--source-image", IMAGE, "--output", str(output)],
    )
    return output


@pytest.mark.parametrize("mode", ["logical", "physical"])
def test_dry_run_changes_neither_docker_nor_files(monkeypatch, tmp_path, capsys, mode):
    source = shared_source(mode == "logical")
    output = setup_cli(monkeypatch, tmp_path, mode)
    commands = []

    def capture(command):
        commands.append(command)
        if command[1:3] == ["container", "inspect"]:
            return json.dumps([source])
        if command[1] == "exec" and "psql" in command:
            return json.dumps(
                {
                    "server_version_num": 170010,
                    "superuser": True,
                    "tablespaces": 0,
                    "databases": [],
                }
            )
        if command[1] == "ps":
            return ""
        pytest.fail(f"意外 Docker 命令：{command}")

    monkeypatch.setattr(pg, "capture", capture)
    monkeypatch.setattr(pg.subprocess, "run", lambda *a, **kw: pytest.fail("实际执行了备份命令"))
    pg.main()
    assert "dry-run:" in capsys.readouterr().out
    assert not output.exists()
    assert len(commands) == 2


@pytest.mark.parametrize("damage", ["wrong_volume", "dirty_exit", "running", "other_mount"])
def test_physical_backup_refuses_unsafe_state(monkeypatch, tmp_path, damage):
    source = shared_source(damage == "running")
    if damage == "wrong_volume":
        source["Mounts"][0]["Name"] = "different-volume"
    if damage == "dirty_exit":
        source["State"]["ExitCode"] = 137
    output = setup_cli(monkeypatch, tmp_path, "physical")
    monkeypatch.setattr(
        pg,
        "capture",
        lambda command: json.dumps([source]) if command[1] == "container" else "other-container",
    )
    monkeypatch.setattr(pg.subprocess, "run", lambda *a, **kw: pytest.fail("实际执行了归档命令"))
    with pytest.raises(SystemExit, match="1"):
        pg.main()
    assert not output.exists()


def test_executing_backup_requires_explicit_maintenance_confirmation(monkeypatch, tmp_path):
    output = setup_cli(monkeypatch, tmp_path, "logical")
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--execute"])
    monkeypatch.setattr(pg, "capture", lambda *a: pytest.fail("缺少确认时不应访问 Docker"))
    with pytest.raises(SystemExit, match="1"):
        pg.main()
    assert not output.exists()


def test_logical_backup_refuses_database_collation_mismatch(monkeypatch):
    data = {
        "server_version_num": 170010,
        "superuser": True,
        "tablespaces": 0,
        "databases": [
            {
                "name": "existing",
                "stored": "2.41",
                "actual": "2.36",
                "template": False,
                "connectable": True,
            },
        ],
    }
    monkeypatch.setattr(pg, "capture", lambda command: json.dumps(data))
    with pytest.raises(ValueError, match="排序规则版本不一致"):
        pg.catalog("container-id")


def test_physical_tar_is_readonly_and_checks_pg_control(monkeypatch):
    monkeypatch.setattr(pg, "capture", lambda command: "")
    command = pg.physical_command(shared_source(False))
    assert command[0:4] == ["docker", "run", "--rm", "--pull"]
    assert command[command.index("--network") + 1] == "none"
    mount = command[command.index("--mount") + 1]
    assert f"source={pg.VOLUME}" in mount
    assert mount.endswith(",readonly,volume-nocopy")
    assert command[-3] == IMAGE
    assert command[-1].index("shut down$") < command[-1].index("exec tar")


def test_failed_backup_never_publishes_partial_file(monkeypatch, tmp_path):
    output = tmp_path / "backup.sql"

    def failed_dump(command, stdout, check):
        stdout.write(b"incomplete")
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(pg.subprocess, "run", failed_dump)
    with pytest.raises(subprocess.CalledProcessError):
        pg.backup(["docker"], output, shared_source(True), "logical")
    assert list(tmp_path.iterdir()) == []


def test_fault_ports_and_imports_are_current():
    for fault in ("f01-bad-release", "f03-redis-latency"):
        assert "${PF_PORT:-18080}" in (ROOT / "faults" / fault / "repeat.sh").read_text("utf-8")
    for fault in ("f01-bad-release", "f03-redis-latency", "a01-pod-rebuild"):
        guide = (ROOT / "faults" / fault / "README.md").read_text("utf-8")
        assert "docker exec -i k3s-1_35 ctr images import -" in guide
        assert "k3d image import" not in guide
