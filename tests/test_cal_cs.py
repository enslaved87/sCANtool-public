"""Calibration checksums come from the file's own segment list."""

from __future__ import annotations

import struct

from scantool_public.features.cal_cs import (
    ChecksumOptionRefused,
    _stamp_segment,
    calibration_segments,
    restamp_calibration_image,
    segment_checksums_match,
)

_HEADER = 0xC0100
_RECORD = 0x24
# The fixed list the option used to stamp. On a five-segment file the third
# and fourth of these are not segment starts.
_OLD = (
    (0x40000, 12288),
    (0x43000, 20480),
    (0x48000, 4096),
    (0x49000, 94208),
)
_FIVE = (
    (0x40000, 0x42FFF),
    (0x43000, 0x47FFF),
    (0x48000, 0x49FFF),
    (0x4A000, 0x5FEFF),
    (0x5FF00, 0xBFFFF),
)
_OLDER = (
    (0x40000, 0x42FFF),
    (0x43000, 0x47FFF),
    (0x48000, 0x48FFF),
    (0x49000, 0x5FFFF),
)


def _image(segments: tuple[tuple[int, int], ...], *, n_os: int = 1) -> bytearray:
    end = max(stop for _, stop in segments)
    raw = bytearray(max(end + 1, _HEADER + 0x400))
    for n, (start, stop) in enumerate(segments):
        for i in range(start, stop + 1):
            raw[i] = (n + 1 + i) & 0xFF
        span = raw[start:stop + 1]
        _stamp_segment(span)
        raw[start:stop + 1] = span
    raw[_HEADER + 0x22] = n_os
    raw[_HEADER + 0x23] = 0
    raw[_HEADER + 0x24] = 0
    raw[_HEADER + 0x25] = len(segments)
    base = _HEADER + 0x26 + 8 * n_os
    for n, (start, stop) in enumerate(segments):
        struct.pack_into(">II", raw, base + n * _RECORD + 4, start, stop)
    return raw


def _old_stamp(image: bytearray) -> None:
    for start, size in _OLD:
        span = image[start:start + size]
        _stamp_segment(span)
        image[start:start + size] = span


def test_five_segment_file_is_left_alone_where_the_old_list_writes():
    raw = _image(_FIVE)
    assert calibration_segments(bytes(raw)) == list(_FIVE)
    old = bytearray(raw)
    _old_stamp(old)
    assert old[0x49000:0x49002] != raw[0x49000:0x49002]
    out, notes = restamp_calibration_image(bytes(raw))
    assert out == bytes(raw)
    assert notes == ["Checksums recalculated for 5 calibration segments."]
    assert out[0x49000:0x49002] == raw[0x49000:0x49002]


def test_older_layout_still_recalculates():
    good = bytes(_image(_OLDER, n_os=0))
    out, _notes = restamp_calibration_image(good)
    assert out == good
    broken = bytearray(good)
    broken[0x40000] ^= 0xFF
    assert not segment_checksums_match(broken[0x40000:0x43000])
    fixed, _notes = restamp_calibration_image(bytes(broken))
    assert fixed == good
    assert segment_checksums_match(fixed[0x40000:0x43000])


def test_a_valid_file_comes_out_byte_identical():
    raw = bytes(_image(_FIVE))
    out, _notes = restamp_calibration_image(raw)
    assert out == raw
    for start, end in _FIVE:
        assert segment_checksums_match(out[start:end + 1])


def test_a_list_that_cannot_be_read_refuses_the_option():
    raw = bytearray(_image(_OLDER, n_os=0))
    raw[_HEADER + 0x25] = 0
    try:
        restamp_calibration_image(bytes(raw))
    except ChecksumOptionRefused as exc:
        text = str(exc)
    else:
        raise AssertionError("the option was applied")
    assert "cannot be read" in text
    assert "Nothing was written" in text


def _refuse(raw: bytearray, phrase: str) -> None:
    try:
        restamp_calibration_image(bytes(raw))
    except ChecksumOptionRefused as exc:
        text = str(exc)
    else:
        raise AssertionError("the option was applied")
    assert phrase in text
    assert "Nothing was written" in text


def _patch(raw: bytearray, index: int, start: int, end: int, *, n_os: int = 0) -> None:
    base = _HEADER + 0x26 + 8 * n_os
    struct.pack_into(">II", raw, base + index * _RECORD + 4, start, end)


def test_a_segment_below_the_calibration_area_is_refused():
    raw = _image(_OLDER, n_os=0)
    _patch(raw, 0, 0x3F000, 0x3FFFF)
    _refuse(raw, "below the calibration area")


def test_a_segment_past_the_calibration_area_is_refused():
    raw = _image(_OLDER, n_os=0)
    _patch(raw, 0, 0x40000, 0xC0000)
    _refuse(raw, "past the calibration area")


def test_an_odd_start_is_refused():
    raw = _image(_OLDER, n_os=0)
    _patch(raw, 0, 0x40001, 0x41000)
    _refuse(raw, "odd address")


def test_an_odd_length_is_refused():
    raw = _image(_OLDER, n_os=0)
    _patch(raw, 0, 0x40000, 0x41000)
    _refuse(raw, "odd length")


def test_an_overlap_is_refused():
    raw = _image(_OLDER, n_os=0)
    _patch(raw, 0, 0x40000, 0x43FFF)
    _patch(raw, 1, 0x43000, 0x47FFF)
    _refuse(raw, "overlaps another segment")


def test_a_segment_outside_the_file_refuses_the_option():
    raw = bytearray(_image(_OLDER, n_os=0))
    base = _HEADER + 0x26
    struct.pack_into(">II", raw, base + 4, 0x40000, len(raw))
    try:
        restamp_calibration_image(bytes(raw))
    except ChecksumOptionRefused as exc:
        text = str(exc)
    else:
        raise AssertionError("the option was applied")
    assert "outside this file" in text
    assert "Nothing was written" in text
