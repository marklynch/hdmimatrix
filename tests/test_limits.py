"""Welcome-banner wait and reply size limit, against a real TCP server."""

import time
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from hdmimatrix import AsyncHDMIMatrix, HDMIMatrix

from .conftest import DEVICE_NAME, DEVICE_TYPE, ScriptedServer

# --- Welcome banner (L6) ---


@pytest.mark.parametrize("server", [{"script": ["answer"], "banner": False}], indirect=True)
def test_sync_connect_waits_briefly_for_a_missing_banner(server: ScriptedServer) -> None:
    """With no banner, connecting takes about 1 second, not the 5-second connect timeout."""
    start = time.monotonic()
    with HDMIMatrix("127.0.0.1", server.port) as matrix:
        elapsed = time.monotonic() - start
        assert matrix.get_device_name() == DEVICE_NAME
    assert elapsed < 2.5


@pytest.mark.parametrize("server", [{"script": ["answer"], "banner": False}], indirect=True)
async def test_async_connect_waits_briefly_for_a_missing_banner(server: ScriptedServer) -> None:
    start = time.monotonic()
    async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
        elapsed = time.monotonic() - start
        assert await matrix.get_device_name() == DEVICE_NAME
    assert elapsed < 2.5


# --- Reply size limit (L9) ---

LIMIT = 4096


@pytest.fixture
def small_limit() -> Iterator[None]:
    with (
        patch("hdmimatrix.hdmimatrix.MAX_RESPONSE_SIZE", LIMIT),
        patch("hdmimatrix.hdmimatrix.SOCKET_END_OF_DATA_TIMEOUT", 0.1),
    ):
        yield


@pytest.mark.usefixtures("small_limit")
@pytest.mark.parametrize("server", [["flood", "answer"]], indirect=True)
async def test_async_endless_reply_is_truncated(server: ScriptedServer) -> None:
    async with AsyncHDMIMatrix("127.0.0.1", server.port) as matrix:
        start = time.monotonic()
        reply = await matrix.get_device_name()
        assert time.monotonic() - start < 1.0  # Stopped at the limit, not the read timeout
        assert 0 < len(reply) <= LIMIT
        # The rest of the flood is discarded with the connection.
        assert await matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 2


@pytest.mark.usefixtures("small_limit")
@pytest.mark.parametrize("server", [["flood", "answer"]], indirect=True)
def test_sync_endless_reply_is_truncated(server: ScriptedServer) -> None:
    with HDMIMatrix("127.0.0.1", server.port) as matrix:
        reply = matrix.get_device_name()
        assert 0 < len(reply) <= LIMIT
        assert matrix.get_device_type() == DEVICE_TYPE
    assert server.connections == 2
