"""A phone's screenshot (BMP on most models, PNG on some) as the PNG the pages show (phone/image.py)."""

from __future__ import annotations

import struct
import zlib

import pytest

from ciscoprc.phone import image
from ciscoprc.phone.image import ImageError, to_png


def bmp(width, height, bits, rows, *, palette=(), header=40, compression=0, masks=None, top_down=False,
        colours=None):
    """A BMP of these rows (top row first; each a bytes of packed pixels, padded here to 4 bytes)."""
    stride = (bits * width + 31) // 32 * 4
    stored = [row.ljust(stride, b"\x00") for row in rows]
    if not top_down:
        stored.reverse()
    if header == 12:
        info = struct.pack("<IHhHH", 12, width, height, 1, bits)
        table = b"".join(bytes((b, g, r)) for r, g, b in palette)
    else:
        info = struct.pack("<IiiHHIIiiII", header, width, -height if top_down else height, 1, bits, compression,
                           stride * height, 2835, 2835, len(palette) if colours is None else colours, 0)
        info = info.ljust(header, b"\x00")
        table = b"".join(bytes((b, g, r, 0)) for r, g, b in palette)
    extra = struct.pack("<III", *masks) if masks is not None and header == 40 else b""
    if masks is not None and header >= 52:
        info = info[:40] + struct.pack("<III", *masks) + info[52:]
    offset = 14 + len(info) + len(extra) + len(table)
    pixels = b"".join(stored)
    return b"BM" + struct.pack("<IHHI", offset + len(pixels), 0, 0, offset) + info + extra + table + pixels


def decode(png: bytes):
    """(width, height, colour type, depth, palette, rows): a PNG as Cisco PRC writes it (filter 0)."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    at, chunks = 8, {}
    while at < len(png):
        length = struct.unpack(">I", png[at:at + 4])[0]
        kind, payload = png[at + 4:at + 8], png[at + 8:at + 8 + length]
        assert struct.unpack(">I", png[at + 8 + length:at + 12 + length])[0] == zlib.crc32(kind + payload)
        chunks[kind] = chunks.get(kind, b"") + payload
        at += 12 + length
    assert list(chunks)[0] == b"IHDR" and list(chunks)[-1] == b"IEND"
    width, height, depth, colour, *_ = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    raw = zlib.decompress(chunks[b"IDAT"])
    per_row = (width * depth * (3 if colour == 2 else 1) + 7) // 8
    rows = []
    for y in range(height):
        line = raw[y * (per_row + 1):(y + 1) * (per_row + 1)]
        assert line[0] == 0  # filter 0
        rows.append(line[1:])
    return width, height, colour, depth, chunks.get(b"PLTE", b""), rows


RED, GREEN, BLUE, WHITE = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)


def test_a_24_bit_bmp_bottom_up_becomes_rgb_top_down():
    rows = [bytes((0, 0, 255, 0, 255, 0)), bytes((255, 0, 0, 255, 255, 255))]  # BGR: red, green / blue, white
    picture = to_png(bmp(2, 2, 24, rows))
    assert (picture.width, picture.height, picture.source) == (2, 2, "BMP 24 bits")
    width, height, colour, depth, _, out = decode(picture.png)
    assert (width, height, colour, depth) == (2, 2, 2, 8)
    assert out == [bytes((*RED, *GREEN)), bytes((*BLUE, *WHITE))]


def test_a_top_down_bmp_keeps_its_order():
    rows = [bytes((0, 0, 255)), bytes((255, 0, 0))]
    out = decode(to_png(bmp(1, 2, 24, rows, top_down=True)).png)[5]
    assert out == [bytes(RED), bytes(BLUE)]


def test_16_bit_bmps_are_read_through_their_masks():
    # 5-6-5 (BI_BITFIELDS, most phones): pure red, pure green, pure blue, white.
    pixels = struct.pack("<4H", 0xF800, 0x07E0, 0x001F, 0xFFFF)
    for header in (40, 56, 108, 124):
        picture = to_png(bmp(4, 1, 16, [pixels], header=header, compression=3, masks=(0xF800, 0x07E0, 0x001F)))
        assert decode(picture.png)[5] == [bytes((*RED, *GREEN, *BLUE, *WHITE))], header
    # 5-5-5 without masks (BI_RGB).
    pixels = struct.pack("<2H", 0x7C00, 0x03E0)
    assert decode(to_png(bmp(2, 1, 16, [pixels])).png)[5] == [bytes((*RED, *GREEN))]


def test_32_bit_bmps():
    bgrx = bytes((0, 0, 255, 0, 255, 0, 0, 0))
    assert decode(to_png(bmp(2, 1, 32, [bgrx])).png)[5] == [bytes((*RED, *BLUE))]
    # Other masks (RGBX here): read through them.
    rgbx = struct.pack("<2I", 0xFF000000, 0x0000FF00)
    out = to_png(bmp(2, 1, 32, [rgbx], compression=3, masks=(0xFF000000, 0x00FF0000, 0x0000FF00)))
    assert decode(out.png)[5] == [bytes((*RED, *BLUE))]


def test_indexed_bmps_keep_their_palette_padded_to_their_depth():
    # 8 bits, 3 colours used: the PNG palette has 256 entries, the missing ones black.
    picture = to_png(bmp(3, 1, 8, [bytes((0, 1, 2))], palette=(RED, GREEN, BLUE)))
    width, height, colour, depth, palette, rows = decode(picture.png)
    assert (colour, depth, len(palette)) == (3, 8, 256 * 3)
    assert palette[:9] == bytes((*RED, *GREEN, *BLUE)) and set(palette[9:]) == {0}
    assert rows == [bytes((0, 1, 2))]
    # 1 bit (the 7940's 2-colour screens): 9 pixels, two bytes a row.
    picture = to_png(bmp(9, 1, 1, [bytes((0b10101010, 0b10000000))], palette=(WHITE, (0, 0, 0))))
    *_, palette, rows = decode(picture.png)
    assert palette == bytes((*WHITE, 0, 0, 0)) and rows == [bytes((0b10101010, 0b10000000))]
    # 4 bits with clrUsed above 16: clamped.
    picture = to_png(bmp(2, 1, 4, [bytes((0x12,))], palette=[RED] * 16, colours=20))
    assert len(decode(picture.png)[4]) == 16 * 3
    # An OS/2 header (12 bytes, 3-byte palette entries), 2 bits (the 7960's grey levels).
    greys = ((255, 255, 255), (170, 170, 170), (85, 85, 85), (0, 0, 0))
    picture = to_png(bmp(4, 1, 2, [bytes((0b00011011,))], palette=greys, header=12))
    assert decode(picture.png)[4] == b"".join(bytes(g) for g in greys)


def test_a_png_is_passed_on_as_it_is():
    png = to_png(bmp(1, 1, 24, [bytes((0, 0, 255))])).png
    again = to_png(png)
    assert again.png == png and (again.width, again.height, again.source) == (1, 1, "PNG")


@pytest.mark.parametrize("data, why", [
    (b"<CiscoIPPhoneError Number=\"4\"/>", "with text"),
    (b"GIF89a....", "a format Cisco PRC cannot read"),
    (b"BM\x00", "cut short"),
    (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, "without its header"),
])
def test_what_is_not_a_screenshot_is_refused(data, why):
    with pytest.raises(ImageError, match=why):
        to_png(data)


def test_broken_or_odd_bmps_are_refused():
    good = bmp(2, 2, 24, [bytes(6), bytes(6)])
    with pytest.raises(ImageError, match="cut short"):
        to_png(good[:-4])
    with pytest.raises(ImageError, match="compressed"):
        to_png(bmp(2, 1, 8, [bytes(2)], palette=(RED,), compression=1))  # RLE8
    with pytest.raises(ImageError, match="not a screen's"):
        to_png(bmp(image.MAX_SIDE + 1, 1, 24, [bytes(3 * (image.MAX_SIDE + 1))]))
    with pytest.raises(ImageError, match="unknown header"):
        to_png(good[:14] + struct.pack("<I", 64) + good[18:])
    with pytest.raises(ImageError, match="too large"):
        to_png(b"BM" + bytes(image.MAX_BYTES))
