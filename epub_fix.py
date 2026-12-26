"""Kindle EPUB fixes — Python port of innocenat/kindle-epub-fix (from mottipython/kindle-sender).

Four fixes, all applied in-memory then repacked atomically:

  encoding   Kindle assumes latin-1 for XHTML with no XML declaration, which
             turns every non-ASCII character into mojibake. Prepend one.
  language   A missing/invalid <dc:language> makes the Kindle refuse the book
             or file it under the wrong dictionary.
  body-id    A hyperlink targeting an id that lives on <body> (common in TOCs)
             silently dead-ends on Kindle. The fragment is dropped so the link
             lands at the top of the file, which is the same place.
  stray img  <img> pointing at a file that isn't in the archive aborts the
             Kindle's renderer for the whole chapter.
"""

from __future__ import annotations

import codecs
import html
import os
import posixpath
import re
import shutil
import tempfile
import unicodedata
import zipfile
from urllib.parse import unquote

XHTML_EXT = (".xhtml", ".html", ".htm", ".xht")

# Matches an XML declaration at the very start of the document.
_XML_DECL = re.compile(r"^\s*<\?xml[^>]*\?>", re.IGNORECASE)
_XML_DECL_ENCODING = re.compile(r'encoding\s*=\s*["\'][^"\']*["\']', re.IGNORECASE)
_BODY_ID = re.compile(r"<body\b[^>]*\bid\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_HREF = re.compile(r"""(href\s*=\s*)(["'])([^"']+)(\2)""", re.IGNORECASE)
# Quoted values may hold ">" and the other kind of quote.
_IMG_TAG = re.compile(r"""<!--.*?-->|<img\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.IGNORECASE | re.DOTALL)
_ATTRIBUTE = re.compile(r"""([^\s"'<>/=]+)\s*=\s*("[^"]*"|'[^']*')""")
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_META_CHARSET = re.compile(rb"""<meta\b[^>]*?\bcharset\s*=\s*["']?\s*([\w.:-]+)""", re.IGNORECASE)
_DC_LANGUAGE = re.compile(
    r"<(dc:language|language)\b([^>]*)>(.*?)</\1>", re.IGNORECASE | re.DOTALL
)
_METADATA_OPEN = re.compile(r"<(\w*:?metadata)\b[^>]*>", re.IGNORECASE)
_LANG_CODE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,8})*$", re.IGNORECASE)
_BAD_LANGS = {"", "und", "unknown", "none", "null", "xx"}


class EpubFixError(Exception):
    pass


MAX_UNPACKED_BYTES = 1024**3


def _read_all(path):
    """Return (ordered names, {name: bytes}) for every entry in the epub."""
    with zipfile.ZipFile(path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise EpubFixError(f"corrupt entry in archive: {bad}")
        names = zf.namelist()
        files, left = {}, MAX_UNPACKED_BYTES
        for n in names:
            with zf.open(n) as entry:
                files[n] = entry.read(left + 1)
            left -= len(files[n])
            if left < 0:
                raise EpubFixError("the book unpacks to more than 1 GiB")
        return names, files


def _declared(data):
    """The encoding an XML declaration or a meta tag names, as Python knows it, or None."""
    m = re.match(rb"""\s*<\?xml[^>]*?\bencoding\s*=\s*["']([\w.:-]+)["']""", data, re.IGNORECASE)
    m = m or _META_CHARSET.search(data)
    try:
        name = codecs.lookup(m.group(1).decode("ascii")).name if m else None
    except (LookupError, UnicodeDecodeError):
        return None
    # A label that could be read as ASCII isn't in UTF-16.
    return None if name and name.startswith(("utf-16", "utf-32")) else name


def _mostly_utf8(data):
    """UTF-8 text with a few stray bytes, those read as cp1252, or None if it isn't mostly UTF-8."""
    stray = []

    def one_byte(e):
        stray.append(e.start)
        return e.object[e.start : e.start + 1].decode("cp1252", "replace"), e.start + 1

    codecs.register_error("epub-stray-byte", one_byte)
    text = data.decode("utf-8-sig", "epub-stray-byte")
    whole = sum(ch > "\x7f" for ch in text) - len(stray)
    return text if whole > len(stray) else None


def _decode(data):
    """The text without its byte order mark, and the encoding it was in."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ("utf-16",)
    elif data.startswith(b"<\0"):
        encodings = ("utf-16-le",)
    elif data.startswith(b"\0<"):
        encodings = ("utf-16-be",)
    else:
        encodings = ("utf-8-sig",)
    for enc in encodings:
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            pass
    declared = _declared(data)
    if declared in (None, "utf-8"):
        text = _mostly_utf8(data)
        if text is not None:
            return text, "utf-8"
    for enc in filter(None, (declared, "cp1252")):
        try:
            return data.decode(enc), enc
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("latin-1"), "latin-1"


def _encode(text):
    """UTF-8 bytes, with the XML declaration, if there is one, saying so."""
    decl = _XML_DECL.match(text)
    if decl:
        fixed = _XML_DECL_ENCODING.sub('encoding="utf-8"', decl.group(0))
        text = fixed + text[decl.end():]
    return text.encode("utf-8")


def _same_file(name):
    """A name as a reader that forgives case, slashes and accent forms would compare it."""
    return unicodedata.normalize("NFC", name.replace("\\", "/")).casefold()


def _in_archive(src, base, present):
    """Whether a link points at a file in the archive, as written or with its escapes undone."""
    plain = html.unescape(src)
    for link in (src, plain, unquote(plain), unquote(plain.split("?")[0])):
        for path in (link, link.split("#")[0]):
            path = posixpath.join(base, path.replace("\\", "/"))
            if _same_file(posixpath.normpath(path).lstrip("/")) in present:
                return True
    return False


def _opf_path(files):
    """Locate the OPF via META-INF/container.xml, falling back to a scan."""
    container = files.get("META-INF/container.xml")
    if container:
        m = re.search(
            r"""full-path\s*=\s*["']([^"']+)["']""", container.decode("utf-8", "replace")
        )
        if m:
            return m.group(1)
    for name in files:
        if name.lower().endswith(".opf"):
            return name
    return None


def _fix_encoding(files, changes):
    for name in list(files):
        if not name.lower().endswith(XHTML_EXT):
            continue
        text, _ = _decode(files[name])
        decl = _XML_DECL.match(text)
        if decl is None:
            files[name] = ('<?xml version="1.0" encoding="utf-8"?>\n' + text).encode("utf-8")
            changes.append(f"encoding: added XML declaration to {name}")
        elif not (named := _XML_DECL_ENCODING.search(decl.group(0))):
            fixed = decl.group(0).rstrip()[:-2].rstrip() + ' encoding="utf-8"?>'
            files[name] = (fixed + text[decl.end():]).encode("utf-8")
            changes.append(f"encoding: added utf-8 to declaration in {name}")
        elif "utf-8" not in named.group(0).lower():
            files[name] = _encode(text)
            changes.append(f"encoding: converted {name} to utf-8")


def _fix_language(files, changes, default_lang="en"):
    opf = _opf_path(files)
    if not opf or opf not in files:
        return
    text, _ = _decode(files[opf])
    m = _DC_LANGUAGE.search(text)
    if m:
        current = m.group(3).strip()
        if current.lower() in _BAD_LANGS or not _LANG_CODE.match(current):
            new = f"<{m.group(1)}{m.group(2)}>{default_lang}</{m.group(1)}>"
            text = text[: m.start()] + new + text[m.end():]
            files[opf] = _encode(text)
            changes.append(f"language: {current!r} -> {default_lang!r}")
        return
    # No language element at all — insert one right after <metadata>.
    meta = _METADATA_OPEN.search(text)
    if meta:
        text = (
            text[: meta.end()]
            + f"\n    <dc:language>{default_lang}</dc:language>"
            + text[meta.end():]
        )
        files[opf] = _encode(text)
        changes.append(f"language: missing -> {default_lang!r}")


def _fix_body_id_links(files, changes):
    # Collect every id that sits on a <body> tag, keyed by archive path.
    body_ids = {}
    for name in files:
        if not name.lower().endswith(XHTML_EXT):
            continue
        text, _ = _decode(files[name])
        m = _BODY_ID.search(text)
        if m:
            body_ids[name] = m.group(1)
    if not body_ids:
        return

    for name in list(files):
        if not name.lower().endswith(XHTML_EXT):
            continue
        text, _ = _decode(files[name])
        base = posixpath.dirname(name)
        hits = []

        def repl(match):
            href = match.group(3)
            if "#" not in href or href.startswith(("http:", "https:", "mailto:")):
                return match.group(0)
            target, _, frag = href.partition("#")
            plain = unquote(html.unescape(target))
            resolved = posixpath.normpath(posixpath.join(base, plain)) if target else name
            if body_ids.get(resolved) != frag:
                return match.group(0)
            hits.append(href)
            return f"{match.group(1)}{match.group(2)}{target or ''}{match.group(4)}"

        new_text = _HREF.sub(repl, text)
        if hits:
            files[name] = _encode(new_text)
            changes.append(f"body-id: stripped {len(hits)} link fragment(s) in {name}")


def _fix_stray_images(files, changes):
    present = {_same_file(name) for name in files}
    for name in list(files):
        if not name.lower().endswith(XHTML_EXT):
            continue
        text, _ = _decode(files[name])
        base = posixpath.dirname(name)
        removed = []

        def repl(match):
            tag = match.group(0)
            if tag.startswith("<!--"):
                return tag
            sources = [v[1:-1].strip() for k, v in _ATTRIBUTE.findall(tag) if k.lower() == "src"]
            if not sources and re.search(r"\ssrc\s*=", tag, re.IGNORECASE):
                return tag  # unquoted: not worth a guess
            src = sources[0] if sources else ""
            if _SCHEME.match(src) or (src and _in_archive(src, base, present)):
                return tag
            removed.append(src)
            return ""

        new_text = _IMG_TAG.sub(repl, text)
        if removed:
            files[name] = _encode(new_text)
            changes.append(f"stray-img: removed {len(removed)} broken <img> in {name}")


def _repack(src_path, names, files, dest_path):
    """Write a spec-compliant epub: mimetype first and stored, rest deflated."""
    order = [n for n in names if n in files]
    order += [n for n in files if n not in names]
    if "mimetype" in order:
        order.remove("mimetype")
    order.insert(0, "mimetype")
    if "mimetype" not in files:
        files["mimetype"] = b"application/epub+zip"

    with zipfile.ZipFile(dest_path, "w") as zf:
        zf.writestr(
            zipfile.ZipInfo("mimetype"), files["mimetype"], compress_type=zipfile.ZIP_STORED
        )
        for name in order[1:]:
            zf.writestr(name, files[name], compress_type=zipfile.ZIP_DEFLATED)


def _validate(path):
    with zipfile.ZipFile(path, "r") as zf:
        if zf.testzip() is not None:
            raise EpubFixError("repacked archive failed CRC check")
        names = zf.namelist()
        if not names or names[0] != "mimetype":
            raise EpubFixError("mimetype is not the first entry")
        if zf.read("mimetype").strip() != b"application/epub+zip":
            raise EpubFixError("mimetype content is wrong")
        if "META-INF/container.xml" not in names:
            raise EpubFixError("META-INF/container.xml missing")
        opf = _opf_path({n: zf.read(n) for n in ("META-INF/container.xml",)})
        if opf and opf not in names:
            raise EpubFixError(f"OPF {opf} referenced but missing")


def fix_epub(path, in_place=True, dest=None, default_lang="en", dry_run=False):
    """Apply all Kindle fixes to `path`.

    Returns a list of human-readable change descriptions (empty = nothing to do).
    With dry_run, nothing is written.
    The original is only replaced once the rewritten file validates.
    """
    if not zipfile.is_zipfile(path):
        raise EpubFixError("not a zip archive — is this really an epub?")

    names, files = _read_all(path)
    changes = []
    _fix_encoding(files, changes)
    _fix_language(files, changes, default_lang)
    _fix_body_id_links(files, changes)
    _fix_stray_images(files, changes)

    target = dest or path
    if dry_run or (not changes and in_place and target == path):
        return changes

    tmp_dir = os.path.dirname(os.path.abspath(target)) or "."
    fd, tmp = tempfile.mkstemp(suffix=".epub", dir=tmp_dir)
    os.close(fd)
    try:
        _repack(path, names, files, tmp)
        _validate(tmp)
        shutil.move(tmp, target)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return changes
