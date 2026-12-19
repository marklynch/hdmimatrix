"""Shared fixtures and helpers for hdmimatrix tests."""

import asyncio
import socket
import struct
import threading
import time
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hdmimatrix.hdmimatrix import (
    SOCKET_TIMEOUT,
    AsyncHDMIMatrix,
    HDMIMatrix,
)

# --- Test constants ---
TEST_HOST = "10.0.0.99"
TEST_PORT = 5001
WELCOME_DATA = b"Welcome to HDMI Matrix\r\n"

SAMPLE_HDBT_POWER_STATUS_ON = "HDBT Power ON!"
SAMPLE_HDBT_POWER_STATUS_OFF = "HDBT Power OFF!"

SAMPLE_INPUT_STATUS = "IN 1 2 3 4\nLINK N Y N Y"
SAMPLE_INPUT_STATUS_PARSED = {1: False, 2: True, 3: False, 4: True}

SAMPLE_OUTPUT_STATUS = "OUT 1 2 3 4 5 6 7 8\nLINK N N Y N N N Y N"
SAMPLE_OUTPUT_STATUS_PARSED = {
    1: False, 2: False, 3: True, 4: False,
    5: False, 6: False, 7: True, 8: False,
}

SAMPLE_OUTPUT_POWER_STATUS = (
    "Turn ON Output 01!\n"
    "Turn ON Output 02!\n"
    "Turn OFF Output 03!\n"
    "Turn OFF Output 04!\n"
    "Turn OFF Output 05!\n"
    "Turn OFF Output 06!\n"
    "Turn OFF Output 07!\n"
    "Turn OFF Output 08!\n"
)
SAMPLE_OUTPUT_POWER_STATUS_PARSED = {
    1: True, 2: True, 3: False, 4: False,
    5: False, 6: False, 7: False, 8: False,
}

SAMPLE_VIDEO_STATUS = (
    "Output 1 Switch To In 1!\n"
    "Output 2 Switch To In 3!\n"
    "Output 3 Switch To In 2!\n"
    "Output 4 Switch To In 4!\n"
)

SAMPLE_VIDEO_STATUS_PARSED = {1: 1, 2: 3, 3: 2, 4: 4}


# --- Helpers ---

def make_recv_side_effect(data_chunks):
    """Create a side_effect callable for mock socket.recv.

    Returns data chunks in order, then raises socket.timeout forever.
    """
    chunks = list(data_chunks)
    index = 0

    def side_effect(bufsize):
        nonlocal index
        if index < len(chunks):
            chunk = chunks[index]
            index += 1
            return chunk
        raise TimeoutError

    return side_effect


def make_async_read_side_effect(data_chunks):
    """Create a side_effect list for mock async reader.read.

    Returns data chunks in order, then raises asyncio.TimeoutError.
    """
    effects = list(data_chunks) + [asyncio.TimeoutError]
    return effects


# --- Sync fixtures ---

@pytest.fixture
def sync_matrix():
    """Unconnected HDMIMatrix instance."""
    return HDMIMatrix(TEST_HOST, TEST_PORT)


@pytest.fixture
def connected_sync_matrix():
    """HDMIMatrix with a mocked socket connection.

    Yields (matrix, mock_socket). After connect, recv is reset to raise
    socket.timeout so tests can configure their own responses.
    """
    matrix = HDMIMatrix(TEST_HOST, TEST_PORT)
    mock_sock = MagicMock()
    mock_sock.recv.return_value = WELCOME_DATA
    mock_sock.gettimeout.return_value = SOCKET_TIMEOUT

    with patch("hdmimatrix.hdmimatrix.socket.socket", return_value=mock_sock):
        result = matrix.connect()
        assert result is True

    # Reset recv so tests can set their own side_effect
    mock_sock.recv.reset_mock()
    mock_sock.recv.side_effect = socket.timeout

    yield matrix, mock_sock

    matrix.disconnect()


# --- Async fixtures ---

@pytest.fixture
def async_matrix():
    """Unconnected AsyncHDMIMatrix instance."""
    return AsyncHDMIMatrix(TEST_HOST, TEST_PORT)


@pytest.fixture
async def connected_async_matrix():
    """AsyncHDMIMatrix with mocked asyncio streams.

    Yields (matrix, mock_reader, mock_writer). After connect, reader.read
    is reset to raise asyncio.TimeoutError so tests can configure responses.
    """
    matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)

    mock_reader = MagicMock()
    mock_reader.read = AsyncMock(return_value=WELCOME_DATA)

    mock_writer = MagicMock()
    mock_writer.write = MagicMock()
    mock_writer.drain = AsyncMock()
    mock_writer.close = MagicMock()
    mock_writer.wait_closed = AsyncMock()
    mock_writer.is_closing = MagicMock(return_value=False)

    with patch(
        "hdmimatrix.hdmimatrix.asyncio.open_connection",
        new_callable=AsyncMock,
        return_value=(mock_reader, mock_writer),
    ):
        result = await matrix.connect()
        assert result is True

    # Reset reader for test-specific configuration
    mock_reader.read.reset_mock()
    mock_reader.read.side_effect = asyncio.TimeoutError

    yield matrix, mock_reader, mock_writer

    # Teardown - clear references without calling real close
    matrix.writer = None
    matrix.reader = None


# --- Real TCP server for connection-level tests ---

DEVICE_NAME = "TMX44PRO AVK"
DEVICE_TYPE = "HDBaseT Matrix"


class ScriptedServer:
    """A local TCP server that handles each connection as scripted.

    ``script`` gives one behaviour per connection, in order; the last one
    repeats. For each command on a connection:
      - "answer": reply at once, like a powered-on matrix
      - "close": close the connection without replying
      - "reset": reset the connection (TCP RST) without replying
      - "late": reply after ``delay`` seconds
      - "slow": send the reply one character every ``chunk_interval``
        seconds, three times over, so it outlasts a short read timeout
      - "flood": send data without end (up to 1 MiB), like a faulty device

    With ``banner=False`` it sends no welcome banner on connecting.

    It answers "/*Type." with DEVICE_TYPE and anything else with DEVICE_NAME.
    """

    def __init__(
        self,
        script: list[str],
        delay: float = 0.8,
        chunk_interval: float = 0.05,
        banner: bool = True,
    ) -> None:
        self.script = script
        self.banner = banner
        self.delay = delay
        self.chunk_interval = chunk_interval
        self.connections = 0
        self.open_connections = 0  # Connections the client has not closed yet
        self.commands: list[str] = []
        self._count_lock = threading.Lock()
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
            with self._count_lock:
                self.connections += 1
                self.open_connections += 1
            threading.Thread(
                target=self._handle, args=(conn, behaviour), daemon=True
            ).start()

    def _handle(self, conn: socket.socket, behaviour: str) -> None:
        with conn:
            try:
                # A banner lets connect() return at once instead of waiting for one.
                if self.banner:
                    conn.sendall(b"Welcome\r\n")
                buf = b""
                while data := conn.recv(256):
                    buf += data
                    while b"." in buf:
                        cmd, buf = buf.split(b".", 1)
                        self.commands.append(cmd.decode())
                        reply = DEVICE_TYPE if cmd == b"/*Type" else DEVICE_NAME
                        if behaviour == "close":
                            return
                        if behaviour == "reset":
                            # SO_LINGER with a zero timeout makes close() send RST.
                            conn.setsockopt(
                                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                            )
                            return
                        if behaviour == "flood":
                            for _ in range(1024):
                                conn.sendall(b"x" * 1024)
                            return
                        if behaviour == "late":
                            time.sleep(self.delay)
                        if behaviour == "slow":
                            for char in reply * 3:
                                conn.sendall(char.encode())
                                time.sleep(self.chunk_interval)
                            conn.sendall(b"\r\n")
                        else:
                            conn.sendall(f"{reply}\r\n".encode())
            except OSError:
                pass  # The client went away mid-reply
            finally:
                with self._count_lock:
                    self.open_connections -= 1

    def wait_for_open_connections(self, count: int, timeout: float = 2.0) -> int:
        """Wait until ``count`` connections are open, and return how many are."""
        deadline = time.monotonic() + timeout
        while self.open_connections != count and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.open_connections

    def close(self) -> None:
        self._sock.close()


@pytest.fixture
def server(request: pytest.FixtureRequest) -> Iterator[ScriptedServer]:
    """A ScriptedServer. Parametrize indirectly with its script, or with a
    dict of ScriptedServer arguments."""
    param = request.param
    srv = ScriptedServer(**param) if isinstance(param, dict) else ScriptedServer(param)
    yield srv
    srv.close()
