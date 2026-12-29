"""Check center image build commands without contacting a Docker daemon."""

import os
import shutil
import subprocess  # nosec B404
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class CenterImageTest(unittest.TestCase):
    def setUp(self):
        self.bin = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.bin)
        self.log = self.bin / "calls"
        docker = self.bin / "docker"
        docker.write_text('#!/bin/sh\necho "$@" >> "$CALLS"\nexit "$RESULT"\n', encoding="utf-8")
        docker.chmod(0o700)

    def run_script(self, *args, result=0, expected=0):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "CALLS": str(self.log), "RESULT": str(result)}
        proc = subprocess.run(  # nosec B603 B607
            ["bash", str(ROOT / "deploy/center/build_image.sh"), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr)
        return proc.stdout

    def build(self, image, system="both", result=0, expected=0):
        self.run_script(image, "visualization", system, result=result, expected=expected)
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def test_help_lists_systems_without_building(self):
        help_text = self.run_script("--help")
        self.assertEqual(self.run_script("-h"), help_text)
        for option in ("ubuntu", "openEuler", "both", "Debian"):
            self.assertIn(option, help_text)
        self.assertFalse(self.log.exists())

    def test_daily_pair_shares_timestamp_and_preserves_registry_port(self):
        ubuntu, oe = self.build("registry:5000/center:daily")
        version = ubuntu.split("MSMONITOR_VERSION=")[1].split()[0]
        self.assertRegex(version, r"^\d{14}$")
        for command, system, suffix in (
            (ubuntu, "ubuntu", "ubuntu24.04-py3.12"),
            (oe, "openEuler", "openeuler24.03-py3.11"),
        ):
            self.assertIn(f"Dockerfile.{system} ", command)
            self.assertIn(f"MSMONITOR_VERSION={version} ", command)
            self.assertIn(f"-t registry:5000/center:{version}-{suffix}-", command)
        self.assertNotIn("PGDG_MIRROR_URL", oe)

    def test_quarterly_pair(self):
        ubuntu, oe = self.build("center:v1.2.3")
        self.assertIn("-t center:v1.2.3-ubuntu", ubuntu)
        self.assertIn("-t center:v1.2.3-openeuler", oe)

    def test_reject_shared_local_tag(self):
        self.assertEqual(self.build("center:local", expected=2), [])

    def test_single_system_keeps_local_tag(self):
        (command,) = self.build("center:local", "openEuler")
        self.assertIn("Dockerfile.openEuler", command)
        self.assertIn("-t center:local ", command)

    def test_default_keeps_debian_build(self):
        (command,) = self.build("center:local", "")
        self.assertIn("DEBIAN_MIRROR_URL=", command)
        self.assertNotIn(" -f ", command)

    def test_stop_on_first_failure(self):
        calls = self.build("center", result=7, expected=7)
        self.assertEqual(len(calls), 1)
        self.assertIn("Dockerfile.ubuntu", calls[0])
