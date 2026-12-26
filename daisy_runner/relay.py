"""Run only inside one network-isolated container. No account material here."""

import select
import signal
import socket
import socketserver
import subprocess
import threading


class Tunnel(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
            upstream.connect("/opt/runtime/responses.sock")
            peers = {self.request: upstream, upstream: self.request}
            while True:
                ready = select.select(list(peers), [], [], 300)[0]
                if not ready:
                    return
                for source in ready:
                    packet = source.recv(65536)
                    if not packet:
                        return
                    peers[source].sendall(packet)


if __name__ == "__main__":
    signal.alarm(1810)
    with socketserver.ThreadingTCPServer(("127.0.0.1", 8765), Tunnel) as relay:
        relay.daemon_threads = True
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        raise SystemExit(subprocess.call(["/opt/codex", "app-server", "--listen", "stdio://"]))
