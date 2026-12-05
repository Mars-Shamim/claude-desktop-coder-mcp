#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Interactive persistent terminal sessions for CodebaseMCP (ConPTY / POSIX PTY / pipe fallback)."""
from __future__ import annotations

import collections
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

if os.name == "nt":
    import ctypes
    import ctypes.wintypes as wt
    import msvcrt
else:
    import fcntl
    import pty
    import struct
    import termios

MAX_BUF_BYTES = 1024 * 1024  # 1 MiB rolling output buffer per terminal

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CUR_ROW_RE = re.compile(r"\x1b\[(\d+);(\d+)[Hf]")
_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ESC_RE = re.compile(r"\x1b[@-Z\\-_]|\x1b[()#][A-Za-z0-9]")


def strip_ansi(text: str) -> str:
    """Remove ANSI/VT escape sequences and normalize carriage returns."""
    if not text:
        return ""
    text = _OSC_RE.sub("", text)
    text = _CUR_ROW_RE.sub(lambda m: "\n" if int(m.group(2)) == 1 else " ", text)
    text = _CSI_RE.sub("", text)
    text = _ESC_RE.sub("", text)
    text = text.replace("\r\n", "\n")
    # Collapse standalone carriage returns (progress spinners) per line
    out_lines = []
    for line in text.split("\n"):
        if "\r" in line:
            line = line.rsplit("\r", 1)[-1]
        out_lines.append(line)
    return "\n".join(out_lines)


def default_shell() -> list[str]:
    """Return the default interactive shell command list for the current OS."""
    if os.name == "nt":
        comspec = os.environ.get("COMSPEC")
        if comspec and os.path.exists(comspec):
            return [comspec]
        for cand in ("cmd.exe", "powershell.exe", "pwsh.exe"):
            exe = shutil.which(cand)
            if exe:
                return [exe]
        return ["cmd.exe"]
    sh = os.environ.get("SHELL")
    if sh and os.path.exists(sh):
        return [sh]
    for cand in ("bash", "zsh", "sh"):
        exe = shutil.which(cand)
        if exe:
            return [exe]
    return ["/bin/sh"]


def _resolve_shell(shell: list[str] | None) -> list[str]:
    if not shell:
        return default_shell()
    cmd = list(shell)
    exe = shutil.which(cmd[0]) or cmd[0]
    cmd[0] = exe
    return cmd


# ---- Windows ConPTY ctypes bindings ---------------------------------------------------------
if os.name == "nt":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wt.DWORD),
            ("lpSecurityDescriptor", wt.LPVOID),
            ("bInheritHandle", wt.BOOL),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD),
            ("lpReserved", wt.LPWSTR),
            ("lpDesktop", wt.LPWSTR),
            ("lpTitle", wt.LPWSTR),
            ("dwX", wt.DWORD),
            ("dwY", wt.DWORD),
            ("dwXSize", wt.DWORD),
            ("dwYSize", wt.DWORD),
            ("dwXCountChars", wt.DWORD),
            ("dwYCountChars", wt.DWORD),
            ("dwFillAttribute", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("wShowWindow", wt.WORD),
            ("cbReserved2", wt.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wt.HANDLE),
            ("hStdOutput", wt.HANDLE),
            ("hStdError", wt.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("StartupInfo", _STARTUPINFOW),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wt.HANDLE),
            ("hThread", wt.HANDLE),
            ("dwProcessId", wt.DWORD),
            ("dwThreadId", wt.DWORD),
        ]

    _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
    _EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    _CREATE_UNICODE_ENVIRONMENT = 0x00000400
    _STILL_ACTIVE = 259
    _INFINITE = 0xFFFFFFFF

    _HAS_CONPTY = all(
        hasattr(_k32, fn)
        for fn in ("CreatePseudoConsole", "ResizePseudoConsole", "ClosePseudoConsole")
    )

    if _HAS_CONPTY:
        _k32.CreatePipe.argtypes = [
            ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE),
            ctypes.POINTER(_SECURITY_ATTRIBUTES), wt.DWORD,
        ]
        _k32.CreatePipe.restype = wt.BOOL

        _k32.CreatePseudoConsole.argtypes = [
            _COORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ]
        _k32.CreatePseudoConsole.restype = ctypes.c_long  # HRESULT

        _k32.ResizePseudoConsole.argtypes = [ctypes.c_void_p, _COORD]
        _k32.ResizePseudoConsole.restype = ctypes.c_long

        _k32.ClosePseudoConsole.argtypes = [ctypes.c_void_p]
        _k32.ClosePseudoConsole.restype = None

        _k32.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t),
        ]
        _k32.InitializeProcThreadAttributeList.restype = wt.BOOL

        _k32.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p, wt.DWORD, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
        ]
        _k32.UpdateProcThreadAttribute.restype = wt.BOOL

        _k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        _k32.DeleteProcThreadAttributeList.restype = None

        _k32.CreateProcessW.argtypes = [
            wt.LPCWSTR, wt.LPWSTR, wt.LPVOID, wt.LPVOID, wt.BOOL,
            wt.DWORD, wt.LPVOID, wt.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOEXW), ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        _k32.CreateProcessW.restype = wt.BOOL

        _k32.ReadFile.argtypes = [
            wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
        ]
        _k32.ReadFile.restype = wt.BOOL

        _k32.WriteFile.argtypes = [
            wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
        ]
        _k32.WriteFile.restype = wt.BOOL

        _k32.CloseHandle.argtypes = [wt.HANDLE]
        _k32.CloseHandle.restype = wt.BOOL

        _k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        _k32.WaitForSingleObject.restype = wt.DWORD

        _k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        _k32.GetExitCodeProcess.restype = wt.BOOL

        _k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        _k32.TerminateProcess.restype = wt.BOOL
else:
    _HAS_CONPTY = False


class TermSession:
    """Single interactive terminal session backed by ConPTY, POSIX PTY, or stdio pipes."""

    def __init__(self, tid: str, cwd: str, shell: list[str] | None = None,
                 cols: int = 120, rows: int = 30, title: str = "",
                 owner: str = "user", force_pipe: bool = False):
        self.id = tid
        self.cwd = cwd
        self.shell = _resolve_shell(shell)
        self.cols = max(10, int(cols))
        self.rows = max(3, int(rows))
        self.title = title or os.path.basename(self.shell[0])
        self.owner = owner
        self.ai_pos = 0

        self._cond = threading.Condition()
        self._chunks: collections.deque[bytes] = collections.deque()
        self._buf_bytes = 0
        self._base = 0
        self.end = 0
        self.alive = True
        self.exit_code: int | None = None
        self._closed = False

        # Backend handles
        self.mode = "pipe"
        self._proc: subprocess.Popen | None = None
        self._pty_master: int | None = None
        # Windows ConPTY handles
        self._hpc: ctypes.c_void_p | None = None
        self._con_in_w = None
        self._con_out_r = None
        self._hproc = None
        self._pid: int | None = None

        self._start(force_pipe=force_pipe)

    def _start(self, force_pipe: bool):
        if not force_pipe:
            if os.name == "nt" and _HAS_CONPTY:
                try:
                    self._start_conpty()
                    self.mode = "conpty"
                    return
                except Exception:
                    self._cleanup_conpty()
            elif os.name != "nt":
                try:
                    self._start_posix_pty()
                    self.mode = "pty"
                    return
                except Exception:
                    pass
        self._start_pipe()
        self.mode = "pipe"

    def _start_conpty(self):
        in_r, in_w = wt.HANDLE(), wt.HANDLE()
        out_r, out_w = wt.HANDLE(), wt.HANDLE()
        if not _k32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe(in) failed")
        if not _k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0):
            _k32.CloseHandle(in_r)
            _k32.CloseHandle(in_w)
            raise OSError(ctypes.get_last_error(), "CreatePipe(out) failed")

        hpc = ctypes.c_void_p()
        hr = _k32.CreatePseudoConsole(_COORD(self.cols, self.rows), in_r, out_w, 0, ctypes.byref(hpc))
        # Parent no longer needs the console-side pipe ends after CreatePseudoConsole
        _k32.CloseHandle(in_r)
        _k32.CloseHandle(out_w)
        if hr != 0:
            _k32.CloseHandle(in_w)
            _k32.CloseHandle(out_r)
            raise OSError(f"CreatePseudoConsole failed: HRESULT {hr:#x}")

        attr_size = ctypes.c_size_t(0)
        _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        attr_ptr = ctypes.cast(attr_buf, ctypes.c_void_p)
        if not _k32.InitializeProcThreadAttributeList(attr_ptr, 1, 0, ctypes.byref(attr_size)):
            _k32.ClosePseudoConsole(hpc)
            _k32.CloseHandle(in_w)
            _k32.CloseHandle(out_r)
            raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList failed")

        try:
            if not _k32.UpdateProcThreadAttribute(
                attr_ptr, 0, _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                hpc, ctypes.sizeof(ctypes.c_void_p), None, None,
            ):
                raise OSError(ctypes.get_last_error(), "UpdateProcThreadAttribute failed")

            si = _STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
            # Clear inherited std handles so child binds to ConPTY even when parent uses stdio pipes (MCP stdio mode).
            si.StartupInfo.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
            si.lpAttributeList = attr_ptr
            pi = _PROCESS_INFORMATION()
            cmdline = subprocess.list2cmdline(self.shell)
            ok = _k32.CreateProcessW(
                None, cmdline, None, None, False,
                _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT,
                None, self.cwd, ctypes.byref(si), ctypes.byref(pi),
            )
            if not ok:
                raise OSError(ctypes.get_last_error(), f"CreateProcessW failed for {cmdline}")
            _k32.CloseHandle(pi.hThread)
        except Exception:
            _k32.DeleteProcThreadAttributeList(attr_ptr)
            _k32.ClosePseudoConsole(hpc)
            _k32.CloseHandle(in_w)
            _k32.CloseHandle(out_r)
            raise

        _k32.DeleteProcThreadAttributeList(attr_ptr)
        self._hpc = hpc
        self._con_in_w = in_w
        self._con_out_r = out_r
        self._hproc = pi.hProcess
        self._pid = pi.dwProcessId

        threading.Thread(target=self._conpty_reader, daemon=True).start()
        threading.Thread(target=self._conpty_waiter, daemon=True).start()

    def _conpty_reader(self):
        buf = ctypes.create_string_buffer(8192)
        nread = wt.DWORD(0)
        while True:
            h = self._con_out_r
            if not h:
                break
            ok = _k32.ReadFile(h, buf, len(buf), ctypes.byref(nread), None)
            if not ok or nread.value == 0:
                break
            self._append(buf.raw[:nread.value])

    def _conpty_waiter(self):
        if self._hproc:
            _k32.WaitForSingleObject(self._hproc, _INFINITE)
            code = wt.DWORD(0)
            if _k32.GetExitCodeProcess(self._hproc, ctypes.byref(code)):
                ec = int(code.value)
            else:
                ec = 0
        else:
            ec = 0
        self._finish(ec)
        # Closing the pseudo console flushes and closes the output pipe so _conpty_reader exits cleanly
        self._cleanup_conpty()

    def _cleanup_conpty(self):
        hpc, self._hpc = self._hpc, None
        in_w, self._con_in_w = self._con_in_w, None
        out_r, self._con_out_r = self._con_out_r, None
        hproc, self._hproc = self._hproc, None
        if hpc:
            try:
                _k32.ClosePseudoConsole(hpc)
            except Exception:
                pass
        for h in (in_w, out_r, hproc):
            if h:
                try:
                    _k32.CloseHandle(h)
                except Exception:
                    pass

    def _start_posix_pty(self):
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))
            env = dict(os.environ)
            env.setdefault("TERM", "xterm-256color")
            p = subprocess.Popen(
                self.shell, cwd=self.cwd, stdin=slave, stdout=slave, stderr=slave,
                env=env, start_new_session=True, close_fds=True,
            )
        except Exception:
            os.close(master)
            os.close(slave)
            raise
        os.close(slave)
        self._pty_master = master
        self._proc = p
        self._pid = p.pid
        threading.Thread(target=self._posix_pty_reader, daemon=True).start()
        threading.Thread(target=self._proc_waiter, daemon=True).start()

    def _posix_pty_reader(self):
        fd = self._pty_master
        while fd is not None:
            try:
                data = os.read(fd, 8192)
            except OSError:
                break
            if not data:
                break
            self._append(data)

    def _start_pipe(self):
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        env = dict(os.environ)
        env.update(PYTHONUNBUFFERED="1")
        self._proc = subprocess.Popen(
            self.shell, cwd=self.cwd, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, **kw,
        )
        self._pid = self._proc.pid
        threading.Thread(target=self._pipe_reader, daemon=True).start()
        threading.Thread(target=self._proc_waiter, daemon=True).start()

    def _pipe_reader(self):
        out = self._proc.stdout if self._proc else None
        if not out:
            return
        while True:
            try:
                data = out.read1(8192) if hasattr(out, "read1") else out.read(1)
            except OSError:
                break
            if not data:
                break
            self._append(data)

    def _proc_waiter(self):
        p = self._proc
        ec = p.wait() if p else 0
        if self._pty_master is not None:
            try:
                os.close(self._pty_master)
            except OSError:
                pass
            self._pty_master = None
        self._finish(ec)

    def _append(self, data: bytes):
        if not data:
            return
        with self._cond:
            self._chunks.append(data)
            self._buf_bytes += len(data)
            self.end += len(data)
            while self._buf_bytes > MAX_BUF_BYTES and len(self._chunks) > 1:
                old = self._chunks.popleft()
                self._buf_bytes -= len(old)
                self._base += len(old)
            self._cond.notify_all()

    def _finish(self, exit_code: int):
        with self._cond:
            self.alive = False
            self.exit_code = exit_code
            self._cond.notify_all()

    def read(self, since: int = 0, wait: float = 0.0) -> tuple[bytes, int, bool]:
        """Return (bytes, new_offset, truncated) starting from `since`."""
        since = max(0, int(since))
        deadline = time.time() + max(0.0, float(wait))
        with self._cond:
            while since >= self.end and self.alive:
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            truncated = since < self._base
            start_off = max(since, self._base)
            if start_off >= self.end:
                return b"", self.end, truncated
            # Reconstruct slice from chunks starting at self._base
            skip = start_off - self._base
            parts = []
            for ch in self._chunks:
                if skip >= len(ch):
                    skip -= len(ch)
                    continue
                parts.append(ch[skip:] if skip else ch)
                skip = 0
            return b"".join(parts), self.end, truncated

    def write(self, text: str):
        """Send input text to the terminal session."""
        if not self.alive or self._closed:
            raise RuntimeError(f"Terminal {self.id} is not running")
        if not isinstance(text, str):
            text = str(text)
        if self.mode == "conpty":
            data = text.encode("utf-8")
            h = self._con_in_w
            if not h:
                raise RuntimeError("ConPTY input handle closed")
            written = wt.DWORD(0)
            mv = memoryview(data)
            pos = 0
            while pos < len(data):
                chunk = bytes(mv[pos:])
                if not _k32.WriteFile(h, chunk, len(chunk), ctypes.byref(written), None):
                    raise OSError(ctypes.get_last_error(), "WriteFile to ConPTY failed")
                pos += written.value
            return
        if self.mode == "pty":
            if self._pty_master is None:
                raise RuntimeError("PTY closed")
            os.write(self._pty_master, text.encode("utf-8"))
            return
        # pipe mode: translate Ctrl+C and carriage returns for line-oriented stdin
        if "\x03" in text and self._proc and self._proc.poll() is None:
            if os.name == "nt":
                try:
                    self._proc.send_signal(signal.CTRL_BREAK_EVENT)
                except Exception:
                    pass
            else:
                try:
                    os.killpg(os.getpgid(self._proc.pid), signal.SIGINT)
                except Exception:
                    pass
            text = text.replace("\x03", "")
            if not text:
                return
        nl = "\r\n" if os.name == "nt" else "\n"
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", nl)
        p = self._proc
        if not p or not p.stdin:
            raise RuntimeError("Pipe stdin closed")
        p.stdin.write(text.encode("utf-8"))
        p.stdin.flush()

    def resize(self, cols: int, rows: int):
        self.cols = max(10, int(cols))
        self.rows = max(3, int(rows))
        if self.mode == "conpty" and self._hpc:
            _k32.ResizePseudoConsole(self._hpc, _COORD(self.cols, self.rows))
        elif self.mode == "pty" and self._pty_master is not None:
            fcntl.ioctl(self._pty_master, termios.TIOCSWINSZ,
                        struct.pack("HHHH", self.rows, self.cols, 0, 0))

    def close(self):
        self._closed = True
        if self.mode == "conpty":
            hproc = self._hproc
            if hproc and self.alive:
                try:
                    _k32.TerminateProcess(hproc, 1)
                except Exception:
                    pass
            self._cleanup_conpty()
        else:
            p = self._proc
            if p and p.poll() is None:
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
            if self._pty_master is not None:
                try:
                    os.close(self._pty_master)
                except OSError:
                    pass
                self._pty_master = None
        if self.alive:
            self._finish(-1 if self.exit_code is None else self.exit_code)

    def info(self) -> dict:
        return {
            "id": self.id,
            "shell": os.path.basename(self.shell[0]),
            "mode": self.mode,
            "owner": self.owner,
            "title": self.title,
            "cwd": self.cwd,
            "alive": self.alive,
            "exit_code": self.exit_code,
            "cols": self.cols,
            "rows": self.rows,
            "end": self.end,
        }


class TermManager:
    """Thread-safe registry of active terminal sessions."""

    def __init__(self):
        self._lock = threading.Lock()
        self._seq = 0
        self._terms: dict[str, TermSession] = {}

    def new(self, cwd: str, shell: list[str] | None = None, cols: int = 120,
            rows: int = 30, title: str = "", owner: str = "user",
            force_pipe: bool = False) -> TermSession:
        with self._lock:
            self._seq += 1
            tid = f"t{self._seq}"
        t = TermSession(tid, cwd, shell=shell, cols=cols, rows=rows,
                        title=title, owner=owner, force_pipe=force_pipe)
        with self._lock:
            self._terms[tid] = t
        return t

    def get(self, tid: str) -> TermSession:
        with self._lock:
            t = self._terms.get(tid)
        if t is None:
            raise KeyError(f"Unknown terminal '{tid}'")
        return t

    def list(self) -> list[dict]:
        with self._lock:
            items = list(self._terms.values())
        return [t.info() for t in items]

    def close(self, tid: str):
        with self._lock:
            t = self._terms.pop(tid, None)
        if t is None:
            raise KeyError(f"Unknown terminal '{tid}'")
        t.close()

    def close_all(self):
        with self._lock:
            items = list(self._terms.values())
            self._terms.clear()
        for t in items:
            try:
                t.close()
            except Exception:
                pass
