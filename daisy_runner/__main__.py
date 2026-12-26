"""Start manually with one private, operator-owned configuration."""

import argparse
import json
import logging
import os
from pathlib import Path

from .client import AgentLink, Client
from .docker import Docker
from .policy import require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--check", action="store_true", help="check local Docker and read-only views, then exit"
    )
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    st = args.config.stat()
    require(st.st_uid == os.getuid() and st.st_mode & 0o077 == 0)
    config = json.loads(args.config.read_text())
    client = Client(config["origin"], config.pop("credential"))
    executor = Docker(config)
    if args.check:
        executor.check()
    else:
        AgentLink(client, executor).serve()


if __name__ == "__main__":
    main()
