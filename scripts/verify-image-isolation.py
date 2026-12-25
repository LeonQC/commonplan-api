"""Build and probe the three HTTP images without mounts, databases or external networking."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SERVICES = {"bff": ("bff", 8000), "api": ("main", 8000), "rag": ("ai_rag", 8002)}

PROBE = """
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import urlopen

target, port, entry, *cmd = sys.argv[1:]
assert cmd[1] == f"app.{entry}:app", cmd
assert {f.stem for f in Path("app").glob("*.py")} & {"bff", "main", "ai_rag"} == {entry}
assert Path("app/retrieval").exists() == (target == "rag")
assert not Path("app/ingestion").exists()
assert bool(importlib.util.find_spec("langgraph")) == (target == "rag")
assert not importlib.util.find_spec("docling")
if target == "bff":
    assert not Path("app/models.py").exists()
    assert not Path("app/issue_routes.py").exists()
    assert not importlib.util.find_spec("boto3")
if target == "rag":
    assert not Path("app/issue_routes.py").exists()
if target != "bff":
    assert not Path("app/auth_routes.py").exists()
server = subprocess.Popen(cmd)
try:
    for _ in range(100):
        if server.poll() is not None:
            raise RuntimeError(f"{target} failed to start")
        try:
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                assert json.load(response) == {"status": "ok"}
                break
        except OSError:
            time.sleep(0.1)
    else:
        raise TimeoutError(target)
finally:
    server.terminate()
    server.wait(timeout=10)
"""


def build(context, target):
    tag = f"commonplan-isolation-check:{target}"
    subprocess.run([
        "docker", "build", "--quiet", "--provenance=false", "--target", target, "-t", tag, str(context)
    ], check=True)
    return subprocess.check_output([
        "docker", "image", "inspect", "--format", "{{.Id}}", tag
    ], text=True).strip()


def probe(image, target):
    entry, port = SERVICES[target]
    cmd = json.loads(subprocess.check_output([
        "docker", "image", "inspect", "--format", "{{json .Config.Cmd}}", image
    ], text=True))
    subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "python",
                    image, "-c", PROBE, target, str(port), entry, *cmd], check=True)
    print(f"{target}: isolated image and /health passed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-change", action="store_true", help="Rebuild after a temporary BFF-only change")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        context = Path(temp) / "backend"
        shutil.copytree(ROOT / "backend", context, ignore=shutil.ignore_patterns(
            ".env*", ".venv*", "__pycache__", ".pytest_cache", "tests", "*.pem", "*.key"))
        images = {target: build(context, target) for target in SERVICES}
        for target, image in images.items():
            probe(image, target)
        if args.check_change:
            with (context / "app/bff.py").open("a") as source:
                source.write("\n# Local image isolation probe\n")
            changed = {target for target in SERVICES if build(context, target) != images[target]}
            if changed != {"bff"}:
                raise RuntimeError(f"Expected only the BFF image to change; got {sorted(changed)}")
            print("BFF-only change: API and RAG image IDs unchanged")


if __name__ == "__main__":
    main()
