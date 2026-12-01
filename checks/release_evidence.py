"""Exercise release evidence sealing with small, synthetic runner artifacts."""

from contextlib import chdir, redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "deploy/release-evidence.py"
SPEC = importlib.util.spec_from_file_location("release_evidence_sealer", SCRIPT)
SEALER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SEALER)

VERSION = "0.4.5"
CANDIDATE = "a" * 40
PREFIX = "rc-fixture"
WINDOWS_NAME = f"japka-{VERSION}-windows-amd64.zip"
WINDOWS_REPORT_PATH = r"C:\Users\runner\work\japka\japka\release-dist" + "\\" + WINDOWS_NAME
WINDOWS_BINARY = "japka/japka.exe"
ARCHIVED_HOMEPAGE = "japka/public/index.html"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def add_tar_file(archive, name, data):
    member = tarfile.TarInfo(name)
    member.size = len(data)
    archive.addfile(member, io.BytesIO(data))


def write_oci(path, arch):
    manifest_type = "application/vnd.oci.image.manifest.v1+json"
    with tarfile.open(path, "w:") as archive:
        def blob(media_type, data):
            raw = json.dumps(data).encode()
            digest = sha256(raw)
            add_tar_file(archive, f"blobs/sha256/{digest}", raw)
            return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(raw)}

        config = blob("application/vnd.oci.image.config.v1+json", {
            "os": "linux",
            "architecture": arch,
            "config": {"Labels": {
                "org.opencontainers.image.revision": CANDIDATE,
                "org.opencontainers.image.version": VERSION,
            }},
            "rootfs": {"type": "layers", "diff_ids": []},
        })
        manifest = blob(manifest_type, {
            "schemaVersion": 2, "mediaType": manifest_type, "config": config, "layers": [],
        })
        add_tar_file(archive, "index.json", json.dumps({
            "schemaVersion": 2, "manifests": [manifest],
        }).encode())
        add_tar_file(archive, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
    return {
        "file": path.name,
        "platform": f"linux/{arch}",
        "manifest_digest": manifest["digest"],
        "config_digest": config["digest"],
    }


class ReleaseEvidenceTest(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(work))
        self.enterContext(patch.dict(os.environ, {
            "RC_PREFIX": PREFIX,
            "RC_MODE": "package-only",
            "VERSION": VERSION,
            "GITHUB_RUN_ID": "101",
            "GITHUB_RUN_ATTEMPT": "1",
            "FEATURE_RESULT": "skipped",
        }, clear=True))
        self.enterContext(patch.object(SEALER, "candidate", return_value=CANDIDATE))
        self.source = work / "tested"
        self.destination = work / "verified"
        self.payloads = {}
        self.homepage = b"<html>Japka fixture</html>\n"
        Path("public").mkdir()
        Path("public/index.html").write_bytes(self.homepage)
        self.homepage_digest = sha256(self.homepage)

        for platform in ("macos-arm64", "linux-amd64", "windows-amd64"):
            self.write_native(platform)
        linux_stage = self.source / f"{PREFIX}-native-linux-amd64"
        for name in (f"japka-{VERSION}.crate", "kubernetes.yaml"):
            path = linux_stage / name
            path.write_bytes(f"fixture {name}\n".encode())
            self.payloads[name] = path
        for arch in ("amd64", "arm64"):
            self.write_image(arch)

    def http_report(self):
        return {"ok": True, "expected_version": VERSION, "checks": {
            "version": f"japka {VERSION}",
            "bundled_homepage": {"status": 200, "body_sha256": self.homepage_digest},
            "mounted_site": {"status": 200},
            "forwarded_path_and_query": {"status": 200},
            "stopped_backend": {"status": 502},
            "static_after_backend_stop": {"status": 200},
        }}

    def write_native(self, platform):
        stage = self.source / f"{PREFIX}-native-{platform}"
        stage.mkdir(parents=True)
        binary = f"Japka executable fixture for {platform}\n".encode()
        if platform == "windows-amd64":
            path = stage / WINDOWS_NAME
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(WINDOWS_BINARY, binary)
                archive.writestr(ARCHIVED_HOMEPAGE, self.homepage)
            report_path = WINDOWS_REPORT_PATH
            self.windows_binary_digest = sha256(binary)
        else:
            path = stage / f"japka-{VERSION}-{platform}.tar.gz"
            with tarfile.open(path, "w:gz") as archive:
                add_tar_file(archive, "japka/japka", binary)
                add_tar_file(archive, ARCHIVED_HOMEPAGE, self.homepage)
            report_path = f"/home/runner/work/japka/release-dist/{path.name}"

        self.payloads[path.name] = path
        (stage / "binary.sha256").write_text(sha256(binary) + "\n", encoding="utf-8")
        (stage / "platform.log").write_text("Fixture platform checks passed\n", encoding="utf-8")
        write_json(stage / "http.json", {
            **self.http_report(),
            "archive": report_path,
            "archive_sha256": sha256(path.read_bytes()),
        })

    def write_image(self, arch):
        stage = self.source / f"{PREFIX}-image-{arch}"
        stage.mkdir(parents=True)
        path = stage / f"linux-{arch}.oci.tar"
        self.payloads[path.name] = path
        info = write_oci(path, arch)
        write_json(stage / "image.json", info)
        report = {**self.http_report(), "runtime": "docker",
                  "image": f"japka@{info['manifest_digest']}"}
        report["checks"].update(image_user="10001:10001", runtime_cleanup=True)
        write_json(stage / "http.json", report)

    def seal(self):
        with redirect_stdout(io.StringIO()):
            SEALER.seal(self.source, self.destination)

    def replace_windows_member(self, name, data):
        path = self.payloads[WINDOWS_NAME]
        with zipfile.ZipFile(path) as archive:
            entries = [(member, archive.read(member)) for member in archive.infolist()]
        with zipfile.ZipFile(path, "w") as archive:
            for member, contents in entries:
                archive.writestr(member, data if member.filename == name else contents)

    def test_seals_windows_report_and_hashes_exact_payloads(self):
        self.seal()
        evidence = json.loads((self.destination / "release-evidence.json").read_bytes())
        windows = evidence["native"]["windows-amd64"]
        self.assertEqual(windows["file"], WINDOWS_NAME)
        self.assertEqual(windows["binary_sha256"], self.windows_binary_digest)
        self.assertEqual(windows["http"]["archive_sha256"],
                         sha256(self.payloads[WINDOWS_NAME].read_bytes()))

        expected = {}
        for name, path in self.payloads.items():
            data = path.read_bytes()
            digest = sha256(data)
            self.assertEqual((self.destination / name).read_bytes(), data)
            expected[name] = digest
            if not name.endswith(".oci.tar"):
                sidecar = f"{name}.sha256"
                checksum = f"{digest}  {name}\n".encode()
                self.assertEqual((self.destination / sidecar).read_bytes(), checksum)
                expected[sidecar] = sha256(checksum)
        self.assertEqual(evidence["files"], expected)

    def test_rejects_windows_report_for_a_different_archive(self):
        path = self.payloads[WINDOWS_NAME].parent / "http.json"
        report = json.loads(path.read_bytes())
        report["archive"] = WINDOWS_REPORT_PATH.replace(VERSION, "0.4.6")
        write_json(path, report)
        with self.assertRaisesRegex(ValueError, "wrong tested archive"):
            self.seal()
        self.assertFalse((self.destination / "release-evidence.json").exists())

    def test_rejects_windows_executable_changed_since_the_report(self):
        self.replace_windows_member(WINDOWS_BINARY, b"changed executable")
        with self.assertRaisesRegex(ValueError, "wrong tested binary"):
            self.seal()
        self.assertFalse((self.destination / "release-evidence.json").exists())

    def test_rejects_windows_homepage_changed_since_the_report(self):
        self.replace_windows_member(ARCHIVED_HOMEPAGE, b"<html>Changed fixture</html>\n")
        with zipfile.ZipFile(self.payloads[WINDOWS_NAME]) as archive:
            self.assertEqual(sha256(archive.read(WINDOWS_BINARY)), self.windows_binary_digest)
        with self.assertRaisesRegex(ValueError, "wrong tested archive checksum"):
            self.seal()
        self.assertFalse((self.destination / "release-evidence.json").exists())

    def test_prerelease_can_verify_but_cannot_publish(self):
        Path("Cargo.toml").write_text('[package]\nversion = "0.4.6-rc.1"\n')
        output = Path("workflow-output")
        previous_digest = "sha256:" + "c" * 64
        latest = {"tag_name": "v0.4.5", "assets": [
            {"name": "japka-0.4.5-macos-arm64.tar.gz", "digest": previous_digest},
        ]}
        with patch.object(SEALER, "api", return_value=latest), \
                patch.object(SEALER, "tag_sha", return_value="b" * 40), \
                patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
            for mode in ("package-only", "verify"):
                with self.subTest(mode=mode), patch.dict(os.environ, {"RC_MODE": mode}):
                    SEALER.prepare()
                    self.assertIn("version=0.4.6-rc.1", output.read_text())
                    output.unlink()
            with patch.dict(os.environ, {"RC_MODE": "release"}):
                with self.assertRaisesRegex(ValueError, "stable versions only"):
                    SEALER.prepare()
        self.assertFalse(output.exists())

    def test_retry_uploads_only_missing_assets_and_reuses_a_public_release(self):
        self.seal()
        paths = [self.destination / WINDOWS_NAME, self.destination / f"{WINDOWS_NAME}.sha256"]
        assets = {path.name: (path, "sha256:" + SEALER.digest_file(path)) for path in paths}

        def uploaded(path):
            return {"name": path.name, "state": "uploaded", "size": path.stat().st_size,
                    "digest": assets[path.name][1]}

        release = {"draft": True, "assets": [uploaded(paths[0])]}
        with patch.object(SEALER, "gh") as gh, patch.dict(os.environ, {"GITHUB_REPOSITORY": "test/japka"}):
            self.assertTrue(SEALER.sync_github_assets("v0.4.5", release, assets))
            gh.assert_called_once_with("release", "upload", "v0.4.5", "--repo", "test/japka", str(paths[1]))
            gh.reset_mock()
            release = {"draft": False, "assets": [uploaded(path) for path in paths]}
            self.assertFalse(SEALER.sync_github_assets("v0.4.5", release, assets))
            gh.assert_not_called()
            release["assets"][0]["digest"] = "sha256:" + "0" * 64
            with self.assertRaisesRegex(ValueError, "contains different bytes"):
                SEALER.sync_github_assets("v0.4.5", release, assets)
            gh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
