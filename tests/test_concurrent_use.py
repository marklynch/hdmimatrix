"""Sharing one instance between tasks or threads, against a real TCP server.

Commands are serialised by a lock that lasts as long as the instance, and
overlapping context-manager blocks share one connection, which closes when
the last block exits.
"""

import asyncio
import gc
import threading
import warnings
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from hdmimatrix import AsyncHDMIMatrix, HDMIMatrix

from .conftest import DEVICE_NAME, DEVICE_TYPE, ScriptedServer


@pytest.fixture(autouse=True)
def short_end_of_data() -> Iterator[None]:
    """Treat a 0.1 s gap as the end of a reply, so each command is quick."""
    with patch("hdmimatrix.hdmimatrix.SOCKET_END_OF_DATA_TIMEOUT", 0.1):
        yield


async def _use_async(matrix: AsyncHDMIMatrix, names: int) -> tuple[list[str], str]:
    async with matrix:
        got = await asyncio.gather(*(matrix.get_device_name() for _ in range(names)))
        return list(got), await matrix.get_device_type()


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
async def test_async_overlapping_blocks_share_one_connection(server: ScriptedServer) -> None:
    """The review's case: a second "async with" replaced the first's connection."""
    matrix = AsyncHDMIMatrix("127.0.0.1", server.port)
    # Different amounts of work, so one block exits while the other still runs.
    results = await asyncio.wait_for(
        asyncio.gather(_use_async(matrix, 1), _use_async(matrix, 4)), timeout=10
    )
    for names, device_type in results:
        assert names == [DEVICE_NAME] * len(names)
        assert device_type == DEVICE_TYPE
    assert server.connections == 1
    assert not matrix.is_connected  # Closed once the last block exited


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
async def test_async_concurrent_reconnects_open_one_connection(server: ScriptedServer) -> None:
    """Commands that each need to (re)connect don't race to open connections."""
    matrix = AsyncHDMIMatrix("127.0.0.1", server.port)  # Not connected yet
    name, device_type = await asyncio.wait_for(
        asyncio.gather(matrix.get_device_name(), matrix.get_device_type()), timeout=10
    )
    assert (name, device_type) == (DEVICE_NAME, DEVICE_TYPE)
    assert server.connections == 1
    await matrix.disconnect()


def _unclosed_resource_warnings(caught: list[warnings.WarningMessage]) -> list[str]:
    return [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)]


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
async def test_async_connect_twice_does_not_leak(server: ScriptedServer) -> None:
    """The first connection is closed, not left for the garbage collector.

    CPython closes an abandoned connection when it is garbage collected, and
    warns that it was left unclosed, so check for that warning.
    """
    matrix = AsyncHDMIMatrix("127.0.0.1", server.port)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        await matrix.connect()
        await matrix.connect()
        gc.collect()
        await asyncio.sleep(0.05)  # Let the event loop finish closing
    assert _unclosed_resource_warnings(caught) == []
    open_now = await asyncio.to_thread(server.wait_for_open_connections, 1)
    assert open_now == 1
    await matrix.disconnect()


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
async def test_async_lock_survives_reconnect(server: ScriptedServer) -> None:
    matrix = AsyncHDMIMatrix("127.0.0.1", server.port)
    lock = matrix._lock
    await matrix.connect()
    await matrix.disconnect()
    await matrix.connect()
    assert matrix._lock is lock
    await matrix.disconnect()


def _use_sync(
    matrix: HDMIMatrix, names: int, both_inside: threading.Barrier
) -> tuple[list[str], str]:
    with matrix:
        # Make sure the blocks overlap: otherwise one thread can finish and
        # close the connection before the other enters, which rightly
        # opens a second one.
        both_inside.wait(timeout=10)
        return [matrix.get_device_name() for _ in range(names)], matrix.get_device_type()


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
def test_sync_overlapping_blocks_share_one_connection(server: ScriptedServer) -> None:
    matrix = HDMIMatrix("127.0.0.1", server.port)
    both_inside = threading.Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_use_sync, matrix, n, both_inside) for n in (1, 4)]
        results = [f.result(timeout=10) for f in futures]
    for names, device_type in results:
        assert names == [DEVICE_NAME] * len(names)
        assert device_type == DEVICE_TYPE
    assert server.connections == 1
    assert not matrix.is_connected


@pytest.mark.parametrize("server", [["answer"]], indirect=True)
def test_sync_connect_twice_does_not_leak(server: ScriptedServer) -> None:
    matrix = HDMIMatrix("127.0.0.1", server.port)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        matrix.connect()
        matrix.connect()
        gc.collect()
    assert _unclosed_resource_warnings(caught) == []
    assert server.wait_for_open_connections(1) == 1
    matrix.disconnect()
