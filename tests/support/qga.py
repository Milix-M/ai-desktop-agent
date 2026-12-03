import json
import socket
import tempfile
import threading
from contextlib import suppress
from pathlib import Path


def reply(request, value):
    return {"id": request.get("id"), "return": value}


def encoded(value):
    return (json.dumps(value) + "\n").encode()


class Agent:
    def __init__(self, handle, *, stale=b"", sync=None):
        self.handle, self.stale, self.sync = handle, stale, sync
        self.directory = tempfile.TemporaryDirectory(prefix="qga-test-")
        self.path = str(Path(self.directory.name) / "agent.sock")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen()
        self.listener.settimeout(0.05)
        self.stopping = threading.Event()
        self.disconnected = threading.Event()
        self.requests, self.raw, self.errors = [], [], []
        self.connection = None
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def serve(self):
        try:
            while not self.stopping.is_set():
                try:
                    connection, _ = self.listener.accept()
                except TimeoutError:
                    continue
                self.connection = connection
                self.disconnected.clear()
                try:
                    with connection, connection.makefile("rb") as stream:
                        connection.sendall(self.stale)
                        for line in stream:
                            self.raw.append(line)
                            request = json.loads(line.rsplit(b"\xff", 1)[-1])
                            self.requests.append(request)
                            if request["execute"] == "guest-sync-delimited":
                                response = (
                                    self.sync(request, connection, self.stopping)
                                    if self.sync
                                    else b"\xff"
                                    + encoded(reply(request, request["arguments"]["id"]))
                                )
                            else:
                                response = self.handle(request, connection, self.stopping)
                            if response is not None:
                                connection.sendall(
                                    response if isinstance(response, bytes) else encoded(response)
                                )
                except OSError:
                    pass
                finally:
                    self.connection = None
                    self.disconnected.set()
        except Exception as error:
            self.errors.append(error)

    def __exit__(self, *_):
        self.stopping.set()
        connection = self.connection
        if connection:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        self.thread.join(timeout=2)
        self.listener.close()
        self.directory.cleanup()
        assert not self.thread.is_alive()
        assert not self.errors
