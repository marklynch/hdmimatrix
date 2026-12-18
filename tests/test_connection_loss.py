"""Losing the connection while waiting for a reply, against a real TCP server.

The device answers most commands with silence while it is powered off, so an
empty reply has to mean "no answer". A connection the device closed or reset
must not look the same: it raises HDMIMatrixConnectionError, after one retry
on a fresh connection.
"""

import socket
import struct
import threading
from collections.abc import Iterator

import pytest

from hdmimatrix import AsyncHDMIMatrix, HDMIMatrix, HDMIMatrixConnectionError

DEVICE_NAME = "TMX44PRO AVK"


class ScriptedServer:
    """A local TCP server that handles each connection as scripted.

    ``script`` gives one behaviour per connection, in order; the last one
    repeats. On the first command of a connection:
      - "answer": reply to every command, like a powered-on matrix
      - "close": close the connection without replying
      - "reset": reset the connection (TCP RST) without replying
    """

    def __init__(self, script: list[str]) -> None:
        self.script = script
        self.connections = 0
        self.commands: list[str] = []
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return  # Server closed
            behaviour = self.script[min(self.connections, len(self.script) - 1)]
            self.connections += 1
            threading.Thread(
                target=self._handle, args=(conn, behaviour), daemon=True
            ).start()

    def _handle(self, conn: socket.socket, behaviour: str) -> None:
        with conn:
            # A banner lets connect() return at once instead of waiting for one.
            conn.sendall(b"Welcome\r\n")
            buf = b""
            while data := conn.recv(256):
                buf += data
                while b"." in buf:
                    cmd, buf = buf.split(b".", 1)
                    self.commands.append(cmd.decode())
                    if behaviour == "close":
                        return
                    if behaviour == "reset":
                        # SO_LINGER with a zero timeout makes close() send RST.
                        conn.setsockopt(
                            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                        )
                        return
                    conn.sendall(f"{DEVICE_NAME}\r\n".encode())

    def close(self) -> None:
        self._sock.close()


@pytest.fixture
def server(request: pytest.FixtureRequest) -> Iterator[ScriptedServer]:
    srv = ScriptedServer(request.param)
    yield srv
    srv.close()


@pytest.mark.parametrize("server", [["close", "answer"], ["reset", "answer"]], indirect=True)
async def test_async_retries_on_a_fresh_connection(server: ScriptedServer) -> None:
    """A dropped connection is retried, so the reply is not mistaken for silence."""
    async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
        assert await matrix.is_powered_on() is True
    assert server.connections == 2
    assert server.commands == ["/*Name", "/*Name"]


@pytest.mark.parametrize("server", [["close"], ["reset"]], indirect=True)
async def test_async_raises_when_the_retry_fails_too(server: ScriptedServer) -> None:
    """A connection that keeps dropping raises, instead of reading as "off"."""
    async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
        with pytest.raises(HDMIMatrixConnectionError) as excinfo:
            await matrix.is_powered_on()
        assert not matrix.is_connected
    # Callers catching either of the older exception types still catch it.
    assert isinstance(excinfo.value, OSError)
    assert isinstance(excinfo.value, RuntimeError)
    assert server.connections == 2


@pytest.mark.parametrize("server", [["close"]], indirect=True)
async def test_async_without_auto_reconnect_raises_at_once(server: ScriptedServer) -> None:
    matrix = AsyncHDMIMatrix("127.0.0.1", server.port, auto_reconnect=False)
    async with matrix:
        with pytest.raises(HDMIMatrixConnectionError, match="Connection lost"):
            await matrix.get_device_name()
    assert server.connections == 1


@pytest.mark.parametrize("server", [["close", "answer"], ["reset", "answer"]], indirect=True)
def test_sync_retries_on_a_fresh_connection(server: ScriptedServer) -> None:
    with HDMIMatrix("127.0.0.1", server.port) as matrix:
        assert matrix.get_device_name() == DEVICE_NAME
    assert server.connections == 2


@pytest.mark.parametrize("server", [["close"], ["reset"]], indirect=True)
def test_sync_raises_when_the_retry_fails_too(server: ScriptedServer) -> None:
    with HDMIMatrix("127.0.0.1", server.port) as matrix:
        with pytest.raises(HDMIMatrixConnectionError):
            matrix.get_device_name()
        assert not matrix.is_connected
    assert server.connections == 2
