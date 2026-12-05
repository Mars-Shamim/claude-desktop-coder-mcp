# Security Policy

## Supported Versions
Only the latest release / `main` branch is supported with security updates.

## Operational Security Notes
- **Local Binding:** By default, HTTP and UI servers bind to `127.0.0.1` and require a randomly generated bearer token stored in `~/.codebase_mcp/config.json`.
- **Shell Execution:** Shell and terminal tools execute commands as the current OS user. Use `--read-only` or `--no-shell` whenever exposing the server over a tunnel or connecting untrusted clients.
- **Path Sandboxing:** File tools reject paths outside registered project directories unless `--unrestricted` is explicitly passed.

## Reporting a Vulnerability
Please do **not** open a public GitHub issue for security vulnerabilities (such as auth bypasses or path-traversal flaws). Instead, contact the repository maintainer privately via GitHub Security Advisories or email listed on the maintainer's GitHub profile with reproduction steps.
