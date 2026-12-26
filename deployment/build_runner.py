"""Build a dependency-free zipapp with only the device runtime and shared stdio adapter."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


def build(destination):
    root = Path(__file__).resolve().parents[1]
    with ZipFile(destination, "x") as bundle:

        def add(name, body):
            bundle.writestr(ZipInfo(name), body, compress_type=ZIP_DEFLATED)

        add("__main__.py", "from daisy_runner.__main__ import main\nmain()\n")
        add("daisy_v2/__init__.py", "")
        add("daisy_v2/sessions/__init__.py", "")
        for name in ("__init__", "__main__", "client", "docker", "policy", "proxy", "relay"):
            file = f"daisy_runner/{name}.py"
            add(file, (root / file).read_bytes())
        file = "daisy_v2/sessions/codex.py"
        add(file, (root / file).read_bytes())
        add("LICENSE", (root / "LICENSE").read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output")
    build(parser.parse_args().output)
