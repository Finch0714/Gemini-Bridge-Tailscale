#!/usr/bin/env python3
"""Generate split Tailscale (left) + Gemini (right) PNG icons for the browser extension.
Uses only Python standard library (math, struct, zlib) so it runs anywhere with zero dependencies.
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def blend(
    dst: tuple[float, float, float, float],
    src: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    sr, sg, sb, sa = src
    dr, dg, db, da = dst
    out_a = sa + da * (1.0 - sa)
    if out_a <= 1e-9:
        return (0.0, 0.0, 0.0, 0.0)
    r = (sr * sa + dr * da * (1.0 - sa)) / out_a
    g = (sg * sa + dg * da * (1.0 - sa)) / out_a
    b = (sb * sa + db * da * (1.0 - sa)) / out_a
    return (r, g, b, out_a)


def sd_rounded_box(px: float, py: float, bx: float, by: float, r: float) -> float:
    qx = abs(px) - bx + r
    qy = abs(py) - by + r
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def sample_icon(u: float, v: float, size: int) -> tuple[float, float, float, float]:
    """Sample RGBA color in [0, 1] at normalized coordinates (u, v) in [0, 1]^2."""
    pad = 0.04 if size >= 32 else 0.02
    half = 0.5 - pad
    radius = 0.22 * (half / 0.46)
    cx = u - 0.5
    cy = v - 0.5
    d_box = sd_rounded_box(cx, cy, half, half, radius)
    aa = 1.15 / size
    mask_a = 1.0 - smoothstep(-aa, aa, d_box)
    if mask_a <= 1e-4:
        return (0.0, 0.0, 0.0, 0.0)

    # Split cleanly at u = 0.5
    split_t = smoothstep(0.5 - aa * 0.65, 0.5 + aa * 0.65, u)

    # Left half: Tailscale deep charcoal-slate subtle gradient
    left_r = lerp(0.118, 0.165, v)
    left_g = lerp(0.133, 0.185, v)
    left_b = lerp(0.178, 0.240, v)

    # Right half: Gemini signature blue -> indigo -> violet gradient
    diag = clamp(0.65 * (u - 0.5) * 2.0 + 0.55 * v - 0.1)
    if diag < 0.5:
        t = diag * 2.0
        right_r = lerp(0.106, 0.255, t)
        right_g = lerp(0.431, 0.412, t)
        right_b = lerp(0.953, 0.961, t)
    else:
        t = (diag - 0.5) * 2.0
        right_r = lerp(0.255, 0.545, t)
        right_g = lerp(0.412, 0.361, t)
        right_b = lerp(0.961, 0.965, t)

    # Soft glow behind Gemini sparkle
    glow_d = math.hypot((u - 0.73) / 0.26, (v - 0.46) / 0.32)
    glow = (1.0 - smoothstep(0.0, 1.0, glow_d)) * 0.13
    right_r = clamp(right_r + glow)
    right_g = clamp(right_g + glow * 0.9)
    right_b = clamp(right_b + glow * 0.7)

    bg_r = lerp(left_r, right_r, split_t)
    bg_g = lerp(left_g, right_g, split_t)
    bg_b = lerp(left_b, right_b, split_t)
    col = (bg_r, bg_g, bg_b, 1.0)

    # Subtle crisp divider line right at u = 0.5
    div_w = max(0.008, 0.85 / size)
    div_a = (1.0 - smoothstep(0.0, div_w, abs(u - 0.5))) * 0.24
    if div_a > 0.0:
        col = blend(col, (1.0, 1.0, 1.0, div_a))

    # Left symbol: Tailscale 3x3 dot matrix
    ts_cx = 0.27
    ts_cy = 0.50
    spacing = 0.114 if size >= 32 else 0.122
    dot_r = 0.039 if size >= 32 else 0.044
    active_dots = {(1, 0), (1, 1), (1, 2), (2, 1)}
    for row in range(3):
        for col_idx in range(3):
            dx = u - (ts_cx + (col_idx - 1) * spacing)
            dy = v - (ts_cy + (row - 1) * spacing)
            d = math.hypot(dx, dy) - dot_r
            a = (1.0 - smoothstep(-aa, aa, d)) * (1.0 - split_t)
            if a > 0.0:
                if (row, col_idx) in active_dots:
                    col = blend(col, (0.98, 0.99, 1.0, a))
                else:
                    col = blend(col, (0.60, 0.66, 0.76, a * 0.50))

    # Right symbol: Gemini 4-point sparkle star
    gm_cx = 0.73
    gm_cy = 0.50
    star_r = 0.175 if size >= 32 else 0.195
    gx = abs(u - gm_cx) / star_r
    gy = abs(v - gm_cy) / star_r

    p = 0.63
    val = (gx ** p) + (gy ** p)
    grad = p * math.hypot(max(gx, 1e-4) ** (p - 1.0), max(gy, 1e-4) ** (p - 1.0)) / star_r
    d_star = (val - 1.0) / max(grad, 1e-4)
    star_a = (1.0 - smoothstep(-aa * 1.1, aa * 1.1, d_star)) * split_t
    if star_a > 0.0:
        col = blend(col, (1.0, 1.0, 1.0, star_a))

    # Subtle inner border around the squircle
    border_w = max(0.014, 1.1 / size)
    border_a = (1.0 - smoothstep(0.0, border_w, abs(d_box + border_w * 0.5))) * 0.18
    if border_a > 0.0:
        col = blend(col, (1.0, 1.0, 1.0, border_a))

    return (col[0], col[1], col[2], col[3] * mask_a)


def write_png(path: Path, size: int, samples: int = 4) -> None:
    raw = bytearray()
    inv_n = 1.0 / samples
    inv_total = 1.0 / (samples * samples)
    for y in range(size):
        raw.append(0)
        for x in range(size):
            ar = ag = ab = aa = 0.0
            for sy in range(samples):
                v = (y + (sy + 0.5) * inv_n) / size
                for sx in range(samples):
                    u = (x + (sx + 0.5) * inv_n) / size
                    r, g, b, a = sample_icon(u, v, size)
                    ar += r * a
                    ag += g * a
                    ab += b * a
                    aa += a
            aa *= inv_total
            if aa > 1e-6:
                r = clamp(ar * inv_total / aa)
                g = clamp(ag * inv_total / aa)
                b = clamp(ab * inv_total / aa)
            else:
                r = g = b = 0.0
            raw.extend((
                int(round(r * 255)),
                int(round(g * 255)),
                int(round(b * 255)),
                int(round(clamp(aa) * 255)),
            ))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def main() -> None:
    out_dir = Path(__file__).resolve().parent / "icons"
    for sz in (16, 32, 48, 128):
        samples = 6 if sz <= 32 else 4
        write_png(out_dir / f"icon{sz}.png", sz, samples=samples)
        print(f"Generated {out_dir / f'icon{sz}.png'}")


if __name__ == "__main__":
    main()
