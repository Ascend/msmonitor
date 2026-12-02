"""Verify first-start publication and credential reuse in a standalone Docker image."""

import argparse
import json
import os
import secrets
import socket
import ssl
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, build_opener

from daemon_smoke import NoRedirect, request, verify_control, verify_write
from test_standalone import docker


def exercise(image, root):
    config = root / "config"
    shared = root / "enrollment"
    config.mkdir()
    config.chmod(0o755)
    (config / "enrollment").mkdir()
    shared.mkdir()
    docker(
        "run",
        "--rm",
        "--user",
        "0:0",
        "--entrypoint",
        "/bin/sh",
        "-v",
        f"{shared}:/shared",
        image,
        "-ec",
        'chown "10001:$1" /shared; chmod 2770 /shared',
        "sh",
        str(shared.stat().st_gid),
    )
    key, ca = root / "key.pem", config / "ca.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(ca),
        ],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    (config / "tls.pem").write_bytes(ca.read_bytes() + key.read_bytes())
    (config / "grafana-admin-password").write_text(secrets.token_hex(24), encoding="utf-8")
    for name in ("ca.pem", "tls.pem", "grafana-admin-password"):
        (config / name).chmod(0o644)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"https://127.0.0.1:{port}"
    opener = build_opener(NoRedirect(), HTTPSHandler(context=ssl.create_default_context(cafile=str(ca))))

    identity = {"daemon_id": "enrollment-" + secrets.token_hex(8), "instance_id": "boot-1"}
    volume = docker("volume", "create", identity["daemon_id"])
    credentials = None
    session = None
    try:
        for attempt in range(3):
            migration = []
            if attempt == 2:
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    new_port = sock.getsockname()[1]
                    if new_port == port:
                        with socket.socket() as alternate:
                            alternate.bind(("127.0.0.1", 0))
                            new_port = alternate.getsockname()[1]
                migration = ["--migrate-shared-origin-from", origin]
                port = new_port
                origin = f"https://127.0.0.1:{port}"
            container = docker(
                "run",
                "-d",
                "-p",
                f"127.0.0.1:{port}:8443",
                "-v",
                f"{shared}:/etc/msmonitor/enrollment",
                "-v",
                f"{config}:/etc/msmonitor:ro",
                "-v",
                f"{volume}:/data",
                image,
                "--remote-write-url",
                origin + "/insert/10/prometheus/api/v1/write",
                "--enable-auth",
                *migration,
            )
            try:
                deadline = time.monotonic() + 180
                while docker("inspect", "-f", "{{.State.Health.Status}}", container) != "healthy":
                    if (
                        time.monotonic() >= deadline
                        or docker("inspect", "-f", "{{.State.Running}}", container) != "true"
                    ):
                        raise RuntimeError(docker("logs", "--tail", "40", container))
                    time.sleep(2)
                manifest = json.loads((shared / "client.json").read_text(encoding="utf-8"))
                assert manifest["origin"] == origin
                assert manifest["remote_write_url"] == origin + "/insert/10/prometheus/api/v1/write"
                assert {path.name for path in shared.iterdir()} == {
                    "client.json",
                    "ca.pem",
                    "control.token",
                    "write.token",
                }
                assert (shared / "ca.pem").read_bytes() == ca.read_bytes()
                control, write = [
                    (shared / name).read_text(encoding="utf-8").strip() for name in ("control.token", "write.token")
                ]
                state = json.loads(docker("exec", container, "cat", "/data/center.generated.json"))
                read = state["tenants"]["10"]["read_token"]
                if credentials is None:
                    credentials = control, write, read
                    verify_control(opener, origin, control, secrets.token_hex(8))
                else:
                    assert credentials == (control, write, read)
                    query = urlencode(
                        {
                            "query": f'last_over_time(msmonitor_smoke_alert{{run_id="{identity["daemon_id"]}"}}[5m])',
                            "latency_offset": "1ms",
                            "nocache": "1",
                        }
                    )
                    samples = json.loads(
                        request(
                            opener,
                            origin,
                            "/select/10/prometheus/api/v1/query?" + query,
                            token=read,
                        )
                    )["data"]["result"]
                    assert len(samples) == 1 and float(samples[0]["value"][1]) == 3
                response = request(
                    opener,
                    origin,
                    "/api/v1/daemon/register",
                    token=control,
                    body=json.dumps(identity).encode(),
                    headers={"Content-Type": "application/json"},
                )
                registered = json.loads(response)["session_id"]
                if session is not None:
                    assert session == registered
                session = registered
                probe_id = secrets.token_hex(8) if attempt else identity["daemon_id"]
                verify_write(opener, origin, 10, write, probe_id, query_token=read)
            finally:
                docker("stop", "-t", "45", container)
                docker("rm", container)
    finally:
        docker("volume", "rm", volume)
    print("PASS: HTTPS enrollment, session, credentials and samples preserved after recreate and port migration")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".msmonitor-shared-enrollment-") as directory:
        exercise(args.image, Path(directory))
