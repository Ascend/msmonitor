# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Publish standalone center enrollment files to a trusted shared directory."""

import json
import os
import re
import secrets
import ssl
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from center_config import ACCOUNT, load_config, registration_urls

DIRECTORY = "/etc/msmonitor/enrollment"
CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----")


def atomic_write(path, content, mode=0o600):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as file:
            temporary = Path(file.name)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def remote_write_address(url, *, dedicated=False):
    message = "Pass --remote-write-url as http(s)://HOST:PORT/insert/TENANT/prometheus/api/v1/write"
    try:
        parsed = urlsplit(url)
        valid_host = parsed.hostname and parsed.username is None and parsed.port != 0
    except ValueError:
        raise ValueError(message) from None
    path = parsed.path
    if dedicated and path in ("", "/"):
        path = "/insert/10/prometheus/api/v1/write"
    match = re.fullmatch(r"/insert/([0-9]+)/prometheus/api/v1/write", path)
    if parsed.scheme not in ("http", "https") or not valid_host or not match:
        raise ValueError(message)
    account = match[1]
    if not ACCOUNT.fullmatch(account) or int(account) > 2**32 - 1 or any(ch.isspace() or ch in "?#" for ch in url):
        raise ValueError(message)
    return f"{parsed.scheme}://{parsed.netloc}", account


def standalone_access(config_dir, data_dir, *, remote_write_url, enable_auth=False, migrate_from=None):
    """Select access under the volume lock and keep authenticated volumes fail-closed."""
    marker = data_dir / "center.access"
    previous = marker.read_text(encoding="ascii") if marker.exists() else None
    if previous not in (None, "private", "authenticated"):
        raise ValueError("Invalid center.access on the data volume")
    shared = Path(DIRECTORY)
    existing = (
        (config_dir / "center.json").exists()
        or (data_dir / "center.generated.json").exists()
        or shared.is_dir()
        or previous == "authenticated"
        or (previous is None and (data_dir / "postgres").exists())
    )
    if shared.is_dir():
        if not os.access(shared, os.W_OK | os.X_OK):
            raise ValueError(f"Detected {shared} but it is not writable. Mount the shared directory read-write there")
        if not remote_write_url:
            raise ValueError("Shared enrollment requires --remote-write-url with the full HTTPS write URL")
    secure = existing or enable_auth
    origin, account = remote_write_address(remote_write_url, dedicated=not secure) if remote_write_url else ("", None)
    if migrate_from is not None and (not shared.is_dir() or not origin):
        raise ValueError("Address migration requires the original shared directory and --remote-write-url")
    tls = (config_dir / "tls.pem").is_file()
    if secure:
        if not tls:
            raise ValueError("Authenticated center requires /etc/msmonitor/tls.pem")
        shared = shared if origin else None
        config = center_config(config_dir, data_dir, shared, origin=origin, account=account, migrate_from=migrate_from)
        urls = registration_urls(config)
        if remote_write_url and tuple(urls.values()) != (remote_write_url,):
            raise ValueError("--remote-write-url must match the tenant and URL bound by scope_accounts")
    else:
        if account is None:
            raise ValueError("Pass --remote-write-url with the center address reachable from training nodes")
        if account != "10":
            raise ValueError("Use tenant 10 in --remote-write-url for a dedicated center")
        if tls and not origin.startswith("https://"):
            raise ValueError("Use an HTTPS --remote-write-url with tls.pem")
        if not tls and origin.startswith("https://"):
            raise ValueError(
                "HTTPS --remote-write-url requires /etc/msmonitor/tls.pem. Use HTTP for a plaintext center"
            )
        shared = None
        config = {"tenants": {"10": {}}, "i8_tokens": {}}
        urls = {"default": f"{origin}/insert/{account}/prometheus/api/v1/write"}
    atomic_write(marker, "authenticated" if secure else "private")
    return config, urls, shared, secure, tls


def center_config(config_dir, data_dir, enrollment_dir, *, origin, account="10", migrate_from=None):
    configured = config_dir / "center.json"
    if enrollment_dir is None:
        return load_config(configured)
    if not enrollment_dir.is_dir():
        raise ValueError(f"Mount a shared directory at {enrollment_dir}")

    generated = data_dir / "center.generated.json"
    if migrate_from is not None:
        if not generated.is_file() and not configured.is_file():
            raise ValueError("Address migration requires an existing center configuration")
        config = load_config(configured if configured.exists() else generated)
        saved_origin = config.get("public_write_origin", "").rstrip("/")
        allowed_origins = (origin,) if configured.exists() else (migrate_from, origin)
        if saved_origin not in allowed_origins or migrate_from == origin:
            raise ValueError("Address migration must match the saved center address and change the origin")
        config["public_write_origin"] = origin
        descriptor = enrollment_descriptor(config)
        if descriptor["tenant"] != account:
            raise ValueError("Address migration must keep the same tenant")
        check_existing_manifest(enrollment_dir, config, descriptor, migrate_from)
        if not configured.exists() and saved_origin != origin:
            atomic_write(generated, json.dumps(config))
        return config
    if configured.exists():
        config = load_config(configured)
        if origin != config.get("public_write_origin", "").rstrip("/"):
            raise ValueError("The origin in --remote-write-url does not match public_write_origin in center.json")
        return config
    if not generated.exists():
        if not origin:
            raise ValueError("Pass --remote-write-url with the HTTPS address reachable from training nodes")
        config = {
            "tenants": {account: {name: secrets.token_hex(32) for name in ("write_token", "read_token")}},
            "i8_tokens": {"default": secrets.token_hex(32)},
            "scope_accounts": {"default": account},
            "public_write_origin": origin,
        }
        registration_urls(config)
        atomic_write(generated, json.dumps(config))
    config = load_config(generated)
    if origin and origin != config["public_write_origin"]:
        raise ValueError("The origin in --remote-write-url differs from the address saved on the center data volume")
    return config


def enrollment_descriptor(config):
    urls = registration_urls(config)
    if len(urls) != 1:
        raise ValueError("Shared enrollment requires exactly one scope_accounts binding per directory")
    scope, write_url = next(iter(urls.items()))
    tenant = config["scope_accounts"][scope]
    url = urlsplit(write_url)
    return {
        "version": 1,
        "origin": f"{url.scheme}://{url.netloc}",
        "scope": scope,
        "tenant": tenant,
        "remote_write_url": write_url,
    }


def check_existing_manifest(directory, config, descriptor, migrate_from):
    manifest = directory / "client.json"
    if not manifest.exists() and migrate_from is None:
        return
    if not manifest.is_file():
        raise ValueError("Address migration requires the original client.json")
    existing = json.loads(manifest.read_text(encoding="utf-8"))
    allowed = [descriptor]
    if migrate_from is not None:
        allowed.append(enrollment_descriptor({**config, "public_write_origin": migrate_from}))
    if not isinstance(existing, dict) or not any(
        all(existing.get(key) == value for key, value in candidate.items()) for candidate in allowed
    ):
        raise ValueError("Enrollment directory already belongs to another center, tenant or scope")
    if migrate_from is not None:
        control, write = enrollment_tokens(config, descriptor)
        for name, token in (("control.token", control), ("write.token", write)):
            path = directory / name
            if not path.is_file() or path.read_text(encoding="utf-8").strip() != token:
                raise ValueError("Address migration requires the original shared credentials")


def enrollment_tokens(config, descriptor):
    control = config["i8_tokens"][descriptor["scope"]]
    if isinstance(control, list):
        # Rotation uses [old, new]. Publish the new token for clients that restart.
        control = control[-1]
    return control, config["tenants"][descriptor["tenant"]]["write_token"]


def publish(config, config_dir, directory, *, migrate_from=None):
    descriptor = enrollment_descriptor(config)
    check_existing_manifest(directory, config, descriptor, migrate_from)
    source_ca = config_dir / "ca.pem"
    descriptor["has_ca"] = source_ca.is_file()
    if descriptor["has_ca"]:
        bundle = source_ca.read_text(encoding="ascii")
        certs = CERTIFICATE.findall(bundle)
        if not certs or CERTIFICATE.sub("", bundle).strip():
            raise ValueError("Enrollment ca.pem must contain only public PEM certificates")
        for cert in certs:
            ssl.PEM_cert_to_DER_cert(cert)
        atomic_write(directory / "ca.pem", bundle, 0o640)
    control, write = enrollment_tokens(config, descriptor)
    atomic_write(directory / "control.token", control + "\n", 0o640)
    atomic_write(directory / "write.token", write + "\n", 0o640)
    atomic_write(directory / "client.json", json.dumps(descriptor), 0o640)
    if not descriptor["has_ca"]:
        (directory / "ca.pem").unlink(missing_ok=True)
