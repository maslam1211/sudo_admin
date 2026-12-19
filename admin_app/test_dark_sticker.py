import io

from django.test import SimpleTestCase
from PIL import Image

from admin_app import dark_sticker

QR_ID = 'abcdefghijklmn-_'  # worst case: no characters the short alphanumeric mode can pack


class DarkStickerTests(SimpleTestCase):
    def test_normalize_theme_defaults_to_light(self):
        self.assertEqual(dark_sticker.normalize_theme('dark'), 'dark')
        self.assertEqual(dark_sticker.normalize_theme(' DARK '), 'dark')
        self.assertEqual(dark_sticker.normalize_theme(None), 'light')
        self.assertEqual(dark_sticker.normalize_theme('purple'), 'light')

    def test_png_is_template_size_and_prints_100mm_wide(self):
        img = Image.open(io.BytesIO(dark_sticker.png_bytes(QR_ID)))
        self.assertEqual(img.size, (1519, 786))
        self.assertAlmostEqual(img.size[0] / img.info['dpi'][0] * 25.4, 100, delta=0.5)
        self.assertEqual(dark_sticker.print_size_mm(), [100.0, 51.7])

    def test_qr_is_white_on_black_with_logo_in_centre(self):
        qr = dark_sticker.render_qr(dark_sticker.scan_url(QR_ID), 448)
        self.assertEqual(qr.getpixel((4, 35)), (255, 255, 255))  # left edge of finder ring
        self.assertEqual(qr.getpixel((0, 0)), (0, 0, 0))  # rounded corner stays black
        self.assertEqual(sum(qr.getpixel((224, 224 - 50))), 255 * 3)  # white logo disc
        r, g, b = qr.getpixel((224, 224))
        self.assertGreater(r, 200)
        self.assertLess(b, 80)  # orange logo mark

    def test_short_link_fits_29_by_29_like_the_artwork(self):
        url = dark_sticker.scan_url(QR_ID)
        self.assertEqual(url, 'HTTPS://SUDOTAG.COM/Q' + QR_ID)
        self.assertEqual(len(dark_sticker._matrix(url)), 29)


class ShortScanRedirectTests(SimpleTestCase):
    def test_short_link_opens_vehicle_scan_page(self):
        for prefix in ('/Q', '/q'):
            resp = self.client.get(prefix + QR_ID, HTTP_HOST='sudotag.com', secure=True)
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp['Location'], f'/admin/send-notification/{QR_ID}/')

    def test_other_lengths_are_not_short_links(self):
        resp = self.client.get('/Qshort', HTTP_HOST='sudotag.com', secure=True)
        self.assertNotEqual(resp.status_code, 302)
