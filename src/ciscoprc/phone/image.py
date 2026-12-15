"""A phone's screenshot as PNG, whatever the phone sends.

The phones' /CGI/Screenshot answers a Windows bitmap (BMP) on most models (7900, 8900, 9900),
in 4, 8, 16 or 24 bits per pixel, or a PNG. Browsers could show a BMP, but an 800x480 screen in
24 bits weighs over a megabyte, every few seconds of the live view: it is turned into a PNG of
a few dozen kilobytes. Python's standard library only (zlib): no image package to install.

Only what a phone's screen can be is read: uncompressed BMP (BI_RGB, or BI_BITFIELDS in 16 or 32
bits), bottom-up or top-down, with a palette up to 8 bits; anything else is refused
(ImageError), as is any picture larger than MAX_SIDE or not whole. A PNG is checked (its
signature and its size) and passed on as it came.
"""

from __future__ import annotations

import struct
import zlib
from array import array
from dataclasses import dataclass

MAX_SIDE = 2048  # pixels: the largest phone screen is 1280x720 (9971's video, CE desk devices)
MAX_BYTES = 8 * 1024 * 1024  # a 1280x720 screen in 32 bits is 3.7 MB
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

BI_RGB, BI_BITFIELDS, BI_ALPHABITFIELDS = 0, 3, 6


class ImageError(Exception):
    """Not a picture Cisco PRC can read: `str(exc)` says why (in English, for the log and the page)."""


@dataclass(frozen=True)
class Picture:
    png: bytes
    width: int
    height: int
    source: str  # "BMP 24 bits", "PNG"...: what the phone sent, for the page and the log


def to_png(data: bytes) -> Picture:
    """`data`, a phone's screenshot, as a PNG (ImageError if it cannot be read)."""
    if len(data) > MAX_BYTES:
        raise ImageError(f"the screenshot is too large ({len(data)} bytes)")
    if data.startswith(PNG_SIGNATURE):
        return _png_as_is(data)
    if data.startswith(b"BM"):
        return _from_bmp(data)
    if data[:1] == b"<":
        raise ImageError("the phone answered with text (XML or HTML) instead of a picture")
    raise ImageError("the phone's screenshot is in a format Cisco PRC cannot read")


def _png_as_is(data: bytes) -> Picture:
    if len(data) < 33 or data[12:16] != b"IHDR":
        raise ImageError("the phone sent a PNG without its header")
    width, height = struct.unpack(">II", data[16:24])
    _check_size(width, height)
    return Picture(data, width, height, "PNG")


def _check_size(width: int, height: int) -> None:
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise ImageError(f"the screenshot's size is not a screen's ({width}x{height})")


def _from_bmp(data: bytes) -> Picture:
    if len(data) < 26:
        raise ImageError("the phone sent a BMP cut short")
    offset = struct.unpack_from("<I", data, 10)[0]
    header = struct.unpack_from("<I", data, 14)[0]
    if header == 12:  # BITMAPCOREHEADER (OS/2): 16-bit sizes, 3-byte palette entries
        width, height, _planes, bits = struct.unpack_from("<HhHH", data, 18)
        compression, colours, entry, masks_at = BI_RGB, 0, 3, None
    elif header in (40, 52, 56, 108, 124):
        if len(data) < 14 + 40:
            raise ImageError("the phone sent a BMP cut short")
        width, height, _planes, bits, compression = struct.unpack_from("<iiHHI", data, 18)
        colours = struct.unpack_from("<I", data, 46)[0]
        entry = 4
        # BI_BITFIELDS' masks: in the header from version 3 (52 bytes) on, else right after it.
        masks_at = 54
    else:
        raise ImageError(f"the phone sent a BMP with an unknown header ({header} bytes)")
    top_down = height < 0
    height = abs(height)
    _check_size(width, height)
    if bits not in (1, 2, 4, 8, 16, 24, 32):
        raise ImageError(f"the phone sent a BMP in {bits} bits per pixel")
    if compression not in (BI_RGB, BI_BITFIELDS, BI_ALPHABITFIELDS) or (
            compression != BI_RGB and bits not in (16, 32)):
        raise ImageError(f"the phone sent a compressed BMP (compression {compression})")
    stride = (bits * width + 31) // 32 * 4
    if offset < 14 + header or offset + stride * height > len(data):
        raise ImageError("the phone sent a BMP cut short")
    rows = [data[offset + stride * y: offset + stride * (y + 1)] for y in range(height)]
    if not top_down:
        rows.reverse()  # BMP rows go from the bottom up, PNG's from the top down
    source = f"BMP {bits} bits"
    if bits <= 8:
        # A PNG palette has at most 2**bits entries, and every index a pixel may hold needs one:
        # the BMP's own entries (clrUsed, else 2**bits), the missing ones black.
        count = min(colours or (1 << bits), 1 << bits)
        start = 14 + header
        if start + count * entry > offset:
            raise ImageError("the phone sent a BMP whose palette is cut short")
        palette = b"".join(data[start + i * entry: start + i * entry + 3][::-1] for i in range(count))
        palette += b"\x00\x00\x00" * ((1 << bits) - count)
        used = (bits * width + 7) // 8
        return Picture(_png(width, height, 3, bits, [row[:used] for row in rows], palette), width, height, source)
    if bits == 24:
        return Picture(_png(width, height, 2, 8, [_bgr_to_rgb(row, width, 3) for row in rows]), width, height, source)
    masks = None
    if compression in (BI_BITFIELDS, BI_ALPHABITFIELDS):
        if masks_at is None or masks_at + 12 > len(data):
            raise ImageError("the phone sent a BMP without its colour masks")
        masks = struct.unpack_from("<III", data, masks_at)
    if bits == 32:
        if masks not in (None, (0xFF0000, 0x00FF00, 0x0000FF)):
            return Picture(_png(width, height, 2, 8, [_masked(row, width, 4, masks) for row in rows]),
                           width, height, source)
        return Picture(_png(width, height, 2, 8, [_bgr_to_rgb(row, width, 4) for row in rows]), width, height, source)
    # 16 bits: 5-5-5 without masks (BI_RGB), else as the masks say (5-6-5 on most phones).
    masks = masks or (0x7C00, 0x03E0, 0x001F)
    return Picture(_png(width, height, 2, 8, [_masked(row, width, 2, masks) for row in rows]), width, height, source)


def _bgr_to_rgb(row: bytes, width: int, size: int) -> bytes:
    """A row of BGR (size 3) or BGRX (size 4) pixels as RGB, by slices (no loop per pixel)."""
    out = bytearray(width * 3)
    out[0::3] = row[2:width * size:size]
    out[1::3] = row[1:width * size:size]
    out[2::3] = row[0:width * size:size]
    return bytes(out)


_TABLES: dict[tuple[int, int, int, int], list[bytes]] = {}
MAX_TABLES = 4  # the usual masks are 5-6-5 and 5-5-5: one table each


def _channel(mask: int) -> tuple[int, int]:
    """(shift, bits) of a colour mask."""
    if mask == 0:
        return 0, 0
    shift = (mask & -mask).bit_length() - 1
    return shift, (mask >> shift).bit_length()


def _masked(row: bytes, width: int, size: int, masks: tuple[int, int, int]) -> bytes:
    """A row of 16- or 32-bit pixels, read through their colour masks, as RGB."""
    channels = [_channel(mask) for mask in masks]
    if any(bits > 8 for _shift, bits in channels):
        raise ImageError("the phone sent a BMP with colour masks of more than 8 bits")

    def scale(value: int, bits: int) -> int:
        return 0 if bits == 0 else value * 255 // ((1 << bits) - 1)

    values = array("H" if size == 2 else "I")
    values.frombytes(row[:width * size])
    if values.itemsize != size:
        raise ImageError("this system cannot read the BMP's pixels")
    if size == 2:  # 65536 values at most: one table per set of masks
        key = (size, *masks)
        table = _TABLES.get(key)
        if table is None:
            table = [bytes(scale((v & m) >> s, b) for m, (s, b) in zip(masks, channels)) for v in range(65536)]
            if len(_TABLES) >= MAX_TABLES:  # about 3 MB each: a phone sending odd masks keeps few
                _TABLES.pop(next(iter(_TABLES)))
            _TABLES[key] = table
        return b"".join(table[v] for v in values)
    return b"".join(bytes(scale((v & m) >> s, b) for m, (s, b) in zip(masks, channels)) for v in values)


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def _png(width: int, height: int, colour_type: int, depth: int, rows: list[bytes], palette: bytes = b"") -> bytes:
    """A PNG of these rows (each without its filter byte; filter 0 for all)."""
    raw = b"".join(b"\x00" + row for row in rows)
    parts = [PNG_SIGNATURE, _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, colour_type, 0, 0, 0))]
    if palette:
        parts.append(_chunk(b"PLTE", palette))
    parts.append(_chunk(b"IDAT", zlib.compress(raw, 6)))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)
