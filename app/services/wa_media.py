"""
Turn a picture this shop already has into one WhatsApp will actually deliver.

WHY THIS EXISTS
---------------
Meta accepts JPEG and PNG for an image message and refuses WebP, and it caps
an image at 5MB. Neither constraint was met anywhere:

  * The cake photography is WebP throughout - all 30 files in public/cakes and
    all 18 in public/bakes. Sending one as it stands is rejected by Meta.
  * Nothing resizes an upload. MAX_UPLOAD_MB is 10, so a photograph straight
    off a phone can be saved happily and then refused by Meta for being twice
    the size it will carry. Today's proof photo is 275KB and fine; the next one
    taken on a newer phone need not be.

So everything that goes out as a picture comes through here first: converted to
JPEG, bounded in dimensions, and stepped down in quality until it is under the
limit. The result is written into UPLOAD_DIR, which is a Railway volume, and
served from /media - a URL Meta can fetch, which is the other half of what it
needs.

FAILURE IS NOT AN ERROR
-----------------------
Every entry point returns None rather than raising. A missing picture must cost
the shop a picture, never the message it was attached to and never the order
transition behind that. The caller sends what it has.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os

import httpx

from app.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

# Meta's ceiling is 5MB. Aim well under it: the figure is for the encoded file
# and we would rather re-encode once more than have a send refused.
MAX_BYTES = 4 * 1024 * 1024
# Big enough to read a cake on a phone, small enough to send quickly.
MAX_EDGE = 1600
QUALITY_STEPS = (85, 75, 65, 55)

# Where the converted copies live, under the uploads volume.
CACHE_DIR = "wa"


def _cache_name(source: str, fingerprint: str) -> str:
    """
    A stable name for one source picture in one state.

    The fingerprint is part of it so that replacing the art behind an unchanged
    filename produces a new name rather than serving the old picture for ever.
    """
    digest = hashlib.sha256(f"{source}|{fingerprint}".encode()).hexdigest()[:16]
    return f"{digest}.jpg"


def _local_path(rel: str) -> str | None:
    """
    The file on disk behind a /media/... path, or None if it escapes UPLOAD_DIR.

    Resolved and then checked rather than reduced to a basename: the cache
    writes into /media/wa/, so a nested path has to keep working, and ".." has
    to be refused rather than flattened into something that happens to exist.
    """
    root = os.path.realpath(settings.UPLOAD_DIR)
    full = os.path.realpath(os.path.join(root, rel[len("/media/"):]))
    if full != root and not full.startswith(root + os.sep):
        logger.warning("[WA MEDIA] refusing a path outside the uploads directory")
        return None
    return full


def _read_source(source: str) -> tuple[bytes, str] | None:
    """
    The bytes of the source picture, and a fingerprint of its current state.

    `source` is a /media path (a file this API serves), a site-relative path
    such as /cakes/x.webp (served by the website), or an absolute URL.
    """
    try:
        if source.startswith("/media/"):
            path = _local_path(source)
            if path is None:
                return None
            stat = os.stat(path)
            with open(path, "rb") as fh:
                return fh.read(), f"{stat.st_size}:{int(stat.st_mtime)}"

        url = source
        if source.startswith("/"):
            base = (settings.PUBLIC_SITE_URL or "").rstrip("/")
            if not base:
                logger.warning("[WA MEDIA] PUBLIC_SITE_URL is unset; cannot fetch %s", source)
                return None
            url = base + source

        reply = httpx.get(url, timeout=20, follow_redirects=True)
        reply.raise_for_status()
        return reply.content, reply.headers.get("etag") or str(len(reply.content))
    except Exception as e:                      # noqa: BLE001 - see module docstring
        logger.warning("[WA MEDIA] could not read %s: %s", source, e)
        return None


def _encode(raw: bytes) -> bytes | None:
    """JPEG bytes within Meta's limits, or None if the picture cannot be read."""
    try:
        from PIL import Image
    except ImportError:
        logger.error("[WA MEDIA] Pillow is not installed; pictures cannot be converted")
        return None

    try:
        picture = Image.open(io.BytesIO(raw))
        # JPEG has no alpha channel, and a transparent PNG flattened without a
        # background turns black. White matches both the site and the paper a
        # cake is photographed on.
        if picture.mode in ("RGBA", "LA", "P"):
            picture = picture.convert("RGBA")
            backing = Image.new("RGB", picture.size, (255, 255, 255))
            backing.paste(picture, mask=picture.split()[-1])
            picture = backing
        elif picture.mode != "RGB":
            picture = picture.convert("RGB")

        if max(picture.size) > MAX_EDGE:
            picture.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)

        for quality in QUALITY_STEPS:
            buffer = io.BytesIO()
            picture.save(buffer, format="JPEG", quality=quality, optimize=True)
            if buffer.tell() <= MAX_BYTES:
                return buffer.getvalue()

        # Still too large at the lowest quality: halve the dimensions once and
        # take whatever that gives. A grainy cake beats no cake.
        picture.thumbnail((MAX_EDGE // 2, MAX_EDGE // 2), Image.LANCZOS)
        buffer = io.BytesIO()
        picture.save(buffer, format="JPEG", quality=70, optimize=True)
        return buffer.getvalue()
    except Exception as e:                      # noqa: BLE001
        logger.warning("[WA MEDIA] could not convert a picture: %s", e)
        return None


def jpeg_for_whatsapp(source: str | None) -> str | None:
    """
    An absolute URL of a JPEG copy of `source`, ready to hand to Meta.

    Cached: the conversion happens once per source picture. Returns None when
    the picture cannot be read or converted, and the caller leaves it out.
    """
    if not source:
        return None

    base = (settings.BACKEND_BASE_URL or "").rstrip("/")
    if not base:
        logger.warning("[WA MEDIA] BACKEND_BASE_URL is unset; Meta could not fetch a picture")
        return None

    read = _read_source(source)
    if read is None:
        return None
    raw, fingerprint = read

    name = _cache_name(source, fingerprint)
    rel = f"/media/{CACHE_DIR}/{name}"
    out = os.path.join(settings.UPLOAD_DIR, CACHE_DIR, name)

    if not os.path.exists(out):
        encoded = _encode(raw)
        if not encoded:
            return None
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            # Written beside the target and moved into place, so a reader can
            # never be handed a half-written file.
            tmp = out + ".part"
            with open(tmp, "wb") as fh:
                fh.write(encoded)
            os.replace(tmp, out)
            logger.info("[WA MEDIA] converted %s -> %s (%dKB)",
                        source, rel, len(encoded) // 1024)
        except Exception as e:                  # noqa: BLE001
            logger.warning("[WA MEDIA] could not write %s: %s", out, e)
            return None

    return base + rel
