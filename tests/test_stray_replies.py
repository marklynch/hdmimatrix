"""Replies that arrive too late, or too slowly, for their command.

The protocol has no framing, so a reply that arrives after the read timeout
would be read as the next command's reply. After a read that times out, the
next request reconnects first, which discards anything still to arrive.

Real TCP server; the timeouts are shortened to keep the tests fast.
"""

import logging
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from hdmimatrix import AsyncHDMIMatrix, HDMIMatrix

from .conftest import DEVICE_NAME, DEVICE_TYPE, ScriptedServer

# A reply is complete after a 0.1 s gap, and must arrive within 0.5 s. The
# "late" server replies after 0.8 s, and the "slow" one takes about 1.8 s.
READ_TIMEOUT = 0.5
END_OF_DATA = 0.1


@pytest.fixture(autouse=True)
def short_timeouts() -> Iterator[None]:
    with (
        patch("hdmimatrix.hdmimatrix.SOCKET_READ_TIMEOUT", READ_TIMEOUT),
        patch("hdmimatrix.hdmimatrix.SOCKET_END_OF_DATA_TIMEOUT", END_OF_DATA),
    ):
        yield


@pytest.mark.parametrize("server", [["late", "answer"]], indirect=True)
async def test_async_late_reply_is_not_read_as_the_next_one(server: ScriptedServer) -> None:
    """The review's case: a late name must not come back as the device type."""
    async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
        assert await matrix.get_device_name() == ""  # Timed out
        assert await matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 2


@pytest.mark.parametrize("server", [["slow", "answer"]], indirect=True)
async def test_async_cut_off_reply_does_not_leak_into_the_next(server: ScriptedServer) -> None:
    async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
        partial = await matrix.get_device_name()
        assert partial and partial != DEVICE_NAME * 3  # Cut off by the timeout
        assert await matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 2


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
async def test_async_complete_replies_keep_the_connection(server: ScriptedServer) -> None:
    async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
        assert await matrix.get_device_name() == DEVICE_NAME
        assert await matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 1


@pytest.mark.parametrize("server", [["late"]], indirect=True)
async def test_async_without_auto_reconnect_keeps_the_connection(
    server: ScriptedServer,
) -> None:
    """With auto_reconnect off, the library does not open connections itself."""
    matrix = AsyncHDMIMatrix("127.0.0.1", server.port, auto_reconnect=False)
    async with matrix:
        await matrix.get_device_name()
        await matrix.get_device_type()
    assert server.connections == 1


@pytest.mark.parametrize("server", [["late", "answer"]], indirect=True)
def test_sync_late_reply_is_not_read_as_the_next_one(server: ScriptedServer) -> None:
    with HDMIMatrix("127.0.0.1", server.port) as matrix:
        assert matrix.get_device_name() == ""
        assert matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 2


@pytest.mark.parametrize("server", [["slow", "answer"]], indirect=True)
def test_sync_cut_off_reply_does_not_leak_into_the_next(server: ScriptedServer) -> None:
    with HDMIMatrix("127.0.0.1", server.port) as matrix:
        assert matrix.get_device_name() != DEVICE_NAME * 3
        assert matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 2


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
def test_sync_complete_replies_keep_the_connection(server: ScriptedServer) -> None:
    with HDMIMatrix("127.0.0.1", server.port) as matrix:
        assert matrix.get_device_name() == DEVICE_NAME
        assert matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 1


@pytest.mark.parametrize("server", [["late"]], indirect=True)
def test_sync_without_auto_reconnect_keeps_the_connection(
    server: ScriptedServer, caplog: pytest.LogCaptureFixture
) -> None:
    """With auto_reconnect off, the library does not open connections itself."""
    matrix = HDMIMatrix("127.0.0.1", server.port, auto_reconnect=False)
    with caplog.at_level(logging.DEBUG, logger="hdmimatrix"), matrix:
        matrix.get_device_name()
        matrix.get_device_type()
    assert server.connections == 1
    assert "auto_reconnect is off" in caplog.text
