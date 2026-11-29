"""Serve the static artifact at its production prefix and follow its internal links."""

from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree


class Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.ids = set()
        self.links = []
        self.meta = {}
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.add(attrs["id"])
        for key in ("href", "src", "component-url", "renderer-url"):
            if attrs.get(key):
                self.links.append(attrs[key])
        if tag == "meta":
            self.meta[attrs.get("property") or attrs.get("name")] = attrs.get("content")
        if tag == "link":
            rel = attrs.get("rel")
            if rel in ("canonical", "describedby"):
                self.meta[rel] = attrs["href"]
            if rel == "alternate" and attrs.get("type") == "text/markdown":
                self.meta["markdown"] = attrs["href"]


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def check(origin, site, dist):
    base = site.path.rstrip("/") + "/"
    pages = {}
    visited = set()
    for index in dist.rglob("index.html"):
        folder = index.parent.relative_to(dist).as_posix()
        route = base if folder == "." else base + folder + "/"
        with urlopen(origin + route) as response:
            page = Page(response.read().decode())
        pages[route] = page
        for key in ("og:title", "og:description", "og:image", "og:image:alt"):
            assert page.meta.get(key), (route, key)
        absolute = site._replace(path=route).geturl()
        assert page.meta["canonical"] == page.meta["og:url"] == absolute, (route, page.meta)
        assert page.meta["twitter:card"] == "summary_large_image"
        page.links.append(page.meta["og:image"])
        assert page.meta["describedby"] == base + "llms.txt"
        if route.startswith(base + "docs/"):
            raw = (route.rstrip("/") + ".md") if folder != "docs" else route + "index.md"
            assert page.meta["markdown"] == raw, route
    assert len({page.meta["og:image"] for page in pages.values()}) == len(pages)
    for route, page in pages.items():
        for href in page.links:
            link = urlsplit(urljoin(site._replace(path=route).geturl(), href))
            if link.netloc != site.netloc or link.scheme not in ("http", "https"):
                continue
            assert link.path.startswith(base), (route, href, "outside site prefix")
            if link.path not in visited:
                with urlopen(Request(origin + link.path, method="HEAD")) as response:
                    assert response.status == 200, (route, href)
                visited.add(link.path)
            if link.fragment and link.path in pages:
                assert unquote(link.fragment) in pages[link.path].ids, (route, href, "missing anchor")
    with urlopen(Request(origin + base + "pagefind/pagefind.js", method="HEAD")) as response:
        assert response.status == 200
    with urlopen(origin + base + "llms.txt") as response:
        index = response.read().decode()
    assert index.startswith("# Japka\n")
    guides = re.findall(r"^- \[.*?\]\(([^)]+)\)", index, re.M)
    published = {base + file.relative_to(dist).as_posix() for file in (dist / "docs").glob("*.md")}
    paths = {urlsplit(url).path for url in guides}
    assert published and paths == published | {base + name for name in ("AGENTS.md", "llms-full.txt", "generated/config.schema.json")}
    with urlopen(origin + base + "llms-full.txt") as response:
        bundle = response.read().decode()
    for url in guides:
        link = urlsplit(url)
        assert link.scheme == site.scheme and link.netloc == site.netloc and link.path.startswith(base), url
        with urlopen(origin + link.path) as response:
            source = response.read().decode()
        if link.path.endswith(".json"):
            assert json.loads(source)["title"] == "FileConfig"
            continue
        assert source.startswith("# "), (url, "expected Markdown")
        if link.path in published:
            assert source in bundle, (url, "guide missing from bundle")
        if link.fragment:
            html = link.path.removesuffix(".md") + "/"
            assert link.fragment in pages[html].ids, url
        prose = re.sub(r"^```.*?^```[ \t]*$", "", source, flags=re.M | re.S)
        for href in re.findall(r"\]\(([^)\s]+)\)", prose):
            link = urlsplit(urljoin(url, href))
            if link.netloc == site.netloc and link.path not in visited:
                assert link.path.startswith(base), (url, href)
                with urlopen(Request(origin + link.path, method="HEAD")) as response:
                    assert response.status == 200, (url, href)
                visited.add(link.path)
    with urlopen(origin + base + "robots.txt") as response:
        robots = response.read().decode().splitlines()
    assert "User-agent: *" in robots and "Allow: " + base in robots
    sitemap = base + "sitemap-index.xml"
    assert "Sitemap: " + site._replace(path=sitemap).geturl() in robots
    with urlopen(origin + sitemap) as response:
        index = ElementTree.fromstring(response.read())
    sitemaps = index.findall("{*}sitemap/{*}loc")
    assert sitemaps, sitemap
    for entry in sitemaps:
        link = urlsplit(entry.text)
        assert link.scheme == site.scheme and link.netloc == site.netloc and link.path.startswith(base), entry.text
        with urlopen(Request(origin + link.path, method="HEAD")) as response:
            assert response.status == 200, entry.text
    print(f"{len(pages)} pages and {len(visited)} internal targets verified at {base}")


if __name__ == "__main__":
    dist = Path(__file__).resolve().parents[1] / "dist"
    site = urlsplit(os.getenv("READTHEDOCS_CANONICAL_URL") or os.getenv("JAPKA_SITE_URL") or "https://japka.org/")
    with TemporaryDirectory() as temp:
        base = site.path.strip("/")
        root = Path(temp)
        if base:
            mount = root / base
            mount.parent.mkdir(parents=True, exist_ok=True)
            mount.symlink_to(dist, target_is_directory=True)
        else:
            root = dist
        handler = partial(QuietHandler, directory=str(root))
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                check(f"http://127.0.0.1:{server.server_port}", site, dist)
            finally:
                server.shutdown()
