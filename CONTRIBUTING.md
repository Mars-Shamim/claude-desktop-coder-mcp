# Contributing to Claude Desktop Coder MCP

Thank you for helping improve Claude Desktop Coder MCP!

## Principles
- **Zero required runtime dependencies:** Keep `codebase_mcp.py`, `cbmcp_terminal.py`, `cbmcp_hardware.py`, and `app_launcher.py` compatible with Python 3.9+ standard library only. Any third-party library (like `pyserial`) must be strictly optional with a graceful stdlib fallback.
- **Cross-platform & Windows-friendly:** Test subprocesses in `stdio` mode with `stdin=subprocess.DEVNULL` so child processes never deadlock on Windows pipes.
- **Single-file Web UI:** Keep `codebase_ui.html` self-contained (vanilla HTML/CSS/JS, no build step).

## Running Tests
```bash
python selftest.py
```
If Node.js is installed, `selftest.py` also validates the JavaScript syntax of `codebase_ui.html`.

## Pull Requests
1. Fork the repository and create a topic branch.
2. Make focused changes and add coverage in `selftest.py`.
3. Ensure `python selftest.py` passes with `0 failed`.
4. Open a pull request describing the change and test results.
