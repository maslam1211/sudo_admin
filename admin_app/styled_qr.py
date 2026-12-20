"""Styled QR used for the standard (light) vehicle sticker.

Round black dots on white, rounded finder squares with an orange centre, and
the SudoTag mark on a dark tile in the middle.
"""

from __future__ import annotations

import os
from functools import lru_cache

import qrcode
from django.conf import settings
from PIL import Image, ImageChops, ImageDraw

_IMAGES = os.path.join(settings.BASE_DIR, 'admin_app', 'static', 'images')
LOGO_PATH = os.path.join(_IMAGES, 'qr_dark_logo.png')

_FG = (17, 14, 12)
_BG = (255, 255, 255)
_ORANGE = (240, 138, 63)
_TILE = (20, 17, 15)
_SCALE = 4
_LOGO_FRACTION = 0.21   # tile side / QR side
_CLEAR_FRACTION = 0.255  # white gap around the tile


@lru_cache(maxsize=1)
def _mark() -> Image.Image:
    """Dark rounded tile with an orange border and the SudoTag glyph."""
    logo = Image.open(LOGO_PATH).convert('RGB')
    # The artwork is orange on white: turn the white into the dark tile colour.
    white = Image.new('RGB', logo.size, (255, 255, 255))
    diff = ImageChops.difference(logo, white).convert('L').point(lambda v: min(255, v * 3))
    tile_bg = Image.new('RGB', logo.size, _TILE)
    glyph = Image.composite(logo, tile_bg, diff)
    w = 512
    glyph = glyph.resize((w, w), Image.Resampling.LANCZOS)
    tile = Image.new('RGBA', (w, w), (0, 0, 0, 0))
    mask = Image.new('L', (w, w), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, w - 1), radius=int(w * 0.2), fill=255)
    tile.paste(glyph, (0, 0), mask)
    ImageDraw.Draw(tile).rounded_rectangle((2, 2, w - 3, w - 3), radius=int(w * 0.2), outline=_ORANGE, width=6)
    return tile


def _matrix(data: str):
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H, border=0)
    qr.add_data(data)
    qr.make(fit=True)
    return qr.get_matrix()


def _in_finder(r: int, c: int, n: int) -> bool:
    return (r < 7 and c < 7) or (r < 7 and c >= n - 7) or (r >= n - 7 and c < 7)


def _draw_finder(draw: ImageDraw.ImageDraw, x: float, y: float, m: float) -> None:
    draw.rounded_rectangle((x, y, x + 7 * m, y + 7 * m), radius=2.2 * m, fill=_FG)
    draw.rounded_rectangle((x + m, y + m, x + 6 * m, y + 6 * m), radius=1.5 * m, fill=_BG)
    draw.rounded_rectangle((x + 2 * m, y + 2 * m, x + 5 * m, y + 5 * m), radius=1.0 * m, fill=_ORANGE)


def render_qr(data: str, width: int, height: int | None = None) -> Image.Image:
    """Styled QR, `width` px square (height is ignored unless it is smaller)."""
    side = min(width, height) if height else width
    matrix = _matrix(data)
    n = len(matrix)
    big = side * _SCALE
    m = big / n
    img = Image.new('RGB', (big, big), _BG)
    draw = ImageDraw.Draw(img)

    centre = big / 2
    clear_half = big * _CLEAR_FRACTION / 2
    dot = m * 0.82
    inset = (m - dot) / 2
    for r, row in enumerate(matrix):
        for c, on in enumerate(row):
            if not on or _in_finder(r, c, n):
                continue
            x, y = c * m + inset, r * m + inset
            if abs(x + dot / 2 - centre) < clear_half and abs(y + dot / 2 - centre) < clear_half:
                continue
            draw.ellipse((x, y, x + dot, y + dot), fill=_FG)
    for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
        _draw_finder(draw, fc * m, fr * m, m)

    img = img.resize((side, side), Image.Resampling.LANCZOS)
    d = int(round(side * _LOGO_FRACTION))
    mark = _mark().resize((d, d), Image.Resampling.LANCZOS)
    off = (side - d) // 2
    img.paste(mark, (off, off), mark)
    return img
