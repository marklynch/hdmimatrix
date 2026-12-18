"""Losing the connection while waiting for a reply, against a real TCP server.

The device answers most commands with silence while it is powered off, so an
empty reply has to mean "no answer". A connection the device closed or reset
must not look the same: it raises HDMIMatrixConnectionError, after one retry
on a fresh connection.
"""

import logging
import socket

import pytest

from hdmimatrix import AsyncHDMIMatrix, HDMIMatrix, HDMIMatrixConnectionError

from .conftest import DEVICE_NAME, ScriptedServer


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


def _closed_port() -> int:
    """Return a local port nothing listens on, so connecting is refused."""
    with socket.create_server(("127.0.0.1", 0)) as sock:
        return int(sock.getsockname()[1])


async def test_async_connect_failure_reason_is_in_the_error(caplog: pytest.LogCaptureFixture) -> None:
    """The reason reaches the caller in the exception, not as an ERROR log."""
    port = _closed_port()
    with (
        caplog.at_level(logging.DEBUG, logger="hdmimatrix"),
        pytest.raises(HDMIMatrixConnectionError, match=f"Failed to connect to 127.0.0.1:{port}: .+"),
    ):
        async with AsyncHDMIMatrix("127.0.0.1", port):
            pass
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("failed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
async def test_async_routine_use_logs_only_at_debug(
    server: ScriptedServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Connecting and sending commands, as on every poll, logs below INFO."""
    with caplog.at_level(logging.DEBUG, logger="hdmimatrix"):
        async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
            await matrix.get_device_name()
    assert caplog.records
    assert all(r.levelno == logging.DEBUG for r in caplog.records)


def test_sync_connect_failure_reason_is_in_the_error(caplog: pytest.LogCaptureFixture) -> None:
    port = _closed_port()
    with (
        caplog.at_level(logging.DEBUG, logger="hdmimatrix"),
        pytest.raises(HDMIMatrixConnectionError, match=f"Failed to connect to 127.0.0.1:{port}: .+"),
        HDMIMatrix("127.0.0.1", port),
    ):
        pass
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
