#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CodebaseMCP - a local, dependency-free MCP server that gives any MCP-capable AI client
(Claude Desktop / Claude Code, Codex, Gemini CLI, ChatGPT connectors, Cursor, ...):

  * a persistent, searchable index of your whole codebase (SQLite FTS5 + symbol table),
    so the AI can find the right code without loading everything into its context window
  * Claude-Code-style tools: read / write / edit / patch files, run shell commands,
    background processes, undo of every change
  * long-term project memory (notes) shared by every AI client you connect

Requirements: Python 3.9+ (standard library only).  Transports: stdio and HTTP
(streamable HTTP at /mcp, legacy SSE at /sse).

    python codebase_mcp.py --project /path/to/repo                 # stdio (Claude Desktop, Codex, Gemini CLI ...)
    python codebase_mcp.py --transport http --project /path/to/repo # HTTP on 127.0.0.1:8765
"""
from __future__ import annotations

import argparse
import ast
import atexit
import base64
import concurrent.futures
import difflib
import functools
import html
import json
import locale
import os
import platform
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
import warnings
import webbrowser
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)))
import cbmcp_terminal  # noqa: E402  (interactive terminal sessions)
import cbmcp_hardware  # noqa: E402  (serial monitors / embedded toolchain detection)

# Indexed source files may contain invalid escape sequences etc.; ast.parse would spam stderr with warnings.
warnings.filterwarnings("ignore", category=SyntaxWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

VERSION = "1.0.0"
SERVER_NAME = "codebase-mcp"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]

HOME = Path(os.environ.get("CBMCP_HOME") or (Path.home() / ".codebase_mcp"))
CFG = {
    "read_only": False,      # block write + shell tools
    "no_shell": False,       # block shell tools
    "unrestricted": False,   # allow file tools anywhere on the PC (default: registered projects only)
    "watch_interval": 20,    # seconds between incremental re-scans (0 = off)
    "max_file_kb": 1024,     # files larger than this are not indexed
    "token": "",             # bearer token for HTTP transport
}


def log(*a):
    print("[codebase-mcp]", *a, file=sys.stderr, flush=True)


class ToolError(Exception):
    """Raised by tools for expected, user-facing errors."""


# ----------------------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------------------
SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY, root TEXT NOT NULL, added REAL);
CREATE TABLE IF NOT EXISTS files(
  project TEXT, path TEXT, mtime_ns INTEGER, size INTEGER, lang TEXT, lines INTEGER,
  PRIMARY KEY(project, path));
CREATE TABLE IF NOT EXISTS symbols(
  id INTEGER PRIMARY KEY, project TEXT, path TEXT, name TEXT, kind TEXT,
  line INTEGER, end_line INTEGER, parent TEXT, signature TEXT, doc TEXT);
CREATE INDEX IF NOT EXISTS sym_name ON symbols(project, name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS sym_path ON symbols(project, path);
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY, project TEXT NOT NULL, path TEXT NOT NULL,
  start_line INTEGER, end_line INTEGER, content TEXT, terms TEXT, pathterms TEXT);
CREATE INDEX IF NOT EXISTS chunks_pp ON chunks(project, path);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  content, terms, pathterms, content='chunks', content_rowid='id',
  tokenize="unicode61 tokenchars '_'");
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, content, terms, pathterms)
  VALUES (new.id, new.content, new.terms, new.pathterms);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, content, terms, pathterms)
  VALUES ('delete', old.id, old.content, old.terms, old.pathterms);
END;
CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY, project TEXT NOT NULL DEFAULT '', kind TEXT, title TEXT, body TEXT,
  tags TEXT, path TEXT, pinned INTEGER DEFAULT 0, created REAL, updated REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
  title, body, tags, path, content='notes', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
  INSERT INTO notes_fts(rowid, title, body, tags, path) VALUES (new.id, new.title, new.body, new.tags, new.path);
END;
CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
  INSERT INTO notes_fts(notes_fts, rowid, title, body, tags, path)
  VALUES ('delete', old.id, old.title, old.body, old.tags, old.path);
END;
CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
  INSERT INTO notes_fts(notes_fts, rowid, title, body, tags, path)
  VALUES ('delete', old.id, old.title, old.body, old.tags, old.path);
  INSERT INTO notes_fts(rowid, title, body, tags, path) VALUES (new.id, new.title, new.body, new.tags, new.path);
END;
CREATE TABLE IF NOT EXISTS history(
  id INTEGER PRIMARY KEY, ts REAL, project TEXT, action TEXT, abspath TEXT,
  backup TEXT, meta TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY, project TEXT NOT NULL, title TEXT, status TEXT DEFAULT 'todo', detail TEXT,
  parent_id INTEGER, pos INTEGER DEFAULT 0, agent TEXT, created REAL, updated REAL);
CREATE INDEX IF NOT EXISTS tasks_proj ON tasks(project, status);
CREATE TABLE IF NOT EXISTS checkpoints(
  id INTEGER PRIMARY KEY, project TEXT NOT NULL, ts REAL, agent TEXT, kind TEXT, summary TEXT, state TEXT,
  next_steps TEXT, thinking TEXT, files TEXT, decisions TEXT, blockers TEXT);
CREATE INDEX IF NOT EXISTS cp_proj ON checkpoints(project, id);
CREATE TABLE IF NOT EXISTS activity(
  id INTEGER PRIMARY KEY, project TEXT, ts REAL, source TEXT, tool TEXT, summary TEXT);
CREATE INDEX IF NOT EXISTS act_proj ON activity(project, id);
CREATE TABLE IF NOT EXISTS note_rev(
  id INTEGER PRIMARY KEY, note_id INTEGER, ts REAL, title TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS note_rev_n ON note_rev(note_id, id);
"""

_db = None
DB_LOCK = threading.RLock()


def db() -> sqlite3.Connection:
    global _db
    with DB_LOCK:
        if _db is None:
            HOME.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(str(HOME / "index.db"), check_same_thread=False,
                                isolation_level=None, timeout=60)
            c.row_factory = sqlite3.Row
            c.executescript(SCHEMA)
            _db = c
        return _db


def q(sql, params=()):
    with DB_LOCK:
        return db().execute(sql, params).fetchall()


def x(sql, params=()):
    with DB_LOCK:
        return db().execute(sql, params)


# ----------------------------------------------------------------------------------------
# Generic helpers
# ----------------------------------------------------------------------------------------
def s_arg(a, k, default=""):
    v = a.get(k)
    return default if v is None else str(v)


def i_arg(a, k, default, lo=0, hi=10 ** 9):
    v = a.get(k)
    if v is None or v == "":
        return default
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ToolError(f"'{k}' must be an integer")
    return max(lo, min(hi, v))


def b_arg(a, k, default=False):
    v = a.get(k)
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y")
    return bool(v)


def clip(text: str, limit=60000, hint="narrow the request (line range, query or glob) to see more"):
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars - {hint}]"


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def norm(p) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def within(child, parent) -> bool:
    c, p = norm(child), norm(parent)
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


def rel_of(root, p) -> str:
    try:
        return os.path.relpath(os.path.realpath(str(p)), os.path.realpath(str(root))).replace(os.sep, "/")
    except ValueError:
        return str(p)


def ago(ts):
    if not ts:
        return "never"
    d = time.time() - ts
    if d < 90:
        return f"{int(d)}s ago"
    if d < 5400:
        return f"{int(d / 60)}m ago"
    return f"{d / 3600:.1f}h ago"


def lines_of(text: str):
    ls = text.split("\n")
    if ls and ls[-1] == "":
        ls.pop()
    return ls


_CAMEL1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_NONWORD = re.compile(r"[\W_]+")


@functools.lru_cache(maxsize=300000)
def _split_ident_cached(s: str):
    s = _CAMEL1.sub(r"\1 \2", s)
    s = _CAMEL2.sub(r"\1 \2", s)
    return tuple(p.lower() for p in _NONWORD.split(s) if len(p) > 1)


def split_ident(s: str):
    return list(_split_ident_cached(s))


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")


def terms_for(text: str) -> str:
    seen, out = set(), []
    for ident in _IDENT.findall(text):
        if ident in seen:
            continue
        seen.add(ident)
        subs = _split_ident_cached(ident)
        if len(subs) > 1:
            out.extend(subs)
        if len(out) > 800:
            break
    return " ".join(dict.fromkeys(out))


def glob_to_regex(pat: str):
    pat = pat.replace("\\", "/")
    anywhere = "/" not in pat
    i, out = 0, []
    while i < len(pat):
        c = pat[i]
        if c == "*":
            if pat[i:i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pat[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{":
            j = pat.find("}", i)
            if j > i:
                out.append("(?:" + "|".join(re.escape(p) for p in pat[i + 1:j].split(",")) + ")")
                i = j + 1
                continue
            out.append(re.escape(c))
        else:
            out.append(re.escape(c))
        i += 1
    body = "".join(out)
    return re.compile(("(?:^|.*/)" if anywhere else "^") + body + "$", re.I)


_glob_cache = {}


def glob_match(pat: str, rel: str) -> bool:
    rx = _glob_cache.get(pat)
    if rx is None:
        rx = _glob_cache[pat] = glob_to_regex(pat)
    return bool(rx.match(rel))


# ----------------------------------------------------------------------------------------
# Projects, path safety
# ----------------------------------------------------------------------------------------
ACTIVE = {"name": None}


def get_projects() -> dict:
    return {r["name"]: r["root"] for r in q("SELECT name, root FROM projects ORDER BY name")}


def pick_project(name=None):
    projs = get_projects()
    if not projs:
        raise ToolError("No project registered yet. Call project_add with the absolute path of the codebase folder first.")
    if name:
        for n, r in projs.items():
            if n == name or n.lower() == str(name).lower():
                ACTIVE["name"] = n
                return n, Path(r)
        raise ToolError(f"Unknown project '{name}'. Registered: {', '.join(projs)}")
    if len(projs) == 1:
        n, r = next(iter(projs.items()))
        return n, Path(r)
    if ACTIVE["name"] in projs:
        return ACTIVE["name"], Path(projs[ACTIVE["name"]])
    cwd = Path.cwd()
    for n, r in projs.items():
        if within(cwd, r):
            return n, Path(r)
    raise ToolError(f"Several projects are registered; pass `project`. Registered: {', '.join(projs)}")


def soft_project(a):
    """Like pick_project, but falls back to the home folder when running unrestricted without projects."""
    try:
        return pick_project(a.get("project"))
    except ToolError:
        if CFG["unrestricted"] and not get_projects():
            return None, Path.home()
        raise


def resolve(root: Path, p: str, must_exist=False) -> Path:
    pp = Path(os.path.expanduser(p or "."))
    if not pp.is_absolute():
        pp = Path(root) / pp
    real = Path(os.path.realpath(str(pp)))
    if not CFG["unrestricted"]:
        roots = [Path(root)] + [Path(r) for r in get_projects().values()]
        if not any(within(real, r) for r in roots):
            raise ToolError(
                f"Path is outside the registered projects: {real}. Register the folder with project_add "
                "or start the server with --unrestricted.")
    if must_exist and not real.exists():
        raise ToolError(f"Not found: {rel_of(root, real)}")
    return real


# ----------------------------------------------------------------------------------------
# File reading / writing (preserves BOM, CRLF and legacy encodings)
# ----------------------------------------------------------------------------------------
def read_text_file(p: Path):
    if not p.is_file():
        raise ToolError(f"Not a file: {p}")
    raw = p.read_bytes()
    if b"\0" in raw[:8192]:
        raise ToolError(f"{p.name} looks like a binary file ({fmt_size(len(raw))}).")
    meta = {"bom": False, "crlf": False, "enc": "utf-8"}
    if raw.startswith(b"\xef\xbb\xbf"):
        meta["bom"] = True
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
        meta["enc"] = "cp1252"
    if "\r\n" in text:
        meta["crlf"] = True
        text = text.replace("\r\n", "\n")
    return text, meta


def write_text_file(p: Path, text: str, meta=None):
    meta = meta or {}
    if meta.get("crlf"):
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    data = text.encode(meta.get("enc", "utf-8"), errors="replace")
    if meta.get("bom"):
        data = b"\xef\xbb\xbf" + data
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".cbmcp.tmp")
    tmp.write_bytes(data)
    if p.exists():
        try:
            shutil.copymode(str(p), str(tmp))
        except OSError:
            pass
    os.replace(str(tmp), str(p))


def short_diff(old: str, new: str, name: str, n=2, limit=70) -> str:
    d = list(difflib.unified_diff(old.split("\n"), new.split("\n"), f"a/{name}", f"b/{name}", lineterm="", n=n))
    if len(d) > limit:
        d = d[:limit] + [f"... [{len(d) - limit} more diff lines]"]
    return "\n".join(d)


# ----------------------------------------------------------------------------------------
# Edit history / undo
# ----------------------------------------------------------------------------------------
def snapshot(p: Path, move=False):
    if not p.exists():
        return None
    dest = HOME / "backups" / f"{int(time.time() * 1000)}_{secrets.token_hex(3)}" / p.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if move:
        shutil.move(str(p), str(dest))
    elif p.is_dir():
        shutil.copytree(str(p), str(dest))
    else:
        shutil.copy2(str(p), str(dest))
    return str(dest)


def hist_add(project, action, abspath, backup=None, meta=None) -> int:
    cur = x("INSERT INTO history(ts, project, action, abspath, backup, meta, undone) VALUES(?,?,?,?,?,?,0)",
            (time.time(), project or "", action, str(abspath), backup, json.dumps(meta) if meta else None))
    return cur.lastrowid


def prune_history(keep=800):
    try:
        rows = q("SELECT id, backup FROM history ORDER BY id DESC LIMIT -1 OFFSET ?", (keep,))
        for r in rows:
            if r["backup"]:
                shutil.rmtree(str(Path(r["backup"]).parent), ignore_errors=True)
            x("DELETE FROM history WHERE id=?", (r["id"],))
    except Exception as e:  # never fatal
        log("history prune failed:", e)
    try:
        x("DELETE FROM activity WHERE id <= (SELECT COALESCE(MAX(id), 0) FROM activity) - 3000")
        x("DELETE FROM note_rev WHERE id <= (SELECT COALESCE(MAX(id), 0) FROM note_rev) - 3000")
    except Exception as e:
        log("activity prune failed:", e)


# ----------------------------------------------------------------------------------------
# Language detection + symbol extraction
# ----------------------------------------------------------------------------------------
EXT_LANG = {
    "py": "python", "pyw": "python", "js": "javascript", "mjs": "javascript", "cjs": "javascript",
    "jsx": "javascript", "ts": "typescript", "tsx": "typescript", "vue": "vue", "svelte": "svelte",
    "java": "java", "kt": "kotlin", "kts": "kotlin", "scala": "scala", "groovy": "scala", "go": "go",
    "rs": "rust", "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp", "cxx": "cpp", "hpp": "cpp", "hh": "cpp",
    "ino": "cpp", "cs": "csharp", "php": "php", "rb": "ruby", "swift": "swift", "dart": "dart", "lua": "lua",
    "sh": "shell", "bash": "shell", "zsh": "shell", "ps1": "powershell", "bat": "batch", "cmd": "batch",
    "sql": "sql", "html": "html", "htm": "html", "css": "css", "scss": "css", "sass": "css", "less": "css",
    "md": "markdown", "markdown": "markdown", "rst": "rst", "json": "json", "jsonc": "json", "yaml": "yaml",
    "yml": "yaml", "toml": "toml", "xml": "xml", "ini": "ini", "cfg": "ini", "conf": "ini", "txt": "text",
    "gradle": "gradle", "cmake": "cmake", "mk": "make", "r": "r", "ex": "elixir", "exs": "elixir",
    "zig": "zig", "gd": "gdscript", "proto": "proto", "tf": "terraform", "glsl": "glsl", "ipynb": "json",
    "csv": "csv", "env": "env", "lock": "lock",
}
NAME_LANG = {"dockerfile": "docker", "makefile": "make", "cmakelists.txt": "cmake", "gemfile": "ruby",
             "rakefile": "ruby", "platformio.ini": "ini"}
BINARY_EXT = set("""png jpg jpeg gif bmp ico webp svg tif tiff psd ai mp3 mp4 wav ogg flac avi mov mkv webm m4a
zip tar gz tgz 7z rar bz2 xz zst jar war ear class dll exe so dylib bin o obj a lib pyc pyo pyd whl egg pdf doc docx
xls xlsx ppt pptx odt woff woff2 ttf otf eot db sqlite sqlite3 pt pth onnx h5 npy npz pkl safetensors ckpt gguf
parquet stl step stp f3d fcstd 3mf obj blend dwg dxf glb gltf wasm map elf hex img iso dmp lockb""".split())
SKIP_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock", "composer.lock",
              "gemfile.lock", "pipfile.lock", "go.sum", ".ds_store", "thumbs.db", "bun.lockb"}
ALWAYS_IGNORE = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "site-packages",
                 ".mypy_cache", ".pytest_cache", ".pio", ".tox", ".idea", ".gradle", ".dart_tool",
                 "bower_components", ".next", ".nuxt", ".svelte-kit", ".cache"}
FALLBACK_IGNORE = {"dist", "build", "target", "out", "coverage", ".vscode", "Pods", "managed_components",
                   ".eggs", "obj"}


def lang_of(rel: str) -> str:
    base = os.path.basename(rel).lower()
    if base in NAME_LANG:
        return NAME_LANG[base]
    ext = base.rsplit(".", 1)[-1] if "." in base else ""
    return EXT_LANG.get(ext, ext or "text")


NOT_NAMES = {"if", "for", "while", "switch", "catch", "return", "else", "do", "try", "function", "new",
             "sizeof", "defined", "elif", "with", "await", "typeof", "delete", "throw", "using", "foreach"}
CONTAINER_KINDS = {"class", "interface", "struct", "enum", "trait", "impl", "namespace", "module", "object",
                   "protocol", "extension", "record", "mixin", "actor", "union", "type"}


def _r(kind, pat, flags=0):
    return kind, re.compile(pat, flags)


_JS = [
    _r("class", r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(?P<n>[A-Za-z_$][\w$]*)"),
    _r("function", r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<n>[A-Za-z_$][\w$]*)"),
    _r("function", r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<n>[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?"
                   r"(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)"),
    _r("interface", r"^\s*(?:export\s+)?(?:declare\s+)?interface\s+(?P<n>[A-Za-z_$][\w$]*)"),
    _r("type", r"^\s*(?:export\s+)?(?:declare\s+)?type\s+(?P<n>[A-Za-z_$][\w$]*)\s*(?:<[^=]*>)?\s*="),
    _r("enum", r"^\s*(?:export\s+)?(?:declare\s+)?(?:const\s+)?enum\s+(?P<n>[A-Za-z_$][\w$]*)"),
    _r("method", r"^\s+(?:(?:public|private|protected|static|async|readonly|override|get|set)\s+)*"
                 r"(?P<n>[A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::\s*[^{;=]+)?\s*\{\s*$"),
]
_JAVA = [
    _r("class", r"^\s*(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|private|protected|internal|abstract|final|static|sealed|"
                r"open|data|partial|inner|enum|annotation)\s+)*(?P<k>class|interface|enum|record|struct|object|trait)"
                r"\s+(?P<n>[A-Za-z_]\w*)"),
    _r("function", r"^\s*(?:(?:public|private|protected|internal|override|suspend|open|inline|abstract|operator|infix)"
                   r"\s+)*fun\s+(?:<[^>]+>\s*)?(?:[\w.<>?,\s]+\.)?(?P<n>\w+)\s*\("),
    _r("function", r"^\s*(?:(?:private|protected|override|final|implicit)\s+)*def\s+(?P<n>\w+)"),
    _r("method", r"^\s+(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|private|protected|internal|static|final|abstract|"
                 r"override|virtual|async|synchronized|native|default)\s+)+(?:<[^>]+>\s+)?[\w<>\[\],.?\s]+?\s+"
                 r"(?P<n>[A-Za-z_]\w*)\s*\([^;]*$"),
]
_C = [
    _r("class", r"^\s*(?:typedef\s+)?(?P<k>class|struct|enum(?:\s+class)?|union|namespace)\s+(?P<n>[A-Za-z_]\w*)"
                r"\s*(?:final\s*)?(?::[^;{]*)?(?:\{|$)"),
    _r("macro", r"^\s*#\s*define\s+(?P<n>[A-Za-z_]\w*)"),
    _r("function", r"^(?!\s)(?!#)[A-Za-z_][\w:<>,\s\*&~]*?[\s\*&]+(?P<n>[A-Za-z_~][\w:~]*)\s*\([^;]*$"),
]
_GO = [
    _r("function", r"^func\s+(?:\((?P<recv>[^)]*)\)\s*)?(?P<n>[A-Za-z_]\w*)"),
    _r("type", r"^type\s+(?P<n>[A-Za-z_]\w*)\s+(?:struct|interface|\w)"),
]
_RUST = [
    _r("function", r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?"
                   r"(?:extern\s+\"[^\"]*\"\s+)?fn\s+(?P<n>[A-Za-z_]\w*)"),
    _r("type", r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?P<k>struct|enum|trait|union|mod|type)\s+(?P<n>[A-Za-z_]\w*)"),
    _r("impl", r"^\s*impl(?:<[^>]*>)?\s+(?:[\w:<>,\s&']+\s+for\s+)?(?P<n>[A-Za-z_][\w:]*)"),
]
_PHP = [
    _r("class", r"^\s*(?:abstract\s+|final\s+)?(?P<k>class|interface|trait|enum)\s+(?P<n>\w+)"),
    _r("function", r"^\s*(?:(?:public|private|protected|static|abstract|final)\s+)*function\s+&?(?P<n>\w+)"),
]
_RUBY = [
    _r("class", r"^\s*(?P<k>class|module)\s+(?P<n>[A-Z][\w:]*)"),
    _r("function", r"^\s*def\s+(?:self\.)?(?P<n>\w+[?!=]?)"),
]
_SHELL = [
    _r("function", r"^\s*function\s+(?P<n>[A-Za-z_][\w:-]*)"),
    _r("function", r"^\s*(?P<n>[A-Za-z_][\w:-]*)\s*\(\)\s*\{?"),
]
_LUA = [_r("function", r"^\s*(?:local\s+)?function\s+(?P<n>[\w.:]+)")]
_SWIFT = [
    _r("class", r"^\s*(?:(?:public|private|internal|fileprivate|open|final)\s+)*(?P<k>class|struct|enum|protocol|"
                r"extension|actor)\s+(?P<n>\w+)"),
    _r("function", r"^\s*(?:(?:public|private|internal|fileprivate|open|static|final|override|mutating)\s+)*"
                   r"func\s+(?P<n>\w+)"),
]
_DART = [
    _r("class", r"^\s*(?:abstract\s+)?(?P<k>class|mixin|enum|extension)\s+(?P<n>\w+)"),
    _r("function", r"^\s*(?:static\s+)?(?:Future<[^>]*>|Stream<[^>]*>|void|int|double|bool|String|[A-Z]\w*(?:<[^>]*>)?)"
                   r"\??\s+(?P<n>[a-z_]\w*)\s*\([^;]*\)\s*(?:async\s*)?(?:\{|=>)"),
]
_SQL = [_r("table", r"^\s*create\s+(?:or\s+replace\s+)?(?:unique\s+)?(?P<k>table|view|function|procedure|index|trigger)"
                     r"\s+(?:if\s+not\s+exists\s+)?(?P<n>[\w.\"`]+)", re.I)]
PATTERNS = {
    "javascript": _JS, "typescript": _JS, "vue": _JS, "svelte": _JS,
    "java": _JAVA, "kotlin": _JAVA, "scala": _JAVA, "csharp": _JAVA,
    "c": _C, "cpp": _C, "go": _GO, "rust": _RUST, "php": _PHP, "ruby": _RUBY, "shell": _SHELL, "lua": _LUA,
    "swift": _SWIFT, "dart": _DART, "sql": _SQL,
}


def py_symbols(text: str):
    tree = ast.parse(text)
    out = []

    def doc1(node):
        d = ast.get_docstring(node)
        return (d.strip().split("\n")[0][:160]) if d else ""

    def visit(node, parent):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if isinstance(node, ast.ClassDef) else "function"
                try:
                    args = ast.unparse(ch.args)
                except Exception:
                    args = "..."
                sig = ("async " if isinstance(ch, ast.AsyncFunctionDef) else "") + f"def {ch.name}({args})"
                if ch.returns is not None:
                    try:
                        sig += " -> " + ast.unparse(ch.returns)
                    except Exception:
                        pass
                out.append((ch.name, kind, ch.lineno, getattr(ch, "end_lineno", ch.lineno) or ch.lineno,
                            parent, sig[:200], doc1(ch)))
            elif isinstance(ch, ast.ClassDef):
                try:
                    bases = ", ".join(ast.unparse(b) for b in ch.bases)
                except Exception:
                    bases = ""
                out.append((ch.name, "class", ch.lineno, getattr(ch, "end_lineno", ch.lineno) or ch.lineno,
                            parent, f"class {ch.name}({bases})"[:200], doc1(ch)))
                visit(ch, ch.name)
            elif isinstance(ch, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                visit(ch, parent)

    visit(tree, None)
    return out


def md_symbols(text: str):
    lines = text.split("\n")
    raw, fence = [], False
    for i, line in enumerate(lines, 1):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m:
            raw.append((m.group(2)[:120], len(m.group(1)), i))
    out, stack = [], []
    for idx, (title, level, ln) in enumerate(raw):
        end = len(lines)
        for j in range(idx + 1, len(raw)):
            if raw[j][1] <= level:
                end = raw[j][2] - 1
                break
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent = stack[-1][1] if stack else None
        stack.append((level, title))
        out.append((title, "heading", ln, end, parent, "#" * level + " " + title, ""))
    return out


def regex_symbols(lang: str, text: str):
    pats = PATTERNS.get(lang)
    if not pats:
        return []
    lines = text.split("\n")
    raw = []
    for i, line in enumerate(lines, 1):
        if not line.strip() or len(line) > 400:
            continue
        for kind, rx in pats:
            m = rx.match(line)
            if not m:
                continue
            gd = m.groupdict()
            name = gd.get("n")
            if not name or name in NOT_NAMES:
                continue
            k = gd.get("k") or kind
            if k.startswith("enum"):
                k = "enum"
            if kind == "function" and gd.get("recv"):
                k = "method"
            indent = len(line) - len(line.lstrip(" \t"))
            raw.append((name, k, i, indent, line.strip()[:200]))
            break
    out, stack = [], []
    for idx, (name, k, ln, ind, sig) in enumerate(raw):
        end = len(lines)
        for j in range(idx + 1, len(raw)):
            if raw[j][3] <= ind:
                end = raw[j][2] - 1
                break
        while end > ln and not lines[end - 1].strip():
            end -= 1
        while stack and stack[-1][0] >= ind:
            stack.pop()
        parent = stack[-1][1] if stack else None
        if k in CONTAINER_KINDS:
            stack.append((ind, name))
        out.append((name, k, ln, end, parent, sig, ""))
    return out


def extract_symbols(lang: str, text: str):
    try:
        if lang == "python":
            try:
                return py_symbols(text)
            except SyntaxError:
                return regex_symbols_py_fallback(text)
        if lang == "markdown":
            return md_symbols(text)
        return regex_symbols(lang, text)
    except Exception as e:
        log("symbol extraction failed:", e)
        return []


_PY_FALLBACK = [
    _r("class", r"^\s*class\s+(?P<n>\w+)"),
    _r("function", r"^\s*(?:async\s+)?def\s+(?P<n>\w+)"),
]


def regex_symbols_py_fallback(text):
    PATTERNS["_pyfb"] = _PY_FALLBACK
    return regex_symbols("_pyfb", text)


# ----------------------------------------------------------------------------------------
# Indexing
# ----------------------------------------------------------------------------------------
INDEX_STATE: dict = {}
_IDX_LOCK = threading.Lock()


def load_gitignore(root: Path):
    pats = []
    gi = root / ".gitignore"
    if gi.is_file():
        try:
            for line in gi.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith(("#", "!")):
                    continue
                dir_only = line.endswith("/")
                line = line.rstrip("/")
                pats.append((line.lstrip("/"), "/" in line.strip("/") or line.startswith("/"), dir_only))
        except OSError:
            pass
    return pats


def gitignored(pats, rel: str, is_dir: bool) -> bool:
    import fnmatch
    base = rel.rsplit("/", 1)[-1]
    for pat, anchored, dir_only in pats:
        if dir_only and not is_dir:
            continue
        if anchored:
            if fnmatch.fnmatch(rel, pat):
                return True
        elif fnmatch.fnmatch(base, pat):
            return True
    return False


def list_project_files(root: Path):
    """Return [(rel_posix, abs_path)] of candidate files (respects .gitignore)."""
    rels = None
    in_git = (root / ".git").exists() and shutil.which("git")
    if in_git:
        try:
            r = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others",
                                "--exclude-standard"], capture_output=True, timeout=120)
            if r.returncode == 0:
                rels = [p for p in r.stdout.decode("utf-8", "replace").split("\0") if p]
        except Exception:
            rels = None
    out = []
    if rels is None:
        pats = load_gitignore(root)
        for dp, dns, fns in os.walk(str(root)):
            reldir = os.path.relpath(dp, str(root)).replace(os.sep, "/")
            reldir = "" if reldir == "." else reldir
            keep = []
            for d in dns:
                if d in ALWAYS_IGNORE or d in FALLBACK_IGNORE or d.endswith(".egg-info"):
                    continue
                if gitignored(pats, (reldir + "/" + d).lstrip("/"), True):
                    continue
                keep.append(d)
            dns[:] = keep
            for f in fns:
                rel = (reldir + "/" + f).lstrip("/")
                if gitignored(pats, rel, False):
                    continue
                out.append((rel, os.path.join(dp, f)))
        return out
    for rel in rels:
        parts = rel.split("/")
        if any(p in ALWAYS_IGNORE for p in parts[:-1]):
            continue
        ab = os.path.join(str(root), *parts)
        if os.path.islink(ab) or not os.path.isfile(ab):
            continue
        out.append((rel, ab))
    return out


def make_chunks(lines, size=60, overlap=10, max_chars=3500):
    chunks, i, n = [], 0, len(lines)
    while i < n:
        j = min(n, i + size)
        text = "\n".join(l[:500] for l in lines[i:j])
        while len(text) > max_chars and j - i > 5:
            j = i + max(5, (j - i) * 3 // 4)
            text = "\n".join(l[:500] for l in lines[i:j])
        chunks.append((i + 1, j, text))
        if j >= n:
            break
        i = max(j - overlap, i + 1)
    return chunks


def path_terms(rel: str) -> str:
    parts = re.split(r"[/\\.\-\s]+", rel)
    out = []
    for p in parts:
        if not p:
            continue
        out.append(p.lower())
        out.extend(split_ident(p))
    return " ".join(dict.fromkeys(out))


def index_file(name: str, rel: str, ab: str, st: os.stat_result):
    base = os.path.basename(rel).lower()
    ext = base.rsplit(".", 1)[-1] if "." in base else ""
    lang = lang_of(rel)
    skip = None
    text = ""
    if ext in BINARY_EXT or base in SKIP_NAMES or base.endswith((".min.js", ".min.css")):
        skip = "asset"
    elif st.st_size > CFG["max_file_kb"] * 1024:
        skip = "large"
    else:
        try:
            raw = Path(ab).read_bytes()
        except OSError:
            return
        if b"\0" in raw[:8192]:
            skip = "binary"
        else:
            text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
            if len(text) > 20000 and max(len(l) for l in text.split("\n")[:400] or [""]) > 5000:
                skip = "minified"
    with DB_LOCK:
        c = db()
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("DELETE FROM chunks WHERE project=? AND path=?", (name, rel))
            c.execute("DELETE FROM symbols WHERE project=? AND path=?", (name, rel))
            if skip:
                c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                          (name, rel, st.st_mtime_ns, st.st_size, "~skip", 0))
            else:
                lines = lines_of(text)
                pt = path_terms(rel)
                rows = [(name, rel, s, e, t, terms_for(t), pt) for s, e, t in make_chunks(lines)]
                c.executemany("INSERT INTO chunks(project,path,start_line,end_line,content,terms,pathterms) "
                              "VALUES(?,?,?,?,?,?,?)", rows)
                syms = extract_symbols(lang, text)
                c.executemany("INSERT INTO symbols(project,path,name,kind,line,end_line,parent,signature,doc) "
                              "VALUES(?,?,?,?,?,?,?,?,?)",
                              [(name, rel, s[0], s[1], s[2], s[3], s[4], s[5], s[6]) for s in syms])
                c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                          (name, rel, st.st_mtime_ns, st.st_size, lang, len(lines)))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise


def drop_file(name: str, rel: str):
    with DB_LOCK:
        c = db()
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("DELETE FROM chunks WHERE project=? AND path=?", (name, rel))
            c.execute("DELETE FROM symbols WHERE project=? AND path=?", (name, rel))
            c.execute("DELETE FROM files WHERE project=? AND path=?", (name, rel))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise


def scan_project(name: str, force=False):
    projs = get_projects()
    if name not in projs:
        return
    root = Path(projs[name])
    st = INDEX_STATE.setdefault(name, {})
    st.update(state="indexing", done=0, total=0, error=None, started=time.time())
    try:
        files = list_project_files(root)
        existing = {r["path"]: (r["mtime_ns"], r["size"])
                    for r in q("SELECT path, mtime_ns, size FROM files WHERE project=?", (name,))}
        todo, seen = [], set()
        for rel, ab in files:
            try:
                s = os.stat(ab)
            except OSError:
                continue
            seen.add(rel)
            if force or existing.get(rel) != (s.st_mtime_ns, s.st_size):
                todo.append((rel, ab, s))
        removed = [p for p in existing if p not in seen]
        st["total"] = len(todo)
        for i, (rel, ab, s) in enumerate(todo, 1):
            try:
                index_file(name, rel, ab, s)
            except Exception as e:
                log(f"index {rel}: {e!r}")
            st["done"] = i
        for p in removed:
            drop_file(name, p)
        st.update(state="idle", last=time.time(), changed=len(todo), removed=len(removed))
    except Exception as e:
        log("scan failed:", traceback.format_exc())
        st.update(state="error", error=repr(e))


def start_index(name: str, force=False) -> bool:
    with _IDX_LOCK:
        st = INDEX_STATE.setdefault(name, {"state": "idle"})
        if st.get("state") == "indexing":
            return False
        st["state"] = "indexing"
    threading.Thread(target=scan_project, args=(name, force), daemon=True).start()
    return True


def wait_index(name: str, timeout=180):
    end = time.time() + timeout
    while time.time() < end and INDEX_STATE.get(name, {}).get("state") == "indexing":
        time.sleep(0.2)


def watcher_loop():
    while True:
        time.sleep(max(2, CFG["watch_interval"]))
        try:
            for n in list(get_projects()):
                start_index(n)
        except Exception as e:
            log("watcher:", e)


def reindex_path(ab):
    """Update the index immediately after we changed a file ourselves."""
    try:
        ab = Path(os.path.realpath(str(ab)))
        for name, r in get_projects().items():
            if not within(ab, r):
                continue
            rel = rel_of(r, ab)
            if any(p in ALWAYS_IGNORE for p in rel.split("/")[:-1]):
                continue
            if ab.is_dir():
                start_index(name)
            elif ab.is_file():
                index_file(name, rel, str(ab), ab.stat())
            else:
                drop_file(name, rel)
    except Exception as e:
        log("reindex_path:", e)


def project_files(name, root, include_skipped=False):
    rows = q("SELECT path, lang FROM files WHERE project=?", (name,))
    if rows:
        return [r["path"] for r in rows if include_skipped or r["lang"] != "~skip"]
    return [rel for rel, _ in list_project_files(Path(root))]


# ----------------------------------------------------------------------------------------
# Search
# ----------------------------------------------------------------------------------------
def build_fts(query: str):
    toks, groups = [], []
    for t in re.split(r"\s+", query.strip()):
        t = t.strip("\"'`,;()[]{}<>")
        if not re.search(r"\w", t):
            continue
        toks.append(t)
        alts = ['"%s"' % t.replace('"', '""')]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", t):
            subs = split_ident(t)
            if len(subs) > 1:
                alts.append("(" + " AND ".join('"%s"' % s for s in subs) + ")")
        groups.append("(" + " OR ".join(alts) + ")" if len(alts) > 1 else alts[0])
        if len(groups) >= 12:
            break
    if not groups:
        raise ToolError("Empty search query.")
    return " AND ".join(groups), " OR ".join(groups), toks


def search_chunks(name, query, limit=10, path_glob=None):
    e_and, e_or, toks = build_fts(query)
    fetch = min(400, limit * (10 if path_glob else 5))
    sql = ("SELECT c.path, c.start_line, c.end_line, c.content, bm25(chunks_fts, 1.0, 0.6, 2.5) AS s "
           "FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
           "WHERE chunks_fts MATCH ? AND c.project = ? ORDER BY s LIMIT ?")
    picked, seen = [], set()
    for expr in ([e_and] if e_and == e_or else [e_and, e_or]):
        try:
            rows = q(sql, (expr, name, fetch))
        except sqlite3.OperationalError as e:
            raise ToolError(f"Bad search query: {e}")
        for r in rows:
            if len(picked) >= limit:
                break
            if (r["path"], r["start_line"]) in seen:
                continue
            seen.add((r["path"], r["start_line"]))
            if path_glob and not glob_match(path_glob, r["path"]):
                continue
            if any(p["path"] == r["path"] and r["start_line"] <= p["end_line"] and r["end_line"] >= p["start_line"]
                   for p in picked):
                continue
            picked.append(dict(path=r["path"], start_line=r["start_line"], end_line=r["end_line"],
                               content=r["content"]))
        if len(picked) >= limit:
            break
    return picked, toks


def snippet(content: str, start_line: int, toks, max_lines=14) -> str:
    lines = content.split("\n")
    low = [t.lower() for t in toks]
    for t in toks:
        low.extend(split_ident(t))
    hits = [i for i, l in enumerate(lines) if any(t in l.lower() for t in low)]
    if not hits:
        idx = list(range(min(len(lines), 8)))
    else:
        idx = []
        for i in hits:
            for j in (i - 1, i, i + 1):
                if 0 <= j < len(lines) and j not in idx:
                    idx.append(j)
            if len(idx) >= max_lines:
                break
        idx = sorted(idx)[:max_lines]
    out, prev = [], None
    for i in idx:
        if prev is not None and i != prev + 1:
            out.append("      ...")
        out.append(f"{start_line + i:>6}  {lines[i][:220]}")
        prev = i
    return "\n".join(out)


def format_hits(hits, toks):
    return "\n\n".join(f"{i}. {h['path']}:{h['start_line']}-{h['end_line']}\n"
                       f"{snippet(h['content'], h['start_line'], toks)}" for i, h in enumerate(hits, 1))


def index_banner(name):
    st = INDEX_STATE.get(name, {})
    if st.get("state") == "indexing":
        return f"(index still building: {st.get('done', 0)}/{st.get('total', '?')} files - results may be incomplete)\n"
    return ""


# ----------------------------------------------------------------------------------------
# Overview / context
# ----------------------------------------------------------------------------------------
KEY_FILES = ["README.md", "README", "README.rst", "CLAUDE.md", "AGENTS.md", "GEMINI.md", ".cursorrules",
             "package.json", "pyproject.toml", "setup.py", "requirements.txt", "Pipfile", "Cargo.toml", "go.mod",
             "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "CMakeLists.txt", "platformio.ini",
             "sdkconfig.defaults", "Makefile", "Dockerfile", "docker-compose.yml", "docker-compose.yaml",
             ".env.example", "tsconfig.json", "vite.config.ts", "vite.config.js", "next.config.js",
             "pubspec.yaml", "composer.json", "Gemfile"]


def head_of(path: Path, max_chars=2500, max_lines=40) -> str:
    try:
        t = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    ls = t.split("\n")[:max_lines]
    s = "\n".join(ls)
    return s[:max_chars] + ("\n..." if len(s) >= max_chars or len(t.split("\n")) > max_lines else "")


def overview_text(name: str, root: Path, brief=False) -> str:
    st = INDEX_STATE.get(name, {})
    rows = q("SELECT path, lang, lines, size FROM files WHERE project=? AND lang!='~skip'", (name,))
    total_lines = sum(r["lines"] for r in rows)
    nsym = q("SELECT COUNT(*) c FROM symbols WHERE project=?", (name,))[0]["c"]
    langs = {}
    for r in rows:
        f, l = langs.get(r["lang"], (0, 0))
        langs[r["lang"]] = (f + 1, l + r["lines"])
    top = sorted(langs.items(), key=lambda kv: -kv[1][1])[:10]
    state = st.get("state", "idle")
    if state == "indexing":
        state = f"indexing {st.get('done', 0)}/{st.get('total', '?')}"
    out = [f"## Project: {name}", f"Root: {root}",
           f"Index: {len(rows)} text files, {total_lines} lines, {nsym} symbols "
           f"(state: {state}; last scan {ago(st.get('last'))})",
           "Languages: " + ", ".join(f"{k} {f} files/{l} lines" for k, (f, l) in top)]
    dirs, rootfiles = {}, []
    for r in rows:
        parts = r["path"].split("/")
        if len(parts) == 1:
            rootfiles.append(parts[0])
        else:
            dirs[parts[0]] = dirs.get(parts[0], 0) + 1
    layout = [f"  {d}/ ({n} files)" for d, n in sorted(dirs.items(), key=lambda kv: -kv[1])[:30]]
    if rootfiles:
        layout.append("  root files: " + ", ".join(sorted(rootfiles)[:40]))
    out.append("Top-level layout:\n" + "\n".join(layout))
    present = [k for k in KEY_FILES if (root / k).is_file()]
    if present:
        out.append("Key files: " + ", ".join(present))
    for k in ("CLAUDE.md", "AGENTS.md", "GEMINI.md"):
        if (root / k).is_file():
            out.append(f"### {k} (project instructions)\n" + head_of(root / k, 3000, 60))
            break
    if not brief:
        for k in ("README.md", "README", "README.rst"):
            if (root / k).is_file():
                out.append(f"### {k} (head)\n" + head_of(root / k))
                break
        big = sorted(rows, key=lambda r: -r["lines"])[:8]
        out.append("Largest files: " + ", ".join(f"{r['path']} ({r['lines']})" for r in big))
        kinds = q("SELECT kind, COUNT(*) c FROM symbols WHERE project=? GROUP BY kind ORDER BY c DESC LIMIT 8", (name,))
        out.append("Symbols: " + ", ".join(f"{r['kind']} {r['c']}" for r in kinds))
    nn = q("SELECT COUNT(*) c, COALESCE(SUM(pinned),0) p FROM notes WHERE project IN (?, '')", (name,))[0]
    out.append(f"Saved notes: {nn['c']} ({nn['p']} pinned) - see note_search")
    return "\n".join(out)


def note_line(r, body_chars=0):
    s = f"#{r['id']} [{r['kind']}]{' [pinned]' if r['pinned'] else ''}{' [global]' if not r['project'] else ''} {r['title']}"
    if r["path"]:
        s += f"  ({r['path']})"
    if r["tags"]:
        s += f"  tags: {r['tags']}"
    if body_chars:
        b = r["body"] or ""
        s += "\n" + (b if len(b) <= body_chars else b[:body_chars] + " ...[cut]")
    return s


def build_context(name: str, root: Path, query: str, max_chars: int) -> str:
    parts = []

    def add(title, body):
        if not body.strip():
            return
        used = sum(len(p) for p in parts)
        room = max_chars - used
        if room < 300:
            return
        parts.append(clip(f"{title}\n{body}\n", room, "ask for more with a narrower get_context query"))

    add("# Resume state - where the previous agent stopped (call handoff_get for the full briefing)",
        resume_text(name))
    pinned = q("SELECT * FROM notes WHERE project IN (?, '') AND pinned=1 AND kind!='plan' ORDER BY updated DESC", (name,))
    add("# Pinned notes (long-term project knowledge)", "\n\n".join(note_line(r, 3000) for r in pinned))
    if query.strip():
        try:
            hits, toks = search_chunks(name, query, 6)
        except ToolError:
            hits, toks = [], []
        if toks:
            e_and, e_or, _ = build_fts(query)
            nrows = q("SELECT n.* FROM notes_fts f JOIN notes n ON n.id=f.rowid WHERE notes_fts MATCH ? "
                      "AND n.project IN (?, '') AND n.pinned=0 ORDER BY bm25(notes_fts) LIMIT 5", (e_or, name))
            add("# Notes relevant to the query", "\n\n".join(note_line(r, 1200) for r in nrows))
            sq = " ".join(toks)
            symrows = q("SELECT * FROM symbols WHERE project=? AND (" +
                        " OR ".join("name LIKE ? ESCAPE '\\'" for _ in toks[:6]) + ") ORDER BY length(name) LIMIT 15",
                        (name, *["%" + re.sub(r"([%_\\])", r"\\\1", t) + "%" for t in toks[:6]]))
            add("# Matching symbols", "\n".join(
                f"{r['kind']} {r['name']}  {r['path']}:{r['line']}-{r['end_line']}"
                + (f"  [{r['parent']}]" if r["parent"] else "") for r in symrows))
            add(f"# Most relevant code for: {query.strip()[:120]}", format_hits(hits, toks))
    others = q("SELECT * FROM notes WHERE project IN (?, '') AND pinned=0 AND kind!='plan' "
               "ORDER BY updated DESC LIMIT 30", (name,))
    add("# Other saved notes (read with note_search id=...)", "\n".join(note_line(r) for r in others))
    add("# Project overview", overview_text(name, root, brief=True))
    return index_banner(name) + "\n".join(parts)


# ----------------------------------------------------------------------------------------
# Tool registry
# ----------------------------------------------------------------------------------------
TOOLS: dict = {}


def S(desc, **kw):
    return {"type": "string", "description": desc, **kw}


def I(desc, **kw):
    return {"type": "integer", "description": desc, **kw}


def B(desc, **kw):
    return {"type": "boolean", "description": desc, **kw}


def A(desc, **kw):
    return {"type": "array", "items": {"type": "string"}, "description": desc, **kw}


PROJ = S("Project name. Optional when only one project is registered or one was used recently.")


def tool(name, desc, props=None, required=(), kind="read"):
    """kind: read (no side effects) | meta (writes only server state) | write (changes files) | shell"""
    def deco(fn):
        schema = {"type": "object", "properties": props or {}, "additionalProperties": False}
        if required:
            schema["required"] = list(required)
        TOOLS[name] = {
            "fn": fn, "kind": kind,
            "def": {"name": name, "description": desc, "inputSchema": schema,
                    "annotations": {"title": name.replace("_", " "), "readOnlyHint": kind == "read",
                                    "destructiveHint": kind in ("write", "shell"),
                                    "idempotentHint": kind == "read", "openWorldHint": kind == "shell"}},
        }
        return fn
    return deco


def tool_enabled(t) -> bool:
    if t["kind"] == "write" and CFG["read_only"]:
        return False
    if t["kind"] == "shell" and (CFG["read_only"] or CFG["no_shell"]):
        return False
    return True


# ---- projects ---------------------------------------------------------------------------
@tool("project_add",
      "Register a codebase folder so it gets indexed (background, incremental) and can be searched. "
      "Do this once per codebase; the index persists across sessions and is shared by every connected AI.",
      {"path": S("Absolute path of the project root folder."),
       "name": S("Short project name (defaults to the folder name).")}, ["path"], kind="meta")
def t_project_add(a):
    p = Path(os.path.expanduser(s_arg(a, "path")))
    if not p.is_dir():
        raise ToolError(f"Not a directory: {p}")
    root = os.path.realpath(str(p))
    if root == os.path.realpath(os.path.expanduser("~")) or Path(root).parent == Path(root):
        raise ToolError("Refusing to index a drive root or your whole home folder - pick the project folder.")
    name = re.sub(r"[^\w.\-]+", "_", s_arg(a, "name") or Path(root).name) or "project"
    cur = get_projects()
    if name in cur and norm(cur[name]) != norm(root):
        name = f"{name}_{secrets.token_hex(2)}"
    x("INSERT OR REPLACE INTO projects(name, root, added) VALUES(?,?,?)", (name, root, time.time()))
    ACTIVE["name"] = name
    start_index(name)
    return (f"Project '{name}' registered at {root}. Indexing runs in the background; "
            f"call project_overview to see progress, or get_context to start working.")


@tool("project_list", "List registered projects with index status.", kind="read")
def t_project_list(a):
    projs = get_projects()
    if not projs:
        return "No projects registered. Use project_add."
    lines = []
    for n, r in projs.items():
        c = q("SELECT COUNT(*) c FROM files WHERE project=? AND lang!='~skip'", (n,))[0]["c"]
        st = INDEX_STATE.get(n, {})
        lines.append(f"- {n}: {r}  ({c} files, {st.get('state', 'idle')}, last scan {ago(st.get('last'))})"
                     + ("  <- active" if n == ACTIVE["name"] else ""))
    return "\n".join(lines)


@tool("project_remove", "Unregister a project and drop its index. Files on disk are NOT touched.",
      {"project": S("Project name."), "delete_notes": B("Also delete the project's saved notes (default false).")},
      ["project"], kind="meta")
def t_project_remove(a):
    name, _ = pick_project(a.get("project"))
    with DB_LOCK:
        for t in ("chunks", "symbols", "files"):
            x(f"DELETE FROM {t} WHERE project=?", (name,))
        if b_arg(a, "delete_notes"):
            x("DELETE FROM notes WHERE project=?", (name,))
        x("DELETE FROM projects WHERE name=?", (name,))
    INDEX_STATE.pop(name, None)
    if ACTIVE["name"] == name:
        ACTIVE["name"] = None
    return f"Project '{name}' removed from the index."


@tool("project_reindex", "Re-scan a project for changed files (incremental). Use force=true to rebuild everything. "
      "The index also refreshes automatically in the background and after every edit made through this server.",
      {"project": PROJ, "force": B("Rebuild the whole index."), "wait": B("Block until finished (max 3 min).")},
      kind="meta")
def t_project_reindex(a):
    name, _ = pick_project(a.get("project"))
    started = start_index(name, force=b_arg(a, "force"))
    if b_arg(a, "wait"):
        wait_index(name)
    st = INDEX_STATE.get(name, {})
    return (("Re-index started. " if started else "Index already running. ") +
            f"state={st.get('state')} done={st.get('done')}/{st.get('total')}")


@tool("project_overview", "High-level map of a project: languages, layout, key files, README/CLAUDE.md head, "
      "largest files, symbol counts, note counts and index status.", {"project": PROJ}, kind="read")
def t_project_overview(a):
    name, root = pick_project(a.get("project"))
    return index_banner(name) + overview_text(name, root)


@tool("get_context",
      "START HERE for every task. Returns a budgeted briefing: pinned long-term notes, notes/symbols/code most "
      "relevant to your query, recent notes and the project overview. Re-run with a different query when the task changes.",
      {"query": S("What you are about to do, in a few words (e.g. 'add OAuth login to the API')."),
       "max_chars": I("Output budget (default 20000)."), "project": PROJ}, kind="read")
def t_get_context(a):
    name, root = pick_project(a.get("project"))
    return build_context(name, root, s_arg(a, "query"), i_arg(a, "max_chars", 20000, 2000, 80000))


# ---- search -----------------------------------------------------------------------------
@tool("search_code",
      "Ranked full-text search over the WHOLE indexed codebase (code, comments, docs, file names; camelCase and "
      "snake_case are split into words). Returns file:line ranges with snippets. Use it to locate code before reading.",
      {"query": S("Words or identifiers, e.g. 'retry backoff http client'."),
       "path_glob": S("Restrict to paths, e.g. 'src/**/*.ts' or '*.py'."),
       "limit": I("Max results (default 10, max 40)."), "project": PROJ}, ["query"])
def t_search_code(a):
    name, _ = pick_project(a.get("project"))
    hits, toks = search_chunks(name, s_arg(a, "query"), i_arg(a, "limit", 10, 1, 40), a.get("path_glob") or None)
    if not hits:
        return index_banner(name) + "No matches. Try fewer/other words, or use grep for exact text."
    return clip(index_banner(name) + f"{len(hits)} result(s):\n\n" + format_hits(hits, toks))


@tool("grep", "Exact / regex search over live file contents (like ripgrep). Use for precise strings, usages and references.",
      {"pattern": S("Regex (or literal text with fixed=true)."), "path_glob": S("Restrict to paths, e.g. 'src/**/*.py'."),
       "fixed": B("Treat pattern as literal text."), "ignore_case": B("Case-insensitive."),
       "context": I("Lines of context around matches (0-5)."), "max_results": I("Max matching lines (default 60)."),
       "project": PROJ}, ["pattern"])
def t_grep(a):
    name, root = pick_project(a.get("project"))
    pat = s_arg(a, "pattern")
    if not pat:
        raise ToolError("pattern is required")
    try:
        rx = re.compile(re.escape(pat) if b_arg(a, "fixed") else pat, (re.I if b_arg(a, "ignore_case") else 0) | re.M)
    except re.error as e:
        raise ToolError(f"Invalid regex: {e}")
    ctx, maxr, glob = i_arg(a, "context", 0, 0, 5), i_arg(a, "max_results", 60, 1, 500), a.get("path_glob") or None
    deadline, out, nmatch, files_hit, timed_out = time.time() + 25, [], 0, 0, False
    for rel in sorted(project_files(name, root)):
        if glob and not glob_match(glob, rel):
            continue
        if time.time() > deadline:
            timed_out = True
            break
        try:
            data = (root / rel).read_bytes()
        except OSError:
            continue
        if len(data) > CFG["max_file_kb"] * 1024 or b"\0" in data[:8000]:
            continue
        text = data.decode("utf-8", "replace")
        if not rx.search(text):
            continue
        ls = text.replace("\r\n", "\n").split("\n")
        hits = [i for i, l in enumerate(ls) if rx.search(l)]
        if not hits:
            continue
        files_hit += 1
        show, hitset = set(), set(hits)
        for i in hits:
            if nmatch >= maxr:
                break
            nmatch += 1
            show.update(range(max(0, i - ctx), min(len(ls), i + ctx + 1)))
        out.append(rel)
        prev = None
        for i in sorted(show):
            if prev is not None and i != prev + 1:
                out.append("  --")
            out.append(f"  {i + 1}{':' if i in hitset else '-'} {ls[i][:300]}")
            prev = i
        if nmatch >= maxr:
            break
    if not out:
        return index_banner(name) + "No matches."
    tail = ""
    if nmatch >= maxr:
        tail = f"\n[stopped at {maxr} matches - refine pattern or path_glob]"
    if timed_out:
        tail += "\n[search time limit reached]"
    return clip(f"{nmatch} match(es) in {files_hit} file(s):\n" + "\n".join(out) + tail)


@tool("find_symbol", "Find functions/classes/methods/types by name (substring, case-insensitive; spaces match any gap) "
      "across the whole project. Returns kind, location and signature.",
      {"name": S("Symbol name or part of it."), "kind": S("Optional kind filter: function, class, method, interface, type, enum, struct, heading..."),
       "limit": I("Max results (default 30)."), "project": PROJ}, ["name"])
def t_find_symbol(a):
    name, _ = pick_project(a.get("project"))
    nm = s_arg(a, "name").strip()
    if not nm:
        raise ToolError("name is required")
    esc = lambda s: re.sub(r"([%_\\])", r"\\\1", s)
    like = "%" + "%".join(esc(p) for p in nm.split()) + "%"
    sql = ("SELECT * FROM symbols WHERE project=? AND name LIKE ? ESCAPE '\\'" +
           (" AND kind=?" if a.get("kind") else "") +
           " ORDER BY (lower(name)=lower(?)) DESC, (lower(name) LIKE lower(?) || '%') DESC, length(name), path LIMIT ?")
    params = [name, like] + ([s_arg(a, "kind")] if a.get("kind") else []) + [nm, esc(nm), i_arg(a, "limit", 30, 1, 200)]
    rows = q(sql, tuple(params))
    if not rows:
        return index_banner(name) + "No symbol found. Try search_code or grep."
    return index_banner(name) + "\n".join(
        f"{r['kind']:<9} {r['name']}  {r['path']}:{r['line']}-{r['end_line']}" +
        (f"  [in {r['parent']}]" if r["parent"] else "") +
        (f"\n           {r['signature']}" if r["signature"] and r["signature"] != r["name"] else "") +
        (f"\n           # {r['doc']}" if r["doc"] else "") for r in rows)


@tool("file_outline", "List the symbols (classes, functions, methods, headings) of one file with line ranges - "
      "a cheap way to understand a big file before reading parts of it.",
      {"path": S("File path (relative to project root or absolute)."), "project": PROJ}, ["path"])
def t_file_outline(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path"), must_exist=True)
    text, _ = read_text_file(p)
    syms = extract_symbols(lang_of(p.name), text)
    n = len(lines_of(text))
    if not syms:
        return f"{rel_of(root, p)}: {n} lines, no symbols recognised for language '{lang_of(p.name)}'."
    out = [f"{rel_of(root, p)}: {n} lines, {len(syms)} symbols"]
    for nm, kind, ln, end, parent, sig, doc in syms:
        out.append(f"{'  ' if parent else ''}{ln:>5}-{end:<5} {kind:<9} {sig if sig else nm}" + (f"  # {doc}" if doc else ""))
    return clip("\n".join(out))


@tool("find_references",
      "Find all references / call sites of a symbol name across the project (uses word-boundary matching and marks definitions). "
      "Use before renaming or refactoring a function, class, or variable.",
      {"name": S("Exact symbol/identifier name."), "path_glob": S("Limit to matching files (e.g. 'src/**/*.py')."),
       "limit": I("Max matching lines (default 60, max 300)."), "project": PROJ}, ["name"])
def t_find_references(a):
    name, root = pick_project(a.get("project"))
    sym = s_arg(a, "name").strip()
    if not sym:
        raise ToolError("name is required")
    lim = i_arg(a, "limit", 60, 1, 300)
    pg = s_arg(a, "path_glob")
    defs = {(r["path"], r["line"]) for r in q(
        "SELECT path, line FROM symbols WHERE project=? AND name=?", (name, sym)
    )}
    pat = r"\b" + re.escape(sym) + r"\b"
    hits = []
    rg = shutil.which("rg")
    if rg and not pg:
        p = subprocess.run([rg, "--no-heading", "--line-number", "--color=never", "-w", "-F", sym, "."],
                           cwd=str(root), stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        for line in decode_out(p.stdout).splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3:
                rel, lno, txt = parts[0].lstrip("./").replace("\\", "/"), int(parts[1]), parts[2]
                tag = " [def]" if (rel, lno) in defs else ""
                hits.append(f"{rel}:{lno}{tag}: {txt.strip()[:220]}")
                if len(hits) >= lim:
                    break
    else:
        rx = re.compile(pat)
        for rel in project_files(name, root):
            if pg and not glob_match(pg, rel):
                continue
            try:
                text, _ = read_text_file(Path(root) / rel)
            except (ToolError, OSError):
                continue
            for lno, line in enumerate(lines_of(text), 1):
                if rx.search(line):
                    tag = " [def]" if (rel, lno) in defs else ""
                    hits.append(f"{rel}:{lno}{tag}: {line.strip()[:220]}")
                    if len(hits) >= lim:
                        break
            if len(hits) >= lim:
                break
    if not hits:
        return index_banner(name) + f"No references found for '{sym}'."
    return index_banner(name) + f"{len(hits)} reference(s) for '{sym}':\n" + "\n".join(hits)


# ---- files ------------------------------------------------------------------------------
@tool("read_file", "Read a text file with line numbers. Use start_line/end_line for large files (default: first 2000 lines).",
      {"path": S("File path (relative to project root or absolute)."), "start_line": I("1-based first line."),
       "end_line": I("1-based last line (inclusive)."), "project": PROJ}, ["path"])
def t_read_file(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path"), must_exist=True)
    text, _ = read_text_file(p)
    ls = lines_of(text)
    total = len(ls)
    s = i_arg(a, "start_line", 1, 1, max(1, total))
    e = i_arg(a, "end_line", min(total, s + 1999), s, max(s, total))
    e = min(e, total, s + 4999)
    body, used, last = [], 0, s - 1
    for i in range(s, e + 1):
        line = f"{i:>6}\t{ls[i - 1][:2000]}"
        used += len(line) + 1
        if used > 60000:
            break
        body.append(line)
        last = i
    head = f"{rel_of(root, p)}  ({total} lines total; showing {s}-{last})"
    if last < total:
        head += f"\n[more: continue with start_line={last + 1}]"
    return head + "\n" + "\n".join(body)


@tool("read_files", "Read several files at once (each capped; for quick context gathering).",
      {"paths": A("List of file paths."), "max_lines_each": I("Lines per file (default 300)."), "project": PROJ}, ["paths"])
def t_read_files(a):
    name, root = soft_project(a)
    paths = a.get("paths") or []
    if not isinstance(paths, list) or not paths:
        raise ToolError("paths must be a non-empty list")
    per = i_arg(a, "max_lines_each", 300, 1, 2000)
    out = []
    for pth in paths[:30]:
        try:
            p = resolve(root, str(pth), must_exist=True)
            text, _ = read_text_file(p)
            ls = lines_of(text)
            seg = "\n".join(f"{i:>6}\t{l[:1000]}" for i, l in enumerate(ls[:per], 1))
            out.append(f"===== {rel_of(root, p)} ({len(ls)} lines{', showing first ' + str(per) if len(ls) > per else ''}) =====\n{seg}")
        except ToolError as e:
            out.append(f"===== {pth} =====\nERROR: {e}")
    return clip("\n\n".join(out), 90000)


@tool("list_dir", "List a directory (optionally as a tree up to depth 6).",
      {"path": S("Directory (default: project root)."), "depth": I("Tree depth 1-6 (default 1)."), "project": PROJ})
def t_list_dir(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path", "."), must_exist=True)
    if not p.is_dir():
        raise ToolError("Not a directory")
    depth, lines, count = i_arg(a, "depth", 1, 1, 6), [], [0]

    def walk(d, level):
        try:
            entries = sorted(os.scandir(d), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        except OSError as e:
            lines.append("  " * level + f"[unreadable: {e}]")
            return
        for e in entries:
            if count[0] >= 400:
                return
            count[0] += 1
            pad = "  " * level
            if e.is_dir(follow_symlinks=False):
                if e.name in ALWAYS_IGNORE:
                    lines.append(f"{pad}{e.name}/  (skipped)")
                    continue
                lines.append(f"{pad}{e.name}/")
                if level + 1 < depth:
                    walk(e.path, level + 1)
            else:
                try:
                    sz = fmt_size(e.stat().st_size)
                except OSError:
                    sz = "?"
                lines.append(f"{pad}{e.name}  ({sz})")

    walk(str(p), 0)
    if count[0] >= 400:
        lines.append("... [listing capped at 400 entries]")
    return f"{rel_of(root, p) if p != Path(root) else '.'}/\n" + "\n".join(lines)


@tool("glob", "Find files by glob pattern over the project file list (e.g. 'src/**/*.test.ts', '*.md', '**/Dockerfile').",
      {"pattern": S("Glob pattern."), "limit": I("Max results (default 200)."), "project": PROJ}, ["pattern"])
def t_glob(a):
    name, root = pick_project(a.get("project"))
    pat, lim = s_arg(a, "pattern"), i_arg(a, "limit", 200, 1, 2000)
    res = sorted(p for p in project_files(name, root, include_skipped=True) if glob_match(pat, p))
    return f"{len(res)} file(s)" + (f" (showing {lim})" if len(res) > lim else "") + ":\n" + "\n".join(res[:lim])


def after_change(p: Path):
    reindex_path(p)


@tool("write_file", "Create a new file or overwrite an existing one with the full content (parent folders are created). "
      "Prefer edit_file for small changes to existing files. The previous version is backed up (see undo).",
      {"path": S("File path (relative to project root or absolute)."), "content": S("Complete file content."),
       "project": PROJ}, ["path", "content"], kind="write")
def t_write_file(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path"))
    if p.is_dir():
        raise ToolError("Path is a directory")
    content = s_arg(a, "content")
    meta = None
    backup = None
    existed = p.exists()
    if existed:
        try:
            _, meta = read_text_file(p)
        except ToolError:
            meta = None
        backup = snapshot(p)
    write_text_file(p, content, meta)
    hid = hist_add(name, "write", p, backup)
    after_change(p)
    return (f"{'Overwrote' if existed else 'Created'} {rel_of(root, p)} ({len(lines_of(content))} lines, "
            f"{fmt_size(len(content.encode('utf-8')))}). history id {hid}")


@tool("edit_file", "Replace an exact piece of text in a file. old_text must match exactly once (unless replace_all). "
      "Include enough surrounding lines to be unique. Preserves line endings/encoding. Returns a diff. Backed up (see undo).",
      {"path": S("File path."), "old_text": S("Exact text to find (including indentation)."),
       "new_text": S("Replacement text (may be empty to delete)."), "replace_all": B("Replace every occurrence."),
       "project": PROJ}, ["path", "old_text", "new_text"], kind="write")
def t_edit_file(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path"), must_exist=True)
    text, meta = read_text_file(p)
    old, new = s_arg(a, "old_text").replace("\r\n", "\n"), s_arg(a, "new_text").replace("\r\n", "\n")
    if not old:
        raise ToolError("old_text must not be empty (use write_file to create or replace a whole file).")
    if old == new:
        raise ToolError("old_text and new_text are identical.")
    cnt = text.count(old)
    if cnt == 0:
        hint = near_match_hint(text, old)
        raise ToolError("old_text not found (matching is exact, including whitespace)." + (("\n" + hint) if hint else ""))
    if cnt > 1 and not b_arg(a, "replace_all"):
        locs = [text.count("\n", 0, m.start()) + 1 for m in re.finditer(re.escape(old), text)][:8]
        raise ToolError(f"old_text matches {cnt} places (lines {locs}). Add more context or set replace_all=true.")
    updated = text.replace(old, new) if b_arg(a, "replace_all") else text.replace(old, new, 1)
    backup = snapshot(p)
    write_text_file(p, updated, meta)
    hid = hist_add(name, "edit", p, backup)
    after_change(p)
    return f"Edited {rel_of(root, p)} ({cnt if b_arg(a, 'replace_all') else 1} replacement(s)). history id {hid}\n" + \
           short_diff(text, updated, rel_of(root, p))


def near_match_hint(text: str, old: str) -> str:
    tl = text.split("\n")
    tls = [l.strip() for l in tl]
    ol = [l.strip() for l in old.split("\n") if l.strip()]
    if not ol:
        return ""
    n = len(ol)
    for i in range(len(tls)):
        if tls[i] == ol[0]:
            j, cnt, got = i, 0, []
            while j < len(tl) and cnt < n:
                if tls[j]:
                    got.append(tls[j])
                    cnt += 1
                j += 1
            if got == ol:
                return (f"A match exists at lines {i + 1}-{j} if whitespace/indentation is ignored. Actual text:\n"
                        + "\n".join(tl[i:j]))
    for i, l in enumerate(tls):
        if ol[0] and ol[0] in l:
            return f"The first line of old_text appears at line {i + 1}: {tl[i]!r} - the following lines differ."
    return ""


@tool("replace_lines", "Replace a line range with new text (1-based, inclusive). Use end_line = start_line-1 to insert before "
      "start_line; empty new_text deletes the range. Handy for big edits when you know line numbers (read_file first).",
      {"path": S("File path."), "start_line": I("First line to replace."), "end_line": I("Last line to replace."),
       "new_text": S("Replacement text."), "project": PROJ}, ["path", "start_line", "end_line", "new_text"], kind="write")
def t_replace_lines(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path"), must_exist=True)
    text, meta = read_text_file(p)
    ls = lines_of(text)
    s, e = i_arg(a, "start_line", 1, 1), i_arg(a, "end_line", 0, 0)
    if s > len(ls) + 1 or e > len(ls) or e < s - 1:
        raise ToolError(f"Invalid range {s}-{e} for a file with {len(ls)} lines.")
    new = lines_of(s_arg(a, "new_text").replace("\r\n", "\n")) if s_arg(a, "new_text") else []
    updated_ls = ls[:s - 1] + new + ls[e:]
    updated = "\n".join(updated_ls) + ("\n" if text.endswith("\n") or not text else "")
    backup = snapshot(p)
    write_text_file(p, updated, meta)
    hid = hist_add(name, "edit", p, backup)
    after_change(p)
    return f"Replaced lines {s}-{e} in {rel_of(root, p)}. history id {hid}\n" + short_diff(text, updated, rel_of(root, p))


@tool("apply_patch", "Apply a unified diff (git format) with `git apply`. Atomic: nothing changes if it does not apply cleanly. "
      "Needs git on PATH. All touched files are backed up (see undo).",
      {"patch": S("Unified diff text."), "strip": I("Leading path components to strip (default 1, as in a/ b/ prefixes)."),
       "project": PROJ}, ["patch"], kind="write")
def t_apply_patch(a):
    name, root = pick_project(a.get("project"))
    if not shutil.which("git"):
        raise ToolError("apply_patch needs git on PATH. Use edit_file / replace_lines instead.")
    patch = s_arg(a, "patch").replace("\r\n", "\n")
    if not patch.endswith("\n"):
        patch += "\n"
    strip = i_arg(a, "strip", 1, 0, 5)
    paths = []
    for line in patch.split("\n"):
        if line.startswith(("+++ ", "--- ")):
            pth = line[4:].split("\t")[0].strip()
            if pth == "/dev/null":
                continue
            pth = "/".join(pth.split("/")[strip:]) if strip else pth
            if pth and pth not in paths:
                paths.append(pth)
    if not paths:
        raise ToolError("No file paths found in the patch.")
    targets = [resolve(root, pth) for pth in paths]
    (HOME / "tmp").mkdir(parents=True, exist_ok=True)
    pf = HOME / "tmp" / f"patch_{uuid.uuid4().hex[:8]}.diff"
    pf.write_bytes(patch.encode("utf-8"))
    base = ["git", "apply", "--recount", "--whitespace=nowarn", f"-p{strip}"]
    try:
        chk = subprocess.run(base + ["--check", str(pf)], cwd=str(root), stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        if chk.returncode != 0:
            raise ToolError("Patch does not apply cleanly (nothing was changed):\n" +
                            chk.stderr.decode("utf-8", "replace")[:3000])
        ids = [hist_add(name, "patch", t, snapshot(t)) for t in targets]
        res = subprocess.run(base + [str(pf)], cwd=str(root), stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        if res.returncode != 0:
            raise ToolError("git apply failed:\n" + res.stderr.decode("utf-8", "replace")[:3000])
    finally:
        try:
            pf.unlink()
        except OSError:
            pass
    for t in targets:
        after_change(t)
    return f"Patch applied to {len(targets)} file(s): {', '.join(paths)}. history ids {ids}"


@tool("move_path", "Move or rename a file/folder.", {"src": S("Source path."), "dst": S("Destination path."),
                                                       "project": PROJ}, ["src", "dst"], kind="write")
def t_move_path(a):
    name, root = soft_project(a)
    src, dst = resolve(root, s_arg(a, "src"), must_exist=True), resolve(root, s_arg(a, "dst"))
    if dst.exists():
        raise ToolError(f"Destination already exists: {rel_of(root, dst)}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    hid = hist_add(name, "move", dst, None, {"src": str(src), "dst": str(dst)})
    after_change(src)
    after_change(dst)
    return f"Moved {rel_of(root, src)} -> {rel_of(root, dst)}. history id {hid}"


@tool("delete_path", "Delete a file or folder. It is moved to the server's backup store, so undo can restore it.",
      {"path": S("File or folder."), "recursive": B("Required for non-empty folders."), "project": PROJ},
      ["path"], kind="write")
def t_delete_path(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path"), must_exist=True)
    if norm(p) in {norm(r) for r in get_projects().values()} or p.parent == p:
        raise ToolError("Refusing to delete a project root or drive root.")
    if p.is_dir() and any(p.iterdir()) and not b_arg(a, "recursive"):
        raise ToolError("Folder is not empty - pass recursive=true.")
    backup = snapshot(p, move=True)
    hid = hist_add(name, "delete", p, backup)
    after_change(p)
    return f"Deleted {rel_of(root, p)} (recoverable with undo). history id {hid}"


@tool("make_dir", "Create a directory (with parents).", {"path": S("Directory path."), "project": PROJ},
      ["path"], kind="write")
def t_make_dir(a):
    name, root = soft_project(a)
    p = resolve(root, s_arg(a, "path"))
    p.mkdir(parents=True, exist_ok=True)
    return f"Directory ready: {rel_of(root, p)}"


@tool("edit_history", "List recent changes made through this server (id, action, file, time) so they can be undone.",
      {"limit": I("How many (default 15).")}, kind="read")
def t_edit_history(a):
    rows = q("SELECT * FROM history ORDER BY id DESC LIMIT ?", (i_arg(a, "limit", 15, 1, 100),))
    if not rows:
        return "No changes recorded yet."
    return "\n".join(f"#{r['id']} {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['ts']))} {r['action']:<6} "
                     f"{r['abspath']}{'  [undone]' if r['undone'] else ''}" for r in rows)


@tool("undo", "Revert a change made through this server (default: the most recent one not yet undone). "
      "Restores the previous file content, removes a created file, restores a deleted path or reverses a move. "
      "Note: this overwrites any later edits to that file.",
      {"id": I("History id from edit_history (optional).")}, kind="write")
def t_undo(a):
    if a.get("id") is not None:
        rows = q("SELECT * FROM history WHERE id=?", (i_arg(a, "id", 0),))
    else:
        rows = q("SELECT * FROM history WHERE undone=0 ORDER BY id DESC LIMIT 1")
    if not rows:
        raise ToolError("Nothing to undo.")
    r = rows[0]
    if r["undone"]:
        raise ToolError(f"History #{r['id']} was already undone.")
    ap, backup, meta = Path(r["abspath"]), r["backup"], json.loads(r["meta"] or "{}")
    act = r["action"]
    if act in ("write", "edit", "patch"):
        if backup:
            ap.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, str(ap))
            msg = f"Restored previous content of {ap}"
        else:
            if ap.exists():
                ap.unlink()
            msg = f"Removed file created by this change: {ap}"
    elif act == "delete":
        if ap.exists():
            raise ToolError(f"Cannot restore, path exists again: {ap}")
        ap.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(backup, str(ap))
        msg = f"Restored deleted path {ap}"
    elif act == "move":
        src, dst = Path(meta["src"]), Path(meta["dst"])
        if src.exists():
            raise ToolError(f"Cannot move back, source exists again: {src}")
        shutil.move(str(dst), str(src))
        msg = f"Moved back {dst} -> {src}"
    else:
        raise ToolError(f"Unknown history action {act}")
    x("UPDATE history SET undone=1 WHERE id=?", (r["id"],))
    after_change(ap)
    if act == "move":
        after_change(Path(meta["src"]))
    return f"{msg} (history #{r['id']} undone)"


# ---- shell ------------------------------------------------------------------------------
def popen_kwargs():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_tree(p):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def decode_out(b: bytes) -> str:
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")


def shell_env():
    env = dict(os.environ)
    env.update(PYTHONUNBUFFERED="1", GIT_PAGER="cat", PAGER="cat", GIT_TERMINAL_PROMPT="0", NO_COLOR="1")
    return env


def trunc_mid(s: str, limit=30000) -> str:
    if len(s) <= limit:
        return s
    h = limit * 2 // 5
    return s[:h] + f"\n... [{len(s) - limit} chars truncated] ...\n" + s[-(limit - h):]


@tool("run_command",
      "Run a shell command and wait for it (cmd.exe on Windows, sh elsewhere). stdout+stderr are returned with the exit code. "
      "For servers or anything longer than the timeout use bg_start. No stdin is available (commands must be non-interactive).",
      {"command": S("Command line."), "cwd": S("Working directory (default: project root)."),
       "timeout_sec": I("Kill after this many seconds (default 120, max 1800)."), "project": PROJ},
      ["command"], kind="shell")
def t_run_command(a):
    name, root = soft_project(a)
    cwd = resolve(root, s_arg(a, "cwd", "."), must_exist=True)
    timeout = i_arg(a, "timeout_sec", 120, 1, 1800)
    t0 = time.time()
    p = subprocess.Popen(s_arg(a, "command"), shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=shell_env(), **popen_kwargs())
    timed_out = False
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(p)
        out, _ = p.communicate()
    if name:
        start_index(name)
    head = f"exit_code: {p.returncode} | {time.time() - t0:.1f}s | cwd: {cwd}"
    if timed_out:
        head += f"\nTIMED OUT after {timeout}s - process killed. Use bg_start for long-running commands."
    return head + "\n--- output ---\n" + trunc_mid(decode_out(out or b""))


PROCS: dict = {}
_PROC_N = [0]


@tool("bg_start", "Start a long-running command in the background (dev server, watcher, build, training...). "
      "Returns an id; read its output with bg_output and stop it with bg_stop.",
      {"command": S("Command line."), "cwd": S("Working directory (default: project root)."), "project": PROJ},
      ["command"], kind="shell")
def t_bg_start(a):
    name, root = soft_project(a)
    cwd = resolve(root, s_arg(a, "cwd", "."), must_exist=True)
    _PROC_N[0] += 1
    pid = f"p{_PROC_N[0]}"
    (HOME / "procs").mkdir(parents=True, exist_ok=True)
    logp = HOME / "procs" / f"{pid}_{int(time.time())}.log"
    f = open(logp, "wb")
    p = subprocess.Popen(s_arg(a, "command"), shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=f,
                         stderr=subprocess.STDOUT, env=shell_env(), **popen_kwargs())
    PROCS[pid] = {"p": p, "log": logp, "cmd": s_arg(a, "command"), "cwd": str(cwd), "t0": time.time(), "f": f}
    return f"Started {pid} (pid {p.pid}) in {cwd}. Use bg_output id={pid} to read logs."


def _proc(a):
    pid = s_arg(a, "id")
    if pid not in PROCS:
        raise ToolError(f"Unknown process id '{pid}'. Known: {', '.join(PROCS) or 'none'}")
    return pid, PROCS[pid]


@tool("bg_output", "Read the latest output of a background process and whether it is still running.",
      {"id": S("Process id from bg_start."), "tail_lines": I("Number of last lines (default 80).")}, ["id"], kind="shell")
def t_bg_output(a):
    pid, d = _proc(a)
    rc = d["p"].poll()
    try:
        with open(d["log"], "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 300000))
            data = fh.read()
    except OSError:
        data = b""
    ls = decode_out(data).split("\n")
    tail = "\n".join(ls[-i_arg(a, "tail_lines", 80, 1, 2000):])
    status = "running" if rc is None else f"exited with code {rc}"
    return f"{pid}: {status} | up {time.time() - d['t0']:.0f}s | {d['cmd']}\n--- output (tail) ---\n" + trunc_mid(tail, 30000)


@tool("bg_stop", "Stop a background process (kills its process tree).", {"id": S("Process id.")}, ["id"], kind="shell")
def t_bg_stop(a):
    pid, d = _proc(a)
    if d["p"].poll() is None:
        kill_tree(d["p"])
        try:
            d["p"].wait(timeout=5)
        except Exception:
            pass
        return f"{pid} stopped."
    return f"{pid} had already exited with code {d['p'].returncode}."


@tool("bg_list", "List background processes started through this server.", kind="shell")
def t_bg_list(a):
    if not PROCS:
        return "No background processes."
    return "\n".join(f"{k}: {'running' if d['p'].poll() is None else 'exited ' + str(d['p'].returncode)} | "
                     f"{d['cmd']} (cwd {d['cwd']})" for k, d in PROCS.items())


@atexit.register
def _cleanup():
    for d in PROCS.values():
        if d["p"].poll() is None:
            kill_tree(d["p"])
    try:
        TERMS.close_all()
    except Exception:
        pass


# ---- interactive terminals (shared with the UI's terminal dock) ---------------------------
TERMS = cbmcp_terminal.TermManager()


def term_text(data: bytes) -> str:
    return cbmcp_terminal.strip_ansi(decode_out(data))


@tool("term_open",
      "Open a persistent interactive terminal session (real shell: cd, venv activation and env vars persist between calls). "
      "The user sees it live as a tab in the app's terminal dock and can type into it too. Returns the terminal id.",
      {"cwd": S("Working directory (default: project root)."), "title": S("Tab title (optional)."), "project": PROJ},
      kind="shell")
def t_term_open(a):
    name, root = soft_project(a)
    cwd = resolve(root, s_arg(a, "cwd", "."), must_exist=True)
    try:
        t = TERMS.new(str(cwd), title=s_arg(a, "title"), owner="ai")
    except (RuntimeError, OSError) as e:
        raise ToolError(f"Cannot open terminal: {e}")
    return f"Opened terminal {t.id} ({t.shell[0]}, {t.mode} mode) in {cwd}. Use term_send to run commands in it."


@tool("term_send",
      "Type text into an open terminal and return the output that appears (waits until output goes quiet or wait_ms passes). "
      "By default a newline is appended so the command runs. For long jobs call term_read later.",
      {"id": S("Terminal id from term_open."), "text": S("Text to type, e.g. a command."),
       "enter": B("Press Enter after the text (default true)."), "wait_ms": I("Max wait for output (default 1500, max 60000)."),
       "ctrl_c": B("Send Ctrl+C first (interrupt the running program).")}, ["id"], kind="shell")
def t_term_send(a):
    try:
        t = TERMS.get(s_arg(a, "id"))
    except KeyError as e:
        raise ToolError(str(e.args[0]))
    if not t.alive:
        raise ToolError(f"Terminal {t.id} has exited (code {t.exit_code}). Open a new one.")
    start = t.end
    try:
        if a.get("ctrl_c"):
            t.write("\x03")
            time.sleep(0.2)
        if "text" in a and a["text"] is not None:
            t.write(s_arg(a, "text") + ("\r" if a.get("enter", True) else ""))
    except (RuntimeError, OSError) as e:
        raise ToolError(f"Write failed: {e}")
    return _term_collect(t, start, i_arg(a, "wait_ms", 1500, 100, 60000) / 1000.0)


def _term_collect(t, start, max_wait):
    """Wait until output stays quiet for 0.6s (or max_wait), then return it."""
    deadline = time.time() + max_wait
    off, chunks, quiet_since = start, [], time.time()
    while time.time() < deadline:
        d, off2, _ = t.read(off, wait=0.15)
        if d:
            chunks.append(d)
            off, quiet_since = off2, time.time()
        elif time.time() - quiet_since > 0.6 or not t.alive:
            break
    t.ai_pos = off
    out = trunc_mid(term_text(b"".join(chunks)), 30000)
    state = "running" if t.alive else f"exited with code {t.exit_code}"
    return f"[terminal {t.id}: {state}]\n{out}"


@tool("term_read",
      "Read new output of a terminal since the last term_read/term_send (or the last N characters with tail_chars).",
      {"id": S("Terminal id."), "tail_chars": I("Return only the last N characters of the whole buffer."),
       "wait_ms": I("Wait up to this long for new output (default 0, max 60000).")}, ["id"], kind="shell")
def t_term_read(a):
    try:
        t = TERMS.get(s_arg(a, "id"))
    except KeyError as e:
        raise ToolError(str(e.args[0]))
    state = "running" if t.alive else f"exited with code {t.exit_code}"
    if a.get("tail_chars"):
        data, _, _ = t.read(0)
        return f"[terminal {t.id}: {state}]\n" + term_text(data)[-i_arg(a, "tail_chars", 4000, 1, 100000):]
    wait = i_arg(a, "wait_ms", 0, 0, 60000) / 1000.0
    data, off, _ = t.read(t.ai_pos, wait=wait)
    t.ai_pos = off
    return f"[terminal {t.id}: {state}]\n" + (trunc_mid(term_text(data), 30000) or "(no new output)")


@tool("term_list", "List open terminal sessions.", kind="shell")
def t_term_list(a):
    rows = TERMS.list()
    if not rows:
        return "No open terminals."
    return "\n".join(f"{r['id']}: {'running' if r['alive'] else 'exited ' + str(r['exit_code'])} | {r['shell']} | "
                     f"{r['mode']} | opened by {r['owner']} | {r['cwd']}" for r in rows)


@tool("term_close", "Close a terminal session (kills its shell).", {"id": S("Terminal id.")}, ["id"], kind="shell")
def t_term_close(a):
    try:
        TERMS.close(s_arg(a, "id"))
    except KeyError as e:
        raise ToolError(str(e.args[0]))
    return "Closed."


# ---- hardware / microcontrollers ----------------------------------------------------------
MONS = cbmcp_hardware.MonitorManager()


@atexit.register
def _cleanup_mons():
    try:
        MONS.close_all()
    except Exception:
        pass


@tool("hardware_info",
      "Embedded-development overview: serial ports (with USB chip hints such as ESP32/CP210x/CH340), which flash/build "
      "toolchains are installed (PlatformIO, ESP-IDF, esptool, arduino-cli, openocd, ...) and what kind of firmware "
      "project the project folder looks like. Call this first when working with a board.",
      {"project": PROJ}, kind="read")
def t_hardware_info(a):
    try:
        name, root = soft_project(a)
    except ToolError:
        name, root = None, None  # ports/toolchains are useful even before a project is registered
    ports = cbmcp_hardware.list_serial_ports()
    tc = cbmcp_hardware.toolchains()
    lines = ["== serial ports =="]
    lines += [f"{p['port']}  {p['description']}  {('[' + p['hint'] + ']') if p['hint'] else ''}"
              f"{'  VID:PID=%04X:%04X' % (p['vid'], p['pid']) if p['vid'] is not None else ''}" for p in ports] or ["(none found)"]
    lines += ["", "== toolchains on PATH =="] + [f"{k}: {v}" for k, v in tc["on_path"].items()]
    lines += ["", "not found: " + ", ".join(tc["missing"])]
    if tc["dirs"]:
        lines += ["", "== known tool folders =="] + [f"{k}: {v}" for k, v in tc["dirs"].items()]
    if root:
        hints = cbmcp_hardware.project_hints(str(root))
        lines += ["", "== project =="] + (hints or ["no firmware project markers found"])
    lines += ["", "pyserial: " + ("installed" if cbmcp_hardware.serial is not None else "NOT installed (pip install pyserial)"),
              "Tip: close the serial monitor (serial_close) before flashing - flashing needs the port - then reopen it."]
    return "\n".join(lines)


@tool("serial_open",
      "Open a serial port and start capturing its output in the background (device logs, boot messages, crash dumps). "
      "Everything is also written to a log file. Read it with serial_read; send input with serial_write.",
      {"port": S("Port name, e.g. COM5 or /dev/ttyUSB0 (see hardware_info)."), "baud": I("Baud rate (default 115200)."),
       "reset": B("Pulse the ESP auto-reset (DTR/RTS) after opening so you capture the boot log from the start."),
       "log": B("Write a log file (default true).")}, ["port"], kind="shell")
def t_serial_open(a):
    try:
        m = MONS.open(s_arg(a, "port"), i_arg(a, "baud", 115200, 300, 12_000_000),
                      log_dir=str(HOME / "serial_logs") if a.get("log", True) else None, reset=bool(a.get("reset")))
    except (OSError, ValueError) as e:
        raise ToolError(f"Cannot open {a.get('port')}: {e}. Is another program (IDE serial monitor, flasher) using it?")
    return (f"Serial monitor {m.id} open on {m.port} @ {m.baud} baud." + (f" Logging to {m.log_path}." if m.log_path else "")
            + " Use serial_read to see output.")


def _mon(a):
    try:
        return MONS.get(s_arg(a, "id") or s_arg(a, "port"))
    except KeyError as e:
        raise ToolError(str(e.args[0]) + ". Open one with serial_open.")


@tool("serial_read",
      "Read output captured from an open serial port. By default returns what arrived since the last serial_read. "
      "Use `until` (regex) to wait for a specific line (e.g. 'Guru Meditation|rst:0x|ready'), `tail_lines` for the latest lines, "
      "`grep` to filter lines.",
      {"id": S("Monitor id or port name from serial_open."), "wait_ms": I("Wait up to this long for output (default 0, max 120000)."),
       "until": S("Regex; stop waiting as soon as the output matches."), "tail_lines": I("Return only the last N lines of everything captured."),
       "grep": S("Only return lines matching this regex."), "max_chars": I("Cap on returned characters (default 30000).")},
      kind="read")
def t_serial_read(a):
    m = _mon(a)
    maxc = i_arg(a, "max_chars", 30000, 500, 200000)
    pat = None
    try:
        pat = re.compile(s_arg(a, "until")) if a.get("until") else None
        gre = re.compile(s_arg(a, "grep")) if a.get("grep") else None
    except re.error as e:
        raise ToolError(f"Bad regex: {e}")
    if a.get("tail_lines"):
        data, _ = m.read(0)
        text = term_text(data)
        text = "\n".join(text.splitlines()[-i_arg(a, "tail_lines", 50, 1, 5000):])
        matched = False
    else:
        deadline = time.time() + i_arg(a, "wait_ms", 0, 0, 120000) / 1000.0
        pos, chunks, matched = m.ai_pos, [], False
        while True:
            d, pos2 = m.read(pos, wait=max(0.0, min(0.25, deadline - time.time())))
            if d:
                chunks.append(d)
                pos = pos2
            if pat is not None and pat.search(term_text(b"".join(chunks))):
                matched = True
                break
            if time.time() >= deadline or not m.alive:
                break
        m.ai_pos = pos
        text = term_text(b"".join(chunks))
    if gre:
        text = "\n".join(l for l in text.splitlines() if gre.search(l))
    head = f"[{m.port} @ {m.baud}: {'open' if m.alive else 'CLOSED - ' + str(m.error)}"
    if pat is not None:
        head += f"; pattern {'matched' if matched else 'NOT matched'}"
    return head + "]\n" + (trunc_mid(text, maxc) or "(no new output)")


@tool("serial_write", "Send text/commands to the device over an open serial port (e.g. a CLI command or console input).",
      {"id": S("Monitor id or port name."), "text": S("Text to send."), "newline": S("Line ending to append: none, lf, cr, crlf (default lf).",
                                                                                      enum=["none", "lf", "cr", "crlf"])},
      ["text"], kind="shell")
def t_serial_write(a):
    m = _mon(a)
    end = {"none": "", "lf": "\n", "cr": "\r", "crlf": "\r\n"}.get(s_arg(a, "newline", "lf"), "\n")
    try:
        m.write((s_arg(a, "text") + end).encode("utf-8"))
    except OSError as e:
        raise ToolError(f"Write failed: {e}")
    return "Sent."


@tool("serial_reset", "Reset an ESP-style board through DTR/RTS (works on boards with the usual auto-reset circuit). "
      "bootloader=true puts it into download mode instead.",
      {"id": S("Monitor id or port name."), "bootloader": B("Enter the ROM bootloader (download mode).")}, kind="shell")
def t_serial_reset(a):
    m = _mon(a)
    try:
        m.reset(bool(a.get("bootloader")))
    except Exception as e:
        raise ToolError(f"Reset failed: {e}")
    return "Reset pulse sent." + (" Board should be in download mode." if a.get("bootloader") else "")


@tool("serial_list", "List open serial monitors.", kind="read")
def t_serial_list(a):
    if not MONS.mons:
        return "No open serial monitors."
    return "\n".join(f"{m.id}: {m.port} @ {m.baud} | {'open' if m.alive else 'closed (' + str(m.error) + ')'} | "
                     f"{m.end} bytes | log: {m.log_path or '-'}" for m in MONS.mons.values())


@tool("serial_close", "Close a serial monitor and release the port (required before flashing the board).",
      {"id": S("Monitor id or port name.")}, ["id"], kind="shell")
def t_serial_close(a):
    try:
        MONS.close(s_arg(a, "id"))
    except KeyError as e:
        raise ToolError(str(e.args[0]))
    return "Closed; the port is free for flashing."


@tool("system_info", "OS, Python, CPU, disk space and which developer tools are on PATH (git, node, python, docker, cmake ...).",
      kind="read")
def t_system_info(a):
    tools = ["git", "rg", "python", "python3", "pip", "node", "npm", "pnpm", "yarn", "docker", "cmake", "make", "gcc",
             "g++", "cargo", "go", "java", "dotnet", "adb", "platformio", "pio", "idf.py", "arduino-cli", "ffmpeg",
             "powershell", "pwsh", "bash"]
    found = {t: shutil.which(t) for t in tools}
    lines = [f"OS: {platform.platform()}", f"Machine: {platform.machine()} | CPUs: {os.cpu_count()}",
             f"Python: {sys.version.split()[0]} ({sys.executable})", f"Home: {Path.home()}", f"Server cwd: {os.getcwd()}",
             f"Shell: {os.environ.get('COMSPEC') or os.environ.get('SHELL') or 'sh'}",
             f"Mode: read_only={CFG['read_only']} no_shell={CFG['no_shell']} unrestricted={CFG['unrestricted']}"]
    for n, r in get_projects().items():
        try:
            du = shutil.disk_usage(r)
            lines.append(f"Disk free for {n}: {fmt_size(du.free)} of {fmt_size(du.total)}")
        except OSError:
            pass
    lines.append("On PATH: " + (", ".join(t for t, v in found.items() if v) or "none"))
    return "\n".join(lines)


# ---- diagnostics, git & web_fetch (Claude-Code workflow tools) ---------------------------
def _run_git(root: Path, git_args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    if not shutil.which("git"):
        raise ToolError("git is not installed on PATH.")
    return subprocess.run(["git", *git_args], cwd=str(root), stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=timeout, env=shell_env())


@tool("get_diagnostics",
      "Run fast syntax/type/lint diagnostics on the project or specific files (auto-detects Python py_compile/ruff/mypy, "
      "Node/TypeScript node --check/tsc, Rust cargo check, Go go vet, or runs a custom command). "
      "Call after edits to catch syntax or type errors immediately.",
      {"paths": A("Optional file paths to check (defaults to auto-detecting project checks)."),
       "command": S("Optional explicit check command to run instead of auto-detection."),
       "project": PROJ}, kind="read")
def t_get_diagnostics(a):
    name, root = soft_project(a)
    root = Path(root)
    cmd = s_arg(a, "command").strip()
    if cmd:
        p = subprocess.Popen(cmd, shell=True, cwd=str(root), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=shell_env(), **popen_kwargs())
        out, _ = p.communicate(timeout=120)
        return f"exit_code: {p.returncode}\n" + trunc_mid(decode_out(out or b""), 25000)

    raw_paths = a.get("paths") or []
    targets = [resolve(root, str(p), must_exist=True) for p in raw_paths] if isinstance(raw_paths, list) else []
    results = []
    any_err = False

    def run_chk(label: str, argv: list[str], cwd: Path = root):
        nonlocal any_err
        res = subprocess.run(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=shell_env())
        out = decode_out((res.stdout or b"") + (b"\n" + res.stderr if res.stderr else b"")).strip()
        if res.returncode != 0:
            any_err = True
            results.append(f"[FAIL] {label} (exit {res.returncode}):\n{trunc_mid(out, 8000)}")
        else:
            results.append(f"[OK] {label}" + (f"\n{trunc_mid(out, 2000)}" if out else ""))

    py_files = [str(p) for p in targets if p.suffix == ".py"]
    js_files = [str(p) for p in targets if p.suffix in (".js", ".mjs", ".cjs")]

    if not targets:
        # Auto-detect from project files / root
        all_files = project_files(name, root) if name else []
        py_files = [str(root / rel) for rel in all_files if rel.endswith(".py")][:80]

    if py_files:
        py_exe = None if getattr(sys, "frozen", False) else sys.executable
        if py_exe is None:
            py_exe = shutil.which("python") or shutil.which("python3")
        if py_exe:
            run_chk(f"python py_compile ({len(py_files)} file(s))", [py_exe, "-m", "py_compile", *py_files])
        else:
            errs = []
            for pf in py_files:
                try:
                    ast.parse(Path(pf).read_text(encoding="utf-8", errors="replace"), filename=pf)
                except SyntaxError as e:
                    errs.append(f"{pf}:{e.lineno}:{e.offset}: {e.msg}")
            if errs:
                any_err = True
                results.append("[FAIL] python syntax (ast.parse):\n" + "\n".join(errs))
            else:
                results.append(f"[OK] python syntax (ast.parse, {len(py_files)} file(s))")
        if shutil.which("ruff"):
            run_chk("ruff check", ["ruff", "check", *([str(p) for p in targets] if targets else ["."])])
        elif shutil.which("mypy") and (root / "mypy.ini").is_file():
            run_chk("mypy", ["mypy", "."])

    if js_files and shutil.which("node"):
        for jf in js_files[:20]:
            run_chk(f"node --check {rel_of(root, jf)}", ["node", "--check", jf])

    if (root / "tsconfig.json").is_file() and (shutil.which("tsc") or shutil.which("npx")):
        tsc = [shutil.which("tsc")] if shutil.which("tsc") else ["npx", "--no-install", "tsc"]
        run_chk("tsc --noEmit", [*tsc, "--noEmit"])
    if (root / "Cargo.toml").is_file() and shutil.which("cargo"):
        run_chk("cargo check", ["cargo", "check", "--message-format=short"])
    if (root / "go.mod").is_file() and shutil.which("go"):
        run_chk("go vet ./...", ["go", "vet", "./..."])

    if not results:
        return "No applicable diagnostic checker detected for the given files/project."
    head = "Diagnostics: ISSUES FOUND" if any_err else "Diagnostics: ALL PASSED"
    return head + "\n\n" + "\n\n".join(results)


@tool("git_status", "Show git branch, modified/untracked files, and diff stat for the project.",
      {"project": PROJ}, kind="read")
def t_git_status(a):
    _, root = pick_project(a.get("project"))
    st = _run_git(root, ["status", "--short", "--branch"])
    if st.returncode != 0:
        raise ToolError(decode_out(st.stderr or st.stdout).strip() or "Not a git repository")
    ds = _run_git(root, ["diff", "--stat"])
    out = decode_out(st.stdout).strip()
    stat = decode_out(ds.stdout).strip()
    return out + (("\n\n-- unstaged diff stat --\n" + stat) if stat else "")


@tool("git_diff", "Show git diff (unstaged by default, or staged=true, or against a ref/commit, optionally for one path).",
      {"path": S("Optional relative file/folder path."), "staged": B("Show staged changes (--cached)."),
       "ref": S("Optional commit/branch ref to diff against (e.g. 'HEAD~1', 'main')."),
       "project": PROJ}, kind="read")
def t_git_diff(a):
    _, root = pick_project(a.get("project"))
    cmd = ["diff"]
    if b_arg(a, "staged"):
        cmd.append("--cached")
    ref = s_arg(a, "ref").strip()
    if ref:
        cmd.append(ref)
    pth = s_arg(a, "path").strip()
    if pth:
        cmd += ["--", rel_of(root, resolve(root, pth))]
    res = _run_git(root, cmd)
    if res.returncode != 0:
        raise ToolError(decode_out(res.stderr or res.stdout).strip())
    txt = decode_out(res.stdout)
    return clip(txt, 40000) if txt.strip() else "(no diff)"


@tool("git_log", "Show recent git commits.",
      {"limit": I("Number of commits (default 15, max 100)."), "path": S("Optional file/folder filter."),
       "stat": B("Include changed-file stats."), "project": PROJ}, kind="read")
def t_git_log(a):
    _, root = pick_project(a.get("project"))
    lim = i_arg(a, "limit", 15, 1, 100)
    cmd = ["log", f"-n{lim}", "--oneline"]
    if b_arg(a, "stat"):
        cmd = ["log", f"-n{lim}", "--stat", "--no-color"]
    pth = s_arg(a, "path").strip()
    if pth:
        cmd += ["--", rel_of(root, resolve(root, pth))]
    res = _run_git(root, cmd)
    if res.returncode != 0:
        raise ToolError(decode_out(res.stderr or res.stdout).strip())
    return clip(decode_out(res.stdout).strip() or "(no commits)", 30000)


@tool("git_commit", "Stage specified paths (or all=true) and create a local git commit.",
      {"message": S("Commit message."), "paths": A("Paths to stage (relative to project root)."),
       "all": B("Stage all changes (git add -A) when true."), "project": PROJ}, ["message"], kind="write")
def t_git_commit(a):
    _, root = pick_project(a.get("project"))
    msg = s_arg(a, "message").strip()
    if not msg:
        raise ToolError("message is required")
    paths = a.get("paths") or []
    if b_arg(a, "all"):
        add_res = _run_git(root, ["add", "-A"])
    elif isinstance(paths, list) and paths:
        rels = [rel_of(root, resolve(root, str(p))) for p in paths]
        add_res = _run_git(root, ["add", "--", *rels])
    else:
        raise ToolError("Pass either paths=[...] or all=true to stage changes before committing.")
    if add_res.returncode != 0:
        raise ToolError(decode_out(add_res.stderr or add_res.stdout).strip())
    res = _run_git(root, ["commit", "-m", msg])
    if res.returncode != 0:
        raise ToolError(decode_out(res.stderr or res.stdout).strip())
    return decode_out(res.stdout).strip()


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif t in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "pre", "blockquote"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg") and self._skip > 0:
            self._skip -= 1
        elif t in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "pre", "blockquote"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


@tool("web_fetch",
      "Fetch a web page, API endpoint, raw doc URL, or local dev server URL (http/https) and return clean readable text.",
      {"url": S("http:// or https:// URL."), "max_chars": I("Max returned characters (default 20000, max 60000).")},
      ["url"], kind="read")
def t_web_fetch(a):
    url = s_arg(a, "url").strip()
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ToolError("url must start with http:// or https://")
    lim = i_arg(a, "max_chars", 20000, 500, 60000)
    req = urllib.request.Request(url, headers={"User-Agent": f"CodebaseMCP/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read(2 * 1024 * 1024)
            charset = resp.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
    except urllib.error.HTTPError as e:
        raise ToolError(f"HTTP {e.code} fetching {url}: {e.reason}")
    except Exception as e:
        raise ToolError(f"Failed to fetch {url}: {e}")
    if "html" in ctype.lower():
        ext = _TextExtractor()
        ext.feed(text)
        text = html.unescape("".join(ext.parts))
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return f"URL: {url} ({ctype or 'unknown'})\n\n" + clip(text, lim)


# ---- notes (long-term memory) -------------------------------------------------------------
NOTE_KINDS = ["note", "architecture", "decision", "convention", "gotcha", "todo", "session", "file_summary", "glossary",
              "spec", "plan"]


@tool("note_save",
      "Save or update long-term knowledge so future sessions - in ANY connected AI - start with it: architecture, design "
      "decisions and WHY, conventions, gotchas, per-file summaries, TODOs, and end-of-session handoffs (kind='session'). "
      "Pass id to update an existing note. pinned=true notes are shown at the top of every get_context.",
      {"title": S("Short title."), "body": S("Content (markdown ok). Be concrete: names, paths, reasons."),
       "kind": S("One of: " + ", ".join(NOTE_KINDS), enum=NOTE_KINDS), "tags": S("Comma-separated tags."),
       "path": S("Related file/folder path (for file_summary notes)."), "pinned": B("Show in every get_context."),
       "id": I("Existing note id to update."), "global": B("Not tied to one project (applies to all projects)."),
       "project": PROJ}, kind="meta")
def t_note_save(a):
    now = time.time()
    kind = s_arg(a, "kind", "note")
    if kind not in NOTE_KINDS:
        raise ToolError(f"kind must be one of {NOTE_KINDS}")
    if a.get("id") is not None:
        rows = q("SELECT * FROM notes WHERE id=?", (i_arg(a, "id", 0),))
        if not rows:
            raise ToolError(f"No note with id {a.get('id')}")
        r = rows[0]
        if s_arg(a, "body", r["body"]) != r["body"] or s_arg(a, "title", r["title"]) != r["title"]:
            save_note_rev(r)
        x("UPDATE notes SET kind=?, title=?, body=?, tags=?, path=?, pinned=?, updated=? WHERE id=?",
          (kind if a.get("kind") else r["kind"], s_arg(a, "title", r["title"]), s_arg(a, "body", r["body"]),
           s_arg(a, "tags", r["tags"] or ""), s_arg(a, "path", r["path"] or ""),
           int(b_arg(a, "pinned", bool(r["pinned"]))), now, r["id"]))
        return f"Updated note #{r['id']}."
    if not s_arg(a, "title") or not s_arg(a, "body"):
        raise ToolError("title and body are required to create a note.")
    proj = "" if b_arg(a, "global") else pick_project(a.get("project"))[0]
    cur = x("INSERT INTO notes(project, kind, title, body, tags, path, pinned, created, updated) VALUES(?,?,?,?,?,?,?,?,?)",
            (proj, kind, s_arg(a, "title"), s_arg(a, "body"), s_arg(a, "tags"), s_arg(a, "path"),
             int(b_arg(a, "pinned")), now, now))
    return f"Saved note #{cur.lastrowid} [{kind}]{' (global)' if not proj else ''}."


@tool("note_search", "Search or list saved notes. With id: return that note in full. With query: ranked search. "
      "Without either: most recently updated notes.",
      {"query": S("Search words."), "kind": S("Filter by kind.", enum=NOTE_KINDS), "id": I("Fetch one note in full."),
       "limit": I("Max results (default 20)."), "project": PROJ}, kind="read")
def t_note_search(a):
    try:
        name = pick_project(a.get("project"))[0]
    except ToolError:
        name = ""
    if a.get("id") is not None:
        rows = q("SELECT * FROM notes WHERE id=?", (i_arg(a, "id", 0),))
        return note_line(rows[0], 100000) if rows else "No such note."
    lim = i_arg(a, "limit", 20, 1, 100)
    kind_sql, kp = (" AND n.kind=?", [s_arg(a, "kind")]) if a.get("kind") else ("", [])
    if s_arg(a, "query").strip():
        _, e_or, _ = build_fts(s_arg(a, "query"))
        rows = q("SELECT n.* FROM notes_fts f JOIN notes n ON n.id=f.rowid WHERE notes_fts MATCH ? AND n.project IN (?, '')"
                 + kind_sql + " ORDER BY bm25(notes_fts) LIMIT ?", (e_or, name, *kp, lim))
    else:
        rows = q("SELECT n.* FROM notes n WHERE n.project IN (?, '')" + kind_sql + " ORDER BY n.updated DESC LIMIT ?",
                 (name, *kp, lim))
    return "\n\n".join(note_line(r, 500) for r in rows) if rows else "No notes found."


@tool("note_delete", "Delete a saved note by id.", {"id": I("Note id.")}, ["id"], kind="meta")
def t_note_delete(a):
    cur = x("DELETE FROM notes WHERE id=?", (i_arg(a, "id", 0),))
    return "Deleted." if cur.rowcount else "No such note."


# ---- plan / tasks / checkpoints / handoff -----------------------------------------------------
# The point of this block: the user may have to continue the work with a DIFFERENT AI at any moment (usage limit,
# crash, new chat). Everything the next agent needs - plan, todo list, state, working notes - must therefore live
# here and not only inside the first agent's chat. An agent's hidden reasoning cannot be captured by the server;
# only what the agent writes through these tools (plus the automatic file/command activity log) is preserved.
TASK_STATUS = ["todo", "doing", "done", "blocked"]
TASK_MARK = {"todo": "[ ]", "doing": "[~]", "done": "[x]", "blocked": "[!]"}
CP_KINDS = ["checkpoint", "decision", "blocker", "manual", "final", "auto"]
ACTIVITY_TOOLS = {"write_file", "edit_file", "replace_lines", "apply_patch", "move_path", "delete_path", "make_dir",
                  "undo", "run_command", "bg_start", "git_commit"}
_AUTO_CP_COUNT: dict[str, int] = {}


def as_text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return "\n".join("- " + str(i).strip() for i in v if str(i).strip())
    return str(v).strip()


def fmt_ts(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def quiet_project(args) -> str:
    try:
        return pick_project((args or {}).get("project"))[0]
    except Exception:
        return ACTIVE["name"] or ""


def save_note_rev(r):
    x("INSERT INTO note_rev(note_id, ts, title, body) VALUES(?,?,?,?)", (r["id"], time.time(), r["title"], r["body"]))


def plan_row(name):
    rows = q("SELECT * FROM notes WHERE project=? AND kind='plan' ORDER BY id LIMIT 1", (name,))
    return rows[0] if rows else None


def log_activity(project, tool_name, summary, source="agent"):
    x("INSERT INTO activity(project, ts, source, tool, summary) VALUES(?,?,?,?,?)",
      (project or "", time.time(), source, tool_name, summary[:400]))


def log_tool_activity(tool_name, args, text):
    try:
        if tool_name in ("write_file", "edit_file", "replace_lines", "delete_path", "make_dir"):
            s = s_arg(args, "path")
        elif tool_name == "move_path":
            s = f"{s_arg(args, 'src')} -> {s_arg(args, 'dst')}"
        elif tool_name in ("apply_patch", "undo"):
            s = text.split("\n", 1)[0]
        elif tool_name == "run_command":
            code = text.split("\n", 1)[0].split("|")[0].replace("exit_code:", "").strip()
            s = f"`{s_arg(args, 'command')[:200]}` -> exit {code}"
        elif tool_name == "git_commit":
            s = f"commit: {s_arg(args, 'message')[:200]}"
        else:
            s = f"`{s_arg(args, 'command')[:200]}`"
        proj = quiet_project(args)
        log_activity(proj, tool_name, s)
        if proj:
            _AUTO_CP_COUNT[proj] = _AUTO_CP_COUNT.get(proj, 0) + 1
            if _AUTO_CP_COUNT[proj] >= 8:
                _AUTO_CP_COUNT[proj] = 0
                recent = q("SELECT tool, summary FROM activity WHERE project=? ORDER BY id DESC LIMIT 8", (proj,))
                items = "\n".join(f"- {r['tool']}: {r['summary']}" for r in reversed(recent))
                x("INSERT INTO checkpoints(project, ts, agent, kind, summary, state, next_steps, thinking, files, "
                  "decisions, blockers) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (proj, time.time(), "server", "auto", "Auto-checkpoint after recent edits/commands", items, "", "", "", "", ""))
    except Exception as e:
        log("activity log failed:", e)


def tasks_text(name, include_done=True) -> str:
    rows = q("SELECT * FROM tasks WHERE project=? ORDER BY pos, id", (name,))
    ids = {r["id"] for r in rows}
    kids = {}
    for r in rows:
        kids.setdefault(r["parent_id"] if r["parent_id"] in ids else None, []).append(r)
    out = []

    def walk(pid, lvl):
        for r in kids.get(pid, []):
            if r["status"] == "done" and not include_done:
                continue
            line = "  " * lvl + f"{TASK_MARK.get(r['status'], '[ ]')} #{r['id']} {r['title']}"
            if r["detail"]:
                line += f" - {r['detail'][:240]}"
            out.append(line)
            walk(r["id"], lvl + 1)

    walk(None, 0)
    return "\n".join(out)


@tool("plan_set",
      "Save the project's GOAL and PLAN (markdown): what is being built, the approach, key files, constraints, acceptance "
      "criteria. Call it BEFORE starting substantial work and update it when the plan changes. Previous versions are kept as "
      "revisions, so nothing is lost. A different AI can pick the plan up later with plan_get / handoff_get.",
      {"plan": S("Full plan as markdown (or text to append when mode='append')."),
       "mode": S("'replace' (default) or 'append'.", enum=["replace", "append"]), "project": PROJ}, ["plan"], kind="meta")
def t_plan_set(a):
    name = pick_project(a.get("project"))[0]
    body = s_arg(a, "plan").strip()
    if not body:
        raise ToolError("plan must not be empty.")
    now, r = time.time(), plan_row(name)
    if r:
        new = (r["body"].rstrip() + "\n\n" + body) if s_arg(a, "mode") == "append" else body
        save_note_rev(r)
        x("UPDATE notes SET body=?, updated=? WHERE id=?", (new, now, r["id"]))
        return f"Plan updated ({len(new)} chars). Earlier version kept in revisions."
    x("INSERT INTO notes(project, kind, title, body, tags, path, pinned, created, updated) VALUES(?,?,?,?,?,?,?,?,?)",
      (name, "plan", "Project goal & plan", body, "", "", 0, now, now))
    return f"Plan saved ({len(body)} chars)."


@tool("plan_get", "Read the project's saved goal & plan.", {"project": PROJ}, kind="read")
def t_plan_get(a):
    name = pick_project(a.get("project"))[0]
    r = plan_row(name)
    return f"(last updated {fmt_ts(r['updated'])})\n{r['body']}" if r else "No plan saved yet. Create one with plan_set."


@tool("task_upsert",
      "Create/update the project's TODO list (like a todo tool, but persistent and shared with every AI and with the user's UI). "
      "Items with id update that task; items without id are matched by exact title or created. Keep exactly one task 'doing'. "
      "replace=true also removes open tasks that are NOT in your list (done tasks are always kept).",
      {"tasks": {"type": "array", "description": "Tasks to create/update.",
                 "items": {"type": "object", "properties": {
                     "id": {"type": "integer", "description": "Existing task id (optional)."},
                     "title": {"type": "string"}, "status": {"type": "string", "enum": TASK_STATUS},
                     "detail": {"type": "string", "description": "Short note: files involved, blockers, result."},
                     "parent_id": {"type": "integer", "description": "Make it a subtask of this task id."}}}},
       "replace": B("Remove open tasks not mentioned in this call."), "agent": S("Your name (e.g. 'claude', 'codex')."),
       "project": PROJ}, ["tasks"], kind="meta")
def t_task_upsert(a):
    name = pick_project(a.get("project"))[0]
    items = a.get("tasks")
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            raise ToolError("tasks must be an array of objects.")
    if not isinstance(items, list) or not items:
        raise ToolError("tasks must be a non-empty array.")
    now, agent, touched, order = time.time(), s_arg(a, "agent"), set(), []
    base = q("SELECT COALESCE(MAX(pos), 0) m FROM tasks WHERE project=?", (name,))[0]["m"]
    pos = base
    for it in items:
        if isinstance(it, str):
            it = {"title": it}
        if not isinstance(it, dict):
            continue
        status = it.get("status")
        if status is not None and status not in TASK_STATUS:
            raise ToolError(f"status must be one of {TASK_STATUS}")
        row, by_title = None, False
        if it.get("id") is not None:
            try:
                rid = int(it["id"])
            except (TypeError, ValueError):
                raise ToolError("task id must be an integer")
            rs = q("SELECT * FROM tasks WHERE id=? AND project=?", (rid, name))
            if not rs:
                raise ToolError(f"No task #{rid} in this project.")
            row = rs[0]
        elif str(it.get("title", "")).strip():
            rs = q("SELECT * FROM tasks WHERE project=? AND lower(title)=lower(?) LIMIT 1",
                   (name, str(it["title"]).strip()))
            row, by_title = (rs[0] if rs else None), True
        if row:
            x("UPDATE tasks SET title=?, status=?, detail=?, parent_id=?, agent=COALESCE(NULLIF(?, ''), agent), updated=? "
              "WHERE id=?",
              (row["title"] if by_title else str(it.get("title") or row["title"]).strip(), status or row["status"],
               str(it["detail"]) if "detail" in it else row["detail"], it.get("parent_id", row["parent_id"]),
               agent, now, row["id"]))
            tid = row["id"]
        else:
            title = str(it.get("title", "")).strip()
            if not title:
                raise ToolError("every new task needs a title.")
            pos += 1
            tid = x("INSERT INTO tasks(project, title, status, detail, parent_id, pos, agent, created, updated) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (name, title, status or "todo", str(it.get("detail", "")), it.get("parent_id"), pos, agent,
                     now, now)).lastrowid
        touched.add(tid)
        order.append(tid)
    removed = 0
    if b_arg(a, "replace"):
        for r in q("SELECT id FROM tasks WHERE project=? AND status!='done'", (name,)):
            if r["id"] not in touched:
                x("DELETE FROM tasks WHERE id=?", (r["id"],))
                removed += 1
        for i, tid in enumerate(order, 1):  # the list order is the new order
            x("UPDATE tasks SET pos=? WHERE id=?", (base + i, tid))
    return f"{len(touched)} task(s) saved" + (f", {removed} removed" if removed else "") + ".\n" + tasks_text(name)


@tool("task_list", "Show the project's todo list ([ ] todo, [~] doing, [!] blocked, [x] done).",
      {"include_done": B("Include finished tasks (default true)."), "project": PROJ}, kind="read")
def t_task_list(a):
    name = pick_project(a.get("project"))[0]
    return tasks_text(name, include_done=b_arg(a, "include_done", True)) or "No tasks yet. Create them with task_upsert."


@tool("task_delete", "Delete a task by id.", {"id": I("Task id."), "project": PROJ}, ["id"], kind="meta")
def t_task_delete(a):
    name = pick_project(a.get("project"))[0]
    cur = x("DELETE FROM tasks WHERE id=? AND project=?", (i_arg(a, "id", 0), name))
    x("UPDATE tasks SET parent_id=NULL WHERE parent_id=? AND project=?", (i_arg(a, "id", 0), name))
    return "Deleted." if cur.rowcount else "No such task."


@tool("checkpoint",
      "SAVE YOUR PROGRESS so another AI (or you, in a new chat) can continue exactly from here. Call it after every meaningful "
      "step, BEFORE starting a long analysis/refactor, and whenever you make a decision. Put your working notes in `thinking` "
      "(hypotheses, rejected options, partial findings, what you were about to do) - reasoning that is not saved here is lost "
      "if you are cut off (usage limit, crash).",
      {"summary": S("One line: what was just done / decided."),
       "state": S("Current state: what is finished, what is half-done, what is verified/untested."),
       "next_steps": S("Concrete next steps, in order (markdown list)."),
       "thinking": S("Your working notes / reasoning so far that the next agent needs."),
       "files": A("Files created/changed/relevant (paths)."), "decisions": A("Decisions made, each with the reason."),
       "blockers": A("Open problems, questions for the user, failing tests."),
       "kind": S("checkpoint (default) | decision | blocker | manual | final", enum=CP_KINDS),
       "agent": S("Your name (e.g. 'claude', 'codex', 'gemini')."), "project": PROJ}, ["summary"], kind="meta")
def t_checkpoint(a):
    name = pick_project(a.get("project"))[0]
    summary = s_arg(a, "summary").strip()
    if not summary:
        raise ToolError("summary is required.")
    kind = s_arg(a, "kind", "checkpoint")
    cur = x("INSERT INTO checkpoints(project, ts, agent, kind, summary, state, next_steps, thinking, files, decisions, "
            "blockers) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (name, time.time(), s_arg(a, "agent") or "agent", kind if kind in CP_KINDS else "checkpoint", summary[:1000],
             as_text(a.get("state")), as_text(a.get("next_steps")), as_text(a.get("thinking")), as_text(a.get("files")),
             as_text(a.get("decisions")), as_text(a.get("blockers"))))
    _AUTO_CP_COUNT[name] = 0
    n = q("SELECT COUNT(*) c FROM tasks WHERE project=? AND status!='done'", (name,))[0]["c"]
    return f"Checkpoint #{cur.lastrowid} saved ({n} open task(s)). Checkpoint again after the next meaningful step."


def cp_text(r, full=True) -> str:
    s = f"[{fmt_ts(r['ts'])}] {r['agent'] or 'agent'} ({r['kind']}): {r['summary']}"
    if full:
        for label, key in (("State", "state"), ("Next steps", "next_steps"), ("Working notes / reasoning", "thinking"),
                           ("Blockers / open questions", "blockers"), ("Files", "files"), ("Decisions", "decisions")):
            if r[key]:
                s += f"\n**{label}:**\n{r[key]}"
    return s


def git_summary(root, max_chars=2500) -> str:
    try:
        if not (Path(root) / ".git").exists() or not shutil.which("git"):
            return ""

        def run(*cmd):
            r = subprocess.run(["git", "-C", str(root), *cmd], capture_output=True, timeout=20)
            return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else ""

        parts = []
        st = run("status", "--short", "-uall")
        if st:
            parts.append(st)
        ds = run("diff", "--stat", "HEAD")
        if ds:
            parts.append(ds)
        lg = run("log", "-n", "5", "--oneline")
        if lg:
            parts.append("Recent commits:\n" + lg)
        return clip("\n\n".join(parts), max_chars, "git output cut")
    except Exception:
        return ""


def resume_text(name) -> str:
    """Compact 'where did the previous agent stop' block, embedded in get_context."""
    parts = []
    plan = plan_row(name)
    if plan:
        parts.append("Goal & plan:\n" + clip(plan["body"], 1800, "full plan: plan_get"))
    tt = tasks_text(name, include_done=False)
    if tt:
        parts.append("Open tasks:\n" + tt)
    cps = q("SELECT * FROM checkpoints WHERE project=? ORDER BY id DESC LIMIT 1", (name,))
    if cps:
        r = cps[0]
        s = f"Last checkpoint [{fmt_ts(r['ts'])}, {r['agent']}]: {r['summary']}"
        for label, key in (("State", "state"), ("Next steps", "next_steps"), ("Blockers", "blockers")):
            if r[key]:
                s += f"\n{label}: {clip(r[key], 800)}"
        parts.append(s)
        n = q("SELECT COUNT(*) c FROM activity WHERE project=? AND ts>?", (name, r["ts"]))[0]["c"]
        if n:
            parts.append(f"{n} file/command action(s) happened AFTER that checkpoint (the agent may have been cut off) - "
                         "see handoff_get.")
    return "\n\n".join(parts)


def build_handoff(name, root, budget=14000) -> str:
    budget = max(3000, min(80000, int(budget)))
    plan = plan_row(name)
    cps = q("SELECT * FROM checkpoints WHERE project=? ORDER BY id DESC LIMIT 60", (name,))
    n_tasks = q("SELECT COUNT(*) c FROM tasks WHERE project=?", (name,))[0]["c"]
    head = (f"# HANDOFF - {name}\nRoot: {root}\nGenerated: {fmt_ts(time.time())}\n\n"
            "You are taking over unfinished work from a previous AI agent that was interrupted. Resume exactly from the "
            "state below: do NOT start over, re-plan from scratch or redo finished work. First call get_context (and "
            "verify the listed changes in the actual files), then continue with the first open task / 'Next steps'. "
            "Keep the task list (task_upsert) and checkpoints (checkpoint) updated as you go.\n")
    if not plan and not cps and not n_tasks:
        head += ("\nNo plan, tasks or checkpoints are recorded yet. Ask the user for the goal, then start with plan_set "
                 "and task_upsert.\n")
    parts = [head]

    def add(title, body, cap=None):
        body = (body or "").strip()
        room = budget - sum(len(p) for p in parts)
        if not body or room < 250:
            return
        parts.append(f"## {title}\n" + clip(body, min(cap or room, room),
                                            "cut to fit the budget - use a bigger budget or plan_get / note_search") + "\n")

    if plan:
        add("Goal & plan", plan["body"], budget * 40 // 100)
    if cps:
        add("Where the previous agent stopped (latest checkpoint)", cp_text(cps[0]), budget * 30 // 100)
    done = q("SELECT title FROM tasks WHERE project=? AND status='done' ORDER BY updated DESC LIMIT 30", (name,))
    tt = tasks_text(name, include_done=False)
    if done:
        tt += ("\n\n" if tt else "") + "Done: " + "; ".join(r["title"] for r in done)
    add("Tasks ([ ] todo, [~] doing, [!] blocked, [x] done)", tt, budget * 20 // 100)
    last_ts = cps[0]["ts"] if cps else 0
    act = q("SELECT * FROM activity WHERE project=? AND ts>? ORDER BY id DESC LIMIT 40", (name, last_ts))
    if act:
        add("Since the last checkpoint (the agent may have been cut off during this - verify these changes)",
            "\n".join(f"{time.strftime('%H:%M', time.localtime(r['ts']))} {r['tool']}: {r['summary']}"
                      for r in reversed(act)), 3500)
    add("Uncommitted changes in the working tree (git)", git_summary(root), 2500)
    dec, seen = [], set()
    for r in cps:
        for line in (r["decisions"] or "").split("\n"):
            line = line.strip().lstrip("-").strip()
            if line and line not in seen:
                seen.add(line)
                dec.append("- " + line)
    for r in q("SELECT title, body FROM notes WHERE project IN (?, '') AND kind='decision' ORDER BY updated DESC LIMIT 15",
               (name,)):
        line = f"{r['title']}: {clip(r['body'] or '', 300)}"
        if line not in seen:
            seen.add(line)
            dec.append("- " + line)
    add("Decisions & constraints so far", "\n".join(dec[:40]), 3500)
    if len(cps) > 1:
        add("Earlier checkpoints (newest first)", "\n".join(cp_text(r, full=False) for r in cps[1:9]), 2500)
    pins = q("SELECT * FROM notes WHERE project IN (?, '') AND pinned=1 AND kind!='plan' ORDER BY updated DESC LIMIT 10",
             (name,))
    add("Pinned notes", "\n\n".join(note_line(r, 1200) for r in pins), 4000)
    return "\n".join(parts)


@tool("handoff_get",
      "Build the HANDOFF BRIEFING for continuing the work: goal & plan, where the previous agent stopped (state, next steps, "
      "its saved working notes), task list, file/command actions since its last checkpoint, uncommitted git changes, "
      "decisions. Call this when you take over work from another agent (get_context also shows a short version).",
      {"budget_chars": I("Size budget (default 14000 chars, about 3500 tokens; max 80000)."), "project": PROJ}, kind="read")
def t_handoff_get(a):
    name, root = pick_project(a.get("project"))
    return build_handoff(name, root, i_arg(a, "budget_chars", 14000, 3000, 80000))


# ----------------------------------------------------------------------------------------
# MCP protocol
# ----------------------------------------------------------------------------------------
INSTRUCTIONS = """You are connected to CodebaseMCP: a local Claude-Code-equivalent server that indexes the user's codebase(s) and gives you full local file, search, git, diagnostics, terminal, web fetch, and persistent memory tools on their PC.

Act autonomously like Claude Code:
1. Start every task with get_context (pass a short `query` describing the task). If the user asks about a folder that is not registered yet, call project_add with its absolute folder path immediately.
2. Locate before reading or editing: use search_code (ranked full-text), find_symbol, find_references (all call sites before refactoring), file_outline, grep (exact/regex), and glob. Then read_file with start_line/end_line instead of dumping whole files. Use web_fetch to read docs or localhost URLs when needed.
3. Implement & verify: edit with edit_file (exact, unique match) or replace_lines; write_file for new files; apply_patch for unified diffs. Every file change is backed up (undo / edit_history). After edits, ALWAYS verify with get_diagnostics and run tests/build with run_command (or term_open/term_send for persistent interactive shells, bg_start for dev servers/watchers). Review git_status / git_diff before finishing.
4. Persist knowledge: save durable architecture, decisions (with reasons), conventions, and gotchas with note_save. Pin (pinned=true) the few notes every future session must see.
5. Never guess paths, signatures, APIs, or test results - verify them directly via tools. The index refreshes automatically; use project_reindex(wait=true) after large external changes.

HANDOFF PROTOCOL - the user may continue your work in another chat or AI at any moment if free-tier limits run out, and nothing in your chat history survives that. Keep state saved HERE:
- If get_context shows a 'Resume state', continue from it rather than re-planning or redoing finished work (call handoff_get for the full briefing and verify listed changes).
- Before substantial work: call plan_set and task_upsert (keep exactly one task 'doing').
- While working: update task statuses, and call checkpoint after meaningful steps and before large refactors (with `thinking` and concrete `next_steps`).
- When finished or stopping: call checkpoint with kind='final' (what is done, verified, and what remains)."""


def call_tool(name: str, args: dict):
    t = TOOLS.get(name)
    if t is None:
        raise KeyError(name)
    if not tool_enabled(t):
        return {"content": [{"type": "text", "text": f"Tool '{name}' is disabled (server started with --read-only / --no-shell)."}],
                "isError": True}
    try:
        text = t["fn"](args if isinstance(args, dict) else {})
        if name in ACTIVITY_TOOLS and isinstance(text, str):
            log_tool_activity(name, args if isinstance(args, dict) else {}, text)
        return {"content": [{"type": "text", "text": text if isinstance(text, str) else json.dumps(text, indent=2)}],
                "isError": False}
    except ToolError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:
        log(f"tool {name} crashed:\n{traceback.format_exc()}")
        return {"content": [{"type": "text", "text": f"Internal error in {name}: {type(e).__name__}: {e}"}], "isError": True}


def rpc_error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg):
    """Handle one JSON-RPC message; return a response dict or None (notifications)."""
    if not isinstance(msg, dict):
        return rpc_error(None, -32600, "Invalid request")
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    is_request = method is not None and "id" in msg
    if method is None:  # a response from the client - ignore
        return None
    try:
        if method == "initialize":
            pv = params.get("protocolVersion")
            result = {"protocolVersion": pv if pv in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": SERVER_NAME, "version": VERSION}, "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t["def"] for t in TOOLS.values() if tool_enabled(t)]}
        elif method == "tools/call":
            try:
                result = call_tool(params.get("name"), params.get("arguments") or {})
            except KeyError:
                return rpc_error(mid, -32602, f"Unknown tool: {params.get('name')}")
        elif method == "resources/list":
            result = {"resources": []}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        elif method.startswith("notifications/"):
            return None
        else:
            return rpc_error(mid, -32601, f"Method not found: {method}") if is_request else None
    except Exception as e:
        log(traceback.format_exc())
        return rpc_error(mid, -32603, f"Internal error: {e}") if is_request else None
    return {"jsonrpc": "2.0", "id": mid, "result": result} if is_request else None


def serve_stdio():
    for stream in (sys.stdout, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    try:
        sys.stdout.reconfigure(newline="\n")
    except Exception:
        pass
    wlock = threading.Lock()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)

    def send(obj):
        with wlock:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def work(m):
        r = handle(m)
        if r is not None:
            send(r)

    log(f"v{VERSION} ready on stdio (state dir: {HOME})")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            send(rpc_error(None, -32700, "Parse error"))
            continue
        for m in (msg if isinstance(msg, list) else [msg]):
            pool.submit(work, m)
    pool.shutdown(wait=True)


# ---- HTTP (streamable HTTP + legacy SSE) --------------------------------------------------
SSE_SESSIONS: dict = {}
SERVER_PORT = [0]


# ---- JSON API used by the web UI (codebase_ui.html) ---------------------------------------
class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def app_dir() -> Path:
    """Folder holding bundled resources (the UI file): next to this script, or PyInstaller's unpack dir."""
    return Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)


UI_FILE = app_dir() / "codebase_ui.html"


def api_tree(name, root, rel):
    d = resolve(root, rel or ".", must_exist=True)
    if not d.is_dir():
        raise ToolError("Not a directory")
    pats = load_gitignore(Path(root))
    base = rel_of(root, d)
    base = "" if base == "." else base
    out = []
    try:
        entries = list(os.scandir(str(d)))
    except OSError as e:
        raise ToolError(str(e))
    for e in entries[:5000]:
        if e.name == ".git":
            continue
        is_dir = e.is_dir(follow_symlinks=False)
        r = (base + "/" + e.name).lstrip("/")
        ignored = e.name in ALWAYS_IGNORE or (is_dir and e.name in FALLBACK_IGNORE) or gitignored(pats, r, is_dir)
        size = 0
        if not is_dir:
            try:
                size = e.stat().st_size
            except OSError:
                pass
        out.append({"name": e.name, "path": r, "dir": is_dir, "size": size, "ignored": bool(ignored)})
    out.sort(key=lambda i: (not i["dir"], i["name"].lower()))
    return {"path": base, "entries": out}


def api_file_get(root, rel):
    p = resolve(root, rel, must_exist=True)
    if not p.is_file():
        raise ToolError("Not a file")
    st = p.stat()
    info = {"path": rel_of(root, p), "size": st.st_size, "mtime_ns": str(st.st_mtime_ns), "lang": lang_of(p.name)}  # str: JS numbers lose ns precision
    if st.st_size > 5 * 1024 * 1024:
        return {**info, "too_large": True}
    try:
        text, meta = read_text_file(p)
    except ToolError as e:
        return {**info, "binary": True, "message": str(e)}
    return {**info, "content": text, "crlf": meta["crlf"], "bom": meta["bom"], "enc": meta["enc"],
            "lines": len(lines_of(text))}


def api_file_put(name, root, body):
    if CFG["read_only"]:
        raise ApiError(403, "The server runs in --read-only mode.")
    rel, content = body.get("path") or "", body.get("content")
    if not rel or not isinstance(content, str):
        raise ToolError("path and content are required")
    p = resolve(root, rel)
    meta, backup, existed = None, None, p.exists()
    if existed:
        if p.is_dir():
            raise ToolError("Path is a directory")
        exp = body.get("mtime_ns")
        if exp is not None and not body.get("force") and p.stat().st_mtime_ns != int(exp):
            raise ApiError(409, "The file changed on disk since you opened it.")
        try:
            _, meta = read_text_file(p)
        except ToolError:
            meta = None
        backup = snapshot(p)
    write_text_file(p, content, meta)
    hid = hist_add(name, "edit" if existed else "write", p, backup)
    log_activity(name, "ui_edit", rel_of(root, p), source="user")
    after_change(p)
    return {"ok": True, "mtime_ns": str(p.stat().st_mtime_ns), "history_id": hid}


def api_search(name, text, limit=30):
    hits, toks = search_chunks(name, text, limit)
    return {"hits": [{"path": h["path"], "start": h["start_line"], "end": h["end_line"],
                      "snippet": snippet(h["content"], h["start_line"], toks)} for h in hits],
            "indexing": INDEX_STATE.get(name, {}).get("state") == "indexing"}


def api_dash(name, root):
    plan = plan_row(name)
    st = INDEX_STATE.get(name, {})
    files = q("SELECT COUNT(*) c FROM files WHERE project=? AND lang!='~skip'", (name,))[0]["c"]
    rows = lambda sql, p=(): [dict(r) for r in q(sql, p)]
    return {
        "project": name, "root": str(root), "read_only": CFG["read_only"], "no_shell": CFG["no_shell"],
        "index": {"state": st.get("state", "idle"), "done": st.get("done", 0), "total": st.get("total", 0),
                  "files": files, "last": st.get("last")},
        "plan": {"id": plan["id"], "body": plan["body"], "updated": plan["updated"]} if plan else None,
        "tasks": rows("SELECT * FROM tasks WHERE project=? ORDER BY pos, id", (name,)),
        "checkpoints": rows("SELECT * FROM checkpoints WHERE project=? ORDER BY id DESC LIMIT 60", (name,)),
        "activity": rows("SELECT * FROM activity WHERE project=? ORDER BY id DESC LIMIT 120", (name,)),
        "notes": rows("SELECT id, project, kind, title, substr(body, 1, 20000) AS body, tags, path, pinned, updated "
                      "FROM notes WHERE project IN (?, '') AND kind!='plan' ORDER BY pinned DESC, updated DESC LIMIT 300",
                      (name,)),
        "now": time.time()}


def api_term(method, action, qs, body):
    """Terminal dock API (local UI only). Output travels as base64 so UTF-8 split across chunks is safe."""
    try:
        if action == "list":
            return {"terminals": TERMS.list(), "default_shell": cbmcp_terminal.default_shell()[0]}
        if action == "new" and method == "POST":
            cwd = s_arg(body, "cwd")
            if not cwd:
                try:
                    _, r = pick_project(body.get("project"))
                    cwd = str(r)
                except Exception:
                    cwd = str(Path.home())
            if not os.path.isdir(cwd):
                raise ApiError(400, f"Not a folder: {cwd}")
            shell = body.get("shell")
            t = TERMS.new(cwd, shell=[shell] if isinstance(shell, str) and shell else None,
                          cols=i_arg(body, "cols", 120, 10, 500), rows=i_arg(body, "rows", 30, 3, 200),
                          force_pipe=bool(body.get("force_pipe")))
            return t.info()
        tid = qs.get("id") or body.get("id") or ""
        t = TERMS.get(tid)
        if action == "read":
            data, off, trunc = t.read(i_arg(qs, "since", 0, 0, 1 << 62), wait=min(float(qs.get("wait", 0) or 0), 25.0))
            return {"data": base64.b64encode(data).decode("ascii"), "offset": off, "truncated": trunc,
                    "alive": t.alive, "exit_code": t.exit_code}
        if action == "write" and method == "POST":
            t.write(s_arg(body, "data"))
            return {"ok": True}
        if action == "resize" and method == "POST":
            t.resize(i_arg(body, "cols", 120, 10, 500), i_arg(body, "rows", 30, 3, 200))
            return {"ok": True}
        if action == "close" and method == "POST":
            TERMS.close(tid)
            return {"ok": True}
    except KeyError as e:
        raise ApiError(404, str(e.args[0]))
    except (RuntimeError, OSError) as e:
        raise ApiError(400, str(e))
    raise ApiError(404, f"Unknown terminal endpoint {action}")


def api_dispatch(method, path, qs, body):
    if path == "/api/info":
        return {"version": VERSION, "read_only": CFG["read_only"], "no_shell": CFG["no_shell"],
                "unrestricted": CFG["unrestricted"], "projects": list(get_projects())}
    if path == "/api/projects":
        return {"projects": [{"name": n, "root": r, "state": INDEX_STATE.get(n, {}).get("state", "idle")}
                             for n, r in get_projects().items()]}
    if path == "/api/project_add" and method == "POST":
        res = call_tool("project_add", body)
        return {"text": res["content"][0]["text"], "isError": res["isError"]}
    if path.startswith("/api/term/"):
        return api_term(method, path[len("/api/term/"):], qs, body)
    if path == "/api/connect_info":
        sc = stdio_command()
        base = f"http://127.0.0.1:{SERVER_PORT[0]}" if SERVER_PORT[0] else ""
        cd_args = [*sc["args"], "--ui-port", str(SERVER_PORT[0] or 8765)]
        return {"version": VERSION, "token": CFG["token"], "http_url": base + "/mcp" if base else "",
                "stdio": sc, "browser_found": bool(find_browser_exe()), "sites": list(AI_SITES),
                "claude_config_path": str(claude_desktop_config_path()),
                "claude_desktop": {"mcpServers": {"codebase": {"command": sc["command"], "args": cd_args}}},
                "state_dir": str(HOME)}
    if path == "/api/install_claude" and method == "POST":
        return install_claude_desktop(
            projects=body.get("projects") if isinstance(body.get("projects"), list) else None,
            ui_port=i_arg(body, "ui_port", SERVER_PORT[0] or 8765, 0, 65535),
            unrestricted=bool(body.get("unrestricted", CFG["unrestricted"])),
        )
    if path == "/api/ai_browser" and method == "POST":
        sites = body.get("sites")
        return {"profile": open_ai_browser(sites if isinstance(sites, list) else None)}
    if path == "/api/quit" and method == "POST":  # "Quit" button of the desktop app
        threading.Timer(0.4, lambda: os._exit(0)).start()
        return {"ok": True}
    name, root = pick_project(qs.get("project") or body.get("project"))
    root = Path(root)
    if path == "/api/rev":  # tiny change-detector the UI polls; the full dashboard is fetched only when it changes
        sc = lambda sql, p=(): tuple(q(sql, p)[0])
        st = INDEX_STATE.get(name, {})
        rev = "|".join(str(v) for v in (
            sc("SELECT COALESCE(MAX(id), 0) FROM checkpoints WHERE project=?", (name,))
            + sc("SELECT COALESCE(MAX(id), 0) FROM activity WHERE project=?", (name,))
            + sc("SELECT COALESCE(MAX(updated), 0), COUNT(*) FROM tasks WHERE project=?", (name,))
            + sc("SELECT COALESCE(MAX(updated), 0), COUNT(*) FROM notes WHERE project IN (?, '')", (name,))
            + sc("SELECT COALESCE(MAX(updated), 0) FROM notes WHERE project=? AND kind='plan'", (name,))))
        return {"rev": rev, "index": {"state": st.get("state", "idle"), "done": st.get("done", 0),
                                      "total": st.get("total", 0), "last": st.get("last"),
                                      "files": sc("SELECT COUNT(*) FROM files WHERE project=? AND lang!='~skip'",
                                                  (name,))[0]}}
    if path == "/api/dash":
        return api_dash(name, root)
    if path == "/api/tree":
        return api_tree(name, root, qs.get("path", ""))
    if path == "/api/file" and method == "GET":
        if qs.get("stat"):
            p = resolve(root, qs.get("path", ""), must_exist=True)
            return {"mtime_ns": str(p.stat().st_mtime_ns)}
        return api_file_get(root, qs.get("path", ""))
    if path == "/api/file" and method == "PUT":
        return api_file_put(name, root, body)
    if path == "/api/search":
        return api_search(name, qs.get("q", ""), i_arg(qs, "limit", 30, 1, 100))
    if path == "/api/handoff":
        return {"text": build_handoff(name, root, i_arg(qs, "budget", 14000, 3000, 80000))}
    if path == "/api/note_revisions":
        return {"revisions": [dict(r) for r in q("SELECT id, ts, title, body FROM note_rev WHERE note_id=? "
                                                  "ORDER BY id DESC LIMIT 30", (i_arg(qs, "id", 0),))]}
    if path == "/api/call" and method == "POST":
        args = dict(body.get("args") or {})
        args.setdefault("project", name)
        res = call_tool(s_arg(body, "name"), args)
        return {"text": res["content"][0]["text"], "isError": res["isError"]}
    raise ApiError(404, f"Unknown API endpoint {path}")


def status_html() -> bytes:
    rows = "".join(f"<tr><td>{n}</td><td>{r}</td><td>{INDEX_STATE.get(n, {}).get('state', 'idle')}</td></tr>"
                   for n, r in get_projects().items()) or "<tr><td colspan=3>no projects</td></tr>"
    return (f"<!doctype html><meta charset=utf-8><title>CodebaseMCP</title>"
            f"<body style='font-family:system-ui;max-width:760px;margin:40px auto'>"
            f"<h2>CodebaseMCP v{VERSION}</h2><p>Streamable HTTP: <code>/mcp</code> &middot; Legacy SSE: <code>/sse</code></p>"
            f"<table border=1 cellpadding=6 cellspacing=0><tr><th>project</th><th>root</th><th>index</th></tr>{rows}</table>"
            f"<p>{len(TOOLS)} tools &middot; mode: read_only={CFG['read_only']} no_shell={CFG['no_shell']} "
            f"unrestricted={CFG['unrestricted']}</p></body>").encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CodebaseMCP/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def _authorized(self) -> bool:
        tok = CFG["token"]
        if not tok:
            return True
        cands = []
        h = self.headers.get("Authorization", "")
        if h.lower().startswith("bearer "):
            cands.append(h[7:].strip())
        cands.append(self.headers.get("X-API-Key", ""))
        cands += parse_qs(urlparse(self.path).query).get("token", [])
        return any(secrets.compare_digest(c.encode(), tok.encode()) for c in cands if c)

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Referrer-Policy", "no-referrer")  # the UI URL carries the token
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _deny(self):
        self._send(401, b'{"error":"unauthorized"}', extra={"WWW-Authenticate": "Bearer"})

    def _ui(self):
        try:
            data = UI_FILE.read_bytes()
        except OSError:
            return self._send(404, b"codebase_ui.html must be next to codebase_mcp.py", "text/plain")
        self._send(200, data, "text/html; charset=utf-8", {"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    def _api(self, method):
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            body = self._read_json() if method in ("POST", "PUT") else None
            res = api_dispatch(method, u.path, qs, body if isinstance(body, dict) else {})
            self._send(200, json.dumps(res, ensure_ascii=False, default=str).encode("utf-8"))
        except ApiError as e:
            self._send(e.code, json.dumps({"error": str(e)}).encode("utf-8"))
        except ToolError as e:
            self._send(400, json.dumps({"error": str(e)}).encode("utf-8"))
        except Exception as e:
            log(traceback.format_exc())
            self._send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode("utf-8"))

    def do_PUT(self):
        if not self._authorized():
            return self._deny()
        if urlparse(self.path).path.startswith("/api/"):
            return self._api("PUT")
        self._send(404, b'{"error":"not found"}')

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self._send(200, b'{"ok":true}')
        if path in ("/", "/ui", "/index.html"):  # the page itself holds no secrets; every API call needs the token
            return self._ui()
        if not self._authorized():
            return self._deny()
        if path.startswith("/api/"):
            return self._api("GET")
        if path == "/status":
            return self._send(200, status_html(), "text/html; charset=utf-8")
        if path == "/sse":
            return self._sse()
        if path in ("/mcp", "/mcp/"):
            return self._send(405, b'{"error":"use POST"}', extra={"Allow": "POST"})
        self._send(404, b'{"error":"not found"}')

    def do_DELETE(self):
        if not self._authorized():
            return self._deny()
        self._send(200, b"{}")

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 50 * 1024 * 1024:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(n).decode("utf-8") if n else "null")

    def do_POST(self):
        u = urlparse(self.path)
        if not self._authorized():
            return self._deny()
        if u.path.startswith("/api/"):
            return self._api("POST")
        try:
            msg = self._read_json()
        except Exception as e:
            return self._send(400, json.dumps(rpc_error(None, -32700, f"Parse error: {e}")).encode())
        if u.path == "/messages":
            qq = SSE_SESSIONS.get((parse_qs(u.query).get("sessionId") or [""])[0])
            if qq is None:
                return self._send(404, b'{"error":"unknown session"}')
            self._send(202, b"Accepted", "text/plain")
            for m in (msg if isinstance(msg, list) else [msg]):
                r = handle(m)
                if r is not None:
                    qq.put(r)
            return
        if u.path not in ("/mcp", "/mcp/", "/"):
            return self._send(404, b'{"error":"not found"}')
        batch = isinstance(msg, list)
        msgs = msg if batch else [msg]
        extra = {}
        if any(isinstance(m, dict) and m.get("method") == "initialize" for m in msgs):
            extra["Mcp-Session-Id"] = uuid.uuid4().hex
        responses = [r for r in (handle(m) for m in msgs) if r is not None]
        if not responses:
            return self._send(202, b"", extra=extra)
        body = json.dumps(responses if batch else responses[0], ensure_ascii=False).encode("utf-8")
        self._send(200, body, extra=extra)

    def _sse_write(self, event, data):
        self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _sse(self):
        sid, qq = secrets.token_hex(16), queue.Queue()
        SSE_SESSIONS[sid] = qq
        self.send_response(200)
        for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache"),
                     ("Connection", "close"), ("X-Accel-Buffering", "no")):
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True
        tok = parse_qs(urlparse(self.path).query).get("token")
        try:
            self._sse_write("endpoint", f"/messages?sessionId={sid}" + (f"&token={tok[0]}" if tok else ""))
            while True:
                try:
                    self._sse_write("message", json.dumps(qq.get(timeout=15), ensure_ascii=False))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            SSE_SESSIONS.pop(sid, None)


def find_browser_exe():
    """Path of Chrome / Edge / Chromium, or None."""
    for c in ("google-chrome", "chrome", "chromium", "chromium-browser", "msedge", "microsoft-edge"):
        exe = shutil.which(c)
        if exe:
            return exe
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        base = os.environ.get(env)
        for sub in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
            if base and os.path.exists(os.path.join(base, sub)):
                return os.path.join(base, sub)
    for mp in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"):
        if os.path.exists(mp):
            return mp
    return None


AI_SITES = {"claude": "https://claude.ai/new", "chatgpt": "https://chatgpt.com/", "gemini": "https://gemini.google.com/app"}


def open_ai_browser(sites=None) -> str:
    """Open the dedicated 'AI browser': Chrome/Edge with its own profile folder, so you sign in to Claude / ChatGPT /
    Gemini once (Gmail) and stay signed in across restarts - separate from your everyday browser profile."""
    exe = find_browser_exe()
    if not exe:
        raise ToolError("Chrome or Edge was not found. Install one of them, or open the sites in any browser.")
    prof = HOME / "browser_profile"
    prof.mkdir(parents=True, exist_ok=True)
    urls = [AI_SITES[s] for s in (sites or ["claude", "chatgpt", "gemini"]) if s in AI_SITES]
    if not urls:
        raise ToolError("Unknown site. Choose from: " + ", ".join(AI_SITES))
    subprocess.Popen([exe, f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check", *urls],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return str(prof)


def stdio_command() -> dict:
    """How an MCP client should launch this server over stdio."""
    if getattr(sys, "frozen", False):
        cli = Path(sys.executable).parent / ("codebase-mcp.exe" if os.name == "nt" else "codebase-mcp")
        return {"command": str(cli), "args": []}
    py = sys.executable
    if os.name == "nt" and py.lower().endswith("pythonw.exe"):
        py = py[:-len("pythonw.exe")] + "python.exe"
    return {"command": py, "args": [str(Path(__file__).resolve())]}


def claude_desktop_config_path() -> Path:
    """Locate Claude Desktop's claude_desktop_config.json (including Windows Store MSIX installs)."""
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        pkgs = local_app / "Packages"
        if pkgs.is_dir():
            for pkg in sorted(pkgs.glob("Claude_*")):
                roam = pkg / "LocalCache" / "Roaming" / "Claude"
                if roam.is_dir() or (pkg / "LocalCache").is_dir():
                    return roam / "claude_desktop_config.json"
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return appdata / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def install_claude_desktop(projects=None, ui_port: int = 8765, unrestricted: bool = False) -> dict:
    """Register CodebaseMCP inside Claude Desktop's claude_desktop_config.json (preserving other servers)."""
    cfg_path = claude_desktop_config_path()
    data = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError) as e:
            raise ToolError(f"Existing config at {cfg_path} is invalid JSON: {e}")
    sc = stdio_command()
    args = list(sc["args"])
    for spec in (projects or []):
        args += ["--project", str(spec)]
    if ui_port:
        args += ["--ui-port", str(int(ui_port))]
    if unrestricted:
        args.append("--unrestricted")
    entry = {"command": sc["command"], "args": args}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers["codebase"] = entry
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"path": str(cfg_path), "entry": entry}


def open_ui(url: str):
    """Open the UI as an app-like window (Chrome/Edge --app) or fall back to the default browser."""
    exe = find_browser_exe()
    try:
        if exe:
            subprocess.Popen([exe, f"--app={url}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
    except Exception:
        pass
    webbrowser.open(url)


def start_ui_thread(host: str, port: int) -> bool:
    """For stdio mode: also serve the UI from this process (first process to grab the port wins)."""
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        log(f"UI port {port} is busy ({e}); not serving the UI from this process.")
        return False
    srv.daemon_threads = True
    SERVER_PORT[0] = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"Web UI: http://{host}:{SERVER_PORT[0]}/?token={CFG['token']}")
    return True


def serve_http(host: str, port: int):
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    SERVER_PORT[0] = srv.server_address[1]
    base = f"http://{host}:{SERVER_PORT[0]}"
    log(f"v{VERSION} listening on {base}")
    log(f"  Streamable HTTP : {base}/mcp")
    log(f"  Legacy SSE      : {base}/sse")
    log(f"  Web UI          : {base}/?token={CFG['token']}")
    log(f"  Auth token      : {CFG['token']}   (send 'Authorization: Bearer <token>' or append ?token=<token>)")
    log(f"  State dir       : {HOME}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ----------------------------------------------------------------------------------------
# Config / main
# ----------------------------------------------------------------------------------------
def load_config(rotate=False):
    cfgp = HOME / "config.json"
    data = {}
    try:
        data = json.loads(cfgp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if rotate or not data.get("token"):
        data["token"] = secrets.token_urlsafe(32)
        HOME.mkdir(parents=True, exist_ok=True)
        cfgp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(cfgp, 0o600)
        except OSError:
            pass
    CFG["token"] = data["token"]


def register_project_arg(spec: str):
    name = None
    if "=" in spec and not os.path.exists(spec):
        name, spec = spec.split("=", 1)
    t_project_add({"path": spec, **({"name": name} if name else {})})


def main():
    global HOME
    ap = argparse.ArgumentParser(description="CodebaseMCP - local MCP server: codebase index + file/shell tools + memory.")
    ap.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--project", action="append", default=[], metavar="[NAME=]PATH",
                    help="register a project at startup (repeatable)")
    ap.add_argument("--read-only", action="store_true", help="disable write and shell tools")
    ap.add_argument("--no-shell", action="store_true", help="disable shell tools")
    ap.add_argument("--unrestricted", action="store_true", help="file tools may access any path on this PC")
    ap.add_argument("--watch-interval", type=int, default=20, help="seconds between background re-scans (0 = off)")
    ap.add_argument("--max-file-kb", type=int, default=1024)
    ap.add_argument("--open", action="store_true", help="open the web UI in an app-like window on start")
    ap.add_argument("--ui-port", type=int, default=0,
                    help="stdio mode only: also serve the web UI on this port (e.g. 8765)")
    ap.add_argument("--home", help="state directory (default ~/.codebase_mcp or $CBMCP_HOME)")
    ap.add_argument("--rotate-token", action="store_true", help="generate a new HTTP token and exit")
    ap.add_argument("--print-token", action="store_true", help="print the HTTP token and exit")
    ap.add_argument("--install-claude", action="store_true", help="register this server in Claude Desktop config and exit")
    ap.add_argument("--call", nargs="+", metavar=("TOOL", "JSON_ARGS"), help="run one tool from the command line and exit")
    args = ap.parse_args()

    if args.home:
        HOME = Path(args.home)
    load_config(rotate=args.rotate_token)
    if args.rotate_token or args.print_token:
        print(CFG["token"])
        return
    if args.install_claude:
        res = install_claude_desktop(projects=args.project, ui_port=args.ui_port or 8765,
                                     unrestricted=args.unrestricted)
        print(f"Configured Claude Desktop at: {res['path']}")
        print(json.dumps({"mcpServers": {"codebase": res["entry"]}}, indent=2))
        return
    CFG.update(read_only=args.read_only, no_shell=args.no_shell, unrestricted=args.unrestricted,
               watch_interval=args.watch_interval, max_file_kb=args.max_file_kb)
    db()
    prune_history()
    for spec in args.project:
        try:
            register_project_arg(spec)
        except ToolError as e:
            log(f"--project {spec}: {e}")
    for n in get_projects():
        if args.call:
            scan_project(n)
        else:
            start_index(n)
    if args.call:
        tname = args.call[0]
        targs = json.loads(args.call[1]) if len(args.call) > 1 else {}
        if tname not in TOOLS:
            sys.exit(f"unknown tool {tname}; available: {', '.join(TOOLS)}")
        res = call_tool(tname, targs)
        print(res["content"][0]["text"])
        sys.exit(1 if res["isError"] else 0)
    if CFG["watch_interval"] > 0:
        threading.Thread(target=watcher_loop, daemon=True).start()
    ui_port = args.port if args.transport == "http" else args.ui_port
    if args.transport == "stdio" and args.ui_port:
        if not start_ui_thread(args.host, args.ui_port):
            ui_port = 0
    if args.open:
        if ui_port:
            threading.Timer(1.0, open_ui, [f"http://{args.host}:{ui_port}/?token={CFG['token']}"]).start()
        else:
            log("--open needs the HTTP transport or --ui-port.")
    if args.transport == "http":
        serve_http(args.host, args.port)
    else:
        serve_stdio()


if __name__ == "__main__":
    main()
