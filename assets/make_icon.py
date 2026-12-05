#!/usr/bin/env python3
"""Generate assets/icon.ico using Python standard library only (no Pillow required)."""
from __future__ import annotations

import struct
import zlib
from pathlib import Path


def _png_bytes(size: int) -> bytes:
    """Render a crisp rounded-square CodebaseMCP icon at `size x size` RGBA."""
    rows = []
    r_outer = size * 0.22
    cx = cy = (size - 1) / 2.0
    half = size / 2.0
    for y in range(size):
        row = bytearray([0])  # filter byte 0
        for x in range(size):
            # Rounded rectangle SDF
            dx = abs(x - cx) - (half - r_outer - 1)
            dy = abs(y - cy) - (half - r_outer - 1)
            dist = ((max(dx, 0.0) ** 2 + max(dy, 0.0) ** 2) ** 0.5) + min(max(dx, dy), 0.0) - r_outer
            if dist > 0.8:
                row.extend((0, 0, 0, 0))
                continue
            alpha = 255 if dist < -0.5 else int(255 * max(0.0, min(1.0, (0.8 - dist) / 1.3)))

            # Background dark slate gradient
            t = (x + y) / (2.0 * max(1, size - 1))
            bg_r = int(17 + t * 14)
            bg_g = int(22 + t * 18)
            bg_b = int(32 + t * 24)

            nx = (x - cx) / half
            ny = (y - cy) / half

            # Draw glowing accent border
            on_border = -2.2 < dist < -0.6
            # Draw stylized "< >" brackets + central MCP node
            in_left = (
                abs((ny + 0.55 * (nx + 0.52))) < 0.095 and -0.52 <= nx <= -0.18 and -0.34 <= ny <= 0.02
            ) or (
                abs((ny - 0.55 * (nx + 0.52))) < 0.095 and -0.52 <= nx <= -0.18 and -0.02 <= ny <= 0.34
            )
            in_right = (
                abs((ny - 0.55 * (nx - 0.52))) < 0.095 and 0.18 <= nx <= 0.52 and -0.34 <= ny <= 0.02
            ) or (
                abs((ny + 0.55 * (nx - 0.52))) < 0.095 and 0.18 <= nx <= 0.52 and -0.02 <= ny <= 0.34
            )
            in_dot = (nx * nx + ny * ny) < 0.022

            if in_left or in_right:
                r, g, b = 76, 154, 255
            elif in_dot:
                r, g, b = 63, 178, 127
            elif on_border:
                r, g, b = 55, 102, 170
            else:
                r, g, b = bg_r, bg_g, bg_b
            row.extend((r, g, b, alpha))
        rows.append(bytes(row))

    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def write_ico(path: Path):
    sizes = [16, 32, 48, 64, 128, 256]
    pngs = [_png_bytes(s) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries = []
    for s, data in zip(sizes, pngs):
        w = 0 if s >= 256 else s
        entries.append(struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(data), offset))
        offset += len(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + b"".join(entries) + b"".join(pngs))


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "icon.ico"
    write_ico(out)
    print("Generated", out)
