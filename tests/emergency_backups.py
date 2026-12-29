"""Answers as the outside backup server does, for a throwaway server that has none. It keeps no data."""

import json
import ssl
import sys
import time
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, unquote, urlsplit

GUEST = "/nodes/drill/lxc/104"
STORAGE = "/nodes/drill/storage/pbs/content"


class Backups(BaseHTTPRequestHandler):
    config: Mapping[str, str]
    refuse: Path
    archives: ClassVar[list[dict[str, object]]] = []
    snapshots: ClassVar[dict[str, dict[str, str | int]]] = {}

    def reply(self, data: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps({"data": data}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # noinspection PyPep8Naming
    def do_GET(self) -> None:
        path = unquote(urlsplit(self.path).path).removeprefix("/api2/json")
        if self.refuse.exists():
            self.reply(None, HTTPStatus.FORBIDDEN)
        elif path == f"{GUEST}/config":
            self.reply(self.config)
        elif path == f"{GUEST}/snapshot":
            self.reply([{"name": name} | row for name, row in self.snapshots.items()])
        elif path.startswith(f"{GUEST}/snapshot/"):
            self.reply(self.snapshots[path.split("/")[-2]])
        elif path == STORAGE:
            self.reply(self.archives)
        elif path.endswith("/extractconfig"):
            self.reply("".join(f"{key}: {value}\n" for key, value in self.config.items()))
        elif path.endswith("/status"):
            kind = path.split("/")[-2].split(":")[2]
            self.reply({"type": kind, "id": "104", "status": "stopped", "exitstatus": "OK"})
        else:
            self.reply([])

    # noinspection PyPep8Naming
    def do_POST(self) -> None:
        path = unquote(urlsplit(self.path).path).removeprefix("/api2/json")
        sent = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        now = int(time.time())
        if path == f"{GUEST}/snapshot":
            self.snapshots[sent["snapname"][0]] = {**self.config, "description": sent["description"][0], "snaptime": now}
            self.reply(f"UPID:drill:vzsnapshot:{now}")
            return
        volume = f"pbs:backup/ct/104/{now}-{len(self.archives)}"
        self.archives.append({"vmid": 104, "volid": volume, "ctime": now, "size": 1, "notes": sent["notes-template"][0]})
        self.reply(f"UPID:drill:vzdump:{now}")

    # noinspection PyPep8Naming
    def do_DELETE(self) -> None:
        self.snapshots.pop(unquote(urlsplit(self.path).path).rsplit("/", 1)[-1])
        self.reply(f"UPID:drill:vzdelsnapshot:{int(time.time())}")


def main() -> None:
    address, folder, hostname, *seen = sys.argv[1:]
    disks = dict.fromkeys(disk.partition("[")[0].rsplit("/", 1)[-1] for disk in seen)
    volumes = {key: f"drill:{disk},backup=1" for key, disk in zip(("rootfs", "mp0"), disks, strict=False)}
    Backups.config = {"hostname": hostname} | volumes
    Backups.refuse = Path(folder) / "refuse"
    server = ThreadingHTTPServer((address, 8006), Backups)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(Path(folder) / "ca.pem", Path(folder) / "key.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
