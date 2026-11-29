"""Generate a GraphML map of this Japka checkout using the local Gortex CLI."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "target" / "repo-map" / "japka.graphml"
NS = "{http://graphml.graphdrawing.org/xmlns}"


def remap_symbol_ids(raw):
    # Gortex 0.64.11 uses Go-quoted symbol IDs in XML attributes. Rust generic
    # names can contain '<' and imports can contain quotes. Remap the three
    # ID attributes together, leaving labels, source locations and metadata intact.
    quoted = r'"(?:[^"\\]|\\.)*"'
    node_tag = re.compile(r'^    <node id=(' + quoted + r')>$', re.MULTILINE)
    edge_tag = re.compile(
        r'^    <edge id="(e\d+)" source=(' + quoted + r') target=(' + quoted + r')>$',
        re.MULTILINE,
    )
    ids = {symbol: f"n{i}" for i, symbol in enumerate(node_tag.findall(raw))}
    raw = node_tag.sub(lambda m: f'    <node id="{ids[m[1]]}">', raw)
    return edge_tag.sub(
        lambda m: f'    <edge id="{m[1]}" source="{ids[m[2]]}" target="{ids[m[3]]}">',
        raw,
    )


def portable_graphml(raw):
    try:
        document = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raw = remap_symbol_ids(raw)
        document = ElementTree.fromstring(raw)
    graph = document.find(NS + "graph")
    if graph is None:
        raise ValueError("Gortex export is missing its graph")
    nodes = [node.attrib["id"] for node in graph.iter(NS + "node")]
    node_ids = set(nodes)
    if not node_ids or len(nodes) != len(node_ids):
        raise ValueError("Gortex export contains missing or duplicate nodes")
    for edge in graph.iter(NS + "edge"):
        if edge.attrib["source"] not in node_ids or edge.attrib["target"] not in node_ids:
            raise ValueError("Gortex export contains an edge with an unknown endpoint")
    return raw


def main():
    subprocess.run(["gortex", "track", "--as-worktree", "--wait", "."], cwd=ROOT, check=True)
    repos = json.loads(subprocess.check_output(["gortex", "repos", "--json"], cwd=ROOT))
    repo = next((r["name"] for r in repos if Path(r["path"]).resolve() == ROOT), None)
    if not repo:
        raise ValueError(f"Gortex has no index for {ROOT}")
    raw = subprocess.check_output(
        ["gortex", "export", ".", "--repo", repo, "--format", "graphml"],
        cwd=ROOT, encoding="utf-8",
    )
    graph = portable_graphml(raw)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=OUTPUT.parent) as staging:
        candidate = Path(staging) / OUTPUT.name
        candidate.write_text(graph, encoding="utf-8")
        candidate.replace(OUTPUT)
    print(OUTPUT)


if __name__ == "__main__":
    try:
        main()
    except FileNotFoundError as error:
        if error.filename == "gortex":
            sys.exit("Install the Gortex CLI on PATH. See tools/README.md.")
        raise
    except (KeyError, ValueError, ElementTree.ParseError, subprocess.CalledProcessError) as error:
        sys.exit(f"Could not generate the Japka map: {error}")
