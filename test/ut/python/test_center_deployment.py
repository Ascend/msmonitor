"""Unit tests for center tenant configuration and Kubernetes migration ordering."""

import json
import os
import re
import subprocess  # nosec B404  # Simulate kubectl's migration error.
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "deploy/center/control"), *sys.path]):
    import center_config
    import enrollment
    import install_k8s


class CenterDeploymentTest(unittest.TestCase):
    def test_auth_script_in_guide(self):
        root = Path(__file__).resolve().parents[3]
        guide = (root / "docs/zh/install_guide/msmonitor_center.md").read_text(encoding="utf-8")
        script = (root / "deploy/center/start_auth.sh").read_text(encoding="utf-8")
        self.assertIn(f"```bash\n{script}```", guide)

    def prepare_auth_script(self):
        script = Path(__file__).resolve().parents[3] / "deploy/center/start_auth.sh"
        state = self.directory / "my-center"
        config = state / "config" / "center.json"
        config.parent.mkdir(parents=True)
        for name in ("tls.pem", "grafana-admin-password"):
            (config.parent / name).touch()
        docker = self.directory / "docker"
        docker.write_text('#!/bin/sh\necho "$@"\nexit "${DOCKER_EXIT:-0}"\n', encoding="utf-8")
        docker.chmod(0o700)

        def run_script(*args, **options):
            return subprocess.run(  # nosec B603 B607
                ["bash", str(script), *args],
                env={
                    "HOME": str(self.directory),
                    "NAME": state.name,
                    "PATH": f"{self.directory}:{os.environ['PATH']}",
                    **options,
                },
                capture_output=True,
                text=True,
                check=True,
            ).stdout

        return run_script, state, config

    def test_auth_script_batch(self):
        run_script, state, config = self.prepare_auth_script()
        args = ("192.0.2.10", "center:beta")
        output = run_script(*args, TENANT_IDS="20,10")
        self.assertEqual(output.count("run -d --name my-center"), 1)
        self.assertIn("MSMONITOR_GRAFANA_TENANT=20", output)
        cfg = center_config.load_config(config)
        self.assertEqual(cfg["scope_accounts"], {"tenant-20": "20", "tenant-10": "10"})
        for tenant in ("10", "20"):
            (directory,) = state.glob(f"client-credentials.{tenant}.*")
            self.assertIn(str(directory), output)
            for role in ("write", "read"):
                self.assertEqual(
                    (directory / f"{role}.token").read_text().strip(), cfg["tenants"][tenant][role + "_token"]
                )
            self.assertEqual((directory / "control.token").read_text().strip(), cfg["i8_tokens"][f"tenant-{tenant}"])
        with self.assertRaises(subprocess.CalledProcessError):
            run_script(*args, TENANT_IDS="10,30")
        self.assertEqual(center_config.load_config(config), cfg)
        run_script("add-tenant", "30", "team-c")
        updated = center_config.load_config(config)
        for tenant in ("10", "20"):
            self.assertEqual(updated["tenants"][tenant], cfg["tenants"][tenant])
        self.assertEqual(updated["scope_accounts"]["team-c"], "30")

    def test_auth_script_rejects_duplicate_tokens_before_export(self):
        run_script, state, config = self.prepare_auth_script()
        args = ("192.0.2.10", "center:beta")
        run_script(*args, TENANT_IDS="10,30")
        cfg = center_config.load_config(config)
        files = set(state.iterdir())
        duplicate = cfg["tenants"]["10"]["write_token"]
        for field, value in (
            ("tenants.30.read_token", duplicate),
            ("i8_tokens.tenant-30", duplicate),
            ("i8_tokens.tenant-30[0]", [duplicate, cfg["i8_tokens"]["tenant-30"]]),
        ):
            with self.subTest(field=field):
                invalid = json.loads(json.dumps(cfg))
                if field.startswith("tenants."):
                    invalid["tenants"]["30"]["read_token"] = value
                else:
                    invalid["i8_tokens"]["tenant-30"] = value
                original = json.dumps(invalid)
                config.write_text(original, encoding="utf-8")
                for command in (args, ("add-tenant", "40", "team-d")):
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        run_script(*command)
                    self.assertIn("tenants.10.write_token", error.exception.stderr)
                    self.assertIn(field, error.exception.stderr)
                    self.assertNotIn(duplicate, error.exception.stderr + error.exception.stdout)
                    self.assertEqual(config.read_text(encoding="utf-8"), original)
                    self.assertEqual(set(state.iterdir()), files)

    def test_auth_script_rolls_back_failed_save(self):
        run_script, state, config = self.prepare_auth_script()
        args = ("192.0.2.10", "center:beta")
        # 仅在测试子进程中模拟配置替换失败。
        (self.directory / "sitecustomize.py").write_text(
            "from pathlib import Path\n"
            "def fail(self, target):\n"
            "    raise OSError('simulated replace failure')\n"
            "Path.replace = fail\n",
            encoding="utf-8",
        )
        with self.assertRaises(subprocess.CalledProcessError) as error:
            run_script(*args, TENANT_IDS="20,10", PYTHONPATH=str(self.directory))
        self.assertIn("simulated replace failure", error.exception.stderr)
        self.assertFalse(config.exists())
        self.assertFalse(list(state.glob("client-credentials.*")))
        self.assertFalse(list(state.glob(".center.json.*")))
        run_script(*args)
        original = config.read_bytes()
        files = set(state.iterdir())
        with self.assertRaises(subprocess.CalledProcessError) as error:
            run_script("add-tenant", "30", "team-c", PYTHONPATH=str(self.directory))
        self.assertIn("simulated replace failure", error.exception.stderr)
        self.assertNotIn("凭据目录", error.exception.stdout)
        self.assertNotIn("原配置备份", error.exception.stderr)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(set(state.iterdir()), files)

    def test_auth_script_rejects_invalid_existing_config(self):
        run_script, state, config = self.prepare_auth_script()
        args = ("192.0.2.10", "center:beta")
        run_script(*args)
        original = config.read_text(encoding="utf-8")
        files = set(state.iterdir())
        for field, value in (
            ("tenants.10", []),
            ("tenants.10.write_token", "short"),
            ("tenants.10.read_token", "a" * 32 + "\n"),
            ("i8_tokens.demo-job", []),
            ("i8_tokens.demo-job", ["a" * 32, "short"]),
            ("scope_accounts", []),
            ("scope_accounts", {"missing": "10"}),
            ("scope_accounts.demo-job", 10),
            ("scope_accounts.demo-job", "30"),
            ("public_write_origin", "http://center"),
        ):
            with self.subTest(field=field, value=value):
                cfg = json.loads(original)
                parent = cfg
                *keys, key = field.split(".")
                for part in keys:
                    parent = parent[part]
                parent[key] = value
                invalid = json.dumps(cfg)
                config.write_text(invalid, encoding="utf-8")
                for command in (args, ("add-tenant", "30", "team-c")):
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        run_script(*command)
                    self.assertIn(field, error.exception.stderr)
                    self.assertNotIn("Traceback", error.exception.stderr)
                    self.assertEqual(config.read_text(encoding="utf-8"), invalid)
                    self.assertEqual(set(state.iterdir()), files)

    def test_auth_script_retry_after_docker_failure(self):
        run_script, state, config = self.prepare_auth_script()
        args = ("192.0.2.10", "center:beta")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            run_script(*args, TENANT_IDS="20,10", DOCKER_EXIT="125")
        self.assertEqual(error.exception.returncode, 125)
        self.assertIn("TENANT_ID=20", error.exception.stderr)
        self.assertIn("client-credentials.10.", error.exception.stdout)
        original = config.read_bytes()
        output = run_script(*args, TENANT_ID="20")
        self.assertIn("MSMONITOR_GRAFANA_TENANT=20", output)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(len(list(state.glob("client-credentials.10.*"))), 1)
        self.assertEqual(len(list(state.glob("client-credentials.20.*"))), 2)

    def test_auth_script_invalid_batch(self):
        run_script, state, config = self.prepare_auth_script()
        args = ("192.0.2.10", "center:beta")
        for ids in ("", "10,10", "10,", "10,01", "10,4294967296"):
            with self.assertRaises(subprocess.CalledProcessError):
                run_script(*args, TENANT_IDS=ids)
        with self.assertRaises(subprocess.CalledProcessError):
            run_script(*args, str(state), TENANT_IDS="10,20")
        with self.assertRaises(subprocess.CalledProcessError):
            run_script(*args, TENANT_IDS="10,20", TENANT_ID="10")
        self.assertFalse(config.exists())
        self.assertFalse(list(state.glob("client-credentials.*")))

    def test_auth_script_add_tenant(self):
        run_script, state, config = self.prepare_auth_script()
        self.assertIn("run -d --name my-center", run_script("192.0.2.10", "center:beta"))
        original = config.read_bytes()
        (first,) = state.glob("client-credentials.*")
        self.assertRegex(first.name, r"^client-credentials\.10\.\d{8}-\d{6}-\d{6}$")
        self.assertIn("docker restart my-center", run_script("add-tenant", "20", "team-b"))
        updated = center_config.load_config(config)
        self.assertEqual(updated["tenants"]["10"], json.loads(original)["tenants"]["10"])
        self.assertEqual(updated["scope_accounts"]["team-b"], "20")
        (backup,) = state.glob("center.json.*.bak")
        self.assertEqual(backup.read_bytes(), original)
        (second,) = set(state.glob("client-credentials.*")) - {first}
        for role in ("read", "write", "control"):
            token = (second / f"{role}.token").read_text(encoding="utf-8").strip()
            expected = (
                updated["i8_tokens"]["team-b"] if role == "control" else updated["tenants"]["20"][role + "_token"]
            )
            self.assertEqual(token, expected)
        for tenant, scope in (("20", "team-c"), ("30", "team-b"), ("01", "team-c"), ("30", "bad/scope")):
            with self.assertRaises(subprocess.CalledProcessError):
                run_script("add-tenant", tenant, scope)
        (config.parent / "enrollment").mkdir()
        with self.assertRaises(subprocess.CalledProcessError):
            run_script("add-tenant", "30", "team-c")
        self.assertEqual(center_config.load_config(config), updated)
        self.assertEqual(set(state.glob("client-credentials.*")), {first, second})

    def test_dedicated_routes_and_volume_guard(self):
        self.path.unlink()
        url = "http://center:8080/insert/10/prometheus/api/v1/write"
        with patch.object(enrollment, "DIRECTORY", str(self.directory / "shared")):
            config, urls, shared, secure, tls = enrollment.standalone_access(
                self.directory, self.directory, remote_write_url=url
            )
            self.assertEqual(urls, {"default": "http://center:8080/insert/10/prometheus/api/v1/write"})
            self.assertEqual((shared, secure, tls), (None, False, False))
            routes = json.loads(
                center_config.auth_config(config["tenants"], "http://write", "http://read", anonymous=True)
            )
            self.assertIn("/insert/10/prometheus/api/v1/write", routes["unauthorized_user"]["url_map"][0]["src_paths"])
            self.assertFalse((self.directory / "center.generated.json").exists())
            with self.assertRaisesRegex(ValueError, "tls.pem"):
                enrollment.standalone_access(self.directory, self.directory, remote_write_url=url, enable_auth=True)
            with self.assertRaisesRegex(ValueError, "tenant 10"):
                enrollment.standalone_access(
                    self.directory, self.directory, remote_write_url=url.replace("/10/", "/20/")
                )
            short = enrollment.standalone_access(self.directory, self.directory, remote_write_url="http://center:8080/")
            self.assertEqual(short[1], urls)
            (self.directory / "center.access").write_text("authenticated")
            with self.assertRaisesRegex(ValueError, "tls.pem"):
                enrollment.standalone_access(self.directory, self.directory, remote_write_url=url)

    def test_dedicated_scheme_must_match_tls(self):
        self.path.unlink()
        directory = self.directory
        with patch.object(enrollment, "DIRECTORY", str(directory / "shared")):
            with self.assertRaisesRegex(ValueError, "HTTPS --remote-write-url requires"):
                enrollment.standalone_access(directory, directory, remote_write_url="https://center:8443")
            self.assertFalse((directory / "center.access").exists())
            (directory / "tls.pem").touch()
            with self.assertRaisesRegex(ValueError, "Use an HTTPS --remote-write-url"):
                enrollment.standalone_access(directory, directory, remote_write_url="http://center:8443")
            _, _, _, secure, tls = enrollment.standalone_access(
                directory, directory, remote_write_url="https://center:8443"
            )
            self.assertEqual((secure, tls), (False, True))

    def test_shared_directory_must_be_writable_before_startup(self):
        directory = self.directory
        shared = directory / "enrollment"
        shared.mkdir()
        with (
            patch.object(enrollment, "DIRECTORY", str(shared)),
            patch.object(enrollment.os, "access", return_value=False),
        ):
            with self.assertRaisesRegex(ValueError, "Mount the shared directory read-write"):
                enrollment.standalone_access(
                    directory, directory, remote_write_url="https://center:8443/insert/20/prometheus/api/v1/write"
                )
        self.assertFalse((directory / "center.access").exists())

    def test_tenant_id_range(self):
        for account in ("0", "4294967295"):
            url = f"https://center/insert/{account}/prometheus/api/v1/write"
            self.assertEqual(enrollment.remote_write_address(url), ("https://center", account))
        for account in ("01", "-1", "team-a", "4294967296"):
            with self.subTest(account=account), self.assertRaises(ValueError):
                enrollment.remote_write_address(f"https://center/insert/{account}/prometheus/api/v1/write")

    def test_shared_enrollment_preserves_credentials_across_restart(self):
        self.path.unlink()
        shared = self.directory / "shared"
        shared.mkdir()
        origin = "https://center.example:8443"
        url = origin + "/insert/4294967295/prometheus/api/v1/write"
        (self.directory / "tls.pem").touch()
        with patch.object(enrollment, "DIRECTORY", str(shared)):
            config, urls, _, secure, _ = enrollment.standalone_access(
                self.directory, self.directory, remote_write_url=url, enable_auth=True
            )
            self.assertTrue(secure)
            self.assertEqual(urls, {"default": url})
            with self.assertRaisesRegex(ValueError, "scope_accounts"):
                enrollment.standalone_access(
                    self.directory,
                    self.directory,
                    remote_write_url=url.replace("/4294967295/", "/20/"),
                    enable_auth=True,
                )
        self.assertEqual(enrollment.center_config(self.directory, self.directory, shared, origin=origin), config)
        enrollment.publish(config, self.directory, shared)
        descriptor = json.loads((shared / "client.json").read_text(encoding="utf-8"))
        self.assertEqual(
            descriptor["remote_write_url"], "https://center.example:8443/insert/4294967295/prometheus/api/v1/write"
        )
        self.assertFalse(descriptor["has_ca"])
        self.assertEqual((shared / "control.token").read_text(encoding="utf-8").strip(), config["i8_tokens"]["default"])
        self.assertEqual(
            (shared / "write.token").read_text(encoding="utf-8").strip(), config["tenants"]["4294967295"]["write_token"]
        )
        self.assertEqual({p.name for p in shared.iterdir()}, {"client.json", "control.token", "write.token"})
        if os.name == "posix":
            self.assertEqual((shared / "write.token").stat().st_mode & 0o777, 0o640)
            self.assertEqual((self.directory / "center.generated.json").stat().st_mode & 0o777, 0o600)

    def test_shared_address_migration_retries_after_volume_update(self):
        self.path.unlink()
        shared = self.directory / "shared"
        shared.mkdir()
        (self.directory / "tls.pem").touch()
        origin = "https://center.example:8443"
        new_origin = "https://center.example:18443"
        route = "/insert/20/prometheus/api/v1/write"
        with patch.object(enrollment, "DIRECTORY", str(shared)):
            original, *_ = enrollment.standalone_access(
                self.directory, self.directory, remote_write_url=origin + route, enable_auth=True
            )
            enrollment.publish(original, self.directory, shared)
            with self.assertRaisesRegex(ValueError, "address saved"):
                enrollment.standalone_access(self.directory, self.directory, remote_write_url=new_origin + route)
            with self.assertRaisesRegex(ValueError, "saved center address"):
                enrollment.standalone_access(
                    self.directory,
                    self.directory,
                    remote_write_url=new_origin + route,
                    migrate_from="https://other.example:8443",
                )
            manifest = shared / "client.json"
            original_manifest = manifest.read_bytes()
            manifest.write_text(json.dumps({**json.loads(original_manifest), "scope": "other"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "another center, tenant or scope"):
                enrollment.standalone_access(
                    self.directory, self.directory, remote_write_url=new_origin + route, migrate_from=origin
                )
            manifest.write_bytes(original_manifest)
            write_token = shared / "write.token"
            original_token = write_token.read_bytes()
            write_token.write_bytes(b"other-token")
            with self.assertRaisesRegex(ValueError, "original shared credentials"):
                enrollment.standalone_access(
                    self.directory, self.directory, remote_write_url=new_origin + route, migrate_from=origin
                )
            write_token.write_bytes(original_token)
            for _ in range(2):
                migrated, urls, *_ = enrollment.standalone_access(
                    self.directory, self.directory, remote_write_url=new_origin + route, migrate_from=origin
                )
                self.assertEqual(migrated, {**original, "public_write_origin": new_origin})
                self.assertEqual(urls, {"default": new_origin + route})
                self.assertEqual(manifest.read_bytes(), original_manifest)
            enrollment.publish(migrated, self.directory, shared, migrate_from=origin)
            self.assertEqual(json.loads(manifest.read_bytes())["remote_write_url"], new_origin + route)
            self.assertEqual(
                enrollment.standalone_access(self.directory, self.directory, remote_write_url=new_origin + route)[0],
                migrated,
            )

    def test_shared_enrollment_requires_write_url(self):
        shared = self.directory / "shared"
        shared.mkdir()
        with patch.object(enrollment, "DIRECTORY", str(shared)):
            with self.assertRaisesRegex(ValueError, "Shared enrollment requires --remote-write-url"):
                enrollment.standalone_access(self.directory, self.directory, remote_write_url="")

    def test_shared_publish_removes_old_ca_and_publishes_new_control_token(self):
        shared = self.directory / "shared"
        shared.mkdir()
        self.config.update(public_write_origin="https://center.example:8443", scope_accounts={"demo-job": "20"})
        self.config["i8_tokens"]["demo-job"] = ["o" * 32, "n" * 32]
        descriptor = enrollment.enrollment_descriptor(self.config)
        (shared / "client.json").write_text(json.dumps({**descriptor, "has_ca": True}), encoding="utf-8")
        (shared / "ca.pem").write_text("old CA", encoding="ascii")
        enrollment.publish(self.config, self.directory, shared)
        self.assertFalse((shared / "ca.pem").exists())
        self.assertFalse(json.loads((shared / "client.json").read_bytes())["has_ca"])
        self.assertEqual((shared / "control.token").read_text(encoding="utf-8").strip(), "n" * 32)

    def test_shared_enrollment_rejects_private_key_in_ca_source(self):
        self.path.unlink()
        shared = self.directory / "shared"
        shared.mkdir()
        config = enrollment.center_config(self.directory, self.directory, shared, origin="https://center.example:8443")
        (self.directory / "ca.pem").write_text("-----BEGIN " + "PRIVATE KEY-----", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "only public PEM certificates"):
            enrollment.publish(config, self.directory, shared)
        self.assertEqual(list(shared.iterdir()), [])

    @patch.object(install_k8s.time, "sleep")
    def test_wait_ondelete_requires_ready_replicas_at_current_revision(self, sleep):
        obj = {
            "metadata": {"generation": 2},
            "spec": {"replicas": 2, "updateStrategy": {"type": "OnDelete"}},
            "status": {"observedGeneration": 2, "replicas": 2, "readyReplicas": 2, "updatedReplicas": 1},
        }
        first = json.dumps(obj)
        obj["status"]["updatedReplicas"] = 2
        snapshots = iter([first, json.dumps(obj)])
        install_k8s.wait_statefulset(lambda *args, **kwargs: next(snapshots), "statefulset/example")
        sleep.assert_called_once_with(2)

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.directory / "center.json"
        self.config = {
            "tenants": {
                "10": {"write_token": "a" * 32, "read_token": "b" * 32},
                "20": {"write_token": "c" * 32, "read_token": "d" * 32},
            },
            "i8_tokens": {"demo-job": "e" * 32},
            "cluster": {
                "namespace": "msmonitor-system",
                "image": "registry.example.com/msmonitor-center:v0.1",
                "host": "monitor.example.com",
                "ingress_class": "nginx",
                "gateway_namespace": "ingress-system",
                "gateway_pod_labels": {"gateway": "center"},
                "tls_secret": "center-tls",
                "database_url_file": "runtime-dsn",
                "migration_database_url_file": "migration-dsn",
            },
        }
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        for filename in ("runtime-dsn", "migration-dsn"):
            (self.directory / filename).write_text("dbname=example", encoding="utf-8")

    def test_auth_routes_keep_tenant_and_read_write_permissions_separate(self):
        loaded = center_config.load_config(self.path)
        auth = center_config.auth_config(loaded["tenants"], "http://writes", "http://reads")
        users = {user["name"]: user["url_map"][0] for user in json.loads(auth)["users"]}
        self.assertEqual(
            users["tenant-10-write"],
            {
                "url_prefix": "http://writes",
                "src_paths": ["/insert/10/prometheus/api/v1/write"],
            },
        )
        self.assertEqual(
            users["tenant-20-read"],
            {
                "url_prefix": "http://reads",
                "src_paths": [f"/select/20/prometheus/api/v1/{name}" for name in center_config.READ_ENDPOINTS],
            },
        )

    def test_tenant_zero_grafana_read_routes(self):
        tenants = {"0": self.config["tenants"]["10"]}
        users = json.loads(center_config.auth_config(tenants, "http://writes", "http://reads"))["users"]
        routes = {u["name"]: u["url_map"][0]["src_paths"] for u in users}
        prefix = "/select/0/prometheus/api/v1/"
        for suffix in ("status/buildinfo", "label/rank/values", "label/comm_group/values", "label/range_name/values"):
            self.assertTrue(any(re.fullmatch(p, prefix + suffix) for p in routes["tenant-0-read"]))
            self.assertFalse(any(re.fullmatch(p, prefix + suffix) for p in routes["tenant-0-write"]))
        for path in (
            prefix + "label/a/b/values",
            prefix + "status/config",
            "/select/1/prometheus/api/v1/label/rank/values",
        ):
            self.assertFalse(any(re.fullmatch(p, path) for p in routes["tenant-0-read"]))

    def test_default_retention_and_explicit_override(self):
        self.assertEqual(center_config.retention_period({}), "30d")
        self.assertEqual(center_config.retention_period({"retention_period": "7d"}), "7d")

    def test_unknown_configuration_keys_report_the_path(self):
        for key in ("retention_peroid", "scope_acounts"):
            self.path.write_text(json.dumps({**self.config, key: {}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, key):
                center_config.load_config(self.path)
        self.config["cluster"]["storage_clas"] = "fast"
        with self.assertRaisesRegex(ValueError, r"cluster\.storage_clas"):
            install_k8s.cluster_config(self.config)

    @patch.object(install_k8s.time, "sleep")
    def test_old_ready_storage_does_not_finish_retention_rollout(self, sleep):
        container = {"name": "vmstorage", "args": ["-retentionPeriod=1d"]}
        obj = {
            "metadata": {"generation": 1},
            "spec": {"replicas": 1, "template": {"spec": {"containers": [container]}}},
            "status": {"observedGeneration": 1, "replicas": 1, "readyReplicas": 1, "updatedReplicas": 1},
        }
        old = json.dumps(obj)
        container["args"] = ["-retentionPeriod=7d"]
        responses = iter([old, json.dumps(obj)])
        install_k8s.wait_statefulset(lambda *a, **kw: next(responses), "storage", retention="7d")
        sleep.assert_called_once_with(2)

    def test_registration_discovers_only_the_bound_tenant(self):
        self.assertEqual(center_config.registration_urls(self.config), {})
        self.config.update(public_write_origin="https://center.example:8443", scope_accounts={"demo-job": "20"})
        self.assertEqual(
            center_config.registration_urls(self.config),
            {"demo-job": "https://center.example:8443/insert/20/prometheus/api/v1/write"},
        )
        self.config["scope_accounts"]["demo-job"] = "30"
        with self.assertRaises(ValueError):
            center_config.registration_urls(self.config)

    def test_shared_token_across_roles_is_rejected(self):
        self.config["i8_tokens"]["demo-job"] = "a" * 32
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "distinct"):
            center_config.load_config(self.path)

    def test_overlay_routes_cluster_and_uses_same_image_for_migration(self):
        output = self.directory / "overlay"
        output.mkdir()
        cluster = self.config["cluster"]
        migration = install_k8s.prepare_overlay(output, self.path, self.config, cluster)
        self.assertIn(cluster["image"], migration)
        ingress = json.loads((output / "ingress.json").read_text(encoding="utf-8"))
        routes = ingress["spec"]["rules"][0]["http"]["paths"]
        service_by_path = {route["path"]: route["backend"]["service"]["name"] for route in routes}
        self.assertEqual(
            service_by_path,
            {
                "/insert": "msmonitor-i3-auth",
                "/select": "msmonitor-i3-auth",
                "/api/v1/daemon/register": "msmonitor-i8",
                "/api/v1/daemon/heartbeat": "msmonitor-i8",
                "/api/v1/daemon/poll-commands": "msmonitor-i8",
                "/api/v1/daemon/ack": "msmonitor-i8",
                "/api/v1/daemon/submit-summary": "msmonitor-i8",
            },
        )
        overlay = json.loads((output / "kustomization.yaml").read_text(encoding="utf-8"))
        rule = next(item for item in overlay["patches"] if item["target"]["kind"] == "NetworkPolicy")
        self.assertEqual(json.loads(rule["patch"])[0]["path"], "/spec/ingress/0/from")
        credentials = json.loads((output / "secrets/migration/kustomization.yaml").read_text(encoding="utf-8"))
        self.assertEqual(credentials["secretGenerator"][0]["files"], ["database_url", "runtime_database_url"])

    def test_external_auth_and_storage_memory_overlay(self):
        cluster = self.config["cluster"]
        cluster.update(external_vmauth_secret=True, vmstorage_memory={"requests": "8Gi", "limits": "16Gi"})
        output = self.directory / "overlay"
        output.mkdir()
        install_k8s.prepare_overlay(output, self.path, self.config, install_k8s.cluster_config(self.config))
        secrets = json.loads((output / "secrets/kustomization.yaml").read_text())
        self.assertEqual([g["name"] for g in secrets["secretGenerator"]], ["msmonitor-i8"])
        overlay = json.loads((output / "kustomization.yaml").read_text())
        ops = json.loads(next(p["patch"] for p in overlay["patches"] if p["target"]["kind"] == "VMCluster"))
        self.assertEqual(
            {op["path"]: op["value"] for op in ops if op["path"].endswith("/memory")},
            {"/spec/vmstorage/resources/requests/memory": "8Gi", "/spec/vmstorage/resources/limits/memory": "16Gi"},
        )

    @patch.object(install_k8s, "command_for")
    def test_missing_external_auth_stops_before_apply(self, command_for):
        self.config["cluster"]["external_vmauth_secret"] = True
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        command_for.return_value.return_value = ""
        with self.assertRaisesRegex(ValueError, "auth.yaml"):
            install_k8s.install(self.path, "test-context", check_only=True)
        self.assertFalse(any(args[0] == "apply" for args, _ in command_for.return_value.call_args_list))

    def test_large_scale_capacity_is_opt_in(self):
        for enabled in (False, True):
            output = self.directory / str(enabled)
            output.mkdir()
            if enabled:
                self.config["cluster"]["i8_large_scale"] = True
            cluster = install_k8s.cluster_config(self.config)
            install_k8s.prepare_overlay(output, self.path, self.config, cluster)
            overlay = json.loads((output / "kustomization.yaml").read_text())
            ops = json.loads(next(p["patch"] for p in overlay["patches"] if p["target"]["name"] == "msmonitor-i8"))
            args = next((op["value"] for op in ops if op["path"].endswith("/args")), [])
            sizes = [
                op["value"]["value"]
                for op in ops
                if op["path"].endswith("/env/-") and op["value"]["name"] == "I8_DB_POOL_SIZE"
            ]
            self.assertEqual(sizes, ["16"] if enabled else [])
            capacities = {
                op["path"]: op["value"]
                for op in ops
                if op["path"] == "/spec/replicas" or op["path"].endswith("/limits/cpu")
            }
            self.assertEqual(
                capacities,
                {
                    "/spec/replicas": 4,
                    "/spec/template/spec/containers/0/resources/limits/cpu": "2",
                }
                if enabled
                else {},
            )
            if enabled:
                self.assertEqual(args[args.index("--limit-concurrency") + 1], "1024")
            else:
                self.assertEqual(args, [])
        self.config["cluster"]["i8_large_scale"] = "false"
        with self.assertRaisesRegex(ValueError, "boolean"):
            install_k8s.cluster_config(self.config)

    @staticmethod
    def rendered_i3(domain="cluster.local", slots=4):
        storage = {"storage": {"volumeClaimTemplate": {"spec": {"storageClassName": "fast"}}}}
        vm = {"vmstorage": storage, "vminsert": {"replicaCount": 3}, "clusterDomainName": domain}
        proxy = {"env": [{"name": "CLUSTER_DOMAIN", "value": "cluster.local"}]}
        source = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "edge"}}}
        items = [
            {"kind": "VMCluster", "metadata": {"name": "msmonitor"}, "spec": vm},
            {
                "kind": "NetworkPolicy",
                "metadata": {"name": "msmonitor-i3-auth"},
                "spec": {"ingress": [{"from": [source]}]},
            },
            {
                "kind": "Deployment",
                "metadata": {"name": "msmonitor-i3-l4"},
                "spec": {"template": {"spec": {"containers": [proxy]}}},
            },
            {
                "kind": "ConfigMap",
                "metadata": {"name": "msmonitor-i3-l4"},
                "data": {"haproxy.cfg": f"server-template writer {slots} host"},
            },
        ]
        return json.dumps({"items": items})

    def preflight_response(self, *args, **_):
        if "--dry-run=server" in args and "-k" in args:
            return self.rendered_i3()
        if args[-1] == "jsonpath={.status.phase}":
            return "Active"
        return ""

    @patch.object(install_k8s, "command_for")
    def test_rendered_writer_configuration_blocks_install(self, command_for):
        command = command_for.return_value
        for kwargs, message in (({"domain": "other.local"}, "differ"), ({"slots": 3}, "slots")):
            with self.subTest(kwargs=kwargs):
                rendered = self.rendered_i3(**kwargs)
                command.side_effect = lambda *args, output=rendered, **opts: (
                    output if "-k" in args else self.preflight_response(*args, **opts)
                )
                with self.assertRaisesRegex(ValueError, message):
                    install_k8s.install(self.path, "test-context", check_only=False)
                command.assert_any_call("get", "storageclass", "fast", capture=True)
                self.assertFalse(any(args[0] == "create" for args, _ in command.call_args_list))

    @patch.object(install_k8s, "command_for")
    def test_missing_default_storage_class_blocks_preflight(self, command_for):
        resources = json.loads(self.rendered_i3())["items"]
        pvc = resources[0]["spec"]["vmstorage"]["storage"]["volumeClaimTemplate"]["spec"]
        del pvc["storageClassName"]

        def command(*args, **_):
            if "-k" in args:
                return "\n".join(json.dumps(item) for item in resources)
            if args[:2] == ("get", "storageclass"):
                return '{"items":[]}'
            return self.preflight_response(*args)

        command_for.return_value.side_effect = command
        with self.assertRaisesRegex(ValueError, "No default StorageClass"):
            install_k8s.install(self.path, "test-context", check_only=True)

    @patch.object(install_k8s, "command_for")
    def test_dry_run_never_creates_live_objects(self, command_for):
        command_for.return_value.side_effect = self.preflight_response
        install_k8s.install(self.path, "test-context", check_only=True)
        calls = [args for args, _ in command_for.return_value.call_args_list]
        self.assertTrue(any(args[0] == "apply" for args in calls))
        self.assertTrue(all("--dry-run=server" in args for args in calls if args[0] in ("apply", "create")))

    @patch.object(install_k8s, "command_for")
    def test_failed_migration_stops_before_workload_apply(self, command_for):
        def command(*args, **_):
            if args[0] == "create":
                return "job.batch/test-migration"
            if "--for=condition=complete" in args:
                raise subprocess.CalledProcessError(1, args)
            return self.preflight_response(*args)

        command_for.return_value.side_effect = command
        with self.assertRaises(subprocess.CalledProcessError):
            install_k8s.install(self.path, "test-context", check_only=False)
        calls = [args for args, _ in command_for.return_value.call_args_list]
        actual_applies = [args for args in calls if args[0] == "apply" and "--dry-run=server" not in args]
        self.assertEqual(len(actual_applies), 1)
        self.assertEqual(Path(actual_applies[0][-1]).name, "migration")


class QueryRuntimeTest(unittest.TestCase):
    def test_headless_query_and_legacy_tenant(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "deploy/center/control"), *sys.path]):
            import center
            import query_runtime

        config = {"tenants": {"10": {}, "20": {"read_token": "reader"}}}
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(center.query_enabled())
            os.environ["MSMONITOR_QUERY"] = "1"
            self.assertTrue(center.query_enabled())
            self.assertFalse(center.visualization_enabled())
            with self.assertRaises(ValueError):
                query_runtime.query_tenant(config)
            os.environ["MSMONITOR_QUERY_TENANT"] = "20"
            tenant = query_runtime.query_tenant(config)
            proxy = query_runtime.query_proxy(config, "127.0.0.1:8427", tenant)
            self.assertIn("bind 127.0.0.1:19104", proxy)
            self.assertIn("/select/20/prometheus", proxy)
            self.assertIn("Bearer reader", proxy)
            self.assertNotIn("/insert/", proxy)
            os.environ["MSMONITOR_GRAFANA_TENANT"] = "10"
            with self.assertRaises(ValueError):
                query_runtime.query_tenant(config)
            del os.environ["MSMONITOR_QUERY_TENANT"]
            del os.environ["MSMONITOR_QUERY"]
            os.environ["MSMONITOR_VISUALIZATION"] = "1"
            self.assertTrue(center.query_enabled())
            self.assertEqual(query_runtime.query_tenant(config), "10")


if __name__ == "__main__":
    unittest.main()
