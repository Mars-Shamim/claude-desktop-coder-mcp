#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Serial port monitors and embedded toolchain detection for CodebaseMCP."""
from __future__ import annotations

import collections
import glob
import os
import re
import shutil
import threading
import time
from pathlib import Path

try:
    import serial  # type: ignore
    import serial.tools.list_ports  # type: ignore
except ImportError:
    serial = None

if os.name == "nt":
    import ctypes
    import ctypes.wintypes as wt
    import winreg
else:
    import termios

MAX_BUF_BYTES = 1024 * 1024

_USB_HINTS = {
    (0x10C4, 0xEA60): "CP210x UART (ESP32/ESP8266)",
    (0x10C4, 0xEA70): "CP2105 Dual UART",
    (0x1A86, 0x7523): "CH340 Serial (ESP/Arduino)",
    (0x1A86, 0x55D4): "CH9102 Serial (ESP32)",
    (0x303A, 0x1001): "Espressif USB JTAG/Serial (ESP32-S3/C3/C6)",
    (0x303A, 0x0002): "Espressif ESP32-S2 USB CDC",
    (0x0403, 0x6001): "FTDI FT232R",
    (0x0403, 0x6010): "FTDI FT2232H (JTAG/UART)",
    (0x0403, 0x6014): "FTDI FT232H",
    (0x0403, 0x6015): "FTDI FT231X",
    (0x2341, 0x0043): "Arduino Uno",
    (0x2341, 0x0042): "Arduino Mega",
    (0x2E8A, 0x0005): "Raspberry Pi Pico (MicroPython)",
    (0x2E8A, 0x000A): "Raspberry Pi Pico (SDK CDC)",
    (0x0483, 0x374B): "STM32 ST-Link VCP",
    (0x0483, 0x374E): "STM32 ST-Link V3 VCP",
    (0x1366, 0x0101): "SEGGER J-Link CDC",
}

_VENDOR_HINTS = {
    0x10C4: "Silicon Labs CP210x",
    0x1A86: "WCH CH34x/CH910x",
    0x303A: "Espressif ESP32",
    0x0403: "FTDI",
    0x2341: "Arduino",
    0x2E8A: "Raspberry Pi",
    0x0483: "STMicroelectronics",
    0x1366: "SEGGER J-Link",
}


def _chip_hint(vid: int | None, pid: int | None, desc: str = "") -> str:
    if vid is not None and pid is not None:
        if (vid, pid) in _USB_HINTS:
            return _USB_HINTS[(vid, pid)]
        if vid in _VENDOR_HINTS:
            return _VENDOR_HINTS[vid]
    dl = desc.lower()
    for kw, label in (
        ("cp210", "CP210x"),
        ("ch340", "CH340"),
        ("ch9102", "CH9102"),
        ("ftdi", "FTDI"),
        ("espressif", "Espressif ESP32"),
        ("jtag", "USB JTAG/Serial"),
        ("arduino", "Arduino"),
        ("stlink", "ST-Link"),
    ):
        if kw in dl:
            return label
    return ""


def _parse_vid_pid(hwid: str) -> tuple[int | None, int | None]:
    m = re.search(r"VID_([0-9A-Fa-f]{4}).*PID_([0-9A-Fa-f]{4})", hwid or "")
    if m:
        return int(m.group(1), 16), int(m.group(2), 16)
    return None, None


def _win32_registry_ports() -> list[dict]:
    """Pure-stdlib Windows serial port discovery via registry."""
    ports: list[dict] = []
    seen: set[str] = set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
            i = 0
            while True:
                try:
                    dev_name, port_name, _ = winreg.EnumValue(k, i)
                    i += 1
                    p = str(port_name).strip()
                    if p and p not in seen:
                        seen.add(p)
                        ports.append({
                            "port": p,
                            "description": str(dev_name),
                            "hint": "",
                            "vid": None,
                            "pid": None,
                        })
                except OSError:
                    break
    except OSError:
        return ports

    # Enrich with FriendlyName + VID/PID from Enum\USB and Enum\FTDIBUS
    port_meta: dict[str, tuple[str, int | None, int | None]] = {}
    for root_sub in (r"SYSTEM\CurrentControlSet\Enum\USB", r"SYSTEM\CurrentControlSet\Enum\FTDIBUS"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root_sub) as rk:
                di = 0
                while True:
                    try:
                        dev_id = winreg.EnumKey(rk, di)
                        di += 1
                    except OSError:
                        break
                    vid, pid = _parse_vid_pid(dev_id)
                    try:
                        with winreg.OpenKey(rk, dev_id) as dk:
                            ii = 0
                            while True:
                                try:
                                    inst = winreg.EnumKey(dk, ii)
                                    ii += 1
                                except OSError:
                                    break
                                try:
                                    with winreg.OpenKey(dk, inst) as ik:
                                        try:
                                            fname, _ = winreg.QueryValueEx(ik, "FriendlyName")
                                        except OSError:
                                            fname = ""
                                        pname = ""
                                        try:
                                            with winreg.OpenKey(ik, "Device Parameters") as pk:
                                                pname, _ = winreg.QueryValueEx(pk, "PortName")
                                        except OSError:
                                            pass
                                        if not pname and fname:
                                            m = re.search(r"\((COM\d+)\)", str(fname), re.I)
                                            if m:
                                                pname = m.group(1).upper()
                                        if pname:
                                            port_meta[pname.upper()] = (str(fname), vid, pid)
                                except OSError:
                                    pass
                    except OSError:
                        pass
        except OSError:
            pass

    for entry in ports:
        meta = port_meta.get(entry["port"].upper())
        if meta:
            desc, vid, pid = meta
            if desc:
                entry["description"] = desc
            entry["vid"] = vid
            entry["pid"] = pid
            entry["hint"] = _chip_hint(vid, pid, desc)
    ports.sort(key=lambda d: (len(d["port"]), d["port"]))
    return ports


def list_serial_ports() -> list[dict]:
    """Return available serial ports as dicts with port, description, hint, vid, pid."""
    if serial is not None:
        out = []
        for p in serial.tools.list_ports.comports():
            vid = getattr(p, "vid", None)
            pid = getattr(p, "pid", None)
            desc = getattr(p, "description", "") or ""
            out.append({
                "port": p.device,
                "description": desc,
                "hint": _chip_hint(vid, pid, desc),
                "vid": vid,
                "pid": pid,
            })
        return out

    if os.name == "nt":
        return _win32_registry_ports()

    out = []
    patterns = ("/dev/cu.*", "/dev/tty.usb*") if os.uname().sysname == "Darwin" else (
        "/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyAMA*", "/dev/ttyS*"
    )
    for pat in patterns:
        for dev in sorted(glob.glob(pat)):
            vid, pid, desc = None, None, dev
            base = os.path.basename(dev)
            sys_dev = Path(f"/sys/class/tty/{base}/device")
            if sys_dev.exists():
                real = sys_dev.resolve()
                for anc in [real, real.parent, real.parent.parent]:
                    vp, pp = anc / "idVendor", anc / "idProduct"
                    if vp.is_file() and pp.is_file():
                        try:
                            vid = int(vp.read_text().strip(), 16)
                            pid = int(pp.read_text().strip(), 16)
                            prod = anc / "product"
                            if prod.is_file():
                                desc = prod.read_text(errors="replace").strip()
                            break
                        except ValueError:
                            pass
            out.append({
                "port": dev,
                "description": desc,
                "hint": _chip_hint(vid, pid, desc),
                "vid": vid,
                "pid": pid,
            })
    return out


def toolchains() -> dict:
    """Detect embedded build/flash toolchains on PATH and in common install directories."""
    names = [
        "pio", "platformio", "idf.py", "esptool", "esptool.py",
        "arduino-cli", "openocd", "avrdude", "probe-rs", "picotool",
        "STM32_Programmer_CLI", "arm-none-eabi-gcc", "xtensa-esp32-elf-gcc",
        "riscv32-esp-elf-gcc", "cmake", "ninja",
    ]
    on_path = {}
    missing = []
    for n in names:
        p = shutil.which(n)
        if p:
            on_path[n] = p
        else:
            missing.append(n)

    home = Path.home()
    candidates = {
        "PlatformIO": [home / ".platformio" / "penv" / ("Scripts" if os.name == "nt" else "bin")],
        "ESP-IDF": [home / "esp" / "esp-idf", home / ".espressif", Path("C:/Espressif")],
        "Arduino": [home / ".arduino15", home / "AppData" / "Local" / "Arduino15"],
        "STM32Cube": [Path("C:/Program Files/STMicroelectronics/STM32Cube/STM32CubeProgrammer/bin")],
    }
    dirs = {}
    for label, paths in candidates.items():
        for p in paths:
            if p.exists():
                dirs[label] = str(p)
                break
    return {"on_path": on_path, "missing": missing, "dirs": dirs}


def project_hints(root: str) -> list[str]:
    """Inspect a project root for firmware/embedded project markers."""
    r = Path(root)
    if not r.is_dir():
        return []
    hints: list[str] = []
    pio = r / "platformio.ini"
    if pio.is_file():
        envs = re.findall(r"^\[env:([^\]]+)\]", pio.read_text(errors="replace"), re.M)
        hints.append("PlatformIO (platformio.ini)" + (f" - envs: {', '.join(envs)}" if envs else ""))
    if (r / "sdkconfig").is_file() or (
        (r / "CMakeLists.txt").is_file()
        and "idf_component_register" in (r / "CMakeLists.txt").read_text(errors="replace")[:4000]
    ):
        hints.append("ESP-IDF project (sdkconfig / idf_component_register)")
    inos = list(r.glob("*.ino")) + list(r.glob("*/*.ino"))
    if inos or (r / "sketch.yaml").is_file():
        hints.append(f"Arduino sketch ({inos[0].name if inos else 'sketch.yaml'})")
    if (r / "prj.conf").is_file():
        hints.append("Zephyr RTOS (prj.conf)")
    if (r / "pico_sdk_import.cmake").is_file():
        hints.append("Raspberry Pi Pico C/C++ SDK")
    iocs = list(r.glob("*.ioc"))
    if iocs:
        hints.append(f"STM32CubeMX ({iocs[0].name})")
    cargo = r / "Cargo.toml"
    if cargo.is_file():
        txt = cargo.read_text(errors="replace")[:4000]
        if any(k in txt for k in ("esp-idf", "embassy", "rp2040", "cortex-m", "embedded-hal")):
            hints.append("Embedded Rust (Cargo.toml)")
    if (r / "boot.py").is_file() and (r / "main.py").is_file():
        hints.append("MicroPython / CircuitPython (boot.py + main.py)")
    return hints


# ---- Win32 pure-stdlib serial backend (fallback when pyserial is not installed) ------------
if os.name == "nt":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _DCB(ctypes.Structure):
        _fields_ = [
            ("DCBlength", wt.DWORD),
            ("BaudRate", wt.DWORD),
            ("fBits", wt.DWORD),
            ("wReserved", wt.WORD),
            ("XonLim", wt.WORD),
            ("XoffLim", wt.WORD),
            ("ByteSize", ctypes.c_ubyte),
            ("Parity", ctypes.c_ubyte),
            ("StopBits", ctypes.c_ubyte),
            ("XonChar", ctypes.c_char),
            ("XoffChar", ctypes.c_char),
            ("ErrorChar", ctypes.c_char),
            ("EofChar", ctypes.c_char),
            ("EvtChar", ctypes.c_char),
            ("wReserved1", wt.WORD),
        ]

    class _COMMTIMEOUTS(ctypes.Structure):
        _fields_ = [
            ("ReadIntervalTimeout", wt.DWORD),
            ("ReadTotalTimeoutMultiplier", wt.DWORD),
            ("ReadTotalTimeoutConstant", wt.DWORD),
            ("WriteTotalTimeoutMultiplier", wt.DWORD),
            ("WriteTotalTimeoutConstant", wt.DWORD),
        ]

    _GENERIC_READ_WRITE = 0x80000000 | 0x40000000
    _OPEN_EXISTING = 3
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _SETDTR, _CLRDTR, _SETRTS, _CLRRTS = 5, 6, 3, 4

    _k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    _k32.CreateFileW.restype = wt.HANDLE
    _k32.GetCommState.argtypes = [wt.HANDLE, ctypes.POINTER(_DCB)]
    _k32.GetCommState.restype = wt.BOOL
    _k32.SetCommState.argtypes = [wt.HANDLE, ctypes.POINTER(_DCB)]
    _k32.SetCommState.restype = wt.BOOL
    _k32.SetCommTimeouts.argtypes = [wt.HANDLE, ctypes.POINTER(_COMMTIMEOUTS)]
    _k32.SetCommTimeouts.restype = wt.BOOL
    _k32.EscapeCommFunction.argtypes = [wt.HANDLE, wt.DWORD]
    _k32.EscapeCommFunction.restype = wt.BOOL
    _k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    _k32.ReadFile.restype = wt.BOOL
    _k32.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    _k32.WriteFile.restype = wt.BOOL
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.CloseHandle.restype = wt.BOOL


class _Win32Serial:
    """Minimal pure-stdlib Win32 serial port wrapper when pyserial is unavailable."""

    def __init__(self, port: str, baud: int):
        dev = port if port.startswith(r"\\.") else rf"\\.\{port}"
        h = _k32.CreateFileW(dev, _GENERIC_READ_WRITE, 0, None, _OPEN_EXISTING, 0, None)
        if not h or h == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise ctypes.WinError(err)
        self.h = h
        try:
            dcb = _DCB()
            dcb.DCBlength = ctypes.sizeof(_DCB)
            if not _k32.GetCommState(h, ctypes.byref(dcb)):
                raise ctypes.WinError(ctypes.get_last_error())
            dcb.BaudRate = int(baud)
            dcb.ByteSize = 8
            dcb.Parity = 0
            dcb.StopBits = 0
            # Enable binary mode (bit 0 = fBinary=1), disable DTR/RTS flow control
            dcb.fBits = (dcb.fBits & ~0x303C) | 0x0001
            if not _k32.SetCommState(h, ctypes.byref(dcb)):
                raise ctypes.WinError(ctypes.get_last_error())
            to = _COMMTIMEOUTS(50, 0, 100, 0, 1000)
            _k32.SetCommTimeouts(h, ctypes.byref(to))
        except Exception:
            _k32.CloseHandle(h)
            raise

    def read(self, n: int = 4096) -> bytes:
        buf = ctypes.create_string_buffer(n)
        nr = wt.DWORD(0)
        if not _k32.ReadFile(self.h, buf, n, ctypes.byref(nr), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return buf.raw[:nr.value]

    def write(self, data: bytes):
        nw = wt.DWORD(0)
        if not _k32.WriteFile(self.h, data, len(data), ctypes.byref(nw), None):
            raise ctypes.WinError(ctypes.get_last_error())

    def set_dtr(self, val: bool):
        _k32.EscapeCommFunction(self.h, _SETDTR if val else _CLRDTR)

    def set_rts(self, val: bool):
        _k32.EscapeCommFunction(self.h, _SETRTS if val else _CLRRTS)

    def close(self):
        h, self.h = self.h, None
        if h:
            _k32.CloseHandle(h)


class SerialMonitor:
    """Background serial capture session with optional log file and DTR/RTS reset."""

    def __init__(self, mid: str, port: str, baud: int = 115200,
                 log_dir: str | None = None, reset: bool = False):
        self.id = mid
        self.port = port
        self.baud = int(baud)
        self.alive = False
        self.error: str | None = None
        self.end = 0
        self.ai_pos = 0
        self.log_path: str | None = None

        self._cond = threading.Condition()
        self._chunks: collections.deque[bytes] = collections.deque()
        self._buf_bytes = 0
        self._base = 0
        self._stop = False
        self._ser = None
        self._win_ser: _Win32Serial | None = None
        self._log_fh = None

        if serial is not None:
            self._ser = serial.Serial(port=port, baudrate=self.baud, timeout=0.1)
        elif os.name == "nt":
            self._win_ser = _Win32Serial(port, self.baud)
        else:
            raise OSError("pyserial is required to open serial ports on this OS (pip install pyserial)")

        if log_dir:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            safe_port = re.sub(r"[^A-Za-z0-9_.-]+", "_", port)
            lp = Path(log_dir) / f"{safe_port}_{int(time.time())}.log"
            self._log_fh = open(lp, "ab")
            self.log_path = str(lp)

        self.alive = True
        if reset:
            try:
                self.reset(bootloader=False)
            except Exception:
                pass
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            while not self._stop:
                if self._ser is not None:
                    n = max(1, min(4096, getattr(self._ser, "in_waiting", 0) or 1))
                    data = self._ser.read(n)
                elif self._win_ser is not None:
                    data = self._win_ser.read(4096)
                else:
                    break
                if data:
                    self._append(data)
        except Exception as e:
            if not self._stop:
                self.error = str(e)
        finally:
            with self._cond:
                self.alive = False
                self._cond.notify_all()

    def _append(self, data: bytes):
        if self._log_fh:
            try:
                self._log_fh.write(data)
                self._log_fh.flush()
            except OSError:
                pass
        with self._cond:
            self._chunks.append(data)
            self._buf_bytes += len(data)
            self.end += len(data)
            while self._buf_bytes > MAX_BUF_BYTES and len(self._chunks) > 1:
                old = self._chunks.popleft()
                self._buf_bytes -= len(old)
                self._base += len(old)
            self._cond.notify_all()

    def read(self, since: int = 0, wait: float = 0.0) -> tuple[bytes, int]:
        since = max(0, int(since))
        deadline = time.time() + max(0.0, float(wait))
        with self._cond:
            while since >= self.end and self.alive:
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            start_off = max(since, self._base)
            if start_off >= self.end:
                return b"", self.end
            skip = start_off - self._base
            parts = []
            for ch in self._chunks:
                if skip >= len(ch):
                    skip -= len(ch)
                    continue
                parts.append(ch[skip:] if skip else ch)
                skip = 0
            return b"".join(parts), self.end

    def write(self, data: bytes):
        if not self.alive:
            raise OSError("Serial monitor is closed")
        if self._ser is not None:
            self._ser.write(data)
            self._ser.flush()
        elif self._win_ser is not None:
            self._win_ser.write(data)

    def _set_lines(self, dtr: bool, rts: bool):
        if self._ser is not None:
            self._ser.dtr = dtr
            self._ser.rts = rts
        elif self._win_ser is not None:
            self._win_ser.set_dtr(dtr)
            self._win_ser.set_rts(rts)

    def reset(self, bootloader: bool = False):
        """Pulse DTR/RTS using the standard ESP auto-reset sequence."""
        if not self.alive:
            raise OSError("Serial monitor is closed")
        if bootloader:
            # IO0 low (DTR=True), EN low then high (RTS=True -> False)
            self._set_lines(False, True)
            time.sleep(0.1)
            self._set_lines(True, False)
            time.sleep(0.05)
            self._set_lines(False, False)
        else:
            # Normal boot: IO0 high (DTR=False), pulse EN (RTS=True -> False)
            self._set_lines(False, True)
            time.sleep(0.1)
            self._set_lines(False, False)

    def close(self):
        self._stop = True
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
        if self._win_ser is not None:
            try:
                self._win_ser.close()
            except Exception:
                pass
            self._win_ser = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None
        with self._cond:
            self.alive = False
            self._cond.notify_all()


class MonitorManager:
    """Thread-safe registry of open serial monitors."""

    def __init__(self):
        self._lock = threading.Lock()
        self._seq = 0
        self.mons: dict[str, SerialMonitor] = {}

    def open(self, port: str, baud: int = 115200,
             log_dir: str | None = None, reset: bool = False) -> SerialMonitor:
        if not port or not str(port).strip():
            raise ValueError("port is required")
        port = str(port).strip()
        with self._lock:
            for m in self.mons.values():
                if m.port.lower() == port.lower() and m.alive:
                    raise OSError(f"Port {port} is already open as {m.id}")
            self._seq += 1
            mid = f"s{self._seq}"
        m = SerialMonitor(mid, port, baud=baud, log_dir=log_dir, reset=reset)
        with self._lock:
            self.mons[mid] = m
        return m

    def get(self, key: str) -> SerialMonitor:
        with self._lock:
            if key in self.mons:
                return self.mons[key]
            kl = (key or "").lower()
            for m in self.mons.values():
                if m.port.lower() == kl:
                    return m
        raise KeyError(f"Unknown serial monitor '{key}'")

    def close(self, key: str):
        with self._lock:
            m = self.mons.pop(key, None)
            if m is None:
                kl = (key or "").lower()
                for mid, cand in list(self.mons.items()):
                    if cand.port.lower() == kl:
                        m = self.mons.pop(mid)
                        break
        if m is None:
            raise KeyError(f"Unknown serial monitor '{key}'")
        m.close()

    def close_all(self):
        with self._lock:
            items = list(self.mons.values())
            self.mons.clear()
        for m in items:
            try:
                m.close()
            except Exception:
                pass
