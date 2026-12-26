"""One-shot loopback browser check using a disposable task ledger and fake execution device."""

import subprocess
import tempfile
import threading
from unittest.mock import patch

from daisy_v2.server import server
from tests.daisy_interfaces.session_fixture import FixtureDevice, config


def main():
    with (
        tempfile.TemporaryDirectory() as root,
        patch("daisy_v2.sessions.service.Device", return_value=FixtureDevice()),
        server(config(root)) as http,
    ):
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run(
                [
                    "node",
                    "tests/daisy_interfaces/task_sessions_browser.cjs",
                    f"http://127.0.0.1:{http.server_port}",
                ],
                check=True,
                timeout=90,
            )
        finally:
            http.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
