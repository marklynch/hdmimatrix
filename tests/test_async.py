"""Tests for AsyncHDMIMatrix (asynchronous asyncio-based implementation)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hdmimatrix.hdmimatrix import SOCKET_TIMEOUT, AsyncHDMIMatrix, HDMIMatrixConnectionError

from .conftest import TEST_HOST, TEST_PORT, WELCOME_DATA

# --- Helpers for _read_response tests ---

def make_wait_for_replacement(side_effects):
    """Create an async function to replace asyncio.wait_for.

    Uses a plain async function instead of AsyncMock to avoid
    unawaited coroutine warnings from mock internals.
    """
    effects = list(side_effects)
    call_count = 0

    async def fake_wait_for(coro, *, timeout=None):
        nonlocal call_count
        # Consume the original coroutine to avoid ResourceWarning
        if asyncio.iscoroutine(coro):
            coro.close()
        if call_count < len(effects):
            effect = effects[call_count]
            call_count += 1
            if isinstance(effect, type) and issubclass(effect, BaseException):
                raise effect()
            return effect
        raise TimeoutError()

    return fake_wait_for


async def noop_sleep(delay):
    """No-op replacement for asyncio.sleep to avoid delays in tests."""
    pass


# --- Connection ---

class TestAsyncConnection:

    async def test_connect_success(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)
        mock_reader = MagicMock()
        mock_reader.read = AsyncMock(return_value=WELCOME_DATA)
        mock_writer = MagicMock()
        mock_writer.is_closing = MagicMock(return_value=False)

        with patch(
            "hdmimatrix.hdmimatrix.asyncio.open_connection",
            new_callable=AsyncMock,
            return_value=(mock_reader, mock_writer),
        ):
            result = await matrix.connect()

        assert result is True
        assert matrix.is_connected
        assert matrix.reader is mock_reader
        assert matrix.writer is mock_writer
        assert isinstance(matrix._lock, asyncio.Lock)

        # Cleanup
        matrix.writer = None
        matrix.reader = None

    async def test_connect_failure(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)

        with patch(
            "hdmimatrix.hdmimatrix.asyncio.open_connection",
            new_callable=AsyncMock,
            side_effect=ConnectionRefusedError("Connection refused"),
        ):
            result = await matrix.connect()

        assert result is False
        assert not matrix.is_connected

    async def test_connect_times_out(self):
        """An unreachable host gives up after SOCKET_TIMEOUT, not the OS TCP timeout."""
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)

        async def never_connects(host, port):
            await asyncio.Event().wait()  # Like a host that never answers

        with (
            patch("hdmimatrix.hdmimatrix.asyncio.open_connection", side_effect=never_connects),
            patch("hdmimatrix.hdmimatrix.SOCKET_TIMEOUT", 0.05),
        ):
            result = await asyncio.wait_for(matrix.connect(), timeout=2)

        assert result is False
        assert not matrix.is_connected

    async def test_context_manager_raises_on_connect_timeout(self):
        """The context manager raises, so callers see the failure."""
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)

        async def never_connects(host, port):
            await asyncio.Event().wait()

        with (
            patch("hdmimatrix.hdmimatrix.asyncio.open_connection", side_effect=never_connects),
            patch("hdmimatrix.hdmimatrix.SOCKET_TIMEOUT", 0.05),
            pytest.raises(HDMIMatrixConnectionError, match="Failed to connect"),
        ):
            # The outer limit makes a missing connect timeout fail, not hang.
            await asyncio.wait_for(matrix.__aenter__(), timeout=2)

    async def test_connect_welcome_data_timeout(self):
        """Welcome data timeout is caught and connect still succeeds."""
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)
        mock_reader = MagicMock()
        # Use a plain MagicMock for read to avoid creating unawaited coroutines
        # when wait_for is patched to raise TimeoutError before calling it
        mock_reader.read = MagicMock(return_value=b"")
        mock_writer = MagicMock()
        mock_writer.is_closing = MagicMock(return_value=False)

        real_wait_for = asyncio.wait_for

        async def fake_wait_for(coro, *, timeout=None):
            # Let the connection through; time out only the welcome read.
            if timeout == SOCKET_TIMEOUT:
                return await real_wait_for(coro, timeout=timeout)
            if asyncio.iscoroutine(coro):
                coro.close()
            raise TimeoutError()

        with (
            patch(
                "hdmimatrix.hdmimatrix.asyncio.open_connection",
                new_callable=AsyncMock,
                return_value=(mock_reader, mock_writer),
            ),
            patch("hdmimatrix.hdmimatrix.asyncio.wait_for", side_effect=fake_wait_for),
        ):
            result = await matrix.connect()

        assert result is True

        # Cleanup
        matrix.writer = None
        matrix.reader = None

    async def test_disconnect_when_connected(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)
        mock_reader = MagicMock()
        mock_reader.read = AsyncMock(return_value=WELCOME_DATA)
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()
        mock_writer.is_closing = MagicMock(return_value=False)

        with patch(
            "hdmimatrix.hdmimatrix.asyncio.open_connection",
            new_callable=AsyncMock,
            return_value=(mock_reader, mock_writer),
        ):
            await matrix.connect()

        await matrix.disconnect()

        mock_writer.close.assert_called_once()
        mock_writer.wait_closed.assert_awaited_once()
        assert matrix.writer is None
        assert matrix.reader is None
        # The lock outlives the connection, so it still serialises commands
        # across a reconnect.
        assert isinstance(matrix._lock, asyncio.Lock)

    async def test_disconnect_when_not_connected(self, async_matrix):
        await async_matrix.disconnect()  # should not raise

    async def test_connect_fails_while_reading_the_banner(self):
        """A connection that fails before its banner arrives is closed, not left open."""
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)
        mock_reader = MagicMock()
        mock_reader.read = AsyncMock(side_effect=ConnectionResetError("reset by peer"))
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()
        mock_writer.is_closing = MagicMock(return_value=False)

        with patch(
            "hdmimatrix.hdmimatrix.asyncio.open_connection",
            new_callable=AsyncMock,
            return_value=(mock_reader, mock_writer),
        ):
            result = await matrix.connect()

        assert result is False
        assert not matrix.is_connected
        assert matrix.writer is None
        assert matrix.reader is None
        mock_writer.close.assert_called_once()
        mock_writer.wait_closed.assert_awaited_once()
        assert matrix._last_connect_error == "reset by peer"

    def test_require_writer_raises_when_not_connected(self, async_matrix):
        """Requests check is_connected first, so this guards only against a bug."""
        with pytest.raises(HDMIMatrixConnectionError, match="Not connected"):
            async_matrix._require_writer()

    def test_is_connected_true(self, async_matrix):
        mock_writer = MagicMock()
        mock_writer.is_closing.return_value = False
        async_matrix.writer = mock_writer
        assert async_matrix.is_connected is True

    def test_is_connected_false_no_writer(self, async_matrix):
        assert async_matrix.is_connected is False

    def test_is_connected_false_writer_closing(self, async_matrix):
        mock_writer = MagicMock()
        mock_writer.is_closing.return_value = True
        async_matrix.writer = mock_writer
        assert async_matrix.is_connected is False


# --- Async context manager ---

class TestAsyncContextManager:

    async def test_connects_and_disconnects(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)
        mock_reader = MagicMock()
        mock_reader.read = AsyncMock(return_value=WELCOME_DATA)
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()
        mock_writer.is_closing = MagicMock(return_value=False)

        with patch(
            "hdmimatrix.hdmimatrix.asyncio.open_connection",
            new_callable=AsyncMock,
            return_value=(mock_reader, mock_writer),
        ):
            async with matrix:
                assert matrix.is_connected

        assert not matrix.is_connected

    async def test_raises_on_connect_failure(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)

        with (
            patch(
                "hdmimatrix.hdmimatrix.asyncio.open_connection",
                new_callable=AsyncMock,
                side_effect=ConnectionRefusedError(),
            ),
            pytest.raises(RuntimeError, match="Failed to connect"),
        ):
            async with matrix:
                pass  # pragma: no cover

    async def test_disconnects_on_exception(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT)
        mock_reader = MagicMock()
        mock_reader.read = AsyncMock(return_value=WELCOME_DATA)
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()
        mock_writer.is_closing = MagicMock(return_value=False)

        with (
            patch(
                "hdmimatrix.hdmimatrix.asyncio.open_connection",
                new_callable=AsyncMock,
                return_value=(mock_reader, mock_writer),
            ),
            pytest.raises(ValueError),
        ):
            async with matrix:
                raise ValueError("test error")

        assert not matrix.is_connected
        mock_writer.close.assert_called()


# --- _process_request ---

class TestAsyncProcessRequest:

    async def test_raises_when_not_connected_and_reconnect_disabled(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT, auto_reconnect=False)
        with pytest.raises(RuntimeError, match="Not connected"):
            await matrix._process_request(b"STA.")

    async def test_sends_and_drains(self, connected_async_matrix):
        matrix, mock_reader, mock_writer = connected_async_matrix

        with patch.object(matrix, "_read_response", new_callable=AsyncMock, return_value="OK"):
            await matrix._process_request(b"STA.")

        mock_writer.write.assert_called_once_with(b"STA.")
        mock_writer.drain.assert_awaited_once()

    async def test_returns_response(self, connected_async_matrix):
        matrix, mock_reader, mock_writer = connected_async_matrix

        with patch.object(matrix, "_read_response", new_callable=AsyncMock, return_value="Device OK"):
            result = await matrix._process_request(b"STA.")

        assert result == "Device OK"

    async def test_auto_reconnects_when_not_connected(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT, auto_reconnect=True)

        mock_writer = MagicMock()
        mock_writer.write = MagicMock()
        mock_writer.drain = AsyncMock()
        mock_writer.is_closing = MagicMock(return_value=False)

        async def fake_connect():
            matrix.writer = mock_writer
            matrix.reader = MagicMock()
            return True

        with (
            patch.object(matrix, "connect", side_effect=fake_connect) as mock_connect,
            patch.object(matrix, "_read_response", new_callable=AsyncMock, return_value="OK"),
        ):
            result = await matrix._process_request(b"STA.")

        mock_connect.assert_called_once()
        mock_writer.write.assert_called_once_with(b"STA.")
        assert result == "OK"

        # Cleanup
        matrix.writer = None
        matrix.reader = None

    async def test_auto_reconnect_fails_raises_error(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT, auto_reconnect=True)
        with (
            patch.object(matrix, "connect", new_callable=AsyncMock, return_value=False),
            pytest.raises(RuntimeError, match="auto-reconnect failed"),
        ):
            await matrix._process_request(b"STA.")

    async def test_retries_on_send_failure(self, connected_async_matrix):
        matrix, mock_reader, mock_writer = connected_async_matrix
        # First drain raises OSError, reconnect succeeds, retry succeeds
        mock_writer.drain = AsyncMock(side_effect=[OSError("Broken pipe"), None])

        async def fake_connect():
            matrix.writer = mock_writer
            matrix.reader = mock_reader
            return True

        with (
            patch.object(matrix, "connect", side_effect=fake_connect) as mock_connect,
            patch.object(matrix, "_read_response", new_callable=AsyncMock, return_value="OK"),
        ):
            result = await matrix._process_request(b"STA.")

        mock_connect.assert_called_once()
        assert result == "OK"

    async def test_reconnect_fails_on_send_failure_raises_error(self, connected_async_matrix):
        matrix, mock_reader, mock_writer = connected_async_matrix
        mock_writer.drain = AsyncMock(side_effect=OSError("Broken pipe"))

        with (
            patch.object(matrix, "connect", new_callable=AsyncMock, return_value=False),
            pytest.raises(RuntimeError, match="Connection lost"),
        ):
            await matrix._process_request(b"STA.")

    async def test_no_retry_when_reconnect_disabled(self):
        matrix = AsyncHDMIMatrix(TEST_HOST, TEST_PORT, auto_reconnect=False)
        mock_writer = MagicMock()
        mock_writer.write = MagicMock()
        mock_writer.drain = AsyncMock(side_effect=OSError("Broken pipe"))
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()
        mock_writer.is_closing = MagicMock(return_value=False)
        matrix.writer = mock_writer
        matrix.reader = MagicMock()

        with pytest.raises(RuntimeError, match="Connection lost"):
            await matrix._process_request(b"STA.")

        # Cleanup
        matrix.writer = None
        matrix.reader = None


# --- _read_response ---

class TestAsyncReadResponse:

    async def test_single_chunk(self, connected_async_matrix):
        matrix, _, _ = connected_async_matrix

        fake_wait_for = make_wait_for_replacement([b"Hello World\r\n", asyncio.TimeoutError])
        mock_loop = MagicMock()
        times = iter([0.0, 0.0, 0.05, 0.6, 1.0, 1.5, 2.0, 2.5])
        mock_loop.time = MagicMock(side_effect=lambda: next(times))

        with (
            patch("hdmimatrix.hdmimatrix.asyncio.wait_for", side_effect=fake_wait_for),
            patch("hdmimatrix.hdmimatrix.asyncio.get_running_loop", return_value=mock_loop),
            patch("hdmimatrix.hdmimatrix.asyncio.sleep", side_effect=noop_sleep),
        ):
            result = await matrix._read_response()

        assert result == "Hello World"

    async def test_multiple_chunks(self, connected_async_matrix):
        matrix, _, _ = connected_async_matrix

        fake_wait_for = make_wait_for_replacement([b"Part1 ", b"Part2\r\n", asyncio.TimeoutError])
        mock_loop = MagicMock()
        times = iter([0.0, 0.0, 0.05, 0.1, 0.15, 0.7, 1.0, 1.5, 2.0, 2.5])
        mock_loop.time = MagicMock(side_effect=lambda: next(times))

        with (
            patch("hdmimatrix.hdmimatrix.asyncio.wait_for", side_effect=fake_wait_for),
            patch("hdmimatrix.hdmimatrix.asyncio.get_running_loop", return_value=mock_loop),
            patch("hdmimatrix.hdmimatrix.asyncio.sleep", side_effect=noop_sleep),
        ):
            result = await matrix._read_response()

        assert result == "Part1 Part2"

    async def test_no_data_returns_empty(self, connected_async_matrix):
        matrix, _, _ = connected_async_matrix

        fake_wait_for = make_wait_for_replacement([asyncio.TimeoutError])
        mock_loop = MagicMock()
        times = iter([0.0, 0.0, 0.1, 0.2, 0.5, 1.0, 1.5, 2.0, 2.5])
        mock_loop.time = MagicMock(side_effect=lambda: next(times))

        with (
            patch("hdmimatrix.hdmimatrix.asyncio.wait_for", side_effect=fake_wait_for),
            patch("hdmimatrix.hdmimatrix.asyncio.get_running_loop", return_value=mock_loop),
            patch("hdmimatrix.hdmimatrix.asyncio.sleep", side_effect=noop_sleep),
        ):
            result = await matrix._read_response()

        assert result == ""

    async def test_not_connected_raises(self, async_matrix):
        async_matrix.reader = None
        with pytest.raises(HDMIMatrixConnectionError, match="Not connected"):
            await async_matrix._read_response()

    async def test_disconnect_survives_failed_close(self, connected_async_matrix):
        """A connection the device dropped can fail to close; state is cleared anyway."""
        matrix, _, mock_writer = connected_async_matrix
        mock_writer.wait_closed = AsyncMock(side_effect=ConnectionResetError("reset"))

        await matrix.disconnect()

        assert matrix.writer is None
        assert matrix.reader is None
        assert not matrix.is_connected

    async def test_connection_closed_returns_partial(self, connected_async_matrix):
        """When reader returns empty bytes, connection is closed."""
        matrix, _, _ = connected_async_matrix

        fake_wait_for = make_wait_for_replacement([b"Partial", b""])
        mock_loop = MagicMock()
        times = iter([0.0, 0.0, 0.05, 0.1, 0.15, 0.2, 0.5, 1.0, 1.5, 2.0])
        mock_loop.time = MagicMock(side_effect=lambda: next(times))

        with (
            patch("hdmimatrix.hdmimatrix.asyncio.wait_for", side_effect=fake_wait_for),
            patch("hdmimatrix.hdmimatrix.asyncio.get_running_loop", return_value=mock_loop),
            patch("hdmimatrix.hdmimatrix.asyncio.sleep", side_effect=noop_sleep),
        ):
            result = await matrix._read_response()

        assert result == "Partial"


# --- Information methods ---

class TestAsyncInfoMethods:

    @pytest.mark.parametrize(
        "method_name,expected_cmd",
        [
            ("get_device_name", b"/*Name."),
            ("get_device_status", b"STA."),
            ("get_device_type", b"/*Type."),
            ("get_device_version", b"/^Version."),
            ("get_video_status", b"STA_VIDEO."),
            ("get_hdbt_power_status", b"STA_PHDBT."),
            ("get_input_status", b"STA_IN."),
            ("get_output_status", b"STA_OUT."),
            ("get_hdcp_status", b"STA_HDCP."),
            ("get_downscaling_status", b"STA_DS."),
            ("get_output_power_status", b"STA_POUT."),
        ],
    )
    async def test_sends_correct_command(self, async_matrix, method_name, expected_cmd):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            method = getattr(async_matrix, method_name)
            result = await method()

        mock_req.assert_called_once_with(expected_cmd)
        assert result == "OK"

    async def test_get_input_status_parsed(self, async_matrix):
        with patch.object(
            async_matrix, "get_input_status", new_callable=AsyncMock
        ) as mock_status:
            mock_status.return_value = "IN 1 2 3 4\nLINK N Y N Y"
            result = await async_matrix.get_input_status_parsed()
        assert result == {1: False, 2: True, 3: False, 4: True}

    async def test_get_output_status_parsed(self, async_matrix):
        with patch.object(
            async_matrix, "get_output_status", new_callable=AsyncMock
        ) as mock_status:
            mock_status.return_value = "OUT 1 2 3 4 5 6 7 8\nLINK Y N Y N Y N Y N"
            result = await async_matrix.get_output_status_parsed()
        assert result == {1: True, 2: False, 3: True, 4: False, 5: True, 6: False, 7: True, 8: False}

    async def test_get_output_power_status_parsed(self, async_matrix):
        with patch.object(
            async_matrix, "get_output_power_status", new_callable=AsyncMock
        ) as mock_status:
            mock_status.return_value = "Turn ON Output 01!\nTurn OFF Output 02!\n"
            result = await async_matrix.get_output_power_status_parsed()
        assert result == {1: True, 2: False}

    async def test_get_video_status_parsed(self, async_matrix):
        with patch.object(
            async_matrix, "get_video_status", new_callable=AsyncMock
        ) as mock_status:
            mock_status.return_value = (
                "Output 1 Switch To In 1!\n"
                "Output 2 Switch To In 3!\n"
            )
            result = await async_matrix.get_video_status_parsed()

        assert result == {1: 1, 2: 3}

    async def test_is_powered_on_returns_true_when_device_responds(self, async_matrix):
        with patch.object(
            async_matrix, "get_device_name", new_callable=AsyncMock, return_value="MyMatrix"
        ):
            result = await async_matrix.is_powered_on()
        assert result is True

    async def test_is_powered_on_returns_false_when_device_is_silent(self, async_matrix):
        with patch.object(
            async_matrix, "get_device_name", new_callable=AsyncMock, return_value=""
        ):
            result = await async_matrix.is_powered_on()
        assert result is False

    async def test_is_hdbt_powered_on_returns_true_when_on(self, async_matrix):
        with patch.object(
            async_matrix, "get_hdbt_power_status", new_callable=AsyncMock, return_value="HDBT Power ON!"
        ):
            result = await async_matrix.is_hdbt_powered_on()
        assert result is True

    async def test_is_hdbt_powered_on_returns_false_when_off(self, async_matrix):
        with patch.object(
            async_matrix, "get_hdbt_power_status", new_callable=AsyncMock, return_value="HDBT Power OFF!"
        ):
            result = await async_matrix.is_hdbt_powered_on()
        assert result is False

    async def test_is_output_on_returns_true_when_on(self, async_matrix):
        with patch.object(async_matrix, "get_output_power_status_parsed",
                          new_callable=AsyncMock, return_value={1: True, 2: False}):
            assert await async_matrix.is_output_on(1) is True

    async def test_is_output_on_returns_false_when_off(self, async_matrix):
        with patch.object(async_matrix, "get_output_power_status_parsed",
                          new_callable=AsyncMock, return_value={1: True, 2: False}):
            assert await async_matrix.is_output_on(2) is False

    async def test_is_output_on_returns_false_for_unknown_port(self, async_matrix):
        with patch.object(async_matrix, "get_output_power_status_parsed",
                          new_callable=AsyncMock, return_value={1: True}):
            assert await async_matrix.is_output_on(99) is False

    async def test_is_output_on_caches_result(self, async_matrix):
        with patch.object(async_matrix, "get_output_power_status_parsed",
                          new_callable=AsyncMock, return_value={1: True}) as mock_parsed:
            await async_matrix.is_output_on(1)
            await async_matrix.is_output_on(1)
        mock_parsed.assert_called_once()

    async def test_is_output_on_refreshes_after_cache_expires(self, async_matrix):
        with (
            patch.object(
                async_matrix, "get_output_power_status_parsed", new_callable=AsyncMock, return_value={1: True}
            ) as mock_parsed,
            patch("hdmimatrix.hdmimatrix.time.monotonic", side_effect=[0.0, 2.0, 2.0]),
        ):
            await async_matrix.is_output_on(1)
            await async_matrix.is_output_on(1)
        assert mock_parsed.call_count == 2


# --- Command methods ---

class TestAsyncCommandMethods:

    async def test_power_on(self, async_matrix):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            result = await async_matrix.power_on()
        mock_req.assert_called_once_with(b"PowerON.")
        assert result == "OK"

    async def test_power_off(self, async_matrix):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            result = await async_matrix.power_off()
        mock_req.assert_called_once_with(b"PowerOFF.")
        assert result == "OK"

    async def test_route_input_to_output(self, async_matrix):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            result = await async_matrix.route_input_to_output(2, 3)
        mock_req.assert_called_once_with(b"OUT03:02.")
        assert result == "OK"

    async def test_route_input_to_output_invalid_input(self, async_matrix):
        with pytest.raises(ValueError, match="Input"):
            await async_matrix.route_input_to_output(0, 1)

    async def test_route_input_to_output_invalid_output(self, async_matrix):
        with pytest.raises(ValueError, match="Output"):
            await async_matrix.route_input_to_output(1, 5)

    @pytest.mark.parametrize("output", [1, 2, 3, 4, 5, 6, 7, 8])
    async def test_output_on_valid_range(self, async_matrix, output):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            await async_matrix.output_on(output)
        expected = f"@OUT{output:02d}.".encode("ascii")
        mock_req.assert_called_once_with(expected)

    async def test_output_on_invalid_zero(self, async_matrix):
        with pytest.raises(ValueError, match="Output must be between"):
            await async_matrix.output_on(0)

    async def test_output_on_invalid_nine(self, async_matrix):
        with pytest.raises(ValueError, match="Output must be between"):
            await async_matrix.output_on(9)

    @pytest.mark.parametrize("output", [1, 2, 3, 4, 5, 6, 7, 8])
    async def test_output_off_valid_range(self, async_matrix, output):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            await async_matrix.output_off(output)
        expected = f"$OUT{output:02d}.".encode("ascii")
        mock_req.assert_called_once_with(expected)

    async def test_output_off_invalid_zero(self, async_matrix):
        with pytest.raises(ValueError, match="Output must be between"):
            await async_matrix.output_off(0)

    async def test_output_off_invalid_nine(self, async_matrix):
        with pytest.raises(ValueError, match="Output must be between"):
            await async_matrix.output_off(9)

    async def test_all_outputs_on_sends_correct_command(self, async_matrix):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            result = await async_matrix.all_outputs_on()
        mock_req.assert_called_once_with(b"@OUT00.")
        assert result == "OK"

    async def test_all_outputs_off_sends_correct_command(self, async_matrix):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            result = await async_matrix.all_outputs_off()
        mock_req.assert_called_once_with(b"$OUT00.")
        assert result == "OK"

    async def test_hdbt_power_on_sends_correct_command(self, async_matrix):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            result = await async_matrix.hdbt_power_on()
        mock_req.assert_called_once_with(b"PHDBTON.")
        assert result == "OK"

    async def test_hdbt_power_off_sends_correct_command(self, async_matrix):
        with patch.object(
            async_matrix, "_process_request", new_callable=AsyncMock, return_value="OK"
        ) as mock_req:
            result = await async_matrix.hdbt_power_off()
        mock_req.assert_called_once_with(b"PHDBTOFF.")
        assert result == "OK"
