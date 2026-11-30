# /// script
# requires-python = ">=3.11"
# dependencies = ["aiohttp==3.14.5", "psutil==7.2.2"]
# ///
"""Replay distinct, cacheable proxy GETs over 64 persistent loopback connections."""

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
from math import ceil
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
import psutil

from run import LOOPBACK, WORKERS, executable, file_sha256, fixture, free_ports, stop_process

CLIENTS = 64
ROUNDS = 256
BODY = fixture(4096)
MODES = {"off": ("0", "0"), "independent": ("30", "0"), "coalesced": ("30", "1")}


async def replay(binary, mode, rounds):
    origin_calls = 0
    pending_rss = 0
    first_wave = asyncio.Event()
    revisit_wave = asyncio.Event()
    revisit_calls = 0

    async def serve(request):
        nonlocal origin_calls, pending_rss, revisit_calls
        if request.path.startswith("/api/revisit/"):
            revisit_calls += 1
            if revisit_calls == CLIENTS:
                revisit_wave.set()
            await asyncio.wait_for(revisit_wave.wait(), 5)
        else:
            origin_calls += 1
            if int(request.match_info["item"]) < CLIENTS:
                if origin_calls == CLIENTS:
                    pending_rss = proxy.memory_info().rss
                    first_wave.set()
                await asyncio.wait_for(first_wave.wait(), 5)
        await asyncio.sleep(0.005)
        return web.Response(body=BODY, headers={"Cache-Control": "public, max-age=30"})

    async with AsyncExitStack() as stack:
        app = web.Application()
        app.router.add_get("/api/item/{item}", serve)
        app.router.add_get("/api/revisit/{item}", serve)
        origin = await stack.enter_async_context(TestServer(app, host=LOOPBACK))
        root = stack.enter_context(TemporaryDirectory())
        port, = free_ports(1)
        ttl, coalesce = MODES[mode]
        process = subprocess.Popen([binary], env=dict(
            WORKERS, DOCUMENT_ROOT=root, LISTEN=f"{LOOPBACK}:{port}",
            UPSTREAMS=f"{LOOPBACK}:{origin.port}", CACHE_TTL=ttl, CACHE_COALESCE=coalesce,
        ), stderr=subprocess.DEVNULL)
        stack.callback(stop_process, process)
        proxy = psutil.Process(process.pid)
        async with asyncio.timeout(10):
            while True:
                try:
                    _, writer = await asyncio.open_connection(LOOPBACK, port)
                    writer.close()
                    await writer.wait_closed()
                    break
                except ConnectionRefusedError:
                    if process.poll() is not None:
                        raise RuntimeError(f"Japka exited with {process.returncode}")
                    await asyncio.sleep(0.02)
        client = await stack.enter_async_context(ClientSession(f"http://{LOOPBACK}:{port}"))
        timings = []
        peak_rss = proxy.memory_info().rss

        async def fetch(path):
            async with client.get(path) as response:
                if response.status != 200 or await response.read() != BODY:
                    raise ValueError(f"unexpected response from {response.url}")
                return "Age" in response.headers

        async def visit(worker):
            nonlocal peak_rss
            for turn in range(rounds):
                start = perf_counter()
                await fetch(f"/api/item/{turn * CLIENTS + worker}")
                timings.append(perf_counter() - start)
                if worker == 0:
                    peak_rss = max(peak_rss, proxy.memory_info().rss)

        async with asyncio.timeout(30):
            start = perf_counter()
            await asyncio.gather(*(visit(worker) for worker in range(CLIENTS)))
            elapsed = perf_counter() - start
        assert origin_calls == len(timings) == CLIENTS * rounds
        paths = [f"/api/revisit/{i}" for i in range(CLIENTS)]
        async with asyncio.timeout(10):
            await asyncio.gather(*(fetch(path) for path in paths))
            hits = sum(await asyncio.gather(*(fetch(path) for path in paths)))
        assert revisit_calls == 2 * CLIENTS - hits
        return dict(mode=mode, requests=origin_calls,
                    pending_rss_bytes=pending_rss, sampled_peak_rss_bytes=max(peak_rss, pending_rss),
                    requests_per_second=origin_calls / elapsed,
                    p95_ms=1000 * sorted(timings)[ceil(0.95 * len(timings)) - 1],
                    revisit_hits=hits)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binaries", type=Path, nargs="+")
    parser.add_argument("--smoke", action="store_true", help="check all three modes with two rounds and one repetition")
    args = parser.parse_args()
    binaries = [executable(parser, path) for path in args.binaries]
    labels = {binary: binary.name for binary in binaries}
    if len(set(labels.values())) != len(binaries):
        labels = {binary: str(path) for binary, path in zip(binaries, args.binaries)}
    hashes = {binary: file_sha256(binary) for binary in binaries}
    cases = [(binary, mode) for binary in binaries for mode in MODES]
    for iteration in range(1 if args.smoke else 6):
        offset = iteration % len(cases)
        for binary, mode in cases[offset:] + cases[:offset]:
            result = await replay(binary, mode, 2 if args.smoke else ROUNDS)
            print(json.dumps(dict(result, binary=labels[binary], run=iteration + 1, sha256=hashes[binary])), flush=True)
    for binary in binaries:
        if file_sha256(binary) != hashes[binary]:
            raise RuntimeError(f"{binary} changed during the replay")


if __name__ == "__main__":
    asyncio.run(main())
