"""Validate and seal the payloads that passed the release-candidate workflow."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile


STABLE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
PRERELEASE = re.compile(STABLE.pattern + r"-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*")
CANDIDATE_VERSION = re.compile(
    STABLE.pattern[1:] + r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
NATIVE = {"macos-arm64": "tar.gz", "linux-amd64": "tar.gz", "windows-amd64": "zip"}
ARCHES = ("amd64", "arm64")
HTTP_CHECKS = {
    "bundled_homepage": 200,
    "mounted_site": 200,
    "forwarded_path_and_query": 200,
    "stopped_backend": 502,
    "static_after_backend_stop": 200,
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_bytes())


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def digest_file(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def stable(tag):
    match = STABLE.fullmatch(tag)
    require(match is not None, f"Expected a stable vX.Y.Z tag, got {tag}")
    return tuple(int(part) for part in match.groups())


def publication_is_prerelease(tag, previous):
    if PRERELEASE.fullmatch(tag):
        require(os.environ.get("PUBLISH_CRATE") != "true",
                "crates.io publication is available only for stable releases")
        return True
    require(stable(tag) > stable(previous), f"Release tag {tag} must be newer than {previous}")
    return False


def candidate():
    sha = os.environ["CANDIDATE_SHA"]
    require(SHA.fullmatch(sha), "CANDIDATE_SHA must be a full commit SHA")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    require(head == sha, f"Checked-out revision {head} differs from candidate {sha}")
    return sha


def gh(*args):
    subprocess.run(["gh", *args], check=True)


def api(endpoint, *, missing=False):
    repo = os.environ["GITHUB_REPOSITORY"]
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/{endpoint}"], capture_output=True, text=True,
    )
    if missing and result.returncode and re.search(r"\(HTTP 404\)", result.stderr):
        return None
    require(result.returncode == 0, f"GitHub API {endpoint}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def tag_sha(tag):
    obj = api(f"git/ref/tags/{tag}", missing=True)
    if obj is None:
        return None
    obj = obj["object"]
    while obj["type"] == "tag":
        obj = api(f"git/tags/{obj['sha']}")["object"]
    require(obj["type"] == "commit" and SHA.fullmatch(obj["sha"]), f"Invalid tag target: {tag}")
    return obj["sha"]


def prepare():
    sha = candidate()
    version = tomllib.loads(Path("Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]
    tag = f"v{version}"
    require(CANDIDATE_VERSION.fullmatch(version), f"Invalid Cargo version: {version}")
    namespace = os.environ.get("DOCKERHUB_NAMESPACE") or "japka"
    require(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", namespace), "Invalid Docker Hub namespace")
    release = api("releases/latest")
    previous = release["tag_name"]
    stable(previous)
    previous_sha = tag_sha(previous)
    require(previous_sha is not None, f"No Git commit for previous release {previous}")
    publish_to_registries = False
    if os.environ["RC_MODE"] == "release":
        publish_to_registries = not publication_is_prerelease(tag, previous)
        require(tag_sha(tag) in (None, sha), f"Existing tag {tag} points to a different commit")
    previous_archive = ""
    if os.environ["RC_MODE"] != "package-only":
        name = f"japka-{previous[1:]}-macos-arm64.tar.gz"
        matches = [asset["digest"] for asset in release["assets"] if asset["name"] == name]
        require(len(matches) == 1 and DIGEST.fullmatch(matches[0] or ""),
                f"Missing published checksum for {name}")
        previous_archive = matches[0]
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"version={version}\nprevious_tag={previous}\nprevious_sha={previous_sha}", file=output)
        print(f"previous_archive={previous_archive}", file=output)
        print(f"dockerhub_namespace={namespace}", file=output)
        print(f"publish_to_registries={str(publish_to_registries).lower()}", file=output)


def image_descriptor(archive):
    member = archive.getmember("index.json")
    require(member.isfile(), "Image index must be a regular file")
    index = json.load(archive.extractfile(member))
    require(index["schemaVersion"] == 2 and len(index["manifests"]) == 1,
            "Expected a single-platform OCI archive")
    descriptor, = index["manifests"]
    require(descriptor["mediaType"] == MANIFEST, "Expected an OCI image manifest")
    return index, descriptor


def oci_blob(archive, descriptor):
    digest = descriptor["digest"]
    require(DIGEST.fullmatch(digest), f"Invalid OCI digest: {digest}")
    member = archive.getmember(f"blobs/sha256/{digest[7:]}")
    require(member.isfile(), f"Not a regular OCI blob: {digest}")
    data = archive.extractfile(member).read()
    require(len(data) == descriptor["size"] and sha256(data) == digest, f"Invalid OCI blob: {digest}")
    return json.loads(data)


def image_info(path, arch, version, sha):
    with tarfile.open(path, "r:") as archive:
        _, descriptor = image_descriptor(archive)
        manifest = oci_blob(archive, descriptor)
        config = oci_blob(archive, manifest["config"])
    require(config["os"] == "linux" and config["architecture"] == arch,
            f"{path.name}: expected linux/{arch}")
    labels = config["config"]["Labels"]
    require(labels["org.opencontainers.image.revision"] == sha and
            labels["org.opencontainers.image.version"] == version, f"{path.name}: wrong image labels")
    return {
        "file": path.name,
        "platform": f"linux/{arch}",
        "manifest_digest": descriptor["digest"],
        "config_digest": manifest["config"]["digest"],
    }


def apple_copy(source, destination, name):
    # Apple needs a local name in the layout's wrapper index. The image manifest stays byte-exact.
    with tarfile.open(source, "r:") as incoming, tarfile.open(destination, "w:") as outgoing:
        index, descriptor = image_descriptor(incoming)
        annotations = descriptor.setdefault("annotations", {})
        for key in ("org.opencontainers.image.ref.name", "io.containerd.image.name",
                    "com.apple.containerization.image.name"):
            annotations[key] = name
        for member in incoming:
            if member.name == "index.json":
                data = json.dumps(index).encode()
                member.size = len(data)
                outgoing.addfile(member, io.BytesIO(data))
            else:
                outgoing.addfile(member, incoming.extractfile(member) if member.isfile() else None)


def binary_digest(path, platform):
    if platform == "windows-amd64":
        with zipfile.ZipFile(path) as archive, archive.open("japka/japka.exe") as binary:
            return hashlib.file_digest(binary, "sha256").hexdigest()
    with tarfile.open(path, "r:gz") as archive:
        member = archive.getmember("japka/japka")
        require(member.isfile(), f"{path.name} has no regular Japka executable")
        return hashlib.file_digest(archive.extractfile(member), "sha256").hexdigest()


def verify_http(report, version, runtime=None, image_digest=None):
    require(report["ok"] is True and report["expected_version"] == version,
            "Packaged HTTP acceptance failed or has the wrong version")
    checks = report["checks"]
    require(checks["version"] == f"japka {version}", "HTTP test observed the wrong Japka version")
    homepage = digest_file(Path("public/index.html"))
    require(checks["bundled_homepage"]["body_sha256"] == homepage, "HTTP test observed the wrong homepage")
    for name, status in HTTP_CHECKS.items():
        require(checks[name]["status"] == status, f"HTTP acceptance: wrong status for {name}")
    if runtime:
        require(report["runtime"] == runtime and checks["image_user"] == "10001:10001" and checks["runtime_cleanup"] is True,
                "Unexpected image runtime or packaged user")
    if image_digest:
        require(report["image"].endswith(f"@{image_digest}"), "Docker tested a different image digest")


def seal(source, destination):
    sha = candidate()
    prefix = os.environ["RC_PREFIX"]
    mode = os.environ["RC_MODE"]
    version = os.environ["VERSION"]
    destination.mkdir()
    evidence = {
        "candidate_sha": sha, "version": version, "mode": mode,
        "run_id": os.environ["GITHUB_RUN_ID"], "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "feature_workflow": os.environ["FEATURE_RESULT"],
        "native": {}, "images": {}, "performance": None,
    }

    for platform, suffix in NATIVE.items():
        stage = source / f"{prefix}-native-{platform}"
        name = f"japka-{version}-{platform}.{suffix}"
        archive = stage / name
        binary = binary_digest(archive, platform)
        require(binary == (stage / "binary.sha256").read_text().strip(), f"{name}: wrong tested binary")
        report = read_json(stage / "http.json")
        verify_http(report, version)
        report_path = PureWindowsPath if platform == "windows-amd64" else PurePosixPath
        require(report_path(report["archive"]).name == name, f"{name}: wrong tested archive")
        require(digest_file(archive) == report["archive_sha256"], f"{name}: wrong tested archive checksum")
        log = (stage / "platform.log").read_text()
        require(log.strip(), f"{name}: missing platform checks")
        evidence["native"][platform] = {
            "file": name, "binary_sha256": binary, "http": report, "platform_checks": log,
        }
        shutil.copyfile(archive, destination / name)

    for arch in ARCHES:
        stage = source / f"{prefix}-image-{arch}"
        name = f"linux-{arch}.oci.tar"
        info = image_info(stage / name, arch, version, sha)
        require(info == read_json(stage / "image.json"), f"{name}: image evidence changed")
        report = read_json(stage / "http.json")
        verify_http(report, version, "docker", info["manifest_digest"])
        evidence["images"][arch] = {**info, "http": report}
        shutil.copyfile(stage / name, destination / name)

    for name in (f"japka-{version}.crate", "kubernetes.yaml"):
        shutil.copyfile(source / f"{prefix}-native-linux-amd64" / name, destination / name)

    if mode != "package-only":
        require(evidence["feature_workflow"] == "success", "The candidate feature workflow must pass")
        stage = source / f"{prefix}-performance"
        summary = read_json(stage / "benchmark/summary.json")
        prior_tag = os.environ["PREVIOUS_TAG"]
        require(summary["passed"] is True and summary["smoke"] is False
                and summary["candidate_sha"] == sha and summary["prior_tag"] == prior_tag,
                "A successful full performance comparison is required")
        for platform in ("native", "apple-container"):
            result = summary["platforms"][platform]
            require(result["passed"] is True and len(result["pairs"]) == 3,
                    f"Expected three successful performance pairs for {platform}")
        tested = summary["artifacts"]["candidate"]
        baseline = summary["artifacts"]["baseline"]
        require(tested["native"]["sha256"] == evidence["native"]["macos-arm64"]["binary_sha256"]
                and tested["apple-container"]["manifest_digest"] == evidence["images"]["arm64"]["manifest_digest"]
                and tested["apple-container"]["revision"] == sha,
                "Performance tests used different candidate payloads")
        require(baseline["apple-container"]["manifest_digest"] == os.environ["PREVIOUS_ARM64"]
                and baseline["apple-container"]["revision"] == os.environ["PREVIOUS_SHA"]
                and baseline["apple-container"]["ref"] == os.environ["PREVIOUS_IMAGE"],
                "Performance tests used a different previous release image")
        apple_http = read_json(stage / "apple-http.json")
        verify_http(apple_http, version, "apple")
        require(apple_http["image"] == tested["apple-container"]["ref"],
                "Apple HTTP and performance tested different images")
        name = f"japka-{version}-performance.tar.gz"
        with tarfile.open(destination / name, "w:gz") as archive:
            archive.add(stage, arcname="performance")
        previous_archive = (stage / "baseline-archive.sha256").read_text().strip()
        require(f"sha256:{previous_archive}" == os.environ["PREVIOUS_ARCHIVE"],
                "Performance tests used a different previous release archive")
        evidence["performance"] = {
            "file": name, "previous_tag": prior_tag, "previous_sha": os.environ["PREVIOUS_SHA"],
            "previous_archive_sha256": previous_archive,
            "apple_http": apple_http, "summary": summary,
        }

    files = {file.name: digest_file(file) for file in sorted(destination.iterdir())}
    for name, digest in files.items():
        if not name.endswith(".oci.tar"):
            (destination / f"{name}.sha256").write_text(f"{digest}  {name}\n", encoding="utf-8")
    evidence["files"] = {file.name: digest_file(file) for file in sorted(destination.iterdir())}
    write_json(destination / "release-evidence.json", evidence)
    print(f"Sealed {len(evidence['files'])} files for {sha} ({mode})")


def release_info(tag):
    # Listing authenticated releases includes drafts. The tag endpoint only guarantees public releases.
    repo = os.environ["GITHUB_REPOSITORY"]
    raw = subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"], text=True,
    )
    releases = [item for page in json.loads(raw) for item in page if item["tag_name"] == tag]
    require(len(releases) <= 1, f"Multiple releases use {tag}")
    return releases[0] if releases else None


def sync_github_assets(tag, release, assets):
    observed = {asset["name"]: asset for asset in release["assets"]}
    for name, asset in observed.items():
        # A failed upload can leave a GitHub-created empty asset in state 'starter'.
        # Delete only that incomplete placeholder on our draft.
        require(name in assets, f"Release {tag} has unexpected asset {name}")
        path, digest = assets[name]
        if release["draft"] and asset["state"] == "starter" and asset["size"] == 0:
            repo = os.environ["GITHUB_REPOSITORY"]
            gh("api", "--method", "DELETE", f"repos/{repo}/releases/assets/{asset['id']}")
            continue
        require(asset["state"] == "uploaded" and asset["digest"] == digest and asset["size"] == path.stat().st_size,
                f"Release {tag} already contains different bytes for {name}")
    missing = [str(path) for name, (path, _) in assets.items()
               if name not in observed or observed[name]["state"] == "starter"]
    if missing:
        require(release["draft"], f"Published release {tag} is missing assets")
        gh("release", "upload", tag, "--repo", os.environ["GITHUB_REPOSITORY"], *missing)
    return bool(missing)


def publish(dist):
    sha = candidate()
    version = os.environ["VERSION"]
    tag = f"v{version}"
    prior = os.environ["PREVIOUS_TAG"]
    require(os.environ["RC_MODE"] == "release", "Publication requires an explicit release request")
    prerelease = publication_is_prerelease(tag, prior)
    if not prerelease:
        for setting in ("DOCKERHUB_USERNAME", "DOCKERHUB_NAMESPACE", "DOCKERHUB_TOKEN"):
            require(os.environ.get(setting), f"Publication requires {setting}")
    if os.environ.get("PUBLISH_CRATE") == "true":
        require(os.environ.get("CARGO_REGISTRY_TOKEN"), "Crates.io publication requires CARGO_REGISTRY_TOKEN")
    evidence_path = dist / "release-evidence.json"
    evidence = read_json(evidence_path)
    require(evidence["mode"] == "release" and evidence["run_id"] == os.environ["GITHUB_RUN_ID"]
            and evidence["candidate_sha"] == sha and evidence["version"] == version
            and evidence["feature_workflow"] == "success",
            "Sealed evidence does not belong to this release request")
    require(evidence["performance"]["previous_tag"] == prior
            and evidence["performance"]["previous_sha"] == os.environ["PREVIOUS_SHA"]
            and f'sha256:{evidence["performance"]["previous_archive_sha256"]}' == os.environ["PREVIOUS_ARCHIVE"],
            "Sealed evidence used a different baseline")
    files = evidence["files"]
    require({path.name for path in dist.iterdir()} == {*files, evidence_path.name},
            "Unexpected files in the sealed bundle")
    for name, digest in files.items():
        require(Path(name).name == name and digest_file(dist / name) == digest,
                f"Sealed file changed: {name}")
    assets = {name: (dist / name, f"sha256:{digest}") for name, digest in files.items()
              if not name.endswith(".oci.tar")}
    assets[evidence_path.name] = (evidence_path, f"sha256:{digest_file(evidence_path)}")

    env = dict(os.environ, RELEASE_TAG=tag)
    for arch in ARCHES:
        info = image_info(dist / f"linux-{arch}.oci.tar", arch, version, sha)
        require(info["manifest_digest"] == evidence["images"][arch]["manifest_digest"],
                f"Sealed image digest changed: {arch}")
        env[f"{arch.upper()}_DIGEST"] = info["manifest_digest"]

    require(tag_sha(prior) == os.environ["PREVIOUS_SHA"], "The previous release tag moved")
    target = tag_sha(tag)
    release = release_info(tag)
    latest = api("releases/latest")["tag_name"]
    if prerelease:
        stable(latest)
    else:
        require(latest in (prior, tag), f"Latest release changed during verification: {latest}")
    require(target in (None, sha), f"Existing tag {tag} points to a different commit")
    if target is None:
        require(release is None, f"Existing release {tag} has no pinned tag")
        repo = os.environ["GITHUB_REPOSITORY"]
        gh("api", "--method", "POST", f"repos/{repo}/git/refs", "-f", f"ref=refs/tags/{tag}", "-f", f"sha={sha}")
    repo = os.environ["GITHUB_REPOSITORY"]
    if release is None:
        flags = ("--prerelease", "--latest=false") if prerelease else ()
        gh("release", "create", tag, "--repo", repo, "--verify-tag", "--draft",
           "--generate-notes", "--notes-start-tag", prior, *flags)
        release = release_info(tag)
    require(release is not None and release["prerelease"] == prerelease, f"Invalid release type for {tag}")
    if sync_github_assets(tag, release, assets):
        release = release_info(tag)
        require(not sync_github_assets(tag, release, assets), "GitHub did not retain all uploaded assets")
    if prerelease:
        require(tag_sha(tag) == sha, f"Tag {tag} moved during publication")
        if release["draft"]:
            gh("release", "edit", tag, "--repo", repo, "--verify-tag", "--draft=false", "--prerelease", "--latest=false")
            release = release_info(tag)
        require(release is not None and not release["draft"] and release["prerelease"] and tag_sha(tag) == sha,
                f"GitHub prerelease {tag} is not public at the verified commit")
        require(api("releases/latest")["tag_name"] == latest, "Latest stable release changed during publication")
        return
    subprocess.run(["bash", "deploy/publish-registries.sh", "publish", dist], env=env, check=True)
    require(tag_sha(tag) == sha, f"Tag {tag} moved during publication")
    if release["draft"]:
        require(api("releases/latest")["tag_name"] == prior, "Latest release changed during publication")
        gh("release", "edit", tag, "--repo", repo, "--verify-tag", "--draft=false", "--latest")
    require(api("releases/latest")["tag_name"] == tag and tag_sha(tag) == sha,
            f"GitHub release {tag} is not current at the verified commit")
    subprocess.run(["bash", "deploy/publish-registries.sh", "promote", dist], env=env, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("prepare")
    image = actions.add_parser("image")
    image.add_argument("archive", type=Path)
    image.add_argument("arch", choices=ARCHES)
    image.add_argument("version")
    apple = actions.add_parser("apple-copy")
    apple.add_argument("source", type=Path)
    apple.add_argument("destination", type=Path)
    apple.add_argument("name")
    sealing = actions.add_parser("seal")
    sealing.add_argument("source", type=Path)
    sealing.add_argument("destination", type=Path)
    publishing = actions.add_parser("publish")
    publishing.add_argument("dist", type=Path)
    args = parser.parse_args()
    match args.action:
        case "prepare":
            prepare()
        case "image":
            print(json.dumps(image_info(args.archive, args.arch, args.version, candidate())))
        case "apple-copy":
            apple_copy(args.source, args.destination, args.name)
        case "seal":
            seal(args.source, args.destination)
        case "publish":
            publish(args.dist)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"Release candidate: {exc}")
