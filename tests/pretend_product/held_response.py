import json
import signal
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import FrameType

HOLD_SOCKET = Path("/tmp/held-response.sock")  # noqa: S108
READY = HOLD_SOCKET.with_suffix(".ready")


class Pages(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/held":
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(HOLD_SOCKET))
                listener.listen(1)
                listener.settimeout(90)
                READY.touch()
                try:
                    listener.accept()[0].close()
                finally:
                    READY.unlink()
                    HOLD_SOCKET.unlink()
        body = json.dumps({"headers": {"Host": self.headers.get("Host")}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve() -> None:
    with ThreadingHTTPServer(("", 80), Pages) as server:
        server.daemon_threads = False

        def finish_requests(_signal: int, _frame: FrameType | None) -> None:
            Thread(target=server.shutdown).start()

        signal.signal(signal.SIGTERM, finish_requests)
        server.serve_forever()


if __name__ == "__main__":
    serve()
