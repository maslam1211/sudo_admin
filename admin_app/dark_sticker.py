"""Dark theme vehicle sticker.

Black poster (car_dark.png) with a styled QR inside the orange brackets:
white rounded dots, rounded finder squares and the SudoTag logo in a white
circle in the middle. Matches the approved poster artwork.

The light sticker (car.png) is unchanged; this is an extra option.
"""

from __future__ import annotations

import os
from functools import lru_cache

import qrcode
from django.conf import settings
from PIL import Image, ImageDraw

THEMES = ('light', 'dark')
DEFAULT_THEME = 'light'

_IMAGES = os.path.join(settings.BASE_DIR, 'admin_app', 'static', 'images')
TEMPLATE_PATH = os.path.join(_IMAGES, 'car_dark.png')
LOGO_PATH = os.path.join(_IMAGES, 'qr_dark_logo.png')

# QR square on car_dark.png (1519 × 786 px), measured from the approved artwork.
# Same printed size as the light sticker's QR (506 / 1600 of the width = 31.6 mm),
# centred in the orange brackets (they span ~897-1473 × 100-676 px).
_QR_BOX = (945, 148, 480)  # left, top, side in px
_PRINT_WIDTH_MM = 100.0
_SCALE = 4  # draw shapes 4× larger, then shrink, for smooth edges

_BG = (0, 0, 0)
_FG = (255, 255, 255)
_ORANGE = (240, 138, 63)  # finder-square centres, like the light sticker
# Both measured from the approved artwork (448 px QR, 113 px logo, black ring to r=64.5 px).
_LOGO_FRACTION = 0.252  # white logo circle diameter, as a share of the QR side
_CLEAR_FRACTION = 0.144  # radius of the dot-free area around the logo, as a share of the QR side


def normalize_theme(value) -> str:
    value = str(value or '').strip().lower()
    return value if value in THEMES else DEFAULT_THEME


def print_dpi() -> int:
    """DPI so the 1519 px wide poster prints at 100 mm wide."""
    width = _template().size[0]
    return int(round(width / (_PRINT_WIDTH_MM / 25.4)))


def print_size_mm() -> list:
    """[width, height] in mm; the poster is a little taller than 2:1."""
    w, h = _template().size
    return [_PRINT_WIDTH_MM, round(_PRINT_WIDTH_MM * h / w, 1)]


@lru_cache(maxsize=1)
def _template() -> Image.Image:
    img = Image.open(TEMPLATE_PATH).convert('RGB')
    # Trim the spare strip at the bottom so the poster is exactly 2:1 (100 x 50 mm),
    # the same shape and size as the light sticker.
    w, h = img.size
    target_h = w // 2
    if h > target_h:
        img = img.crop((0, 0, w, target_h))
    return img


@lru_cache(maxsize=1)
def _logo() -> Image.Image:
    return Image.open(LOGO_PATH).convert('RGBA')


def scan_url(qr_id: str) -> str:
    """Short link printed on the dark sticker; /Q<id> redirects to the scan page.

    Upper-case scheme, host and /Q use the QR alphanumeric mode, so every code
    fits a 29 × 29 grid like the approved artwork instead of 45 × 45 for the
    long /admin/send-notification/<id>/ link. Scheme and host are not case
    sensitive, so phones open it normally.
    """
    return f"{settings.BASE_DOMAIN.rstrip('/').upper()}/Q{qr_id}"


def _matrix(data: str):
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_Q, border=0)
    qr.add_data(data)
    qr.make(fit=True)
    return qr.get_matrix()


def _in_finder(r: int, c: int, n: int) -> bool:
    return (r < 7 and c < 7) or (r < 7 and c >= n - 7) or (r >= n - 7 and c < 7)


def _draw_finder(draw: ImageDraw.ImageDraw, x: float, y: float, m: float) -> None:
    """Rounded 7×7 finder: white ring, black gap, white 3×3 centre."""
    draw.rounded_rectangle((x, y, x + 7 * m, y + 7 * m), radius=2.1 * m, fill=_FG)
    draw.rounded_rectangle((x + m, y + m, x + 6 * m, y + 6 * m), radius=1.4 * m, fill=_BG)
    draw.rounded_rectangle((x + 2 * m, y + 2 * m, x + 5 * m, y + 5 * m), radius=0.9 * m, fill=_ORANGE)


def render_qr(data: str, side: int) -> Image.Image:
    """Styled dark QR, `side` px square, on a black background."""
    matrix = _matrix(data)
    n = len(matrix)
    big = side * _SCALE
    m = big / n
    img = Image.new('RGB', (big, big), _BG)
    draw = ImageDraw.Draw(img)

    centre = big / 2
    clear_r = big * _CLEAR_FRACTION

    dot = m * 0.9
    inset = (m - dot) / 2
    for r, row in enumerate(matrix):
        for c, on in enumerate(row):
            if not on or _in_finder(r, c, n):
                continue
            x, y = c * m + inset, r * m + inset
            draw.rounded_rectangle((x, y, x + dot, y + dot), radius=dot * 0.42, fill=_FG)

    for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
        _draw_finder(draw, fc * m, fr * m, m)

    # Black disc behind the logo cuts the nearest dots, as in the artwork.
    draw.ellipse((centre - clear_r, centre - clear_r, centre + clear_r, centre + clear_r), fill=_BG)

    img = img.resize((side, side), Image.Resampling.LANCZOS)

    d = int(round(side * _LOGO_FRACTION))
    logo = _logo().resize((d, d), Image.Resampling.LANCZOS)
    off = (side - d) // 2
    img.paste(logo, (off, off), logo)
    return img


def compose(qr_id: str) -> Image.Image:
    """Full dark sticker for this QR id, the QR placed in the brackets."""
    left, top, side = _QR_BOX
    final = _template().copy()
    final.paste(render_qr(scan_url(qr_id), side), (left, top))
    return final


def png_bytes(qr_id: str) -> bytes:
    from io import BytesIO
    buf = BytesIO()
    dpi = print_dpi()
    compose(qr_id).save(buf, format='PNG', dpi=(dpi, dpi))
    return buf.getvalue()
