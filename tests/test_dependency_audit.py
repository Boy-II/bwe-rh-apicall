import io
import json
import re
import unittest
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent


def parse_requirements():
    versions = {}
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, version = line.partition("==")
        versions[name.split("[", 1)[0].lower()] = version
    return versions


class DependencyAuditRegressionTests(unittest.TestCase):
    def test_backend_dependencies_are_patched_versions(self):
        versions = parse_requirements()
        expected = {
            "pillow": "13.0.0",
            "python-multipart": "0.0.37",
            "pyjwt": "2.15.1",
            "python-dotenv": "1.2.4",
        }
        for name, minimum in expected.items():
            self.assertEqual(versions.get(name), minimum, name)
        # Optional upgrades from the audit report remain on compatible releases.
        for name, minimum in {
            "fastapi": "0.168.3",
            "uvicorn": "0.58.0",
            "httpx": "0.29.0",
            "redis": "8.2.1",
        }.items():
            self.assertGreaterEqual(
                tuple(int(x) for x in versions[name].split(".")),
                tuple(int(x) for x in minimum.split(".")),
                name,
            )

    def test_frontend_vite_and_lockfile_are_patched(self):
        package = json.loads((ROOT / "web/package.json").read_text(encoding="utf-8"))
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", package["devDependencies"]["vite"])
        self.assertIsNotNone(match)
        self.assertGreaterEqual(tuple(int(x) for x in match.groups()), (6, 4, 6))
        lock = json.loads(
            (ROOT / "web/package-lock.json").read_text(encoding="utf-8")
        )
        vite_version = lock["packages"]["node_modules/vite"]["version"]
        self.assertGreaterEqual(
            tuple(int(x) for x in vite_version.split(".")), (6, 4, 6)
        )

    def test_ci_runs_dependency_audits_without_disabling_npm_audit(self):
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("pip-audit", workflow)
        self.assertIn("npm audit", workflow)
        self.assertNotIn("--no-audit", workflow)

    def test_dockerfile_enables_proxy_headers_with_trusted_proxies_only(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("--proxy-headers", dockerfile)
        match = re.search(r"--forwarded-allow-ips=(\S+)", dockerfile)
        self.assertIsNotNone(match)
        self.assertIn("FORWARDED_ALLOW_IPS", match.group(1))
        self.assertNotEqual(match.group(1), "*")


class PillowParseRegressionTest(unittest.TestCase):
    def test_pillow_still_parses_supported_image(self):
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), "blue").save(buf, "PNG")
        with Image.open(io.BytesIO(buf.getvalue())) as image:
            self.assertEqual((image.format, image.size), ("PNG", (4, 4)))
