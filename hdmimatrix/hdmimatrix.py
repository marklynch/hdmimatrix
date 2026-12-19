import asyncio
import contextlib
import inspect
import logging
import re
import socket
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from enum import Enum
from types import TracebackType
from typing import TYPE_CHECKING, Any

__all__ = ["HDMIMatrix", "AsyncHDMIMatrix", "Commands", "HDMIMatrixConnectionError"]

SOCKET_RECV_BUFFER = 2048 # size of socket recieve buffer
SOCKET_TIMEOUT = 5.0
SOCKET_END_OF_DATA_TIMEOUT = 0.5 # if no data recieved assume end of message
SOCKET_READ_TIMEOUT = 2.0 # longest to wait for a whole reply
SOCKET_WELCOME_TIMEOUT = 1.0 # longest to wait for a welcome banner after connecting
# Largest reply kept. Real replies are at most a few hundred bytes; the limit
# stops a faulty or hostile device from making a read collect data without end.
MAX_RESPONSE_SIZE = 16 * 1024
SOCKET_RECEIVE_DELAY = 0.05 # delay between recieves

INPUT_COUNT = 4          # number of HDMI input ports
OUTPUT_COUNT = 4         # number of routing output ports (HDBT)
OUTPUT_POWER_COUNT = 8   # number of power-controllable output ports (4 HDBT + 4 HDMI loop)
OUTPUT_POWER_CACHE_TTL = 1.0  # seconds to cache output power status


class HDMIMatrixConnectionError(ConnectionError, RuntimeError):
    """The connection to the matrix could not be made, or was lost.

    Raised instead of returning an empty reply, which means the device gave
    no answer (as it does to most commands while powered off). It is a
    ConnectionError, so an ``except OSError`` catches it, and also a
    RuntimeError, so code written against earlier versions, which raised
    RuntimeError for these failures, keeps working.
    """


class Commands(Enum):
    POWERON = "PowerON."
    POWEROFF = "PowerOFF."
    NAME = "/*Name."
    TYPE = "/*Type."
    VERSION = "/^Version."
    STATUS = "STA."
    STATUS_VIDEO = "STA_VIDEO."
    STATUS_PHDBT = "STA_PHDBT."
    STATUS_INPUT = "STA_IN."
    STATUS_OUTPUT = "STA_OUT."
    STATUS_HDCP = "STA_HDCP."
    STATUS_DOWNSCALING = "STA_DS."
    STATUS_OUTPUT_POWER = "STA_POUT."
    ROUTE_OUTPUT = "OUT{:02d}:{:02d}."
    OUTPUT_ON = "@OUT{:02d}."
    OUTPUT_OFF = "$OUT{:02d}."
    ALL_OUTPUTS_ON = "@OUT00."
    ALL_OUTPUTS_OFF = "$OUT00."
    HDBT_POWER_ON = "PHDBTON."
    HDBT_POWER_OFF = "PHDBTOFF."


def _make_sync_command(cmd_bytes: bytes, name: str, qualname: str, doc: str) -> Callable[[Any], str]:
    """Build a synchronous method that sends a fixed command and returns the response."""
    def method(self: Any) -> str:
        response: str = self._process_request(cmd_bytes)
        return response

    method.__name__ = name
    method.__qualname__ = qualname
    method.__doc__ = doc
    return method


def _make_async_command(cmd_bytes: bytes, name: str, qualname: str, doc: str) -> Callable[[Any], Awaitable[str]]:
    """Build an asynchronous method that sends a fixed command and returns the response."""
    async def method(self: Any) -> str:
        response: str = await self._process_request(cmd_bytes)
        return response

    method.__name__ = name
    method.__qualname__ = qualname
    method.__doc__ = doc
    return method


class BaseHDMIMatrix(ABC):
    """Base class for HDMI Matrix controllers with shared functionality"""

    def __init__(self, host: str = "192.168.0.178", port: int = 4001,
                  logger: logging.Logger | None = None,
                  auto_reconnect: bool = True):
        """
        Initialize the matrix switch controller

        Args:
            host: IP address for TCP connection (default 192.168.0.178)
            port: TCP port (default 4001)
            logger: Optional logger instance
            auto_reconnect: Automatically reconnect and retry on connection
                loss (default True)
        """
        self.host = host
        self.port = port
        self.auto_reconnect = auto_reconnect
        # Set when a read did not end cleanly (no reply before the timeout, or
        # a reply cut off by it). The rest of that reply may still arrive, and
        # the protocol has no framing, so it would be read as the next
        # command's reply. The next request reconnects first to discard it.
        self._needs_fresh_connection = False

        # TODO - make this be configurable based on the matrix type
        # eg 4x4 or 8x8
        self._input_count = INPUT_COUNT
        self._output_count = OUTPUT_COUNT

        self._output_power_cache: dict[int, bool] | None = None
        self._output_power_cache_time: float = 0.0

        # Log to a logger under "hdmimatrix" unless one is passed in. The
        # library adds no handlers and sets no level: the application decides
        # what is shown, e.g. logging.getLogger("hdmimatrix").setLevel(...).
        # Routine activity (connecting, each command) logs at DEBUG.
        self.logger = logger or logging.getLogger(
            f"{__name__}.{self.__class__.__name__}"
        )

        # Why the last connect() failed, for the exception callers see.
        self._last_connect_error: str | None = None

    def _connect_failed(self, reason: str) -> bool:
        """Record why connect() failed, log it at DEBUG and return False.

        Not logged at a higher level: callers get the reason in the
        HDMIMatrixConnectionError raised by the context manager or a
        command, and an offline device would otherwise log an error on
        every attempt.
        """
        self._last_connect_error = reason
        self.logger.debug(f"Connection to {self.host}:{self.port} failed: {reason}")
        return False

    def _failed_to_connect_message(self, prefix: str) -> str:
        if self._last_connect_error:
            return f"{prefix}: {self._last_connect_error}"
        return prefix

    # Commands that can change output power: one output or all outputs on or
    # off ("@OUTnn." / "$OUTnn."), and the matrix's own power.
    _OUTPUT_POWER_PREFIXES = (b"@OUT", b"$OUT")
    _MATRIX_POWER_COMMANDS = (
        Commands.POWERON.value.encode("ascii"),
        Commands.POWEROFF.value.encode("ascii"),
    )

    def _clear_output_power_cache_for(self, request: bytes) -> None:
        """Forget the cached output power status if request can change it.

        Otherwise is_output_on() right after output_on() or output_off() could
        return the state from before the command.
        """
        if request.startswith(self._OUTPUT_POWER_PREFIXES) or request in self._MATRIX_POWER_COMMANDS:
            self._output_power_cache = None

    def _cache_output_power(self, status: dict[int, bool]) -> None:
        """Remember a fresh output power status for is_output_on().

        An empty status (no reply, e.g. from a powered-off matrix) says
        nothing about the outputs, so it is not cached.
        """
        if status:
            self._output_power_cache = status
            self._output_power_cache_time = time.monotonic()

    def _cached_output_power(self) -> dict[int, bool] | None:
        """Return the cached output power status, or None if missing or stale."""
        if self._output_power_cache is None:
            return None
        if time.monotonic() - self._output_power_cache_time > OUTPUT_POWER_CACHE_TTL:
            return None
        return self._output_power_cache

    @property
    def input_count(self) -> int:
        """Number of HDMI input ports on the matrix (read-only)."""
        return self._input_count

    @input_count.setter
    def input_count(self, value: int) -> None:
        raise RuntimeError(f"input_count is read-only — attempted to set it to {value}")

    @property
    def output_count(self) -> int:
        """Number of HDMI output ports on the matrix (read-only)."""
        return self._output_count

    @output_count.setter
    def output_count(self, value: int) -> None:
        raise RuntimeError(f"output_count is read-only — attempted to set it to {value}")

    # Declarative mapping: method name -> (docstring, Commands member).
    # __init_subclass__ auto-generates sync or async wrappers for each entry.
    _SIMPLE_COMMANDS = {
        "get_device_name":        ("Query the device name configured on the matrix.", Commands.NAME),
        "get_device_status":      ("Query the overall device status.", Commands.STATUS),
        "get_device_type":        ("Query the device model/type identifier.", Commands.TYPE),
        "get_device_version":     ("Query the firmware version of the device.", Commands.VERSION),
        "get_video_status":       ("Query the raw video routing status string.", Commands.STATUS_VIDEO),
        "get_hdbt_power_status":  ("Get HDBT power status.", Commands.STATUS_PHDBT),
        "get_input_status":       ("Get connection status of all HDMI input ports.", Commands.STATUS_INPUT),
        "get_output_status":      ("Get connection status of all HDMI output ports.", Commands.STATUS_OUTPUT),
        "get_hdcp_status":        ("Get HDCP status information.", Commands.STATUS_HDCP),
        "get_downscaling_status":    ("Get downscaling status of each output.", Commands.STATUS_DOWNSCALING),
        "get_output_power_status":   ("Get power on/off status of each output port.", Commands.STATUS_OUTPUT_POWER),
        "power_on":               ("Power on the HDMI matrix.", Commands.POWERON),
        "power_off":              ("Power off the HDMI matrix.", Commands.POWEROFF),
        "all_outputs_on":         ("Turn on all HDMI output ports.", Commands.ALL_OUTPUTS_ON),
        "all_outputs_off":        ("Turn off all HDMI output ports.", Commands.ALL_OUTPUTS_OFF),
        "hdbt_power_on":          ("Power on the HDBaseT receivers/transmitters.", Commands.HDBT_POWER_ON),
        "hdbt_power_off":         ("Power off the HDBaseT receivers/transmitters.", Commands.HDBT_POWER_OFF),
    }

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        is_async = inspect.iscoroutinefunction(cls.__dict__.get("_process_request"))
        for name, (doc, cmd) in BaseHDMIMatrix._SIMPLE_COMMANDS.items():
            if name not in cls.__dict__:
                cmd_bytes = cmd.value.encode("ascii")
                qualname = f"{cls.__qualname__}.{name}"
                make = _make_async_command if is_async else _make_sync_command
                setattr(cls, name, make(cmd_bytes, name, qualname, doc))

    def _validate_routing_params(self, input_num: int, output_num: int) -> None:
        """Validate input and output parameters for routing"""
        if not 1 <= input_num <= self.input_count:
            raise ValueError(f"Input must be between 1 and {self.input_count}")

        if not 1 <= output_num <= self.output_count:
            raise ValueError(f"Output must be between 1 and {self.output_count}")

    def _build_route_command(self, input_num: int, output_num: int) -> bytes:
        """Validate routing params and build the route command bytes."""
        self._validate_routing_params(input_num, output_num)
        return Commands.ROUTE_OUTPUT.value.format(output_num, input_num).encode("ascii")

    def _build_output_on_command(self, output: int) -> bytes:
        """Validate output param and build the output-on command bytes."""
        if not 1 <= output <= OUTPUT_POWER_COUNT:
            raise ValueError(f"Output must be between 1 and {OUTPUT_POWER_COUNT}")
        return Commands.OUTPUT_ON.value.format(output).encode("ascii")

    def _build_output_off_command(self, output: int) -> bytes:
        """Validate output param and build the output-off command bytes."""
        if not 1 <= output <= OUTPUT_POWER_COUNT:
            raise ValueError(f"Output must be between 1 and {OUTPUT_POWER_COUNT}")
        return Commands.OUTPUT_OFF.value.format(output).encode("ascii")

    def parse_input_status(self, status_response: str) -> dict[int, bool]:
        """
        Parse STA_IN response into a connection-status dictionary.

        Args:
            status_response: Raw response from get_input_status()

        Returns:
            dict: Mapping of input port number to connection state (True=connected)

        Example:
            {1: False, 2: False, 3: False, 4: True}
        """
        ports = []
        for line in status_response.strip().split('\n'):
            line = line.strip()
            if not line:
                continue
            m = re.match(r'^IN\s+([\d\s]+)$', line, re.IGNORECASE)
            if m:
                ports = [int(x) for x in m.group(1).split()]
                continue
            m = re.match(r'^LINK\s+((?:[YN]\s*)+)$', line, re.IGNORECASE)
            if m and ports:
                values = m.group(1).split()
                # strict=False: a truncated or malformed device response should
                # yield the ports it did report, not raise.
                return {p: v.upper() == 'Y' for p, v in zip(ports, values, strict=False)}
        return {}

    def parse_output_status(self, status_response: str) -> dict[int, bool]:
        """
        Parse STA_OUT response into a connection-status dictionary.

        Outputs 1-4 are HDBaseT outputs; outputs 5-8 are HDMI loop outputs.

        Args:
            status_response: Raw response from get_output_status()

        Returns:
            dict: Mapping of output port number to connection state (True=connected)

        Example:
            {1: False, 2: False, 3: True, 4: False, 5: False, 6: False, 7: True, 8: False}
        """
        ports = []
        for line in status_response.strip().split('\n'):
            line = line.strip()
            if not line:
                continue
            m = re.match(r'^OUT\s+([\d\s]+)$', line, re.IGNORECASE)
            if m:
                ports = [int(x) for x in m.group(1).split()]
                continue
            m = re.match(r'^LINK\s+((?:[YN]\s*)+)$', line, re.IGNORECASE)
            if m and ports:
                values = m.group(1).split()
                # strict=False: a truncated or malformed device response should
                # yield the ports it did report, not raise.
                return {p: v.upper() == 'Y' for p, v in zip(ports, values, strict=False)}
        return {}

    def parse_output_power_status(self, status_response: str) -> dict[int, bool]:
        """
        Parse STA_POUT response into a power-state dictionary.

        Args:
            status_response: Raw response from get_output_power_status()

        Returns:
            dict: Mapping of output port number to power state (True=on, False=off)

        Example:
            {1: True, 2: True, 3: False, 4: False, 5: False, 6: False, 7: False, 8: False}
        """
        result = {}
        for line in status_response.strip().split('\n'):
            line = line.strip()
            m = re.match(r'^Turn\s+(ON|OFF)\s+Output\s+(\d+)!', line, re.IGNORECASE)
            if m:
                result[int(m.group(2))] = m.group(1).upper() == 'ON'
        return result

    def parse_video_status(self, status_response: str) -> dict[int, int]:
        """
        Parse video status response into a routing dictionary

        Args:
            status_response: Raw response from get_video_status()

        Returns:
            dict: Mapping of output number to input number

        Example:
            {1: 1, 2: 2, 3: 1, 4: 1}  # output_number: input_number
        """
        routing = {}

        # Parse each line of the response
        for line in status_response.strip().split('\n'):
            line = line.strip()
            if not line:
                continue

            # Match pattern: "Output XX Switch To In YY!"
            match = re.search(r'Output\s+(\d+)\s+Switch\s+To\s+In\s+(\d+)!', line)
            if match:
                output_num = int(match.group(1))
                input_num = int(match.group(2))
                routing[output_num] = input_num

        return routing

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.host}:{self.port}, connected={self.is_connected})"


    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Check if connection is active"""
        ...


class HDMIMatrix(BaseHDMIMatrix):
    """Synchronous controller for AVGear (and possibly other) HDMI Matrix switches"""

    def __init__(self, host: str = "192.168.0.178", port: int = 4001,
                  logger: logging.Logger | None = None,
                  auto_reconnect: bool = True):
        super().__init__(host, port, logger, auto_reconnect)
        self.connection: socket.socket | None = None
        # Serialises commands and context-manager entry/exit across threads.
        # Re-entrant, because those call connect() and disconnect().
        self._lock = threading.RLock()
        # Open "with" blocks; the connection closes when the last one exits.
        self._context_depth = 0

    @property
    def is_connected(self) -> bool:
        """Check if synchronous connection is active"""
        return self.connection is not None

    # Connection methods
    def connect(self) -> bool:
        """Establish TCP/IP connection to the matrix switch.

        Closes any existing connection first, so calling it twice does not
        leak a socket.

        Not coordinated with commands running in other threads: to share an
        instance, use "with" blocks instead, which share one connection.
        """
        self.disconnect()
        try:
            self.connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.connection.settimeout(SOCKET_TIMEOUT)
            self.connection.connect((self.host, self.port))
            self.logger.debug(f"Connected to {self.host}:{self.port}")
            self._needs_fresh_connection = False

            # Discard any welcome banner; ignore timeout if device sends none.
            # Wait only SOCKET_WELCOME_TIMEOUT for it, as the async client does,
            # not the 5-second connect timeout.
            self.connection.settimeout(SOCKET_WELCOME_TIMEOUT)
            try:
                data = self.connection.recv(SOCKET_RECV_BUFFER)
                self.logger.debug(f"Discarding: {data!r}")
            except TimeoutError:
                pass  # No welcome data — that's fine.
            finally:
                self.connection.settimeout(SOCKET_TIMEOUT)

            return True

        except Exception as e:
            if self.connection:
                self.connection.close()
                self.connection = None
            return self._connect_failed(str(e) or type(e).__name__)

    def disconnect(self) -> None:
        """Close the connection.

        Not coordinated with commands running in other threads: to share an
        instance, use "with" blocks instead, which share one connection.
        """
        if self.connection:
            self.connection.close()
            self.connection = None
            self.logger.debug("Disconnected")

    # Simple command methods (get_device_name, power_on, etc.) are
    # auto-generated by BaseHDMIMatrix.__init_subclass__.

    if TYPE_CHECKING:
        # Declared for type checkers and editors only; the runtime versions
        # (including their docstrings) are generated from _SIMPLE_COMMANDS.
        def get_device_name(self) -> str: ...
        def get_device_status(self) -> str: ...
        def get_device_type(self) -> str: ...
        def get_device_version(self) -> str: ...
        def get_video_status(self) -> str: ...
        def get_hdbt_power_status(self) -> str: ...
        def get_input_status(self) -> str: ...
        def get_output_status(self) -> str: ...
        def get_hdcp_status(self) -> str: ...
        def get_downscaling_status(self) -> str: ...
        def get_output_power_status(self) -> str: ...
        def power_on(self) -> str: ...
        def power_off(self) -> str: ...
        def all_outputs_on(self) -> str: ...
        def all_outputs_off(self) -> str: ...
        def hdbt_power_on(self) -> str: ...
        def hdbt_power_off(self) -> str: ...

    def is_powered_on(self) -> bool:
        """Check whether the matrix is powered on.

        Sends a device name query; a non-empty response means the device is on,
        while an empty response (as returned when powered off) means it is off.
        """
        return bool(self.get_device_name())

    def is_hdbt_powered_on(self) -> bool:
        """Check whether HDBaseT power is on.

        Returns True if the response contains 'ON!', False otherwise.
        """
        return "ON!" in self.get_hdbt_power_status()

    def is_output_on(self, output_num: int) -> bool:
        """Check whether a specific output port is powered on.

        Caches the full power status for 1 second to avoid spamming the device
        when called in a loop. Commands that change output power (output_on(),
        output_off(), all_outputs_on/off(), power_on/off()) clear the cache, and
        get_output_power_status_parsed() refreshes it. Call
        get_output_power_status_parsed() directly if you always want a fresh
        value.

        Args:
            output_num: Output port number (1 to output_power_count).

        Returns:
            True if the output is on, False if off or not found.
        """
        status = self._cached_output_power()
        if status is None:
            status = self.get_output_power_status_parsed()
            self._cache_output_power(status)
        return status.get(output_num, False)

    def get_input_status_parsed(self) -> dict:
        """Get input connection status as a dict mapping port number to bool."""
        return self.parse_input_status(self.get_input_status())

    def get_output_status_parsed(self) -> dict:
        """Get output connection status as a dict mapping port number to bool."""
        return self.parse_output_status(self.get_output_status())

    def get_output_power_status_parsed(self) -> dict:
        """Get output power state as a dict mapping port number to bool.

        Always queries the device, and refreshes the cache is_output_on() uses.
        """
        status = self.parse_output_power_status(self.get_output_power_status())
        self._cache_output_power(status)
        return status

    def get_video_status_parsed(self) -> dict:
        """Get video status and return parsed routing dictionary."""
        return self.parse_video_status(self.get_video_status())

    # `input` shadows a builtin, but it is part of the public API and renaming it
    # would break callers using keyword arguments.
    def route_input_to_output(self, input: int, output: int) -> str:  # noqa: A002
        """Route an HDMI input to an HDMI output.

        Args:
            input: Input port number (1 to input_count).
            output: Output port number (1 to output_count).

        Raises:
            ValueError: If input or output is out of range.
        """
        return self._process_request(self._build_route_command(input, output))

    def output_on(self, output: int) -> str:
        """Enable a specific HDMI output port.

        Args:
            output: Output port number (1 to output_count).

        Raises:
            ValueError: If output is out of range.
        """
        return self._process_request(self._build_output_on_command(output))

    def output_off(self, output: int) -> str:
        """Disable a specific HDMI output port.

        Args:
            output: Output port number (1 to output_count).

        Raises:
            ValueError: If output is out of range.
        """
        return self._process_request(self._build_output_off_command(output))

    # Internal methods
    def _require_connection(self) -> socket.socket:
        """Return the active socket, or raise if the connection has gone away."""
        if self.connection is None:
            raise HDMIMatrixConnectionError("Not connected. Call connect() first.")
        return self.connection

    def _process_request(self, request: bytes) -> str:
        # One command at a time, so threads sharing an instance cannot
        # interleave writes or read each other's replies.
        with self._lock:
            self._clear_output_power_cache_for(request)
            return self._process_request_locked(request)

    def _process_request_locked(self, request: bytes) -> str:
        if self._needs_fresh_connection and self.is_connected:
            if self.auto_reconnect:
                self.logger.debug("Last reply was incomplete; reconnecting to discard any late data")
                self.disconnect()
            else:
                self.logger.debug(
                    "Last reply was incomplete, and auto_reconnect is off; "
                    "late data from it may be read as this command's reply"
                )
        if not self.is_connected:
            if self.auto_reconnect:
                self.logger.debug("Not connected, attempting auto-reconnect...")
                if not self.connect():
                    raise HDMIMatrixConnectionError(
                        self._failed_to_connect_message("Not connected and auto-reconnect failed")
                    )
            else:
                raise HDMIMatrixConnectionError("Not connected. Call connect() first.")

        try:
            self._require_connection().send(request)
            self.logger.debug(f'Send Command: {request!r}')
            return self._read_response()
        except (TimeoutError, OSError) as e:
            # Includes a connection the device closed while we waited for the
            # reply: _read_response raises HDMIMatrixConnectionError for that.
            self.logger.warning(f"Connection error during request: {e}")
            self.disconnect()
            if self.auto_reconnect:
                self.logger.debug("Attempting auto-reconnect...")
                if self.connect():
                    self.logger.debug("Reconnected, retrying request...")
                    try:
                        self._require_connection().send(request)
                        self.logger.debug(f'Send Command (retry): {request!r}')
                        return self._read_response()
                    except (TimeoutError, OSError) as retry_error:
                        self.disconnect()
                        raise HDMIMatrixConnectionError(
                            f"Connection lost during request: {retry_error}"
                        ) from retry_error
            raise HDMIMatrixConnectionError(f"Connection lost during request: {e}") from e

    def _read_response(self, timeout: float | None = None) -> str:
        """
        Read all available response data from the device - this uses a timeout
        based method as there is no protocol format and output can be multiple
        lines.

        Args:
            timeout: Total timeout in seconds (default SOCKET_READ_TIMEOUT)

        Returns:
            str: Complete response string, or an empty string if the device
            sent nothing before the timeout (as it does to most commands
            while powered off).

        Raises:
            HDMIMatrixConnectionError: If the device closed the connection
                before sending anything, or the read failed. These used to
                come back as an empty string, which callers could not tell
                apart from a device that gave no answer.
        """
        if timeout is None:
            timeout = SOCKET_READ_TIMEOUT
        connection = self._require_connection()
        original_timeout = connection.gettimeout()
        connection.settimeout(0.1)  # Short timeout for individual reads
        try:
            response_parts: list[str] = []
            received = 0
            ended_cleanly = False
            start_time = time.monotonic()
            last_data_time = start_time

            while (time.monotonic() - start_time) < timeout:
                try:
                    data = connection.recv(SOCKET_RECV_BUFFER)
                except TimeoutError:
                    # No data available right now
                    if response_parts and (time.monotonic() - last_data_time) > SOCKET_END_OF_DATA_TIMEOUT:
                        # We got some data but nothing new for 0.5 seconds
                        ended_cleanly = True
                        break
                    time.sleep(SOCKET_RECEIVE_DELAY)  # Small delay before next attempt
                    continue
                except OSError as e:
                    raise HDMIMatrixConnectionError(f"Read failed: {e}") from e

                if not data:
                    # recv() returns no bytes only once the device has closed
                    # the connection (no data yet raises TimeoutError).
                    if response_parts:
                        ended_cleanly = True
                        break  # A reply, then the device closed: keep the reply.
                    raise HDMIMatrixConnectionError("Connection closed by the device")
                response_parts.append(data.decode('ascii', errors='ignore'))
                last_data_time = time.monotonic()
                self.logger.debug(f"Received data chunk: {repr(data)}")
                received += len(data)
                if received >= MAX_RESPONSE_SIZE:
                    # Leaves ended_cleanly False, so the next command reconnects
                    # and discards whatever else the device is still sending.
                    self.logger.warning(
                        f"Reply exceeded {MAX_RESPONSE_SIZE} bytes; truncating it"
                    )
                    break

            if not ended_cleanly:
                # Timed out: the reply, or the rest of it, may still arrive.
                self._needs_fresh_connection = True
            complete_response = ''.join(response_parts)[:MAX_RESPONSE_SIZE].strip()
            if complete_response:
                self.logger.debug(f"Complete response: {repr(complete_response)}")
            else:
                self.logger.debug("No response received")
            return complete_response
        finally:
            # Always restore the original timeout, even if an exception occurred.
            # If the socket has failed, the caller disconnects it.
            with contextlib.suppress(OSError):
                connection.settimeout(original_timeout)

    # Context manager support
    def __enter__(self) -> "HDMIMatrix":
        """Synchronous context manager entry.

        Connects unless already connected. Overlapping "with" blocks (e.g. in
        different threads) share the connection, which closes when the last
        block exits.
        """
        with self._lock:
            if not self.is_connected and not self.connect():
                raise HDMIMatrixConnectionError(
                    self._failed_to_connect_message(f"Failed to connect to {self.host}:{self.port}")
                )
            self._context_depth += 1
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Synchronous context manager exit"""
        with self._lock:
            self._context_depth = max(0, self._context_depth - 1)
            if self._context_depth == 0:
                self.disconnect()


class AsyncHDMIMatrix(BaseHDMIMatrix):
    """Asynchronous controller for AVGear (and possibly other) HDMI Matrix switches"""

    def __init__(self, host: str = "192.168.0.178", port: int = 4001,
                  logger: logging.Logger | None = None,
                  auto_reconnect: bool = True):
        super().__init__(host, port, logger, auto_reconnect)
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        # Serialises commands and context-manager entry/exit. Created once, so
        # it keeps working across reconnects (it used to be recreated on each).
        self._lock = asyncio.Lock()
        # Open "async with" blocks; the connection closes when the last exits.
        self._context_depth = 0

    @property
    def is_connected(self) -> bool:
        """Check if async connection is active"""
        return self.writer is not None and not self.writer.is_closing()

    # Connection methods
    async def connect(self) -> bool:
        """Establish async TCP/IP connection to the matrix switch.

        Gives up after SOCKET_TIMEOUT seconds, like the synchronous client.
        Without a limit, connecting to an unreachable host can wait for the
        operating system's TCP timeout, which is about 2 minutes on Linux.

        Closes any existing connection first, so calling it twice does not
        leak one.

        Not coordinated with commands running in other tasks: to share an
        instance, use "async with" blocks instead, which share one connection.
        """
        await self.disconnect()
        try:
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=SOCKET_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return self._connect_failed(f"timed out after {SOCKET_TIMEOUT} seconds")
        except Exception as e:
            return self._connect_failed(str(e) or type(e).__name__)

        try:
            self.logger.debug(f"Async connected to {self.host}:{self.port}")
            self._needs_fresh_connection = False

            # Read any welcome data to clear the buffer
            try:
                data = await asyncio.wait_for(
                    self.reader.read(SOCKET_RECV_BUFFER),
                    timeout=SOCKET_WELCOME_TIMEOUT
                )
                self.logger.debug(f"Discarding: {data!r}")
            except asyncio.TimeoutError:
                # No welcome data, that's fine
                pass

            return True

        except Exception as e:
            # Connected, but failed while reading the banner: don't leave the
            # connection open behind a False result.
            await self.disconnect()
            return self._connect_failed(str(e) or type(e).__name__)

    async def disconnect(self) -> None:
        """Close the async connection.

        Not coordinated with commands running in other tasks: to share an
        instance, use "async with" blocks instead, which share one connection.
        """
        if self.writer:
            writer = self.writer
            # Clear the state first, so it is cleared even if closing fails.
            self.writer = None
            self.reader = None
            writer.close()
            try:
                await writer.wait_closed()
            except OSError as e:
                # Expected when the device has already dropped the connection.
                self.logger.debug(f"Error while closing the connection: {e}")
            self.logger.debug("Async disconnected")

    # Simple command methods (get_device_name, power_on, etc.) are
    # auto-generated by BaseHDMIMatrix.__init_subclass__.

    if TYPE_CHECKING:
        # Declared for type checkers and editors only; the runtime versions
        # (including their docstrings) are generated from _SIMPLE_COMMANDS.
        async def get_device_name(self) -> str: ...
        async def get_device_status(self) -> str: ...
        async def get_device_type(self) -> str: ...
        async def get_device_version(self) -> str: ...
        async def get_video_status(self) -> str: ...
        async def get_hdbt_power_status(self) -> str: ...
        async def get_input_status(self) -> str: ...
        async def get_output_status(self) -> str: ...
        async def get_hdcp_status(self) -> str: ...
        async def get_downscaling_status(self) -> str: ...
        async def get_output_power_status(self) -> str: ...
        async def power_on(self) -> str: ...
        async def power_off(self) -> str: ...
        async def all_outputs_on(self) -> str: ...
        async def all_outputs_off(self) -> str: ...
        async def hdbt_power_on(self) -> str: ...
        async def hdbt_power_off(self) -> str: ...

    async def is_powered_on(self) -> bool:
        """Check whether the matrix is powered on.

        Sends a device name query; a non-empty response means the device is on,
        while an empty response (as returned when powered off) means it is off.
        """
        return bool(await self.get_device_name())

    async def is_hdbt_powered_on(self) -> bool:
        """Check whether HDBaseT power is on.

        Returns True if the response contains 'ON!', False otherwise.
        """
        return "ON!" in await self.get_hdbt_power_status()

    async def is_output_on(self, output_num: int) -> bool:
        """Check whether a specific output port is powered on.

        Caches the full power status for 1 second to avoid spamming the device
        when called in a loop. Commands that change output power (output_on(),
        output_off(), all_outputs_on/off(), power_on/off()) clear the cache, and
        get_output_power_status_parsed() refreshes it. Call
        get_output_power_status_parsed() directly if you always want a fresh
        value.

        Args:
            output_num: Output port number (1 to output_power_count).

        Returns:
            True if the output is on, False if off or not found.
        """
        status = self._cached_output_power()
        if status is None:
            status = await self.get_output_power_status_parsed()
            self._cache_output_power(status)
        return status.get(output_num, False)

    async def get_input_status_parsed(self) -> dict:
        """Get input connection status as a dict mapping port number to bool."""
        return self.parse_input_status(await self.get_input_status())

    async def get_output_status_parsed(self) -> dict:
        """Get output connection status as a dict mapping port number to bool."""
        return self.parse_output_status(await self.get_output_status())

    async def get_output_power_status_parsed(self) -> dict:
        """Get output power state as a dict mapping port number to bool.

        Always queries the device, and refreshes the cache is_output_on() uses.
        """
        status = self.parse_output_power_status(await self.get_output_power_status())
        self._cache_output_power(status)
        return status

    async def get_video_status_parsed(self) -> dict:
        """Get video status and return parsed routing dictionary."""
        return self.parse_video_status(await self.get_video_status())

    # `input` shadows a builtin, but it is part of the public API and renaming it
    # would break callers using keyword arguments.
    async def route_input_to_output(self, input: int, output: int) -> str:  # noqa: A002
        """Route an HDMI input to an HDMI output.

        Args:
            input: Input port number (1 to input_count).
            output: Output port number (1 to output_count).

        Raises:
            ValueError: If input or output is out of range.
        """
        return await self._process_request(self._build_route_command(input, output))

    async def output_on(self, output: int) -> str:
        """Enable a specific HDMI output port.

        Args:
            output: Output port number (1 to output_count).

        Raises:
            ValueError: If output is out of range.
        """
        return await self._process_request(self._build_output_on_command(output))

    async def output_off(self, output: int) -> str:
        """Disable a specific HDMI output port.

        Args:
            output: Output port number (1 to output_count).

        Raises:
            ValueError: If output is out of range.
        """
        return await self._process_request(self._build_output_off_command(output))

    # Internal methods
    def _require_writer(self) -> asyncio.StreamWriter:
        """Return the active stream writer, or raise if the connection has gone away."""
        if self.writer is None:
            raise HDMIMatrixConnectionError("Not connected. Call connect() first.")
        return self.writer

    async def _process_request(self, request: bytes) -> str:
        # One command at a time, including any reconnect it needs, so tasks
        # sharing an instance cannot interleave writes, read each other's
        # replies, or close a connection another task just opened.
        async with self._lock:
            self._clear_output_power_cache_for(request)
            return await self._process_request_locked(request)

    async def _process_request_locked(self, request: bytes) -> str:
        if self._needs_fresh_connection and self.is_connected:
            if self.auto_reconnect:
                self.logger.debug("Last reply was incomplete; reconnecting to discard any late data")
                await self.disconnect()
            else:
                self.logger.debug(
                    "Last reply was incomplete, and auto_reconnect is off; "
                    "late data from it may be read as this command's reply"
                )
        if not self.is_connected:
            if self.auto_reconnect:
                self.logger.debug("Not connected, attempting auto-reconnect...")
                if not await self.connect():
                    raise HDMIMatrixConnectionError(
                        self._failed_to_connect_message("Not connected and auto-reconnect failed")
                    )
            else:
                raise HDMIMatrixConnectionError("Not connected. Call connect() first.")

        try:
            writer = self._require_writer()
            writer.write(request)
            await writer.drain()
            self.logger.debug(f'Send Command: {request!r}')
            return await self._read_response()
        except (OSError, asyncio.TimeoutError) as e:
            # Includes a connection the device closed while we waited for
            # the reply: _read_response raises HDMIMatrixConnectionError.
            self.logger.warning(f"Connection error during request: {e}")
            await self.disconnect()
            if self.auto_reconnect:
                self.logger.debug("Attempting auto-reconnect...")
                if await self.connect():
                    self.logger.debug("Reconnected, retrying request...")
                    try:
                        writer = self._require_writer()
                        writer.write(request)
                        await writer.drain()
                        self.logger.debug(f'Send Command (retry): {request!r}')
                        return await self._read_response()
                    except (OSError, asyncio.TimeoutError) as retry_error:
                        await self.disconnect()
                        raise HDMIMatrixConnectionError(
                            f"Connection lost during request: {retry_error}"
                        ) from retry_error
            raise HDMIMatrixConnectionError(
                f"Connection lost during request: {e}"
            ) from e

    async def _read_response(self, timeout: float | None = None) -> str:
        """
        Read all available response data from the device asynchronously

        Args:
            timeout: Total timeout in seconds (default SOCKET_READ_TIMEOUT)

        Returns:
            str: Complete response string, or an empty string if the device
            sent nothing before the timeout (as it does to most commands
            while powered off).

        Raises:
            HDMIMatrixConnectionError: If the device closed the connection
                before sending anything, or the read failed. These used to
                come back as an empty string, which callers could not tell
                apart from a device that gave no answer.
        """
        if self.reader is None:
            raise HDMIMatrixConnectionError("Not connected. Call connect() first.")
        reader = self.reader
        if timeout is None:
            timeout = SOCKET_READ_TIMEOUT

        response_parts: list[str] = []
        received = 0
        ended_cleanly = False
        loop = asyncio.get_running_loop()
        start_time = loop.time()
        last_data_time = start_time

        while (loop.time() - start_time) < timeout:
            try:
                # Try to read data with a short timeout
                data = await asyncio.wait_for(
                    reader.read(SOCKET_RECV_BUFFER),
                    timeout=0.1
                )
            except asyncio.TimeoutError:
                # No data available right now
                if response_parts and (loop.time() - last_data_time) > SOCKET_END_OF_DATA_TIMEOUT:
                    # We got some data but nothing new for 0.5 seconds
                    ended_cleanly = True
                    break
                await asyncio.sleep(SOCKET_RECEIVE_DELAY)  # Small delay before next attempt
                continue
            except OSError as e:
                raise HDMIMatrixConnectionError(f"Read failed: {e}") from e

            if not data:
                # read() returns no bytes only once the device has closed the
                # connection (no data yet times out instead).
                if response_parts:
                    ended_cleanly = True
                    break  # A reply, then the device closed: keep the reply.
                raise HDMIMatrixConnectionError("Connection closed by the device")
            response_parts.append(data.decode('ascii', errors='ignore'))
            last_data_time = loop.time()
            self.logger.debug(f"Received data chunk: {repr(data)}")
            received += len(data)
            if received >= MAX_RESPONSE_SIZE:
                # Leaves ended_cleanly False, so the next command reconnects
                # and discards whatever else the device is still sending.
                self.logger.warning(f"Reply exceeded {MAX_RESPONSE_SIZE} bytes; truncating it")
                break

        if not ended_cleanly:
            # Timed out: the reply, or the rest of it, may still arrive.
            self._needs_fresh_connection = True
        complete_response = ''.join(response_parts)[:MAX_RESPONSE_SIZE].strip()
        if complete_response:
            self.logger.debug(f"Complete response: {repr(complete_response)}")
        else:
            self.logger.debug("No response received")
        return complete_response

    # Async context manager support
    async def __aenter__(self) -> "AsyncHDMIMatrix":
        """Async context manager entry.

        Connects unless already connected. Overlapping "async with" blocks
        (e.g. in different tasks) share the connection, which closes when the
        last block exits.
        """
        async with self._lock:
            if not self.is_connected and not await self.connect():
                raise HDMIMatrixConnectionError(
                    self._failed_to_connect_message(f"Failed to connect to {self.host}:{self.port}")
                )
            self._context_depth += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Async context manager exit"""
        async with self._lock:
            self._context_depth = max(0, self._context_depth - 1)
            if self._context_depth == 0:
                await self.disconnect()
