"""The mime must describe the bytes: prepare_image_for_model's contract.

Regression test for the defect bomu found (2026-11-23): the function re-encodes
everything that is not PNG as JPEG but returned the INPUT mime, so a GIF went
out as ``data:image/gif;base64,<JPEG bytes>`` -- a type describing the wrong
bytes, which is the exact lie this image lane was built to end, one layer down.

The test asserts against magic bytes rather than against the implementation, so
it stays honest if the encoder is ever swapped.
"""

from __future__ import annotations

import io

import pytest

from nanobot.utils.helpers import IMAGE_MAX_LONG_EDGE, prepare_image_for_model

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402


def _encode(image: Image.Image, fmt: str, **kwargs) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def _rgb(w: int = 8, h: int = 6) -> Image.Image:
    return Image.new("RGB", (w, h), (12, 200, 90))


MAGIC = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/gif": b"GIF8",
    "image/webp": b"RIFF",
}


class TestMimeMatchesBytes:
    def test_png_stays_png(self):
        raw = _encode(_rgb(), "PNG")
        prepared, mime, _notes = prepare_image_for_model(raw, "image/png")
        assert mime == "image/png"

    def test_gif_is_declared_jpeg_because_it_is_encoded_jpeg(self):
        raw = _encode(_rgb(), "GIF")
        prepared, mime, notes = prepare_image_for_model(raw, "image/gif")
        assert prepared.startswith(MAGIC["image/jpeg"]), "encoder emitted JPEG"
        assert mime == "image/jpeg", "declared type must follow the bytes"
        assert any("re-encoded image/gif" in n for n in notes)

    def test_webp_is_declared_jpeg_because_it_is_encoded_jpeg(self):
        raw = _encode(_rgb(), "WEBP")
        prepared, mime, notes = prepare_image_for_model(raw, "image/webp")
        assert prepared.startswith(MAGIC["image/jpeg"])
        assert mime == "image/jpeg"
        assert any("re-encoded image/webp" in n for n in notes)

    def test_jpeg_in_jpeg_out_needs_no_reencode_note(self):
        raw = _encode(_rgb(), "JPEG")
        _prepared, mime, notes = prepare_image_for_model(raw, "image/jpeg")
        assert mime == "image/jpeg"
        assert not any("re-encoded" in n for n in notes)

    def test_oversized_png_keeps_a_png_mime(self):
        big = _rgb(IMAGE_MAX_LONG_EDGE + 40, 12)
        raw = _encode(big, "PNG")
        prepared, mime, notes = prepare_image_for_model(raw, "image/png")
        assert mime == "image/png"
        assert prepared.startswith(MAGIC["image/png"])
        assert any("downscaled" in n for n in notes)

    @pytest.mark.parametrize(
        "fmt,mime",
        [("GIF", "image/gif"), ("WEBP", "image/webp"), ("PNG", "image/png")],
    )
    def test_declared_mime_never_contradicts_the_emitted_magic(self, fmt, mime):
        raw = _encode(_rgb(), fmt)
        prepared, out_mime, _notes = prepare_image_for_model(raw, mime)
        declared_magic = MAGIC[out_mime]
        assert prepared.startswith(declared_magic), (
            f"declared {out_mime} but the bytes do not start with "
            f"{declared_magic!r}: {prepared[:12]!r}"
        )
