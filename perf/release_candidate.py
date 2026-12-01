"""Run paired Japka release benchmarks on an Apple Silicon Mac."""

import argparse
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
from statistics import median
import subprocess
import sys

import run


PAIR_COUNT = 3
ROLES = ("baseline", "candidate")
PLATFORMS = {"native": "--japka", "apple-container": "--image"}
TIMED_SETTINGS = {"users": 64, "warmup": 2, "seconds": 10}
SMOKE_SETTINGS = {"users": 1, "warmup": 0, "seconds": None}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
METRICS = ("requests_per_second", "p95_us")


def capture(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise ValueError(f"{' '.join(map(str, command))}: {result.stderr.strip() or result.returncode}")
    return result.stdout.strip()


def native_identity(binary, expected_hash):
    if "arm64" not in capture(["lipo", "-archs", binary]).split():
        raise ValueError(f"{binary} does not contain a macOS ARM64 executable")
    sha256 = run.file_sha256(binary)
    if expected_hash is not None and sha256 != expected_hash:
        raise ValueError(f"{binary}: expected SHA-256 {expected_hash}, found {sha256}")
    version = capture([binary, "--version"])
    if not re.fullmatch(f"japka {VERSION}", version):
        raise ValueError(f"{binary}: unexpected version output {version!r}")
    return {"path": str(binary), "sha256": sha256, "version": version.removeprefix("japka ")}


def image_identity(container, ref, expected_manifest):
    if ref.startswith("-"):
        raise ValueError(f"invalid image reference {ref!r}")
    _, separator, pinned = ref.partition("@")
    if separator and not DIGEST.fullmatch(pinned):
        raise ValueError(f"{ref}: expected an immutable @sha256: reference")
    if not separator and expected_manifest is None:
        raise ValueError(f"{ref}: a local image tag requires an expected Linux/ARM64 manifest digest")
    if expected_manifest is not None and not DIGEST.fullmatch(expected_manifest):
        raise ValueError(f"{ref}: invalid Linux/ARM64 manifest digest {expected_manifest!r}")

    # Inspect uses only the local image store. Apple may wrap an imported manifest
    # in a new index, and the running container reports the enclosing descriptor.
    image, = json.loads(capture([container, "image", "inspect", ref]))
    descriptor = image["configuration"]["descriptor"]["digest"]
    variants = [
        variant for variant in image["variants"]
        if variant["platform"]["os"] == "linux" and variant["platform"]["architecture"] == "arm64"
    ]
    if len(variants) != 1:
        raise ValueError(f"{ref}: expected exactly one Linux/ARM64 image, found {len(variants)}")
    variant = variants[0]
    manifest = variant["digest"]
    if not DIGEST.fullmatch(descriptor) or not DIGEST.fullmatch(manifest):
        raise ValueError(f"{ref}: invalid digest in Apple image inspection")
    if separator and pinned not in (descriptor, manifest):
        raise ValueError(f"{ref}: pinned digest matches neither {descriptor} nor {manifest}")
    if expected_manifest is not None and manifest != expected_manifest:
        raise ValueError(f"{ref}: expected Linux/ARM64 manifest {expected_manifest}, found {manifest}")
    config = variant["config"]
    if (config["os"], config["architecture"]) != ("linux", "arm64"):
        raise ValueError(f"{ref}: OCI config is not Linux/ARM64")
    labels = config.get("config", {}).get("Labels") or {}
    return {
        "ref": ref, "local_name": image["configuration"]["name"],
        "descriptor_digest": descriptor, "manifest_digest": manifest,
        "revision": labels.get("org.opencontainers.image.revision"),
        "version": labels.get("org.opencontainers.image.version"),
    }


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def verify_reports(directory, expected):
    manifest = read_json(directory / "run.json")
    for key, value in expected.items():
        if manifest[key] != value:
            raise ValueError(f"run.json {key}: expected {value!r}, found {manifest[key]!r}")

    smoke = expected["smoke"]
    results = {}
    for case in expected["cases"]:
        report = read_json(directory / f"{case}.json")
        sample = read_json(directory / f"{case}.summary.json")
        count = sample["validated_requests"]
        if report["ended_by"] != ("users_exited" if smoke else "completed") or report["errors"]:
            raise ValueError(f"{case}: benchmark ended early or reported errors")
        if sample["case"] != case or type(count) is not int or count < 1 or (smoke and count != 10):
            raise ValueError(f"{case}: invalid case name or validated request count")
        for metric in METRICS:
            value = sample[metric]
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{case}: invalid {metric}")
        results[case] = {key: sample[key] for key in (*METRICS, "validated_requests")}
    return results


def run_trial(args, container, output, trial_platform, artifact, client_hash):
    settings = SMOKE_SETTINGS if args.smoke else TIMED_SETTINGS
    command = [
        sys.executable, "-B", str(Path(run.__file__).resolve()), "--client", str(args.client),
        "--output", str(output), PLATFORMS[trial_platform],
    ]
    if trial_platform == "native":
        path = Path(artifact["path"])
        if run.file_sha256(path) != artifact["sha256"]:
            raise ValueError(f"{path} changed after preflight")
        command.append(str(path))
        server = {"name": path.name, "sha256": artifact["sha256"]}
    else:
        ref = artifact["ref"]
        if image_identity(container, ref, artifact["manifest_digest"]) != artifact:
            raise ValueError(f"{ref} changed after preflight")
        command.append(ref)
        server = {"image": ref, "digest": artifact["descriptor_digest"]}

    if args.smoke:
        command.append("--smoke")
    else:
        for key, value in settings.items():
            command.extend((f"--{key}", str(value)))
    if run.file_sha256(args.client) != client_hash:
        raise ValueError("load client changed after preflight")
    subprocess.run(command, env=dict(os.environ, CONTAINER_DEFAULT_PLATFORM="linux/arm64"), check=True)
    if trial_platform == "native" and run.file_sha256(path) != artifact["sha256"]:
        raise ValueError(f"{path} changed during the run")
    return verify_reports(output, {
        "platform": trial_platform, "smoke": args.smoke, **settings, "cases": list(run.CASES),
        "client_sha256": client_hash, "server": server,
    })


def paired_metrics(pairs):
    metrics = {}
    for case in run.CASES:
        metrics[case] = {}
        for metric in METRICS:
            baseline, candidate = (
                [pair["runs"][role]["cases"][case][metric] for pair in pairs] for role in ROLES
            )
            changes = [(after / before - 1) * 100 for before, after in zip(baseline, candidate)]
            metrics[case][metric] = {
                "baseline_median": median(baseline), "candidate_median": median(candidate),
                "median_paired_change_percent": median(changes),
            }
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for role in ROLES:
        parser.add_argument(f"--{role}-binary", required=True, type=Path, metavar="PATH")
        parser.add_argument(f"--{role}-binary-sha256", metavar="HEX",
                            help="expected SHA-256 of the extracted executable, if available")
        parser.add_argument(f"--{role}-image", required=True, metavar="REF",
                            help="immutable digest reference or tag already in Apple's local image store")
        parser.add_argument(f"--{role}-image-digest", metavar="SHA256",
                            help="expected Linux/ARM64 manifest digest (required for tags)")
    parser.add_argument("--candidate-sha", required=True, help="full candidate Git commit SHA")
    parser.add_argument("--prior-tag", required=True, help="baseline release tag, such as v0.4.5")
    parser.add_argument("--client", type=Path, default=run.TARGET / "release/japka-perf")
    parser.add_argument("--output", required=True, type=Path, help="new directory for all reports")
    parser.add_argument("--smoke", action="store_true", help="one pair per platform, ten requests per workload")
    args = parser.parse_args()
    if not SHA.fullmatch(args.candidate_sha):
        parser.error("--candidate-sha must be a full lowercase Git SHA")
    if not re.fullmatch(f"v{VERSION}", args.prior_tag):
        parser.error("--prior-tag must be a version tag such as v0.4.5")
    if sys.platform != "darwin" or platform.machine() != "arm64":
        parser.error("an Apple Silicon Mac running native ARM64 Python is required")
    container = shutil.which("container")
    if container is None:
        parser.error("Apple's container CLI is required")

    args.client = run.executable(parser, args.client)
    client_hash = run.file_sha256(args.client)
    artifacts = {}
    for role in ROLES:
        binary = run.executable(parser, getattr(args, f"{role}_binary"))
        native = native_identity(binary, getattr(args, f"{role}_binary_sha256"))
        image = image_identity(container, getattr(args, f"{role}_image"),
                               getattr(args, f"{role}_image_digest"))
        if role == "baseline" and native["version"] != args.prior_tag[1:]:
            raise ValueError(f"{binary}: version {native['version']} differs from {args.prior_tag}")
        if image["version"] is not None and image["version"] != native["version"]:
            raise ValueError(f"{image['ref']}: image version differs from native {native['version']}")
        if role == "candidate" and image["revision"] is not None and image["revision"] != args.candidate_sha:
            raise ValueError(f"{image['ref']}: image revision differs from {args.candidate_sha}")
        artifacts[role] = {"native": native, "apple-container": image}

    root = args.output.resolve()
    root.mkdir(parents=True)
    summary = {
        "candidate_sha": args.candidate_sha, "prior_tag": args.prior_tag,
        "smoke": args.smoke, "host": platform.platform(),
        "client": {"path": str(args.client), "sha256": client_hash},
        "artifacts": artifacts, "platforms": {},
    }
    print(f"Reports: {root}", flush=True)
    failed = False
    for trial_platform in PLATFORMS:
        pairs = []
        for number in range(1, (1 if args.smoke else PAIR_COUNT) + 1):
            baseline_first = (number % 2 == 1) == (trial_platform == "native")
            order = ROLES if baseline_first else ROLES[::-1]
            pair = {"pair": number, "order": order, "runs": {}}
            pairs.append(pair)
            for role in order:
                relative = Path(trial_platform) / f"pair-{number}" / role
                print(f"{trial_platform} pair {number}: {role}", flush=True)
                result = {"directory": relative.as_posix()}
                pair["runs"][role] = result
                try:
                    result["cases"] = run_trial(args, container, root / relative, trial_platform,
                                                artifacts[role][trial_platform], client_hash)
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
                    result["error"] = str(error)
                    print(f"{relative}: {error}", file=sys.stderr, flush=True)
        complete = all("cases" in result for pair in pairs for result in pair["runs"].values())
        failed |= not complete
        summary["platforms"][trial_platform] = {"pairs": pairs, "passed": complete}
        if complete and not args.smoke:
            summary["platforms"][trial_platform]["metrics"] = paired_metrics(pairs)

    summary["passed"] = not failed
    with (root / "summary.json").open("x", encoding="utf-8") as report:
        json.dump(summary, report, indent=2, allow_nan=False)
        report.write("\n")
    print(f"Summary: {root / 'summary.json'}", flush=True)
    return int(failed)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"japka-release-candidate: {error}")
