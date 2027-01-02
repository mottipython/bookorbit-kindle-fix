"""Pages the fixer must leave as they read: images it can't be sure about, and odd encodings."""
import io
import os
import sys
import unicodedata
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import epub_fix  # noqa: E402

PAGE = '<?xml version="1.0" encoding="utf-8"?>\n<html><body><p>x</p>{}</body></html>'


def images(tag, *names):
    files = {"OEBPS/p.xhtml": PAGE.format(tag).encode()} | {n: b"png" for n in names}
    epub_fix._fix_stray_images(files, [])
    return files["OEBPS/p.xhtml"].decode()


GOOD_IMAGES = [
    ('<img src="images/Harry\'s.png"/>', "images/Harry's.png"),
    ('<img alt="x > y" src="images/a.png"/>', "images/a.png"),
    ('<img data-src="lazy.png" src="images/a.png"/>', "images/a.png"),
    ("<img alt='src=\"no.png\"' src='images/a.png'/>", "images/a.png"),
    ('<img src="images/a&#38;b.png"/>', "images/a&b.png"),
    ('<img src="images/a.png?x=1"/>', "images/a.png"),
    ('<img src="Images/A.PNG"/>', "images/a.png"),
    ('<img src="images\\a.png"/>', "images/a.png"),
    ('<img src="images/é.png"/>', unicodedata.normalize("NFD", "images/é.png")),
    ("<img src=images/a.png>", "images/a.png"),
    ('<img src="HTTPS://example.org/a.png"/>', "images/other.png"),
]

HELLO = "Привет, мир"
TEXTS = [
    f'<html><head><meta charset="windows-1252"/></head><body>{HELLO}</body></html>'.encode(),
    f'<html><head><meta charset="utf-16"/></head><body>{HELLO}</body></html>'.encode(),
    f'<?xml version="1.0" encoding="iso-8859-1"?><html><body>{HELLO}</body></html>'.encode(),
    f'<html><head><meta charset="windows-1251"/></head><body>{HELLO}</body></html>'.encode("cp1251"),
    f'<?xml version="1.0" encoding="utf-16"?><html><body>{HELLO}</body></html>'.encode("utf-16-le"),
    f'<?xml version="1.0" encoding="utf-16"?><html><body>{HELLO}</body></html>'.encode("utf-16-be"),
    f"<html><body>{HELLO} ".encode() + b"\x93quoted\x94</body></html>",
]


class DamageTests(unittest.TestCase):
    def test_good_images_stay(self):
        for tag, name in GOOD_IMAGES:
            with self.subTest(tag=tag):
                self.assertEqual(images(tag, "OEBPS/" + name), PAGE.format(tag))

    def test_missing_image_goes_whole(self):
        self.assertEqual(images('<img alt="x > y" src="images/gone.png"/>'), PAGE.format(""))

    def test_text_survives(self):
        for data in TEXTS:
            with self.subTest(data=data):
                files = {"p.html": data}
                epub_fix._fix_encoding(files, [])
                self.assertIn(HELLO, epub_fix._decode(files["p.html"])[0])

    def test_utf8_page_loses_its_wrong_declaration(self):
        files = {"p.html": f'<?xml version="1.0" encoding="iso-8859-1"?><p>{HELLO}</p>'.encode()}
        epub_fix._fix_encoding(files, [])
        self.assertEqual(files["p.html"].decode(), f'<?xml version="1.0" encoding="utf-8"?><p>{HELLO}</p>')

    def test_a_book_may_not_unpack_without_end(self):
        book = io.BytesIO()
        with zipfile.ZipFile(book, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("a", b"x" * 600)
            zf.writestr("b", b"x" * 400)
        with mock.patch.object(epub_fix, "MAX_UNPACKED_BYTES", 1000):
            self.assertEqual(len(epub_fix._read_all(book)[1]["b"]), 400)
        with mock.patch.object(epub_fix, "MAX_UNPACKED_BYTES", 999), self.assertRaises(epub_fix.EpubFixError):
            epub_fix._read_all(book)

    def test_comments_stay(self):
        self.assertEqual(images('<!-- <img src="gone.png"/> -->'), PAGE.format('<!-- <img src="gone.png"/> -->'))

    def test_escaped_link_to_a_body_id(self):
        files = {"a b.html": b'<body id="top"></body>', "toc.html": b'<a href="a%20b.html#top">x</a>'}
        epub_fix._fix_body_id_links(files, [])
        self.assertEqual(files["toc.html"], b'<a href="a%20b.html">x</a>')

    def test_one_bad_byte_costs_one_character(self):
        text, _ = epub_fix._decode(f"<p>{HELLO} ".encode() + b"\x93ok\x94</p>")
        self.assertEqual(text, f"<p>{HELLO} “ok”</p>")


if __name__ == "__main__":
    unittest.main()
