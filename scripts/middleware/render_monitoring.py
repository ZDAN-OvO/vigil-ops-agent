"""渲染 Pod 访问宿主监控服务的两个 IPv4 目标，写到标准输出。"""

import argparse
import ipaddress
import json
import subprocess
import sys
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[2] / "env/manifests/monitoring.yaml"
NETWORK = "windocker_middleware_default"
DESKTOP_HOST = "host.docker.internal"


def gateway(value: str) -> str:
    address = ipaddress.IPv4Address(value)
    if (
        not address.is_private
        or address.is_unspecified
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
    ):
        raise ValueError("目标必须是可供 Pod 访问的私有 IPv4 单播地址")
    return str(address)


def inspect_gateway(network: str) -> str:
    output = subprocess.check_output(
        ["docker", "network", "inspect", "--format", "{{json .IPAM.Config}}", network],
        text=True,
    )
    addresses = [
        entry["Gateway"]
        for entry in json.loads(output)
        if entry.get("Gateway") and ":" not in entry["Gateway"]
    ]
    if len(addresses) != 1:
        raise ValueError(f"{network} 必须恰有一个 IPv4 网关")
    return gateway(addresses[0])


def desktop_host() -> str:
    output = subprocess.check_output(
        ["docker", "exec", "k3s-1_35", "nslookup", "-type=A", DESKTOP_HOST],
        text=True,
    )
    name = ""
    addresses = set()
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key == "Name":
            name = value.strip().rstrip(".")
        if key == "Address" and name == DESKTOP_HOST:
            addresses.add(gateway(value.strip()))
    if len(addresses) != 1:
        raise ValueError(f"{DESKTOP_HOST} 必须恰有一个 IPv4 解析结果")
    return addresses.pop()


def port(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("端口必须在 1 到 65535 之间")
    return number


def render(address: str, webhook_port: int, exporter_port: int) -> str:
    manifest = MANIFEST.read_text(encoding="utf-8")
    for token, count, value in (
        ("__VIGIL_LAB_GATEWAY__", 2, gateway(address)),
        ("__VIGIL_LAB_WEBHOOK_PORT__", 1, str(webhook_port)),
        ("__VIGIL_LAB_EXPORTER_PORT__", 1, str(exporter_port)),
    ):
        if manifest.count(token) != count:
            raise ValueError(f"清单中 {token} 应出现 {count} 次")
        manifest = manifest.replace(token, value)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--network", default=NETWORK, help=f"默认 Docker 网络为 {NETWORK}")
    source.add_argument("--gateway", help="已确认的 IPv4 网关，可离线渲染")
    source.add_argument(
        "--docker-desktop",
        action="store_true",
        help=f"从已启动的 k3s-1_35 解析 {DESKTOP_HOST}，用于访问宿主回环监听",
    )
    parser.add_argument("--webhook-port", type=port, default=8091)
    parser.add_argument("--exporter-port", type=port, default=8092)
    parser.add_argument("--print-target", action="store_true")
    args = parser.parse_args()
    try:
        if args.docker_desktop:
            address = desktop_host()
        elif args.gateway:
            address = gateway(args.gateway)
        else:
            address = inspect_gateway(args.network)
        sys.stdout.write(
            f"{address}\n"
            if args.print_target
            else render(address, args.webhook_port, args.exporter_port)
        )
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        parser.exit(1, f"渲染失败：{exc}\n")


if __name__ == "__main__":
    main()
