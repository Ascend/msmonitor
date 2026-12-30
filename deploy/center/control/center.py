# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Run the center image in standalone mode or hand off to the I8 command in cluster mode."""

import argparse
import fcntl
import json
import logging
import os
import signal
import subprocess  # nosec B404  # Only argv-based calls to bundled executables.
import sys
import tempfile
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from string import Template
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import enrollment
import query_runtime
import visualization
from center_config import auth_config, retention_period, tenant_write_url

APP = Path(__file__).resolve().parent
CONFIG = Path("/etc/msmonitor")
DATA = Path("/data")
PG = Path(os.environ.get("PG_BIN_DIR", "/usr/lib/postgresql/15/bin"))
ADDRESSES = {
    "gateway_health": "127.0.0.1:8404",
    "control": "127.0.0.1:8080",
    "auth_health": "127.0.0.1:8428",
    "insert": "127.0.0.1:8480",
    "select": "127.0.0.1:8481",
    "storage": "127.0.0.1:8482",
    "storage_write": "127.0.0.1:8400",
    "storage_read": "127.0.0.1:8401",
    "auth": "127.0.0.1:8427",
}
PUBLIC_PORT = 8443
CONTROL_COMMAND = (
    "uvicorn",
    "app:app",
    "--port",
    "8080",
    "--no-access-log",
    "--no-proxy-headers",
    "--ws",
    "none",
    "--limit-concurrency",
    "256",
    "--timeout-keep-alive",
    "5",
    "--timeout-graceful-shutdown",
    "15",
)
CHECK_URLS = {
    "gateway_health": f"http://{ADDRESSES['gateway_health']}/readyz",
    "control": f"http://{ADDRESSES['control']}/readyz",
    "auth_health": f"http://{ADDRESSES['auth_health']}/health",
    "insert": f"http://{ADDRESSES['insert']}/-/healthy",
    "select": f"http://{ADDRESSES['select']}/-/healthy",
    "storage": f"http://{ADDRESSES['storage']}/-/healthy",
}
LOCAL_HTTP = build_opener(ProxyHandler({}))
LOGGER = logging.getLogger(__name__)
VISUALIZATION_RESTART_DELAY = 5
VISUALIZATION_MAX_RESTART_DELAY = 60
VISUALIZATION_STABLE_SECONDS = 60


def healthy(url):
    try:
        with LOCAL_HTTP.open(url, timeout=2) as response:
            return response.status == 200
    except (URLError, OSError):
        return False


@dataclass
class Child:
    command: list[str]
    env: dict | None
    stop_signal: int
    readiness_url: str | None
    process: subprocess.Popen | None = None
    restart_at: float = 0
    launched_at: float = 0
    ready_once: bool = False
    failures: int = 0

    def launch(self, log):
        # pylint: disable-next=consider-using-with
        self.process = subprocess.Popen(self.command, env=self.env, stdout=log, stderr=log)  # nosec B603
        self.launched_at = time.monotonic()

    def schedule_restart(self, now, message):
        self.process = None
        self.failures += 1
        delay = min(VISUALIZATION_RESTART_DELAY * 2 ** min(self.failures - 1, 4), VISUALIZATION_MAX_RESTART_DELAY)
        self.restart_at = now + delay
        level = logging.ERROR if delay == VISUALIZATION_MAX_RESTART_DELAY else logging.WARNING
        LOGGER.log(level, "%s. Consecutive failures: %s. Retrying in %s seconds.", message, self.failures, delay)


class Processes:
    """Fail the container when a required child exits and stop children in reverse dependency order."""

    def __init__(self, log=None):
        self.log = log
        self.children = []
        self.stopping = False

    def run_once(self, command, env=None):
        subprocess.run(  # nosec B603  # Bundled binaries only.
            command, env=env, check=True, timeout=90, stdout=self.log, stderr=self.log
        )

    def request_stop(self, *_):
        self.stopping = True

    def start(self, command, env=None, stop_signal=signal.SIGTERM, *, readiness_url=None):
        if self.stopping:
            raise InterruptedError
        child = Child(command, env, stop_signal, readiness_url)
        child.launch(self.log)
        self.children.append(child)

    def wait_for_query_services(self):
        children = [child for child in self.children if child.readiness_url is not None]
        self.wait_for(lambda: all(healthy(child.readiness_url) for child in children), "query service readiness")
        self.check()
        for child in children:
            child.ready_once = True

    def check(self):
        if self.stopping:
            raise InterruptedError
        now = time.monotonic()
        for child in self.children:
            if self.stopping:
                raise InterruptedError
            if child.process is not None:
                status = child.process.poll()
                if status is None:
                    if child.failures and now - child.launched_at >= VISUALIZATION_STABLE_SECONDS:
                        child.failures = 0
                    continue
                message = f"{child.command[0]} exited with status {status}"
                if not child.ready_once:
                    raise RuntimeError(message)
                child.schedule_restart(now, message)
            elif now >= child.restart_at:
                try:
                    child.launch(self.log)
                except OSError as error:
                    child.schedule_restart(now, f"Could not start {child.command[0]}: {error}")

    def wait_for(self, condition, description):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            self.check()
            if condition():
                return
            time.sleep(0.25)
        raise RuntimeError(f"Timed out waiting for {description}")

    def close(self):
        deadline = time.monotonic() + 35
        for child in reversed(self.children):
            process = child.process
            if process is not None and process.poll() is None:
                process.send_signal(child.stop_signal)
                try:
                    timeout = min(20, max(0.1, deadline - time.monotonic()))
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def prepare_postgres(data, processes):
    if data.exists():
        if not (data / "PG_VERSION").is_file():
            raise ValueError("Existing PostgreSQL data directory has no PG_VERSION")
        return
    with tempfile.TemporaryDirectory(prefix=".pg-init-", dir=DATA) as stage:
        initial_data = Path(stage) / "db"
        processes.run_once(
            [
                str(PG / "initdb"),
                "-D",
                str(initial_data),
                "--username=msmonitor",
                "--encoding=UTF8",
                "--locale=C",
                "--auth-local=peer",
                "--auth-host=scram-sha-256",
            ]
        )
        initial_data.rename(data)


def start_postgres(processes, work):
    data = DATA / "postgres"
    prepare_postgres(data, processes)
    socket = work / "postgres"
    socket.mkdir(mode=0o700)
    processes.start(
        [
            str(PG / "postgres"),
            "-D",
            str(data),
            "-c",
            "listen_addresses=",
            "-c",
            f"unix_socket_directories={socket}",
        ],
        stop_signal=signal.SIGINT,
    )

    def ready():
        result = subprocess.run(  # nosec B603  # Fixed pg_isready executable and local socket.
            [str(PG / "pg_isready"), "-h", str(socket), "-d", "postgres", "-t", "1"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=3,
        )
        return result.returncode == 0

    processes.wait_for(ready, "PostgreSQL")
    env = os.environ.copy()
    env.pop("I8_DATABASE_URL_FILE", None)
    env.update(I8_DATABASE_URL=f"dbname=postgres user=msmonitor host={socket}", UVICORN_HOST="127.0.0.1")
    return env


def start_metrics(processes, auth_file, retention):
    processes.start(
        [
            "/usr/local/bin/vmstorage",
            f"-httpListenAddr={ADDRESSES['storage']}",
            f"-vminsertAddr={ADDRESSES['storage_write']}",
            f"-vmselectAddr={ADDRESSES['storage_read']}",
            f"-storageDataPath={DATA / 'victoriametrics'}",
            f"-retentionPeriod={retention}",
            "-dedup.minScrapeInterval=1ms",
        ]
    )
    processes.wait_for(lambda: healthy(CHECK_URLS["storage"]), "vmstorage")
    processes.start(
        [
            "/usr/local/bin/vminsert",
            f"-httpListenAddr={ADDRESSES['insert']}",
            f"-storageNode={ADDRESSES['storage_write']}",
        ]
    )
    processes.start(
        [
            "/usr/local/bin/vmselect",
            f"-httpListenAddr={ADDRESSES['select']}",
            f"-storageNode={ADDRESSES['storage_read']}",
            "-dedup.minScrapeInterval=1ms",
            "-search.maxLabelsAPISeries=10000000",
            "-search.maxLabelsAPIDuration=30s",
        ]
    )
    processes.start(
        [
            "/usr/local/bin/vmauth",
            f"-auth.config={auth_file}",
            f"-httpListenAddr={ADDRESSES['auth']}",
            f"-httpInternalListenAddr={ADDRESSES['auth_health']}",
        ]
    )


def visualization_enabled():
    return os.getenv("MSMONITOR_VISUALIZATION") == "1"


def query_enabled():
    return visualization_enabled() or os.getenv("MSMONITOR_QUERY") == "1"


def standalone(command, *, remote_write_url, enable_auth, migrate_from=None):
    dashboard = visualization_enabled()
    queries = query_enabled()
    with (DATA / ".center.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        log_path = DATA / "center.log"
        log_context = log_path.open("w", encoding="utf-8") if dashboard else nullcontext()
        with log_context as log, tempfile.TemporaryDirectory(prefix="msmonitor-") as directory:
            processes = Processes(log)
            signal.signal(signal.SIGTERM, processes.request_stop)
            signal.signal(signal.SIGINT, processes.request_stop)
            config, urls, shared, secure, tls = enrollment.standalone_access(
                CONFIG, DATA, remote_write_url=remote_write_url, enable_auth=enable_auth, migrate_from=migrate_from
            )
            retention = retention_period(config)
            work = Path(directory)
            proxy = work / "haproxy.cfg"
            template = Template((APP / "standalone-haproxy.cfg").read_text(encoding="utf-8"))
            public_tls = " ssl crt /etc/msmonitor/tls.pem alpn h2,http/1.1" if tls else ""
            proxy_config = template.substitute(ADDRESSES, public_port=PUBLIC_PORT, public_tls=public_tls)
            if queries:
                account = query_runtime.query_tenant(config)
                proxy_config += query_runtime.query_proxy(config, ADDRESSES["auth"], account)
            if dashboard:
                write_url = (
                    tenant_write_url(config.get("public_write_origin") or f"https://127.0.0.1:{PUBLIC_PORT}", account)
                    if secure
                    else urls["default"]
                )
            proxy.write_text(proxy_config, encoding="utf-8")
            processes.run_once(["/usr/sbin/haproxy", "-c", "-f", str(proxy)])
            auth_file = work / "auth.yaml"
            auth_file.write_text(
                auth_config(
                    config["tenants"],
                    f"http://{ADDRESSES['insert']}",
                    f"http://{ADDRESSES['select']}",
                    anonymous=not secure,
                ),
                encoding="utf-8",
            )
            tokens = work / "tokens.json"
            tokens.write_text(json.dumps(config["i8_tokens"]), encoding="utf-8")

            try:
                env = start_postgres(processes, work)
                env["I8_TOKENS_FILE"] = str(tokens)
                env["I8_WRITE_URLS"] = json.dumps(urls)
                env["I8_DEDICATED_ACCESS"] = "0" if secure else "1"
                processes.run_once([sys.executable, "-m", "registry", "migrate"], env)
                processes.start(command, env)
                start_metrics(processes, auth_file, retention)
                processes.wait_for(
                    lambda: all(healthy(url) for name, url in CHECK_URLS.items() if name != "gateway_health"),
                    "internal services",
                )
                if shared is not None:
                    enrollment.publish(config, CONFIG, shared, migrate_from=migrate_from)
                processes.start(["/usr/sbin/haproxy", "-db", "-f", str(proxy)])
                processes.wait_for(lambda: healthy(CHECK_URLS["gateway_health"]), "public gateway")
                auth_status = "enabled" if secure else "off"
                print(f"Center ready on container port {PUBLIC_PORT} (authentication {auth_status})", flush=True)
                for scope, url in urls.items():
                    address = url if secure else remote_write_url.partition("/insert/")[0].rstrip("/")
                    print(f"Training ({scope}): --remote-write-url {address}", flush=True)
                if queries:
                    query_runtime.start(processes)
                    if dashboard:
                        visualization.start(processes, require_password=secure)
                    processes.wait_for_query_services()
                if dashboard:
                    enrollment_dir = shared if account in config.get("scope_accounts", {}).values() else None
                    visualization.print_connections(write_url, enrollment_dir, secure=secure, tls=tls)
                    print(f"Service log: {log_path}", flush=True)
                while True:
                    processes.check()
                    time.sleep(0.25)
            except InterruptedError:
                return
            finally:
                processes.close()


def standalone_args(argv):
    parser = argparse.ArgumentParser(description="Start the standalone msMonitor center", allow_abbrev=False)
    parser.add_argument(
        "--remote-write-url",
        default="",
        help="Dedicated center address or full Remote Write URL reachable from training nodes",
    )
    parser.add_argument("--enable-auth", action="store_true", help="Require Bearer authentication")
    parser.add_argument("--migrate-shared-origin-from", metavar="HTTPS_ORIGIN", help="Previous shared center address")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Override the bundled control server command")
    options = parser.parse_args(argv)
    command = options.command
    if command[:1] == ["--"]:
        command = command[1:]
    return options, command or list(CONTROL_COMMAND)


def main():
    mode = os.getenv("MSMONITOR_MODE", "standalone")
    if sys.argv[1:] == ["query-healthcheck"]:
        return 0 if mode == "standalone" and query_enabled() and healthy(query_runtime.HEALTH_URL) else 1
    if sys.argv[1:] == ["visualization-healthcheck"]:
        if mode != "standalone" or not visualization_enabled():
            print("Bundled visualization is disabled")
            return 1
        status = {"summary": healthy(query_runtime.HEALTH_URL), "grafana": healthy(visualization.HEALTH_URL)}
        print(json.dumps(status))
        return 0 if all(status.values()) else 1
    if sys.argv[1:] == ["healthcheck"]:
        urls = (CHECK_URLS["control"],) if mode == "cluster" else CHECK_URLS.values()
        return 0 if all(map(healthy, urls)) else 1
    if mode == "cluster":
        command = sys.argv[1:] or list(CONTROL_COMMAND)
        os.execvp(command[0], command)  # nosec B606  # Docker CMD, controlled by the deployer.
    if mode != "standalone":
        raise ValueError("Expected standalone or cluster mode")

    os.umask(0o077)
    options, command = standalone_args(sys.argv[1:])
    standalone(
        command,
        remote_write_url=options.remote_write_url,
        enable_auth=options.enable_auth,
        migrate_from=options.migrate_shared_origin_from,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except json.JSONDecodeError:
        sys.exit("Invalid JSON in /etc/msmonitor/center.json")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Center startup/runtime failure: {error}")
