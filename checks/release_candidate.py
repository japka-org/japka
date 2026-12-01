"""Exercise the HTTP contract of a packaged Japka binary or container image."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from hashlib import file_digest, sha256
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import socket
from socketserver import TCPServer
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from threading import Thread
import time
from uuid import uuid4
import zipfile

import release_backend


REPO = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
IMAGE_PORT = 8080
IMAGE_USER = "10001:10001"
BACKEND_PORT = 9000
BACKEND_IMAGE = "python:alpine"
PROXY_PREFIX = "/release-proxy/"
PROXY_TARGET = PROXY_PREFIX + "item%2D42?q=a%2Bb&tag=one&tag=two"
MOUNTED_BODY = b"Japka release check: mounted site\n"


def run(*command, timeout=60, merge_stderr=False, **kwargs):
    result = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        text=True, errors="replace", timeout=timeout, **kwargs,
    )
    if result.returncode:
        detail = ((result.stderr or "").strip() or result.stdout.strip())[-4000:]
        raise RuntimeError(f"{command[0]} {command[1]} exited {result.returncode}: {detail}")
    return result.stdout.strip()


def wait_for(action, description, timeout=30):
    deadline = time.monotonic() + timeout
    error = None
    while time.monotonic() < deadline:
        try:
            result = action()
            if result is not None:
                return result
        except (OSError, HTTPException) as exc:
            error = exc
        time.sleep(0.1)
    detail = f": {error}" if error else ""
    raise RuntimeError(f"Timed out waiting for {description}{detail}")


def request(port, path):
    connection = HTTPConnection(HOST, port, timeout=10)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def assert_bytes(body, expected, description):
    if body != expected:
        raise AssertionError(
            f"{description}: expected {len(expected)} bytes with SHA-256 "
            f"{sha256(expected).hexdigest()}, got {len(body)} bytes with SHA-256 "
            f"{sha256(body).hexdigest()}"
        )


def expect_response(checks, name, path, response, status, body=None, contains=None):
    actual_status, actual_body = response
    if actual_status != status:
        raise AssertionError(f"{name}: GET {path} returned {actual_status}, expected {status}")
    if body is not None:
        assert_bytes(actual_body, body, name)
    if contains is not None and contains not in actual_body:
        raise AssertionError(f"{name}: response body did not contain {contains!r}")
    checks[name] = {"path": path, "status": status, "body_sha256": sha256(actual_body).hexdigest()}


def bundled_checks(port, homepage, checks):
    response = wait_for(lambda: request(port, "/"), "bundled homepage HTTP response")
    expect_response(checks, "bundled_homepage", "/", response, 200, body=homepage)


def load_smoke(port, proxy_body):
    clients, requests = 4, 64
    results = {"clients": clients}

    def measure(path, body):
        start = time.perf_counter()
        status, actual = request(port, path)
        if status != 200:
            raise AssertionError(f"Load smoke GET {path} returned {status}")
        assert_bytes(actual, body, path)
        return (time.perf_counter() - start) * 1000

    with ThreadPoolExecutor(max_workers=clients) as pool:
        for route, path, body in (("static", "/", MOUNTED_BODY), ("proxy", PROXY_TARGET, proxy_body)):
            start = time.perf_counter()
            futures = [pool.submit(measure, path, body) for _ in range(requests)]
            durations = sorted(future.result() for future in futures)
            elapsed = time.perf_counter() - start
            results[route] = {
                "validated_requests": len(durations),
                "requests_per_second": requests / elapsed,
                "p95_ms": durations[math.ceil(0.95 * requests) - 1],
            }
    return results


def configured_checks(port, stop_backend, checks, *, measure_load):
    response = wait_for(lambda: request(port, "/"), "mounted site HTTP response")
    expect_response(checks, "mounted_site", "/", response, 200, body=MOUNTED_BODY)
    expected = release_backend.BODY_PREFIX + PROXY_TARGET.encode("ascii") + b"\n"
    expect_response(
        checks, "forwarded_path_and_query", PROXY_TARGET, request(port, PROXY_TARGET),
        200, body=expected,
    )
    if measure_load:
        checks["load_smoke"] = load_smoke(port, expected)
    stop_backend()
    expect_response(
        checks, "stopped_backend", PROXY_TARGET, request(port, PROXY_TARGET),
        502, contains=b"502 Bad Gateway",
    )
    expect_response(checks, "static_after_backend_stop", "/", request(port, "/"), 200, body=MOUNTED_BODY)


def write_fixture(work, upstream):
    site = work / "site"
    site.mkdir(mode=0o755)
    (site / "index.html").write_bytes(MOUNTED_BODY)
    config = work / "config"
    config.mkdir(mode=0o755)
    path = config / "japka.json"
    path.write_text(json.dumps({"routes": [{"prefix": PROXY_PREFIX, "upstreams": [upstream]}]}),
                    encoding="utf-8")
    # The image runs as its declared non-root user, including with a restrictive host umask.
    for directory in (site, config):
        directory.chmod(0o755)
    for file in (site / "index.html", path):
        file.chmod(0o644)
    return site, path


def assert_version(actual, version, checks):
    expected = f"japka {version}"
    if actual != expected:
        raise AssertionError(f"Version was {actual!r}, expected {expected!r}")
    checks["version"] = actual


@contextmanager
def native_backend():
    with ExitStack() as running:
        server = running.enter_context(TCPServer((HOST, 0), release_backend.Backend))
        worker = Thread(target=server.serve_forever)
        worker.start()
        running.callback(worker.join)
        running.callback(server.shutdown)
        yield server.server_address[1], running.close


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@contextmanager
def native_process(command, listener_pattern, **kwargs):
    # Read the log from a separate file description so polling does not move the
    # subprocess's write cursor.
    with TemporaryDirectory() as directory:
        log = Path(directory) / "process.log"
        with log.open("wb") as output:
            process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT, **kwargs)
            try:
                def bound_port():
                    contents = log.read_text(encoding="utf-8", errors="replace")
                    if process.poll() is not None:
                        raise RuntimeError(f"{command[0]} exited {process.returncode}: {contents[-4000:]}")
                    match = re.search(listener_pattern, contents)
                    return int(match[1]) if match else None

                port = wait_for(bound_port, f"{command[0]} to bind a listener")
                yield port
            except Exception as exc:
                contents = log.read_text(encoding="utf-8", errors="replace").strip()
                if contents:
                    exc.add_note(contents[-4000:])
                raise
            finally:
                stop_process(process)


def check_archive(archive, destination, work, version, homepage, checks):
    is_zip = zipfile.is_zipfile(archive)
    archive.seek(0)
    if is_zip:
        with zipfile.ZipFile(archive) as package:
            for name in package.namelist():
                path = PurePosixPath(name)
                if path.parts[:1] != ("japka",) or ".." in path.parts or "\\" in name or ":" in name:
                    raise ValueError(f"Unexpected ZIP member: {name!r}")
            package.extractall(destination)
    else:
        with tarfile.open(fileobj=archive, mode="r:gz") as package:
            package.extractall(destination, filter="data")

    root = destination / "japka"
    assert_bytes((root / "public" / "index.html").read_bytes(), homepage, "archived homepage")
    checks["archived_homepage"] = {"sha256": sha256(homepage).hexdigest()}
    binary = root / ("japka.exe" if os.name == "nt" else "japka")
    # Keep the host's process environment while removing inputs that could mask
    # the archive's defaults or the explicit test configuration.
    excluded = {"DOCUMENT_ROOT", "LISTEN", "PORT", "UPSTREAMS", "TLS_LISTEN", "TOKIO_WORKER_THREADS"}
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in excluded and not key.upper().startswith(("JAPKA_", "JPM_"))}
    assert_version(run(binary, "--version", cwd=root, env=env), version, checks)
    env["LISTEN"] = f"{HOST}:0"
    listener_pattern = rf"Japka listening on http://{re.escape(HOST)}:(\d+)\s"
    with native_process([binary], listener_pattern, cwd=root, env=env) as port:
        bundled_checks(port, homepage, checks)
    with native_backend() as (backend_port, stop_backend):
        site, config = write_fixture(work, f"{HOST}:{backend_port}")
        env.update(DOCUMENT_ROOT=str(site), JAPKA_CONFIG=str(config))
        with native_process([binary], listener_pattern, cwd=root, env=env) as port:
            configured_checks(port, stop_backend, checks, measure_load=sys.platform in ("linux", "win32"))


class ContainerRuntime:
    def __init__(self, runtime):
        self.apple = runtime == "apple"
        self.cli = "container" if self.apple else "docker"

    def run(self, *args, **kwargs):
        return run(self.cli, *args, **kwargs)

    def assert_image_user(self, image):
        info = json.loads(self.run("image", "inspect", image))[0]
        if self.apple:
            users = [variant["config"].get("config", {}).get("User", "")
                     for variant in info["variants"] if variant["config"].get("os") == "linux"]
        else:
            users = [info["Config"].get("User", "")]
        if not users or any(user != IMAGE_USER for user in users):
            raise AssertionError(f"Expected image user {IMAGE_USER!r}, found {users!r}")
        return IMAGE_USER

    def remove(self, name, remove_args, list_args):
        removal_error = None
        try:
            self.run(*remove_args, name, timeout=30)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            removal_error = exc
        try:
            remaining = self.run(*list_args, timeout=30).splitlines()
        except Exception as exc:
            detail = f" after removal failed ({removal_error})" if removal_error else ""
            raise RuntimeError(f"Could not verify cleanup of {name}{detail}: {exc}") from exc
        if name in remaining:
            detail = f": {removal_error}" if removal_error else ""
            raise RuntimeError(f"{name} still exists after cleanup{detail}")

    @contextmanager
    def resource(self, remove_args, list_args):
        name = f"japka-release-{uuid4().hex[:12]}"
        try:
            yield name
        except BaseException as exc:
            try:
                self.remove(name, remove_args, list_args)
            except Exception as cleanup:
                exc.add_note(f"Cleanup failed: {cleanup}")
            raise
        else:
            self.remove(name, remove_args, list_args)

    @contextmanager
    def network(self):
        if self.apple:
            # Apple uses VM addresses on its local default network, without Docker port discovery.
            yield []
            return
        with self.resource(("network", "rm"), ("network", "ls", "--format", "{{.Name}}")) as name:
            self.run("network", "create", name)
            yield ["--network", name]

    @contextmanager
    def container_name(self):
        listing = (("list", "--all", "--quiet") if self.apple else
                   ("container", "ls", "--all", "--format", "{{.Names}}"))
        with self.resource(("rm", "-f"), listing) as name:
            try:
                yield name
            except Exception as exc:
                try:
                    logs = self.run("logs", name, timeout=15, merge_stderr=True)
                except (RuntimeError, OSError, subprocess.TimeoutExpired) as log_error:
                    exc.add_note(f"Could not obtain logs for {name}: {log_error}")
                else:
                    if logs:
                        exc.add_note(logs[-4000:])
                raise

    @contextmanager
    def container(self, *args):
        with self.container_name() as name:
            self.run("run", "--detach", "--name", name, *args, timeout=180)
            yield name

    def bind(self, source, target):
        # Apple and Docker use different spellings for bind mount destinations.
        destination = "target" if self.apple else "dst"
        return ("--mount", f"type=bind,source={source},{destination}={target},readonly")

    def backend_host(self, name):
        if not self.apple:
            return name
        info = json.loads(self.run("inspect", name))[0]
        return info["status"]["networks"][0]["ipv4Address"].split("/", 1)[0]

    @contextmanager
    def japka(self, network, image, *options):
        if self.apple:
            with socket.socket() as sock:
                sock.bind((HOST, 0))
                port = sock.getsockname()[1]
            published = f"{HOST}:{port}:{IMAGE_PORT}"
        else:
            published = f"{HOST}::{IMAGE_PORT}"
        with self.container(*network, "--publish", published, *options, image) as name:
            if not self.apple:
                address = self.run("port", name, f"{IMAGE_PORT}/tcp")
                port = int(address.rsplit(":", 1)[1])
            yield port


def check_image(image, runtime_name, work, version, homepage, checks):
    runtime = ContainerRuntime(runtime_name)
    checks["image_user"] = runtime.assert_image_user(image)
    with runtime.container_name() as name:
        assert_version(
            runtime.run("run", "--name", name, image, "--version", timeout=180), version, checks
        )
    with runtime.network() as network:
        with runtime.japka(network, image) as port:
            bundled_checks(port, homepage, checks)
        with runtime.container(
            *network, BACKEND_IMAGE, "python", "-u", "-c",
            Path(release_backend.__file__).read_text(encoding="utf-8"), str(BACKEND_PORT),
        ) as backend:
            def backend_ready():
                return True if f"Backend listening on {BACKEND_PORT}" in runtime.run("logs", backend) else None

            wait_for(backend_ready, "backend container listener")
            upstream = f"{runtime.backend_host(backend)}:{BACKEND_PORT}"
            checks["backend_address"] = upstream
            site, config = write_fixture(work, upstream)
            with runtime.japka(
                network, image, *runtime.bind(site, "/app/public"),
                *runtime.bind(config.parent, "/release-config"),
                "--env", f"JAPKA_CONFIG=/release-config/{config.name}",
            ) as port:
                configured_checks(port, lambda: runtime.run("stop", backend), checks,
                                  measure_load=runtime_name == "docker")
    checks["runtime_cleanup"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    artifact = parser.add_mutually_exclusive_group(required=True)
    artifact.add_argument("--archive", type=Path, help="Native release .tar.gz or .zip")
    artifact.add_argument("--image", help="Container image reference")
    parser.add_argument("--version", required=True, help="Expected version, without a leading v")
    parser.add_argument("--extract-to", type=Path, help="Keep the archive's japka/ tree in this directory")
    parser.add_argument("--runtime", choices=("docker", "apple"), help="Image runtime (default: docker)")
    args = parser.parse_args()
    if args.extract_to is not None and args.archive is None:
        parser.error("--extract-to requires --archive")
    if args.runtime is not None and args.image is None:
        parser.error("--runtime requires --image")

    checks = {}
    report = {"expected_version": args.version, "checks": checks}
    archive = args.archive.resolve() if args.archive is not None else None
    if archive is not None:
        report.update(archive=str(archive))
    else:
        report.update(image=args.image, runtime=args.runtime or "docker")
    try:
        homepage = (REPO / "public" / "index.html").read_bytes()
        with TemporaryDirectory(prefix="japka-release-") as directory:
            work = Path(directory).resolve()
            if archive is not None:
                destination = args.extract_to.resolve() if args.extract_to is not None else work / "extract"
                destination.mkdir(parents=True, exist_ok=True)
                if any(destination.iterdir()):
                    raise ValueError(f"Extraction directory must be empty: {destination}")
                if args.extract_to is not None:
                    report["extracted_root"] = str(destination / "japka")
                with archive.open("rb") as package:
                    report["archive_sha256"] = file_digest(package, "sha256").hexdigest()
                    package.seek(0)
                    check_archive(package, destination, work, args.version, homepage, checks)
            else:
                check_image(args.image, report["runtime"], work, args.version, homepage, checks)
    except Exception as exc:
        report.update(ok=False, error=str(exc))
        if notes := getattr(exc, "__notes__", None):
            report["logs"] = notes
    else:
        report["ok"] = True
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
