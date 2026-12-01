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


def write_oci(path, arch, version=VERSION):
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
                "org.opencontainers.image.version": version,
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
            "load_smoke": {
                "clients": 4,
                **{route: {"validated_requests": 64, "requests_per_second": 850, "p95_ms": 4.3}
                   for route in ("static", "proxy")},
            },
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

    def test_rejects_incomplete_load_on_each_hosted_target(self):
        for target in ("native-linux-amd64", "native-windows-amd64", "image-amd64", "image-arm64"):
            with self.subTest(target=target):
                path = self.source / f"{PREFIX}-{target}" / "http.json"
                original = path.read_bytes()
                report = json.loads(original)
                report["checks"]["load_smoke"]["proxy"]["validated_requests"] -= 1
                write_json(path, report)
                with self.assertRaisesRegex(ValueError, "Incomplete proxy load smoke"):
                    self.seal()
                self.destination.rename(self.destination.with_name(target))
                path.write_bytes(original)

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

    def test_prerelease_preflight_accepts_all_modes(self):
        Path("Cargo.toml").write_text('[package]\nversion = "0.4.6-rc.1"\n')
        output = Path("workflow-output")
        latest = {"tag_name": "v0.4.5"}
        with patch.object(SEALER, "api", return_value=latest), \
                patch.object(SEALER, "tag_sha", side_effect=lambda tag: "b" * 40 if tag == "v0.4.5" else None), \
                patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
            for mode in ("package-only", "verify", "release"):
                with self.subTest(mode=mode), patch.dict(os.environ, {"RC_MODE": mode}):
                    SEALER.prepare()
                    self.assertIn("version=0.4.6-rc.1", output.read_text())
                    output.unlink()
        self.assertFalse(output.exists())


    def test_publishes_prerelease_version_pins_and_preserves_latest(self):
        self.check_publication("0.4.6-rc.1", prerelease=True)

    def test_publishes_stable_version_pins_and_promotes_latest(self):
        self.check_publication("0.4.6", prerelease=False)

    def check_publication(self, version, *, prerelease):
        prior = "v0.4.5"
        tag = f"v{version}"
        self.destination.mkdir()
        for name, payload in self.payloads.items():
            if not name.endswith(".oci.tar"):
                dest = self.destination / name.replace(VERSION, version)
                data = payload.read_bytes()
                dest.write_bytes(data)
                dest.with_name(f"{dest.name}.sha256").write_text(f"{sha256(data)}  {dest.name}\n")
        images = {arch: write_oci(self.destination / f"linux-{arch}.oci.tar", arch, version)
                  for arch in SEALER.ARCHES}
        for image in images.values():
            image["http"] = self.http_report()
        evidence = {
            "mode": "release", "run_id": "101", "candidate_sha": CANDIDATE,
            "version": version, "feature_workflow": "success", "images": images,
            "native": {platform: {"http": self.http_report()} for platform in SEALER.NATIVE},
            "previous_release": {"tag": prior, "sha": "b" * 40},
            "files": {path.name: sha256(path.read_bytes()) for path in self.destination.iterdir()},
        }
        write_json(self.destination / "release-evidence.json", evidence)

        tags = {prior: "b" * 40}
        release = None
        fail_edit = True
        hide_new_draft = True
        commands = []

        def lookup_release(_tag):
            nonlocal hide_new_draft
            if release and hide_new_draft:
                hide_new_draft = False
                return None
            return release

        def github(*args):
            nonlocal release, fail_edit
            commands.append(args)
            if args[:3] == ("api", "--method", "POST"):
                self.assertEqual(args[-4:], ("-f", f"ref=refs/tags/{tag}", "-f", f"sha={CANDIDATE}"))
                tags[tag] = CANDIDATE
            elif args[:2] == ("release", "create"):
                self.assertIn("--draft", args)
                self.assertEqual("--prerelease" in args, prerelease)
                self.assertEqual("--latest=false" in args, prerelease)
                release = {"draft": True, "prerelease": prerelease, "assets": []}
            elif args[:2] == ("release", "upload"):
                self.assertTrue(release["draft"])
                for path in map(Path, args[5:]):
                    release["assets"].append(dict(name=path.name, state="uploaded",
                                                  size=path.stat().st_size,
                                                  digest=f"sha256:{sha256(path.read_bytes())}"))
            elif args[:2] == ("release", "edit"):
                self.assertIn("--draft=false", args)
                self.assertEqual("--latest" in args, not prerelease)
                self.assertEqual("--latest=false" in args, prerelease)
                if fail_edit:
                    fail_edit = False
                    raise OSError("simulated GitHub interruption")
                release["draft"] = False
            else:
                self.fail(f"Unexpected GitHub command: {args}")

        environment = {
            "RC_MODE": "release", "VERSION": version, "PREVIOUS_TAG": prior,
            "PREVIOUS_SHA": tags[prior],
            "GITHUB_REPOSITORY": "test/japka",
            "DOCKERHUB_USERNAME": "fixture", "DOCKERHUB_NAMESPACE": "fixture",
            "DOCKERHUB_TOKEN": "fixture", "CARGO_REGISTRY_TOKEN": "fixture",
        }
        with (patch.dict(os.environ, environment),
              patch.object(SEALER, "tag_sha", side_effect=tags.get),
              patch.object(SEALER, "release_info", side_effect=lookup_release),
              patch.object(SEALER.time, "sleep"),
              patch.object(SEALER, "api", side_effect=lambda _: {
                  "tag_name": tag if release and not release["draft"] and not prerelease else prior
              }),
              patch.object(SEALER, "gh", side_effect=github),
              patch.object(SEALER.subprocess, "run") as registry):
            with patch.dict(os.environ, {"CARGO_REGISTRY_TOKEN": ""}), self.assertRaisesRegex(
                    ValueError, "CARGO_REGISTRY_TOKEN"):
                SEALER.publish(self.destination)
            registry.assert_not_called()
            with self.assertRaisesRegex(OSError, "simulated GitHub interruption"):
                SEALER.publish(self.destination)
            self.assertTrue(release["draft"])
            self.assertEqual({item["name"] for item in release["assets"]},
                             {"release-evidence.json", *[name for name in evidence["files"]
                                                        if not name.endswith(".oci.tar")]})
            self.assertEqual(tags, {prior: "b" * 40, tag: CANDIDATE})
            self.assertEqual([cmd[:2] for cmd in commands],
                             [("api", "--method"), ("release", "create"),
                              ("release", "upload"), ("release", "edit")])
            commands.clear()
            SEALER.publish(self.destination)
            self.assertFalse(release["draft"])
            self.assertEqual([cmd[:2] for cmd in commands], [("release", "edit")])
            commands.clear()
            SEALER.publish(self.destination)
            self.assertEqual(commands, [])
            expected_phases = ["publish", "publish", "publish"] if prerelease else [
                "publish", "publish", "promote", "publish", "promote",
            ]
            self.assertEqual([call.args[0][2] for call in registry.call_args_list], expected_phases)
            for call in registry.call_args_list:
                self.assertEqual(call.kwargs["env"]["RELEASE_TAG"], tag)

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
