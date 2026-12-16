import io

from django.test import SimpleTestCase
from PIL import Image

from admin_app import dark_sticker

URL = 'https://sudotag.com/admin/send-notification/AbCdEfGhIjKlMn-_/'


class DarkStickerTests(SimpleTestCase):
    def test_normalize_theme_defaults_to_light(self):
        self.assertEqual(dark_sticker.normalize_theme('dark'), 'dark')
        self.assertEqual(dark_sticker.normalize_theme(' DARK '), 'dark')
        self.assertEqual(dark_sticker.normalize_theme(None), 'light')
        self.assertEqual(dark_sticker.normalize_theme('purple'), 'light')

    def test_png_is_template_size_and_prints_100mm_wide(self):
        img = Image.open(io.BytesIO(dark_sticker.png_bytes(URL)))
        self.assertEqual(img.size, (1519, 786))
        self.assertAlmostEqual(img.size[0] / img.info['dpi'][0] * 25.4, 100, delta=0.5)
        self.assertEqual(dark_sticker.print_size_mm(), [100.0, 51.7])

    def test_qr_is_white_on_black_with_logo_in_centre(self):
        qr = dark_sticker.render_qr(URL, 448)
        self.assertEqual(qr.getpixel((4, 35)), (255, 255, 255))  # left edge of finder ring
        self.assertEqual(qr.getpixel((0, 0)), (0, 0, 0))  # rounded corner stays black
        self.assertEqual(sum(qr.getpixel((224, 224 - 50))), 255 * 3)  # white logo disc
        r, g, b = qr.getpixel((224, 224))
        self.assertGreater(r, 200)
        self.assertLess(b, 80)  # orange logo mark
