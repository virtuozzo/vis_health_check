#!/usr/bin/env python3
"""Measure storage TCP latency to the current node or --server HOST."""
import argparse
import csv
import inspect
import ipaddress
import json
import re
import selectors
import shlex
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, redirect_stdout

from utils import run_cmd, run_ssh_command


def rows(*args):
    with redirect_stdout(sys.stderr):
        result = run_cmd(["vinfra", *args, "-f", "json"], parsejson=True)
    if not isinstance(result, list):
        raise ValueError("Expected a JSON list from vinfra " + " ".join(args))
    return [{k.lower(): v for k, v in row.items()} for row in result]


def values(value):
    if isinstance(value, list):
        for item in value:
            yield from values(item)
    elif isinstance(value, dict):
        for key in ("id", "name", "address", "ip_address", "ip", "addresses", "ips", "ipv4"):
            yield from values(value.get(key))
    elif value:
        yield str(value)


def discover(selected=None):
    networks = [n for n in rows("cluster", "network", "list")
                if any("Storage" in s.replace(",", " ").split()
                       for s in values(n.get("traffic_types")))]
    if len(networks) != 1:
        raise ValueError("Expected one Storage network, found %d" % len(networks))
    keys = set(values(networks[0].get("id"))) | set(values(networks[0].get("name")))
    hosts = {}
    for node in rows("node", "list"):
        host = node.get("host") or node.get("hostname") or node.get("name")
        if not host:
            raise ValueError("Missing node hostname")
        hosts[host] = host
        if node.get("id"):
            hosts[node["id"]] = host

    addresses = {}
    for iface in rows("node", "iface", "list", "-a"):
        refs = set(values(iface.get("network"))) | set(values(iface.get("network_id")))
        if not keys.intersection(refs):
            continue
        node = iface.get("node_id") or iface.get("host") or iface.get("hostname") or iface.get("node")
        host = hosts.get(node)
        if not host:
            raise ValueError("Unknown storage interface node %r" % node)
        for field in ("ipv4", "ip_addresses", "addresses", "ips", "ip"):
            for raw in values(iface.get(field)):
                for token in raw.replace(",", " ").split():
                    try:
                        ip = str(ipaddress.IPv4Interface(token).ip)
                    except ValueError:
                        continue
                    if addresses.setdefault(ip, host) != host:
                        raise ValueError("Duplicate storage IP " + ip)
    local = {a["local"] for dev in json.loads(subprocess.check_output(
        ["ip", "-j", "-4", "addr", "show"])) for a in dev["addr_info"]}
    matches = local.intersection(addresses)
    if len(matches) != 1:
        raise ValueError("Expected one local storage IPv4, found %s. Discovered %s"
                         % (sorted(matches), addresses))
    local_ip = matches.pop()
    server = local_ip
    if selected:
        key = selected.lower().rstrip(".")
        candidates = [ip for ip, host in addresses.items()
                      if key in (ip, host.lower(), host.lower().split(".")[0])]
        if len(candidates) != 1:
            raise ValueError("Expected one storage address for %r, found %s. Choices: %s"
                             % (selected, candidates, addresses))
        server = candidates[0]
    peers = sorted((host, ip) for ip, host in addresses.items()
                   if host != addresses[server])
    missing = set(hosts.values()) - set(addresses.values())
    if not peers:
        raise ValueError("No remote storage IPv4 addresses found")
    return server, addresses[server], peers, sorted(missing), addresses[local_ip]


@contextmanager
def listener(port):
    proc = subprocess.Popen(["qperf", "-lp", str(port)],
                            stdout=subprocess.DEVNULL)
    try:
        # Wait for this process's listening socket without opening a test session.
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError("qperf server exited during startup")
            sockets = subprocess.check_output(
                ["ss", "-Hlnpt", "sport", "=", str(port)], text=True)
            if "pid=%d," % proc.pid in sockets:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Cannot verify qperf listener with ss -p (run as root)")
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@contextmanager
def remote_listener(host, ip, args, count):
    # Keep SSH stdin open for the duration of the tests. EOF triggers cleanup.
    script = r"""
qperf -lp "$2" </dev/null >/dev/null &
pid=$!
cleanup() {
    kill "$pid" 2>/dev/null || :
    wait "$pid" 2>/dev/null || :
}
trap cleanup EXIT
trap 'exit 1' HUP TERM INT
for ((i=0; i<100; i++)); do
    kill -0 "$pid" 2>/dev/null || exit 1
    if ss -Hlnpt "sport = $2" | grep -Fq "pid=$pid,"; then
        echo READY
        read -r -t "$3" message || :
        exit 0
    fi
    sleep 0.1
done
echo "Cannot verify remote qperf listener" >&2
exit 1
"""
    lifetime = 120 + count * (args.seconds + 60)
    command = "bash -c %s -- %s %d %d" % (shlex.quote(script), ip, args.port, lifetime)
    proc = subprocess.Popen(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
         "-o", "ServerAliveInterval=10", "-i", args.ssh_key, "root@" + host, command],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            if not selector.select(25) or proc.stdout.readline().strip() != b"READY":
                raise RuntimeError("Could not start remote qperf on " + host)
        yield proc
    finally:
        proc.stdin.close()
        try:
            if proc.wait(timeout=10) and sys.exc_info()[0] is None:
                raise RuntimeError("Remote server SSH session failed on " + host)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise RuntimeError("Cannot confirm remote cleanup on " + host)
        finally:
            proc.stdout.close()


def measure(host, source, target, args, local=False):
    # qperf follows the kernel route. Reject a different source address.
    cmd = ("ip -4 route get %s | awk -v expected=%s '{for(i=1;i<NF;i++) if ($i==\"src\" && $(i+1)==expected) ok=1} END{exit !ok}' || "
           "{ echo 'Unexpected storage source IP or route unavailable'; exit 1; }; "
           "LC_ALL=C timeout -k 5s %ds qperf -vs -m 9k -lp %d -t %d %s tcp_lat"
           % (target, source, args.seconds + 20, args.port, args.seconds, target))
    if local:
        result = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "Local qperf failed")
        return latency_us(result.stdout)
    # Helper versions differ in the position of timeout and key arguments.
    params = inspect.signature(run_ssh_command).parameters
    options = {}
    if "timeout" in params:
        options["timeout"] = args.seconds + 30
    for name in ("ssh_key", "ssh_key_path", "key_filename", "key_path", "key_file"):
        if name in params:
            options[name] = args.ssh_key
            break
    else:
        if args.ssh_key != "/etc/kolla/id_rsa":
            raise ValueError("Cannot pass custom key to run_ssh_command%s"
                             % inspect.signature(run_ssh_command))
    with redirect_stdout(sys.stderr):
        output = run_ssh_command(host, cmd, **options)
    return latency_us(output)


def latency_us(output, depth=0):
    """Read the qperf latency field, including wrapped SSH results."""
    if depth > 6:
        raise ValueError("Too many nested SSH results")
    if hasattr(output, "stdout"):
        output = output.stdout
    if isinstance(output, bytes):
        output = output.decode(errors="replace")
    if isinstance(output, str):
        raw = output.strip()
        match = re.search(
            r"^\s*latency\s*=\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*"
            r"(ns|us|µs|μs|ms|sec|s)\s*$", raw, re.MULTILINE)
        if not match:
            raise ValueError("No qperf latency: " + (raw[-200:] or "empty SSH output"))
        value, unit = match.groups()
        scale = {"ns": .001, "us": 1, "µs": 1, "μs": 1, "ms": 1000,
                 "sec": 1000000, "s": 1000000}
        return format(float(value) * scale[unit], ".10g")
    if isinstance(output, dict):
        if output.get("error"):
            raise ValueError(str(output["error"]))
        parts = list(output.values())
        reason = "SSH keys: " + ", ".join(map(str, output))
    elif isinstance(output, (tuple, list)):
        parts = output
        reason = "No qperf latency in SSH result"
    else:
        raise ValueError("Unexpected SSH result: " + type(output).__name__)
    for part in parts:
        if part and isinstance(part, (str, bytes, dict, list, tuple)):
            try:
                return latency_us(part, depth + 1)
            except ValueError as exc:
                reason = str(exc)
    raise ValueError(reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", metavar="HOST",
                        help="Short hostname, FQDN or storage IPv4 (default: current node)")
    parser.add_argument("--ssh-key", default="/etc/kolla/id_rsa")
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--port", type=int, default=19765)
    parser.add_argument("--dry-run", action="store_true", help="Only show discovered pairs")
    args = parser.parse_args()
    if args.seconds < 1 or not 1 <= args.port <= 65535:
        parser.error("Use positive seconds and a port in 1..65535")
    target, server, peers, missing, local_host = discover(args.server)
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["server", "server_ip", "client", "client_ip", "latency_us", "status", "error"])
    for host in missing:
        writer.writerow([server, target, host, "", "", "SKIP", "No storage IPv4"])
    failed = bool(missing)
    if args.dry_run:
        for host, ip in peers:
            writer.writerow([server, target, host, ip, "", "PLANNED", ""])
        return int(failed)
    service = (listener(args.port) if server == local_host else
               remote_listener(server, target, args, len(peers)))
    with service as proc:
        for host, ip in peers:
            if proc.poll() is not None:
                raise RuntimeError("qperf server session stopped unexpectedly")
            print("%s (%s) -> %s" % (host, ip, target), file=sys.stderr)
            try:
                latency = measure(host, ip, target, args, local=host == local_host)
            except Exception as exc:
                failed = True
                writer.writerow([server, target, host, ip, "", "ERROR",
                                 " ".join(str(exc).splitlines())])
            else:
                writer.writerow([server, target, host, ip, latency, "OK", ""])
            sys.stdout.flush()
    return int(failed)


def interrupt(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        print("Storage test failed:", error, file=sys.stderr)
        sys.exit(2)
