# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
## [Unreleased]
### Added
### Changed
### Removed
### Fixed
### Deprecated
### Security

## [0.10.0] - 2026-12-20
### Added
- Tested on Python 3.14 and 3.15. The package now lists each supported Python version on PyPI
- Tests for the remaining untested failure paths: the async client failing to connect after the connection opens, the sync client getting a reply just before the device closes the connection, and the sync client with `auto_reconnect` off after a reply was cut short
### Changed
- Lint, type checking and the release build run on Python 3.14, the version Home Assistant uses
- Set pytest-asyncio's `asyncio_default_fixture_loop_scope` to `function`, which stops a warning on every test run
- Timeouts are caught as the built-in `TimeoutError`. Since Python 3.11 `asyncio.TimeoutError` is the same class, so this changes nothing
### Removed
- Support for Python 3.10, which reached end of life on 2026-10-01. The package now needs Python 3.11 or later. pip keeps 0.9.1 on Python 3.10
- The unused `timeout` parameter of the internal `_read_response()`. Reads always wait at most `SOCKET_READ_TIMEOUT`, as before


## [0.9.1] - 2026-12-19
### Fixed
- The synchronous client waited up to 5 seconds for a welcome banner when connecting to
  a device that sends none. It now waits 1 second (`SOCKET_WELCOME_TIMEOUT`), as the
  async client does.
- A reply is now capped at 16 KiB (`MAX_RESPONSE_SIZE`). A faulty device that kept
  sending could make a read collect data for the whole read timeout; the read now stops
  at the cap, and the next command reconnects to discard the rest.
- Replaced `asyncio.iscoroutinefunction`, which is deprecated in Python 3.14 and due to
  be removed in 3.16, with `inspect.iscoroutinefunction`.


## [0.9.0] - 2026-12-19
### Added
- `SOCKET_READ_TIMEOUT` (2 seconds): the longest to wait for a whole reply. It was
  hard-coded.
### Changed
- The library no longer configures logging. It used to set its logger to `INFO` and
  attach its own console handler, so every connect and disconnect was printed, and
  in applications such as Home Assistant some lines appeared twice. It now adds only
  a `NullHandler`, as libraries should: nothing is printed unless the application
  sets up logging (e.g. `logging.basicConfig()`, or
  `logging.getLogger("hdmimatrix").setLevel(logging.DEBUG)`).
- Routine activity (connecting, disconnecting, reconnecting, each command) now logs
  at `DEBUG` instead of `INFO`. A failed connection logs at `DEBUG` instead of
  `ERROR`, because the caller already gets it as an error: an offline device no
  longer logs an error on every attempt. A dropped connection that a retry
  recovers from still logs a warning.
- The `HDMIMatrixConnectionError` raised when connecting fails now says why, e.g.
  "Failed to connect to 192.168.0.178:4001: [Errno 61] Connection refused", instead
  of only "Failed to connect".
### Fixed
- `is_output_on()` could return an output's state from before a command that changed
  it: `output_on()`, `output_off()`, `all_outputs_on()`/`all_outputs_off()` and
  `power_on()`/`power_off()` didn't clear its 1-second cache, so switching an output
  off and on again within a second reported it as still off. Those commands now clear
  the cache, and `get_output_power_status_parsed()` refreshes it. An empty reply (from
  a powered-off matrix) is no longer cached.
- The output power cache, and the synchronous client's read timing, now use a
  monotonic clock (`time.monotonic()`), so a change to the system clock (e.g. an NTP
  correction) can't stretch or cut short the cache or a read.
- One instance can now be shared between asyncio tasks (or, for `HDMIMatrix`, threads):
  - Overlapping `with` / `async with` blocks share one connection, which closes when
    the last block exits. A second block used to replace the first block's
    connection, so the first could read the wrong reply or nothing.
  - Commands run one at a time, under a lock that lasts as long as the instance. The
    async lock used to be recreated on every connect, so it protected nothing across
    a reconnect, and two commands could both reconnect at once.
  - `connect()` closes any existing connection first, instead of abandoning it to the
    garbage collector. The async `connect()` also no longer leaves a connection open
    when it fails while reading the welcome banner.
- A reply that arrived after the read timeout, or was cut off by it, was read as the
  next command's reply (e.g. `get_device_type()` returning the device name). After a
  read that times out, the next command now reconnects first, which discards anything
  still to arrive. This costs a reconnect only after a timeout. With
  `auto_reconnect=False` the connection is kept, so the problem can still happen.
- `AsyncHDMIMatrix.connect()` now gives up after `SOCKET_TIMEOUT` (5 seconds), like the
  synchronous client. Connecting to an unreachable host could wait for the operating
  system's TCP timeout, about 2 minutes on Linux, and the `async with` block waited with it.
### Security
- The release workflow's GitHub Actions are pinned to commit SHAs, so a moved tag or
  branch can't change what runs. That includes the PyPI publish action, which was on
  its moving `release/v1` branch and runs with the token that can publish the package.
- A release run no longer restores the pip cache, which is shared with ordinary
  branch runs.
- Dependabot opens a monthly PR to update the pinned actions.


## [0.8.0] - 2026-12-18
### Added
- `HDMIMatrixConnectionError`, raised when the connection cannot be made or is lost.
  It subclasses both `ConnectionError` (so `except OSError` catches it) and
  `RuntimeError` (so code written for earlier versions, which raised `RuntimeError`
  for these failures, keeps working).
### Changed
- Connection failures that raised `RuntimeError` ("Not connected", "Connection
  lost during request", "Failed to connect") now raise `HDMIMatrixConnectionError`.
### Fixed
- A connection the device closed or reset while a reply was awaited came back as an
  empty reply, which looks exactly like a powered-off matrix, so `is_powered_on()`
  returned `False` after a network glitch. The request is now retried once on a
  fresh connection, and raises `HDMIMatrixConnectionError` if that fails too. An
  empty reply now only ever means the device sent nothing before the timeout.
- Read errors now trigger the reconnect-and-retry that only write errors used to.
- The synchronous client no longer waits out the full read timeout after the
  device closes the connection.
- `AsyncHDMIMatrix.disconnect()` no longer fails, or leaves the connection marked
  open, when closing a connection the device has already dropped.
### Removed


## [0.7.0] - 2026-07-25
### Added
- GitHub Actions CI (tests on Python 3.10–3.13, lint, type check) and an automated
  PyPI release workflow triggered by pushing a `v*` tag.
- The package version is now derived from the git tag by `setuptools-scm`, so it no
  longer needs to be maintained by hand in `pyproject.toml`.
### Changed
- Minimum supported Python is now 3.10 (was 3.9). Python 3.9 reached end of life in
  October 2025.
- The package is now fully type annotated and passes `mypy` cleanly. The
  auto-generated command methods (`get_device_name()`, `power_on()`, …) are declared
  for type checkers, so editors offer completion and type checking for them.
- `parse_video_status()`, `parse_input_status()`, `parse_output_status()` and
  `parse_output_power_status()` now declare precise return types (`dict[int, int]` /
  `dict[int, bool]`) instead of a bare `dict`.
### Fixed
- `build-system.requires` now asks for `setuptools>=77`, which the PEP 639 `license`
  and `license-files` fields need. The previous floor of 61 would fail metadata
  generation.
### Removed
- Dropped support for Python 3.9.


## [0.6.0] - 2026-03-03
### Added
- Added `get_output_power_status()` — queries the power on/off state of each output port (`STA_POUT.`).
- Added `get_output_power_status_parsed()` — parses the `STA_POUT.` response into a `{port: bool}` dict.
- Added `is_output_on(output_num)` — returns `True` if a specific output is powered on, with a 1-second cache to avoid spamming the device.
- Added module-level constants `INPUT_COUNT`, `OUTPUT_COUNT`, and `OUTPUT_POWER_COUNT` for port range definitions.
### Changed
- `output_on()` and `output_off()` now accept outputs 1–8 (previously 1–4), covering both HDBaseT (1–4) and HDMI loop (5–8) outputs.

## [0.5.0] - 2026-03-02
### Added
- Added `is_hdbt_powered_on()` — returns `True` if HDBaseT power is currently on.

## [0.4.0] - 2026-03-02
### Added
- Added `get_input_status_parsed()` — parses `STA_IN.` response into `{port: bool}` dict.
- Added `get_output_status_parsed()` — parses `STA_OUT.` response into `{port: bool}` dict.
- Added `all_outputs_on()` / `all_outputs_off()` — enable/disable all output ports at once (`@OUT00.` / `$OUT00.`).
- Added `hdbt_power_on()` / `hdbt_power_off()` — power the HDBaseT receivers on/off (`PHDBTON.` / `PHDBTOFF.`).

## [0.3.0] - 2026-03-01
### Added
- Added `is_powered_on()` helper function.

## [0.2.0] - 2026-02-25
### Added
- Added autoreconnect functionality
- Added docstrings to all public methods that were missing them
- Explicit __all__: Added __all__ = ["HDMIMatrix", "AsyncHDMIMatrix", "Commands"]

### Changed
- Use `logging.INFO` instead of `'INFO'` string when setting loglevel
- Cleanup extra whitespace in file
- Refactored `HDMIMatrix` and `AsyncHDMIMatrix` to reduce duplicated code
- Import organization: Reorganized imports in alphabetical order for better maintainability
- Logging improvements: Added guard to prevent duplicate log handlers when multiple instances share the same logger
- Socket timeout handling: Wrapped welcome banner reception in try-except to gracefully handle devices that don't send one
- Error handling in _read_response: Improved exception handling with proper socket timeout restoration using a finally block to ensure cleanup even when errors occur
- Async event loop: Replaced deprecated asyncio.get_event_loop() with asyncio.get_running_loop() for better async context handling


## [0.1.0] - 2026-02-08
### Added
- `__repr__` method on base class for easier debugging (e.g. `HDMIMatrix(192.168.0.178:4001, connected=True)`).
- Added examples to the examples folder
- Added tests for the whole library

### Fixed
- Socket not cleaned up on failed connection — `connect()` now closes and nullifies the socket in the error path, preventing `is_connected` from incorrectly returning `True` after a connection failure.
- Added dev tools dependencies and configuration to `pyproject.toml`


## [0.0.6] - 2025-10-13
### Added
- Support for `get_hdcp_status()` and `get_downscaling_status()` commands.

## [0.0.5] - 2025-10-13
### Added
- Support for `output_on` and `output_off` commands.

## [0.0.4] - 2025-10-11
### Added
- Support for `get_hdbt_power_status` and `get_input_status` and `get_output_status` commands.
- Added documenation manuals for reference.

## [0.0.3] - 2025-08-09
### Added
- Support for `get_video_status` and `get_video_status_parsed` to show the routing matrix

## [0.0.2] - 2025-08-08
### Added
- Support for async methods to support homeassistant

## [0.0.1] - 2025-08-06
### Added
- Basic functionality working - poweron/off, switch input/output and get status, version and name