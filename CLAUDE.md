# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run all tests
python3 -m pytest tests/

# Run a single test file
python3 -m pytest tests/test_sync.py

# Run a single test
python3 -m pytest tests/test_sync.py::TestConnect::test_connect_success

# Run tests with coverage
python3 -m pytest tests/ --cov=hdmimatrix --cov-report=term-missing

# Lint
ruff check hdmimatrix/ tests/

# Type check
mypy hdmimatrix/

# Build for PyPI
python3 -m build
python3 -m twine upload dist/*          # real upload
python3 -m twine upload --repository testpypi dist/*  # test upload
```

## Architecture

All code lives in a single module: `hdmimatrix/hdmimatrix.py`.

### Class hierarchy

```
BaseHDMIMatrix (ABC)
├── HDMIMatrix        — synchronous, uses socket
└── AsyncHDMIMatrix   — asynchronous, uses asyncio streams
```

`BaseHDMIMatrix` holds all shared logic: validation helpers (`_validate_routing_params`, `_build_route_command`, etc.), video status parsing (`parse_video_status`), and the `Commands` enum with all wire protocol strings.

### Auto-generated methods

The `_SIMPLE_COMMANDS` dict in `BaseHDMIMatrix` maps method names to `(docstring, Commands member)` pairs. `__init_subclass__` inspects each concrete subclass and auto-generates either sync or async wrappers for any name not already defined in that subclass. This means methods like `get_device_name`, `power_on`, `get_video_status`, etc. are not written explicitly in `HDMIMatrix` or `AsyncHDMIMatrix` — they are generated at class definition time. Only methods that need extra logic (e.g. `route_input_to_output`, `get_video_status_parsed`) are defined explicitly.

### Protocol

The device speaks a simple ASCII line protocol over TCP (default port 4001). Commands end with `.` (e.g. `STA_VIDEO.`, `OUT01:02.`). Responses are multi-line with no framing delimiter, so `_read_response` collects chunks until a 0.5 s idle gap (`SOCKET_END_OF_DATA_TIMEOUT`) or the 2 s total timeout.

A powered-off matrix answers most commands with silence, so `_read_response` returns `""` only for "nothing arrived before the timeout". A connection the device closed or a failed read raises `HDMIMatrixConnectionError` (a `ConnectionError` and a `RuntimeError`); `_process_request` catches it as an `OSError`, reconnects and retries the request once. `tests/test_connection_loss.py` checks this against a real local TCP server.

A read that ends by timing out (no reply, or one cut off by `SOCKET_READ_TIMEOUT`) sets `_needs_fresh_connection`, because the rest of the reply may still arrive and would be read as the next command's. The next `_process_request` disconnects first (if `auto_reconnect` is on), and the usual reconnect path opens a fresh connection. `tests/test_stray_replies.py` covers this. A read also stops at `MAX_RESPONSE_SIZE` without ending cleanly, so the same reconnect discards the rest (`tests/test_limits.py`). Logging: the library adds no handlers and sets no levels (only a `NullHandler` on the `hdmimatrix` logger, in `__init__.py`). Log routine activity at DEBUG; don't log errors that are also raised to the caller (put the reason in the exception instead, as `_connect_failed` does), so an offline device doesn't spam the application's log.

Concurrency: each client has one lock for its lifetime (`asyncio.Lock` / `threading.RLock` in `self._lock`). `_process_request` takes it and calls `_process_request_locked`, so a command and any reconnect it needs run as one unit; the context-manager entry and exit take it too and count open blocks (`_context_depth`), connecting on the first and disconnecting on the last. `connect()` and `disconnect()` don't take the lock, because they are called with it held (the async lock isn't re-entrant). `tests/test_concurrent_use.py` covers this. `tests/conftest.py` has `ScriptedServer`, a real local TCP server that can answer, close, reset, reply late, reply slowly or flood per connection, with or without a welcome banner; tests patch `SOCKET_READ_TIMEOUT` and `SOCKET_END_OF_DATA_TIMEOUT` to keep it fast.

### Tests

Tests are fully mock-based (no real device needed). `tests/conftest.py` provides shared fixtures:
- `sync_matrix` / `async_matrix` — unconnected instances
- `connected_sync_matrix` / `connected_async_matrix` — instances with a mocked socket/stream, pre-connected, with `recv`/`read` reset to raise timeout so each test can configure its own response chunks

Use `make_recv_side_effect(chunks)` (sync) or `make_async_read_side_effect(chunks)` (async) from conftest to simulate multi-chunk device responses.

`asyncio_mode = "auto"` is set in `pyproject.toml`, so async test functions work without explicit `@pytest.mark.asyncio`.
