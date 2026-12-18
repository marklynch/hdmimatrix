"""is_output_on()'s output power cache.

A fake device stands in for the connection: it tracks each output's power and
counts status queries. _process_request_locked is patched, so the real
_process_request still runs, and with it the cache clearing.
"""

import re
from unittest.mock import AsyncMock, patch

import pytest

from hdmimatrix import AsyncHDMIMatrix, HDMIMatrix

from .conftest import TEST_HOST, TEST_PORT


class FakeOutputs:
    def __init__(self) -> None:
        self.on = dict.fromkeys(range(1, 9), True)
        self.powered = True
        self.status_queries = 0

    def reply(self, request: bytes) -> str:
        cmd = request.decode()
        if cmd == "STA_POUT.":
            self.status_queries += 1
            if not self.powered:
                return ""  # A powered-off matrix doesn't answer
            return "\n".join(
                f"Turn {'ON' if on else 'OFF'} Output {o:02d}!" for o, on in self.on.items()
            )
        if m := re.fullmatch(r"([@$])OUT(\d\d)\.", cmd):
            outputs = range(1, 9) if m[2] == "00" else [int(m[2])]
            for o in outputs:
                self.on[o] = m[1] == "@"
            return cmd
        if cmd in ("PowerON.", "PowerOFF."):
            self.powered = cmd == "PowerON."
            return cmd
        return "TMX44PRO AVK"


@pytest.fixture
def fake() -> FakeOutputs:
    return FakeOutputs()


@pytest.fixture
def sync_matrix(fake: FakeOutputs):
    matrix = HDMIMatrix(TEST_HOST, TEST_PORT)
    with patch.object(matrix, "_process_request_locked", side_effect=fake.reply):
        yield matrix


@pytest.fixture
def async_matrix(fake: FakeOutputs):
    matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)
    with patch.object(
        matrix, "_process_request_locked", new_callable=AsyncMock, side_effect=fake.reply
    ):
        yield matrix


# --- Commands that change output power clear the cache ---

def test_sync_toggling_within_the_cache_window(sync_matrix: HDMIMatrix) -> None:
    """The review's case: toggling an output twice within a second."""
    assert sync_matrix.is_output_on(1) is True
    sync_matrix.output_off(1)
    assert sync_matrix.is_output_on(1) is False
    sync_matrix.output_on(1)
    assert sync_matrix.is_output_on(1) is True


async def test_async_toggling_within_the_cache_window(async_matrix: AsyncHDMIMatrix) -> None:
    assert await async_matrix.is_output_on(1) is True
    await async_matrix.output_off(1)
    assert await async_matrix.is_output_on(1) is False
    await async_matrix.output_on(1)
    assert await async_matrix.is_output_on(1) is True


def test_sync_all_outputs_commands_clear_the_cache(sync_matrix: HDMIMatrix) -> None:
    assert sync_matrix.is_output_on(2) is True
    sync_matrix.all_outputs_off()
    assert sync_matrix.is_output_on(2) is False
    sync_matrix.all_outputs_on()
    assert sync_matrix.is_output_on(2) is True


async def test_async_matrix_power_commands_clear_the_cache(
    async_matrix: AsyncHDMIMatrix, fake: FakeOutputs
) -> None:
    await async_matrix.is_output_on(1)
    await async_matrix.power_off()
    await async_matrix.is_output_on(1)
    assert fake.status_queries == 2


# --- Other commands keep it; fresh status refreshes it ---

def test_sync_other_commands_keep_the_cache(sync_matrix: HDMIMatrix, fake: FakeOutputs) -> None:
    sync_matrix.is_output_on(1)
    sync_matrix.get_device_name()
    sync_matrix.hdbt_power_off()
    sync_matrix.is_output_on(1)
    assert fake.status_queries == 1


async def test_async_fresh_status_refreshes_the_cache(
    async_matrix: AsyncHDMIMatrix, fake: FakeOutputs
) -> None:
    """A status read (e.g. a poll) means is_output_on() needn't query again."""
    await async_matrix.get_output_power_status_parsed()
    assert await async_matrix.is_output_on(1) is True
    assert fake.status_queries == 1


def test_sync_empty_reply_is_not_cached(sync_matrix: HDMIMatrix, fake: FakeOutputs) -> None:
    """No answer says nothing about the outputs, so ask again next time."""
    fake.powered = False
    assert sync_matrix.is_output_on(1) is False
    fake.powered = True
    assert sync_matrix.is_output_on(1) is True
    assert fake.status_queries == 2


def test_sync_cache_ignores_the_wall_clock(sync_matrix: HDMIMatrix, fake: FakeOutputs) -> None:
    """A wall-clock change (e.g. an NTP correction) can't stretch the cache."""
    with patch("hdmimatrix.hdmimatrix.time.time", side_effect=AssertionError("wall clock used")):
        sync_matrix.is_output_on(1)
        sync_matrix.is_output_on(1)
    assert fake.status_queries == 1
