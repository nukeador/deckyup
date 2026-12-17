"""Tests for HTTPS update.json manifest updates and their security/capability pipeline."""

import hashlib
import io
import json
import zipfile
from unittest.mock import Mock, patch

from direct_updater.security import ACK_REQUIRED
from test_updater import Workspace


def _http_response(payload, url):
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.geturl.return_value = url
    response.headers = {"Content-Length": str(len(payload))}
    response.read.side_effect = [payload, b""]
    return response


def _plugin_zip(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    return stream.getvalue()


class ManifestUpdates(Workspace):
    MANIFEST_URL = (
        "https://git.example.org/api/packages/dev/generic/sample-decky/latest/manifest.json"
    )
    ARTIFACT_URL = "https://git.example.org/api/packages/dev/generic/sample-decky/latest/sample.zip"

    def _install_manifest_plugin(
        self,
        folder="sample",
        name="Sample",
        package_name="sample-decky",
        version="0.1.0",
        manifest_url=MANIFEST_URL,
        flags=None,
    ):
        plugin_dir = self.root / "plugins" / folder
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": name, "author": "dev", "flags": flags or []})
        )
        (plugin_dir / "package.json").write_text(
            json.dumps({"name": package_name, "version": version})
        )
        (plugin_dir / "main.py").write_text("class Plugin:\n    pass\n")
        (plugin_dir / "dist").mkdir(exist_ok=True)
        (plugin_dir / "dist" / "index.js").write_text("export default () => ({});\n")
        if manifest_url is not None:
            (plugin_dir / "update.json").write_text(
                json.dumps({"channel": "latest", "manifest": manifest_url})
            )
        return plugin_dir

    def test_manifest_update_check_stage_and_security_capabilities(self):
        self._install_manifest_plugin()
        app = self.updater()
        data = _plugin_zip(
            {
                "sample/plugin.json": json.dumps(
                    {"name": "Sample", "author": "dev", "flags": ["root"]}
                ),
                "sample/package.json": json.dumps({"name": "sample-decky", "version": "0.2.0"}),
                "sample/main.py": (
                    "import subprocess\nclass Plugin:\n    def run(self):\n"
                    "        subprocess.run(['ls'])\n"
                ),
                "sample/dist/index.js": "fetch('https://api.example.org/status');\n",
            }
        )
        sha = hashlib.sha256(data).hexdigest()
        manifest_bytes = json.dumps(
            {"version": "0.2.0", "artifact": self.ARTIFACT_URL, "sha256": sha}
        ).encode()

        def fake_open(req, timeout=20):
            url = req.full_url
            if url == self.MANIFEST_URL:
                return _http_response(manifest_bytes, url)
            if url == self.ARTIFACT_URL:
                return _http_response(data, "https://cdn.example.net/blobs/sample.zip")
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            patch.object(app.github, "releases", return_value=[]),
            patch("urllib.request.build_opener") as opener_factory,
        ):
            opener_factory.return_value.open.side_effect = fake_open
            results = app.check(refresh=True)
            item = next(p for p in results if p["id"] == "sample")
            self.assertEqual(item["status"], "update")
            self.assertEqual(item["latest"], "0.2.0")
            self.assertEqual(item["source"], "git.example.org/sample-decky/manifest")

            # Stage and verify full security + capability scanning and acknowledgment enforcement.
            staged = app.stage("sample", item["release_id"], item["asset_id"])
            self.assertEqual(staged["version"], "0.2.0")
            self.assertEqual(staged["hash"], sha)
            assessment = staged["security"]
            self.assertTrue(assessment["root_requested"])
            self.assertTrue(assessment["requires_acknowledgment"])
            finding_kinds = {f["kind"] for f in assessment["findings"]}
            self.assertIn("root_added", finding_kinds)
            categories = {f["category"] for f in assessment["capabilities"]["findings"]}
            self.assertIn("process_execution", categories)
            self.assertIn("network", categories)
            self.assertIn("root", categories)

            # Security preview on plugin_security() includes both installed and staged candidate.
            sec = app.plugin_security("sample")
            self.assertIsNotNone(sec)
            self.assertIsNotNone(sec.get("capabilities"))
            self.assertEqual(sec["candidate"]["version"], "0.2.0")

            # Must reject authorization until acknowledged.
            with self.assertRaisesRegex(ValueError, ACK_REQUIRED):
                app.authorize_staged(staged["review_token"], acknowledged=False)
            authorized = app.authorize_staged(staged["review_token"], acknowledged=True)
            self.assertTrue(authorized["security_authorized"])

    def test_manifest_rejects_missing_sha256_or_wrong_host_or_http(self):
        self._install_manifest_plugin(
            folder="http_only", name="HttpOnly", manifest_url="http://git.example.org/m.json"
        )
        app = self.updater()
        self.assertIsNone(app.plugin("http_only")["update_manifest"])

        self._install_manifest_plugin(folder="bad_sha", name="BadSha", package_name="bad-sha")
        bad_manifest = json.dumps({"version": "0.2.0", "artifact": self.ARTIFACT_URL}).encode()
        with (
            patch.object(app.github, "releases", return_value=[]),
            patch("urllib.request.build_opener") as opener_factory,
        ):
            opener_factory.return_value.open.return_value = _http_response(
                bad_manifest, self.MANIFEST_URL
            )
            results = app.check(refresh=True)
            item = next(p for p in results if p["id"] == "bad_sha")
            self.assertEqual(item["status"], "error")
            self.assertIn("SHA-256", item["error"])

        other_manifest_url = (
            "https://git.example.org/api/packages/dev/generic/bad-host/latest/manifest.json"
        )
        self._install_manifest_plugin(
            folder="bad_host",
            name="BadHost",
            package_name="bad-host",
            manifest_url=other_manifest_url,
        )
        wrong_host = json.dumps(
            {
                "version": "0.2.0",
                "artifact": "https://evil.example.net/sample.zip",
                "sha256": "a" * 64,
            }
        ).encode()
        with (
            patch.object(app.github, "releases", return_value=[]),
            patch("urllib.request.build_opener") as opener_factory,
        ):
            opener_factory.return_value.open.return_value = _http_response(
                wrong_host, other_manifest_url
            )
            results = app.check(refresh=True)
            item = next(p for p in results if p["id"] == "bad_host")
            self.assertEqual(item["status"], "error")
            self.assertIn("manifest host", item["error"])
