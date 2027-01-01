"""Recalculate the checksum of every calibration segment in one image.

The segment list is the file's own header at 0xC0100. A fixed list of
older sizes is not used: on later operating systems it lands inside a
segment and changes calibration data. CS1 is written before CS2.
firmware_ve stays false.
"""
from __future__ import annotations

import struct


def crc16_arc(data: bytes, init: int = 0) -> int:
    crc = init & 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def crc16_swap(crc: int) -> int:
    crc &= 0xFFFF
    return ((crc & 0xFF) << 8) | (crc >> 8)


def a274_u16_sum(data: bytes) -> int:
    if len(data) & 1:
        data = data + b"\x00"
    total = 0
    for i in range(0, len(data), 2):
        total = (total + ((data[i] << 8) | data[i + 1])) & 0xFFFF
    return total


def _two_hole(mod: bytes) -> bytes:
    return bytes(mod[2:0x20]) + bytes(mod[0x22:])


# The file's own directory. Counts sit at +0x22, then skipped range records,
# then one 0x24-byte calibration record per segment. Start and end are at +4.
_HEADER = 0xC0100
_RECORD = 0x24
_REFUSE = "The checksum option was not used. Nothing was written."


class ChecksumOptionRefused(ValueError):
    """The option cannot be applied. Callers already refuse the write on this."""


def calibration_segments(image: bytes) -> list[tuple[int, int]]:
    """Inclusive start and end of each calibration segment, from the file header."""
    if len(image) < _HEADER + 0x26:
        raise ChecksumOptionRefused(
            "This file has no calibration list. " + _REFUSE
        )
    n_os, skip_a, skip_b, count = image[_HEADER + 0x22:_HEADER + 0x26]
    base = _HEADER + 0x26 + 8 * (n_os + skip_a + skip_b)
    if count == 0 or base + count * _RECORD > len(image):
        raise ChecksumOptionRefused(
            "The calibration list in this file cannot be read. " + _REFUSE
        )
    out: list[tuple[int, int]] = []
    for i in range(count):
        try:
            start, end = struct.unpack_from(">II", image, base + i * _RECORD + 4)
        except struct.error as exc:
            raise ChecksumOptionRefused(
                "The calibration list in this file cannot be read. " + _REFUSE
            ) from exc
        if not start + 0x24 <= end < len(image):
            raise ChecksumOptionRefused(
                "A calibration segment falls outside this file. " + _REFUSE
            )
        if start < 0x40000:
            raise ChecksumOptionRefused(
                "A calibration segment starts below the calibration area. " + _REFUSE
            )
        if end > 0xBFFFF:
            raise ChecksumOptionRefused(
                "A calibration segment ends past the calibration area. " + _REFUSE
            )
        if start & 1:
            raise ChecksumOptionRefused(
                "A calibration segment starts at an odd address. " + _REFUSE
            )
        if (end - start + 1) & 1:
            raise ChecksumOptionRefused(
                "A calibration segment has an odd length. " + _REFUSE
            )
        out.append((start, end))
    for i, (start, end) in enumerate(out):
        for other_start, other_end in out[i + 1:]:
            if start <= other_end and other_start <= end:
                raise ChecksumOptionRefused(
                    "A calibration segment overlaps another segment. " + _REFUSE
                )
    return out


def _stamp_segment(span: bytearray) -> None:
    """CRC at +0x20, then the word sum at +0x00 so the whole segment sums to 0."""
    crc = crc16_arc(_two_hole(bytes(span)))
    stored = crc16_swap(crc)
    span[0x20] = (stored >> 8) & 0xFF
    span[0x21] = stored & 0xFF
    body = a274_u16_sum(bytes(span[2:]))
    cs2 = (-body) & 0xFFFF
    span[0] = (cs2 >> 8) & 0xFF
    span[1] = cs2 & 0xFF


def segment_checksums_match(span: bytes) -> bool:
    """True when the word sum of the segment is 0 and the stored CRC matches."""
    if len(span) < 0x24:
        return False
    stored = (span[0x20] << 8) | span[0x21]
    expect = crc16_swap(crc16_arc(_two_hole(span)))
    return a274_u16_sum(span) == 0 and stored == expect


def restamp_calibration_image(image: bytes) -> tuple[bytes, list[str]]:
    """Recalculate every calibration segment. Raises when the option cannot be used."""
    segments = calibration_segments(image)
    out = bytearray(image)
    for start, end in segments:
        span = out[start:end + 1]
        _stamp_segment(span)
        if not segment_checksums_match(span):
            raise ChecksumOptionRefused(
                "A calibration checksum still does not match. " + _REFUSE
            )
        out[start:end + 1] = span
    notes = [f"Checksums recalculated for {len(segments)} calibration segments."]
    return bytes(out), notes
