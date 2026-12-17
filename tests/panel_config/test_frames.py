"""Tests for panel_config.frames: build, parse, stream reassembly and log redaction.

The hex vectors are real: our own frames were accepted by the panel, and the panel frames
were captured from it. No frame in here carries a real code (the download code in the
write, delete and enrol vectors is the dummy ``12 34``).
"""

from __future__ import annotations

import ast
import random
import sys
from pathlib import Path

import pytest
from panel_config import frames as F

PACKAGE_DIR = Path(F.__file__).parent


def h(text: str) -> bytes:
    return bytes.fromhex(text.replace(" ", ""))


def ref_checksum(body: bytes) -> int:
    """The checksum written a second, independent way (modulo 255) to check the first."""
    return (255 - sum(body) % 255) % 255


# Frames the panel really sent. Every one must come out of FrameReader unchanged.
PANEL_FRAMES = [
    h("0d 3c fd 0a 00 00 3f 08 01 00 00 00 73 0a"),  # panel info: 0A inside the body
    h("0d 3f ea b8 0a b9 f8 bf 00 01 2d 13 00 14 01 4a 0a"),  # EEPROM data: length byte is 0A
    h("0d 3f 44 0a 01 01 70 0a"),  # EEPROM data at 0x0A44
    h("0d b0 03 25 06 ff 08 ff 01 00 f3 43 e0 0a"),
    h("0d b0 03 06 02 0d 00 43 f3 0a"),  # busy: 0D inside the body
    h("0d a5 00 04 00 44 00 00 20 01 00 00 43 ae 0a"),  # checksum flavour two (plus one)
    h("0d 02 43 ba 0a"),  # normal mode ACK
    h("0d 0f f0 0a"),  # session end
    h("0d b0 03 35 09 ff 08 ff 04 58 00 04 1e ad 43 96 0a"),
    h("0d 02 fd 0a"),  # session ACK
    h("0d 02 43 bb 0a"),  # normal mode ACK, checksum flavour two
    h("0d 08 f7 0a"),  # access denied
    h("0d b0 03 51 06 ff 08 ff 01 24 ca 43 b9 0a"),
    h(
        "0d b0 03 24 1a ff 08 ff 15 04 00 00 00 20 00 00 00 1b 05 14 10 0c 1a 14 04 01 07 84 00 00"
        " cb 43 af 0a"
    ),
    h("0d a7 ff 2f 01 5c 00 00 41 03 00 00 43 45 0a"),  # flavour two
    h("0d a7 ff cc 00 61 00 ff 00 0c 00 00 43 db 0a"),  # flavour two
    h("0d ad 0d 0b 00 00 00 00 00 00 00 00 43 f6 0a"),  # 0D right after the type
    h("0d b0 01 0c 01 05 43 f8 0a"),
]

# Frames we send (all accepted by the real panel, the three with the dummy code aside).
DC = b"\x12\x34"
OUR_FRAMES = [
    F.ACK,
    F.LOGIN,
    F.LOGOUT,
    F.read_req(0xB8EA, 10),
    F.write_req(0x90C, b"\x00"),
    F.write_req(0xA44, b"\x01"),
    F.b0_read_index(0x31),
    F.build_b0(0x01, 0x25, bytes([0xFF, 0x08, 0xFF, 0x00])),
    F.delete_req(DC, 0x03, 13),
    F.enrol_req(DC, "104", "6329", 13),
    F.partition_req(DC, 0x36, 13, 0x01),
]

ALL_FRAMES = PANEL_FRAMES + OUR_FRAMES
IDS = [f"{i}:{f[:4].hex()}" for i, f in enumerate(ALL_FRAMES)]


# ------------------------------------------------------------------ checksum and build


def test_constants() -> None:
    assert F.ACK == h("0d02fd0a")
    assert F.ACK_PL == h("0d0243ba0a")
    assert F.LOGIN == h("0d09f60a")
    assert F.LOGOUT == h("0d0ff00a")


def test_checksum_end_around_carry() -> None:
    assert F.checksum(b"\x02") == 0xFD
    assert F.checksum(b"\x02\x43") == 0xBA
    assert F.checksum(b"") == 0xFF
    assert F.checksum(b"\xff") == 0x00  # a full byte is a zero
    assert F.checksum(b"\xff\x01") == 0xFE  # 0x100 folds back to 1
    assert F.checksum(b"\xff\xff\xff") == 0x00
    assert F.checksum(bytearray(b"\x3c\xfd\x0a\x00\x00\x3f\x08\x01\x00\x00\x00")) == 0x73


def test_checksum_matches_the_modulo_255_form() -> None:
    rnd = random.Random(7)
    for _ in range(2000):
        body = bytes(rnd.randrange(256) for _ in range(rnd.randrange(1, 300)))
        if any(body):
            assert F.checksum(body) == ref_checksum(body)


@pytest.mark.parametrize("frame", PANEL_FRAMES, ids=IDS[: len(PANEL_FRAMES)])
def test_panel_frames_carry_one_of_the_two_checksum_flavours(frame: bytes) -> None:
    expected = ref_checksum(frame[1:-2])
    has_trailer = frame[-3] == 0x43 and len(frame) > 4
    assert frame[-2] == expected or (has_trailer and frame[-2] == expected + 1)


def test_known_good_vectors() -> None:
    assert F.build_b0(0x01, 0x25, bytes([0xFF, 0x08, 0xFF, 0x00])) == h("0d b0 01 25 04 ff 08 ff 00 43 d9 0a")
    assert F.read_req(0xB8EA, 10) == h("0d 3e ea b8 0a 00 b0 00 00 00 00 00 63 0a")
    assert F.write_req(0x90C, b"\x00") == h("0d 3d 0c 09 01 00 ac 0a")
    assert F.write_req(0xA44, b"\x01") == h("0d 3d 44 0a 01 01 72 0a")
    assert F.b0_read_index(0x31) == h("0d b0 01 35 07 02 ff 08 ff 02 31 00 43 91 0a")


@pytest.mark.parametrize(
    ("frame", "head"),
    [
        (F.delete_req(DC, 0x03, 13), "0d b0 04 25 09 12 34 01 ff 08 03 02 0c 00 43"),
        (F.enrol_req(DC, "104", "6329", 13), "0d b0 00 25 10 12 34 01 ff 08 ff 09 31 30 34 36 33 32 39 0c 00 43"),
        (F.partition_req(DC, 0x36, 13, 0x01), "0d b0 00 42 0c 12 34 01 ff 08 0c 05 36 00 0c 00 01 43"),
    ],
    ids=["delete", "enrol", "partition"],
)
def test_code_carrying_vectors(frame: bytes, head: str) -> None:
    body = h(head)
    assert frame == body + bytes([ref_checksum(body[1:]), 0x0A])


def test_builders_accept_bytes_for_digits_and_count_from_one() -> None:
    assert F.enrol_req(DC, b"104", b"6329", 13) == F.enrol_req(DC, "104", "6329", 13)
    assert F.delete_req(DC, F.DEVICE_TYPES["sensor"], 1)[9:14] == h("08 03 02 00 00")
    assert F.delete_req(bytearray(DC), 0x05, 0x101)[11:14] == h("02 00 01")
    assert F.partition_req(DC, F.PARTITION_TABLES["keyfob"], 2, 0x07)[12:17] == h("37 00 01 00 07")


def test_build_shapes() -> None:
    assert F.build(0x08) == h("0d 08 f7 0a")
    assert F.build(0x3C, h("fd 0a 00 00 3f 08 01 00 00 00")) == PANEL_FRAMES[0]
    assert F.build(0x3F, h("44 0a 01 01")) == PANEL_FRAMES[2]
    assert F.build_b0(0x03, 0x06, h("0d 00")) == PANEL_FRAMES[4]
    assert F.build(0xAD, h("0d 0b 00 00 00 00 00 00 00 00")) == PANEL_FRAMES[16]


@pytest.mark.parametrize(
    "call",
    [
        lambda: F.build(0x100),
        lambda: F.build(-1),
        lambda: F.build(0x02, b"\x00"),  # short types have no body
        lambda: F.build(0x3E, b"\x00" * 9),  # fixed body is 10 bytes
        lambda: F.build(0xA5, b"\x00" * 11),
        lambda: F.build(0x3F, b"\x00\x00\x02\x01"),  # length byte does not match
        lambda: F.build(0x3D, b"\x00\x00"),
        lambda: F.build_b0(0x100, 0x25, b""),
        lambda: F.build_b0(0x01, 0x25, b"\x00" * 256),
        lambda: F.read_req(0, 0),
        lambda: F.read_req(0, 0xB1),
        lambda: F.read_req(-1, 1),
        lambda: F.read_req(0x10000, 1),
        lambda: F.read_req(0xFFFF, 2),
        lambda: F.read_req("0", 1),
        lambda: F.read_req(0, True),
        lambda: F.write_req(0, b""),
        lambda: F.write_req(0, b"\x00" * 0xB1),
        lambda: F.write_req(0xFFFF, b"\x00\x00"),
        lambda: F.write_req(0x10000, b"\x00"),
        lambda: F.b0_read_index(0x10000),
        lambda: F.b0_read_index(-1),
        lambda: F.enrol_req(DC, "10", "6329", 1),
        lambda: F.enrol_req(DC, "1040", "6329", 1),
        lambda: F.enrol_req(DC, "104", "632", 1),
        lambda: F.enrol_req(DC, "1O4", "6329", 1),
        lambda: F.enrol_req(DC, "１０４", "6329", 1),  # full width digits are not ASCII
        lambda: F.enrol_req(DC, "104", "6329", 0),
        lambda: F.delete_req(DC, 0x03, 0),
        lambda: F.delete_req(DC, 0x100, 1),
        lambda: F.delete_req(DC, 0x03, 0x10001),
        lambda: F.partition_req(DC, 0x36, 1, 0x100),
        lambda: F.partition_req(DC, 0x10000, 1, 1),
        lambda: F.partition_req(DC, 0x36, 0, 1),
    ],
)
def test_bad_arguments_are_refused(call) -> None:
    with pytest.raises(ValueError):
        call()


@pytest.mark.parametrize("bad", [b"", b"\x12", b"\x12\x34\x56", "12", 0x1234, None, [0x12, 0x34]])
def test_a_bad_download_code_is_refused_without_quoting_it(bad) -> None:
    for call in (
        lambda: F.delete_req(bad, 0x03, 1),
        lambda: F.enrol_req(bad, "104", "6329", 1),
        lambda: F.partition_req(bad, 0x36, 1, 1),
    ):
        with pytest.raises(ValueError) as caught:
            call()
        assert str(caught.value) == "download code must be exactly 2 bytes"


# ----------------------------------------------------------------------- FrameReader


@pytest.mark.parametrize("frame", ALL_FRAMES, ids=IDS)
def test_every_frame_parses_whole(frame: bytes) -> None:
    reader = F.FrameReader()
    out = reader.feed(frame)
    assert out == [frame]
    assert type(out[0]) is bytes
    assert reader.pending == 0 and reader.dropped == 0
    assert F.is_valid(frame)


@pytest.mark.parametrize("frame", ALL_FRAMES, ids=IDS)
def test_every_frame_split_at_every_byte_boundary(frame: bytes) -> None:
    for cut in range(len(frame) + 1):
        reader = F.FrameReader()
        first = reader.feed(frame[:cut])
        assert first == ([frame] if cut == len(frame) else [])
        assert first + reader.feed(frame[cut:]) == [frame], cut
        assert reader.pending == 0 and reader.dropped == 0


@pytest.mark.parametrize("frame", ALL_FRAMES, ids=IDS)
def test_every_frame_one_byte_at_a_time(frame: bytes) -> None:
    reader = F.FrameReader()
    out: list[bytes] = []
    for i, value in enumerate(frame):
        out += reader.feed(bytes([value]))
        assert len(out) == (1 if i == len(frame) - 1 else 0)
    assert out == [frame]


def test_feed_takes_any_bytes_like_object() -> None:
    frame = PANEL_FRAMES[1]
    assert F.FrameReader().feed(bytearray(frame)) == [frame]
    assert F.FrameReader().feed(memoryview(frame)) == [frame]
    assert F.FrameReader().feed(b"") == []


def test_two_frames_in_one_chunk() -> None:
    for first in ALL_FRAMES:
        for second in ALL_FRAMES:
            assert F.FrameReader().feed(first + second) == [first, second]


def test_all_frames_in_one_chunk_and_at_every_split() -> None:
    stream = b"".join(ALL_FRAMES)
    assert F.FrameReader().feed(stream) == ALL_FRAMES
    for cut in range(len(stream) + 1):
        reader = F.FrameReader()
        assert reader.feed(stream[:cut]) + reader.feed(stream[cut:]) == ALL_FRAMES, cut


def test_random_chunking_gives_the_same_frames() -> None:
    stream = b"".join(ALL_FRAMES) * 3
    for seed in range(50):
        rnd = random.Random(seed)
        reader = F.FrameReader()
        out: list[bytes] = []
        pos = 0
        while pos < len(stream):
            step = rnd.randrange(1, 40)
            out += reader.feed(stream[pos : pos + step])
            pos += step
        assert out == ALL_FRAMES * 3, seed
        assert reader.dropped == 0


def test_payloads_full_of_0d_and_0a_are_never_split() -> None:
    frames = [
        F.build(0x3F, bytes([0x0A, 0x0D, 12]) + b"\x0a" * 12),
        F.build(0x3F, bytes([0x0D, 0x0A, 12]) + b"\x0d" * 12),
        F.build(0x3F, bytes([0x0D, 0x0D, 8]) + b"\x0d\x0a" * 4),
        F.build_b0(0x03, 0x0D, b"\x0d\x02\xfd\x0a" * 3),  # a whole ACK, three times, as data
        F.build(0xA5, b"\x0a\x0d" * 5),
        F.write_req(0x0A0D, F.ACK + F.LOGOUT),
    ]
    for frame in frames:
        for cut in range(len(frame) + 1):
            reader = F.FrameReader()
            assert reader.feed(frame[:cut]) + reader.feed(frame[cut:]) == [frame]
    assert F.FrameReader().feed(b"".join(frames)) == frames


@pytest.mark.parametrize("seed", range(40))
def test_garbage_between_frames(seed: int) -> None:
    rnd = random.Random(seed)
    expected: list[bytes] = []
    stream = bytearray()
    garbage_bytes = 0
    for _ in range(12):
        # Garbage that looks as much like framing as possible: plenty of 0D and 0A.
        junk = bytes(rnd.choice((0x0D, 0x0A, 0x43, rnd.randrange(256))) for _ in range(rnd.randrange(0, 30)))
        stream += junk
        garbage_bytes += len(junk)
        frame = rnd.choice(ALL_FRAMES)
        stream += frame
        expected.append(frame)
    # Junk can look like the start of a long frame and hold the reader until that many
    # bytes came in, so end with enough filler to resolve any such candidate.
    stream += b"\x00" * F.MAX_FRAME
    reader = F.FrameReader()
    out: list[bytes] = []
    pos = 0
    while pos < len(stream):
        step = rnd.randrange(1, 25)
        out += reader.feed(bytes(stream[pos : pos + step]))
        pos += step
    assert out == expected
    assert reader.dropped + reader.pending == garbage_bytes + F.MAX_FRAME


def test_a_broken_frame_does_not_take_the_next_one_with_it() -> None:
    good = PANEL_FRAMES[0]
    for victim in (PANEL_FRAMES[1], PANEL_FRAMES[3], PANEL_FRAMES[5], F.ACK, F.read_req(0xB8EA, 10)):
        for index in range(len(victim)):
            broken = bytearray(victim)
            broken[index] ^= 0x80
            reader = F.FrameReader()
            out = reader.feed(bytes(broken) + good + b"\x00" * F.MAX_FRAME)
            assert out == [good], (victim.hex(" "), index)


def test_eeprom_data_gets_the_strict_checksum() -> None:
    """A 3F frame changed in any one byte, to any value, is never accepted.

    One change is invisible to this kind of checksum on any frame: 00 swapped for FF (the
    sum counts a full byte as zero). That is the protocol, so it is left out here.
    """
    frame = PANEL_FRAMES[1]
    for index in range(len(frame)):
        for value in range(256):
            if value == frame[index] or {value, frame[index]} == {0x00, 0xFF}:
                continue
            broken = bytearray(frame)
            broken[index] = value
            assert not F.is_valid(bytes(broken)), (index, value)
            assert F.FrameReader().feed(bytes(broken) + b"\x00" * F.MAX_FRAME) == [], (index, value)


def test_checksum_flavour_two_only_with_the_trailer() -> None:
    def with_checksum(frame: bytes, delta: int) -> bytes:
        return frame[:-2] + bytes([(frame[-2] + delta) & 0xFF, 0x0A])

    a5 = h("0d a5 00 04 00 44 00 00 20 01 00 00 43 ad 0a")  # flavour one of the captured A5
    assert F.is_valid(a5) and F.is_valid(with_checksum(a5, 1))
    assert not F.is_valid(with_checksum(a5, 2)) and not F.is_valid(with_checksum(a5, -1))
    b0 = PANEL_FRAMES[3]
    assert F.is_valid(with_checksum(b0, 1)) and not F.is_valid(with_checksum(b0, -1))
    assert F.is_valid(h("0d 02 43 bb 0a")) and not F.is_valid(h("0d 02 43 bc 0a"))
    assert not F.is_valid(h("0d 02 43 b9 0a"))
    for strict in (F.ACK, F.LOGOUT, PANEL_FRAMES[0], PANEL_FRAMES[1], F.read_req(0, 1), F.write_req(0, b"\x00")):
        assert F.is_valid(strict)
        assert not F.is_valid(with_checksum(strict, 1)), strict.hex(" ")
        assert not F.is_valid(with_checksum(strict, -1)), strict.hex(" ")


def test_trailer_is_required_from_a0_and_refused_below() -> None:
    body = bytes([0xA5]) + b"\x00" * 10
    no_trailer = b"\x0d" + body + bytes([F.checksum(body), 0x0A])
    assert not F.is_valid(no_trailer)
    assert F.FrameReader().feed(no_trailer + b"\x00" * F.MAX_FRAME) == []
    body = bytes([0x3C]) + b"\x00" * 10 + b"\x43"
    with_trailer = b"\x0d" + body + bytes([F.checksum(body), 0x0A])
    assert not F.is_valid(with_trailer)


def test_is_valid_wants_exactly_one_frame() -> None:
    assert not F.is_valid(b"")
    assert not F.is_valid(F.ACK[:-1])
    assert not F.is_valid(F.ACK + b"\x00")
    assert not F.is_valid(F.ACK + F.ACK)
    assert not F.is_valid(b"\x00" + F.ACK)
    assert F.is_valid(bytearray(F.ACK))


def test_an_incomplete_candidate_waits_and_reset_clears_it() -> None:
    reader = F.FrameReader()
    assert reader.feed(h("0d 3f 00 00 20")) == []  # promises 32 data bytes
    assert reader.feed(F.ACK) == []  # still inside that promise
    assert reader.pending == 9
    reader.reset()
    assert reader.pending == 0 and reader.dropped == 9
    assert reader.feed(F.ACK) == [F.ACK]

    reader = F.FrameReader()
    assert reader.feed(h("0d 3f 00 00 20") + F.ACK) == []
    # Once the promised length is in and does not check out, the hidden ACK is found.
    assert reader.feed(b"\x00" * 40) == [F.ACK]


def test_buffer_stays_bounded() -> None:
    rnd = random.Random(3)
    reader = F.FrameReader()
    for _ in range(64):
        reader.feed(rnd.randbytes(16384))
        assert reader.pending <= F.MAX_FRAME <= F.FrameReader.MAX_BUFFER
    reader = F.FrameReader()
    reader.feed(h("0d 3f 00 00 ff") * 100_000)  # half a megabyte of promises
    assert reader.pending <= F.MAX_FRAME
    reader = F.FrameReader()
    reader.feed(b"\x0d" * 1_000_000)
    assert reader.pending <= F.MAX_FRAME
    assert reader.feed(b"\x02\xfd\x0a") == [F.ACK]
    with pytest.raises(ValueError):
        F.FrameReader(max_buffer=16)


def test_dropped_counts_garbage_bytes() -> None:
    reader = F.FrameReader()
    assert reader.feed(b"\x01\x02\x03" + F.ACK + b"\xff\x0a" + F.LOGOUT) == [F.ACK, F.LOGOUT]
    assert reader.dropped == 5 and reader.pending == 0


def test_frames_outside_the_type_rules_are_garbage() -> None:
    """The 07 frame with a body and F4 image frames: dropped, and nothing false comes out."""
    reader = F.FrameReader()
    odd = h("0d 07 00 00 02 01 00 43 b3 0a") + h("0d f4 01 00 00 00 e4 c0 0a")
    # The F4 looks like the start of a 15 byte frame, so the ACK shows once 15 bytes are in.
    assert reader.feed(odd + F.ACK) == []
    assert reader.feed(F.LOGOUT) == [F.ACK, F.LOGOUT]
    assert reader.dropped == len(odd) and reader.pending == 0


# --------------------------------------------------------------------- parse helpers


def test_frame_type_and_predicates() -> None:
    assert F.frame_type(PANEL_FRAMES[0]) == 0x3C == F.T_INFO
    assert F.frame_type(F.ACK) == F.T_ACK
    with pytest.raises(ValueError):
        F.frame_type(b"\x0d")
    assert all(F.is_ack(f) for f in (F.ACK, F.ACK_PL, h("0d 02 43 bb 0a")))
    assert not F.is_ack(F.LOGOUT) and not F.is_ack(b"")
    assert F.is_session_ack(F.ACK) and not F.is_session_ack(F.ACK_PL)
    assert F.is_normal_ack(F.ACK_PL) and F.is_normal_ack(h("0d 02 43 bb 0a")) and not F.is_normal_ack(F.ACK)
    assert F.is_busy(PANEL_FRAMES[4])
    assert not F.is_busy(PANEL_FRAMES[3]) and not F.is_busy(F.ACK)


def test_parse_3c() -> None:
    assert F.parse_3c(PANEL_FRAMES[0]) == (8, 0x3F)
    with pytest.raises(ValueError):
        F.parse_3c(PANEL_FRAMES[1])
    with pytest.raises(ValueError):
        F.parse_3c(PANEL_FRAMES[0][:8])


def test_parse_3f() -> None:
    assert F.parse_3f(PANEL_FRAMES[1]) == (0xB8EA, h("b9 f8 bf 00 01 2d 13 00 14 01"))
    assert F.parse_3f(PANEL_FRAMES[2]) == (0x0A44, b"\x01")
    assert type(F.parse_3f(bytearray(PANEL_FRAMES[2]))[1]) is bytes
    for bad in (PANEL_FRAMES[0], F.write_req(0xA44, b"\x01"), F.ACK, PANEL_FRAMES[1][:9], b""):
        with pytest.raises(ValueError):
            F.parse_3f(bad)


def test_parse_b0_and_records() -> None:
    f1, cmd, data = F.parse_b0(PANEL_FRAMES[3])
    assert (f1, cmd, data) == (0x03, 0x25, h("ff 08 ff 01 00 f3"))
    assert F.b0_records(data) == [(0xFF, 0x08, 0xFF, b"\x00")]  # the f3 counter is left out

    f1, cmd, data = F.parse_b0(PANEL_FRAMES[8])
    assert (f1, cmd) == (0x03, 0x35)
    assert F.b0_records(data) == [(0xFF, 0x08, 0xFF, h("58 00 04 1e"))]

    f1, cmd, data = F.parse_b0(PANEL_FRAMES[13])
    assert (f1, cmd, len(data)) == (0x03, 0x24, 0x1A)
    ((r0, kind, sub, payload),) = F.b0_records(data)
    assert (r0, kind, sub, len(payload)) == (0xFF, 0x08, 0xFF, 0x15)

    assert F.parse_b0(PANEL_FRAMES[4]) == (0x03, 0x06, h("0d 00"))
    assert F.b0_records(h("0d 00")) == []  # busy data is not record shaped
    assert F.b0_records(b"") == []
    for bad in (PANEL_FRAMES[0], F.ACK, PANEL_FRAMES[3][:9], b""):
        with pytest.raises(ValueError):
            F.parse_b0(bad)


def test_b0_records_several_and_truncated() -> None:
    data = h("ff 08 01 02 aa bb") + h("01 04 02 00") + h("ff 20 03 03 01 02 03") + h("7e")
    assert F.b0_records(data) == [
        (0xFF, 0x08, 0x01, h("aa bb")),
        (0x01, 0x04, 0x02, b""),
        (0xFF, 0x20, 0x03, h("01 02 03")),
    ]
    # A record that claims more than is there ends the list, it is not guessed at.
    assert F.b0_records(h("ff 08 01 02 aa bb") + h("ff 08 02 09 01")) == [(0xFF, 0x08, 0x01, h("aa bb"))]
    assert F.b0_records(bytearray(h("ff 08 01 00"))) == [(0xFF, 0x08, 0x01, b"")]


def test_parse_b0_index() -> None:
    assert F.parse_b0_index(PANEL_FRAMES[8]) == (0x58, 0x04, b"\x1e")
    zone_types = bytes(range(64))
    reply = F.build_b0(0x03, 0x35, bytes([0xFF, 0x08, 0xFF, 67, 0x31, 0x00, 0x04]) + zone_types + b"\x99")
    assert F.FrameReader().feed(reply) == [reply]
    assert F.parse_b0_index(reply) == (0x31, 0x04, zone_types)
    for other in (PANEL_FRAMES[3], PANEL_FRAMES[4], F.b0_read_index(0x31), F.ACK, PANEL_FRAMES[1], b""):
        assert F.parse_b0_index(other) is None


# ------------------------------------------------- session-less index and table frames

# Sent to and received from the real panel (the two writes with the dummy code aside).
LIVE_INDEX_READ = h("0d b0 01 35 07 02 ff 08 ff 02 2d 01 43 94 0a")
LIVE_TABLE_READ = h("0d b0 01 42 0b 02 ff 08 0c 06 33 00 0c 00 0c 00 43 56 0a")
LIVE_INDEX_REPLY = h("0d b0 03 35 09 ff 08 ff 04 2d 01 04 01 b9 43 d1 0a")
LIVE_TABLE_REPLY_16 = h(
    "0d b0 03 42 23 ff 08 ff 1e 31 00 40 00 08 00 00 00 04 1e 00 00 10 00"
    " 04 06 0c 0c 0c 04 04 04 0c 0c 06 05 00 07 0c 0c 8c 43 c8 0a"
)
LIVE_TABLE_REPLY_1 = h("0d b0 03 42 14 ff 08 ff 0f 33 00 40 00 08 00 00 00 04 1e 0c 00 01 00 01 81 43 6e 0a")


def test_index_and_table_requests_match_the_live_frames() -> None:
    assert F.index_read_req(0x12D) == LIVE_INDEX_READ
    assert F.index_read_req(0x31) == F.b0_read_index(0x31)
    assert F.table_read_req(0x33, 12, 12) == LIVE_TABLE_READ

    write = F.index_write_req(DC, 0x12D, b"\x02")
    body = h("b0 00 35 0a 12 34 01 ff 08 ff 03 2d 01 02 43")
    assert write == b"\x0d" + body + bytes([F.checksum(body), 0x0A])

    element = F.table_write_req(DC, 0x33, 12, b"\x00")
    body = h("b0 00 42 0c 12 34 01 ff 08 0c 05 33 00 0c 00 00 43")
    assert element == b"\x0d" + body + bytes([F.checksum(body), 0x0A])
    # the partition write is the same frame: its number is 1-based, a table element 0-based
    assert F.table_write_req(DC, 0x36, 12, b"\x01") == F.partition_req(DC, 0x36, 13, 0x01)

    two = F.index_write_req(DC, 0x58, b"\x1e\x00")
    assert F.parse_b0(two) == (0x00, 0x35, DC + h("01 ff 08 ff 04 58 00 1e 00"))
    for frame in (write, element, two, LIVE_INDEX_READ, LIVE_TABLE_READ):
        assert F.is_valid(frame) and F.FrameReader().feed(frame) == [frame]


@pytest.mark.parametrize(
    "call",
    [
        lambda: F.index_write_req(DC, 0x12D, b""),
        lambda: F.index_write_req(DC, 0x10000, b"\x01"),
        lambda: F.index_write_req(b"\x12", 0x12D, b"\x01"),
        lambda: F.index_write_req(DC, 0x12D, "1"),
        lambda: F.table_read_req(0x33, 12, 11),
        lambda: F.table_read_req(0x33, -1, 3),
        lambda: F.table_read_req(0x10000, 0, 3),
        lambda: F.table_write_req(DC, 0x33, 12, b""),
        lambda: F.table_write_req(DC, 0x33, 0x10000, b"\x01"),
        lambda: F.table_write_req(None, 0x33, 12, b"\x01"),
    ],
)
def test_index_and_table_requests_refuse_bad_arguments(call) -> None:
    with pytest.raises(ValueError) as caught:
        call()
    assert "12 34" not in str(caught.value) and "1234" not in str(caught.value)


def test_parse_index_reply() -> None:
    assert F.is_valid(LIVE_INDEX_REPLY)
    assert F.parse_index_reply(LIVE_INDEX_REPLY) == (0x12D, 4, b"\x01")
    assert F.parse_index_reply(PANEL_FRAMES[8]) == (0x58, 4, b"\x1e")
    for other in (LIVE_TABLE_REPLY_1, LIVE_INDEX_READ, PANEL_FRAMES[4], F.ACK, F.ACK_PL, b""):
        assert F.parse_index_reply(other) is None


def test_parse_table_reply() -> None:
    assert F.is_valid(LIVE_TABLE_REPLY_16) and F.is_valid(LIVE_TABLE_REPLY_1)
    types = h("04 06 0c 0c 0c 04 04 04 0c 0c 06 05 00 07 0c 0c")
    reply = F.parse_table_reply(LIVE_TABLE_REPLY_16)
    assert reply == (0x31, 64, 8, 4, 0, 16, types)
    assert (reply.table, reply.total, reply.bits, reply.dtype, reply.first, reply.count) == (0x31, 64, 8, 4, 0, 16)
    assert reply.values == types  # the counter byte 8c in front of the 43 is not a value
    assert F.parse_table_reply(LIVE_TABLE_REPLY_1) == (0x33, 64, 8, 4, 12, 1, b"\x01")
    for other in (LIVE_INDEX_REPLY, LIVE_TABLE_READ, PANEL_FRAMES[4], PANEL_FRAMES[13], F.ACK, b""):
        assert F.parse_table_reply(other) is None
    short = F.build_b0(0x03, 0x42, h("ff 08 ff 04 33 00 40 00 81"))  # a record too short to be a table
    assert F.parse_table_reply(short) is None


def test_index_and_table_writes_are_redacted() -> None:
    assert F.redact(F.index_write_req(DC, 0x12D, b"\x02")) == "0d b0 00 35 0a ** ** 01 ff 08 ff 03 2d 01 02 43 ** 0a"
    assert (
        F.redact(F.table_write_req(DC, 0x33, 12, b"\x00"))
        == "0d b0 00 42 0c ** ** 01 ff 08 0c 05 33 00 0c 00 00 43 ** 0a"
    )
    for make in (lambda dc: F.index_write_req(dc, 0x12D, b"\x02"), lambda dc: F.table_write_req(dc, 0x33, 12, b"\x00")):
        reference = F.redact(make(b"\x00\x00"))
        for value in range(0, 0x10000, 257):
            assert F.redact(make(value.to_bytes(2, "big"))) == reference
        assert F.redact(make(DC), None) == reference and F.redact(make(DC), [(0, 0xFFFF)]) == reference
        assert "12" not in tokens(reference) and "34" not in tokens(reference)
    # replies: the values are masked, table and index stay readable
    assert F.redact(LIVE_INDEX_REPLY) == "0d b0 03 35 09 ff 08 ff 04 2d 01 04 ** ** 43 ** 0a"
    assert F.redact(LIVE_TABLE_REPLY_1).startswith("0d b0 03 42 14 ff 08 ff 0f 33 00 40 **")
    assert F.redact(LIVE_INDEX_READ) == LIVE_INDEX_READ.hex(" ")


# ------------------------------------------------------------------------- redaction


def tokens(text: str) -> list[str]:
    return text.split(" ")


CODE_FRAMES = {
    "delete": lambda dc: F.delete_req(dc, 0x03, 13),
    "enrol": lambda dc: F.enrol_req(dc, "104", "6329", 13),
    "partition": lambda dc: F.partition_req(dc, 0x36, 13, 0x01),
}


@pytest.mark.parametrize("kind", CODE_FRAMES)
def test_download_code_never_shows(kind: str) -> None:
    make = CODE_FRAMES[kind]
    dc = b"\xc7\x5e"  # two values that occur nowhere else in these frames
    shown = tokens(F.redact(make(dc)))
    assert "c7" not in shown and "5e" not in shown
    assert shown[5:7] == ["**", "**"]
    assert shown[-2] == "**"  # the checksum would give away the sum of the two code bytes
    assert shown[:5] == tokens(make(dc)[:5].hex(" "))
    assert shown[7:-2] == tokens(make(dc)[7:-2].hex(" "))  # the rest stays readable
    assert len(shown) == len(make(dc))


@pytest.mark.parametrize("kind", CODE_FRAMES)
def test_redacted_text_is_the_same_for_every_download_code(kind: str) -> None:
    """The strongest form of "never shows": the output does not depend on the code at all."""
    make = CODE_FRAMES[kind]
    reference = F.redact(make(b"\x00\x00"))
    for value in range(0, 0x10000, 7):
        assert F.redact(make(value.to_bytes(2, "big"))) == reference
    for dc in (b"\xff\xff", b"\x0d\x0a", b"\x0a\x0d", b"\x43\x43", b"\x12\x34"):
        assert F.redact(make(dc)) == reference
        assert F.redact(make(dc), None) == reference
        assert F.redact(make(dc), [(0, 0xFFFF)]) == reference


def test_code_frame_redaction_exact_text() -> None:
    assert F.redact(F.delete_req(DC, 0x03, 13)) == "0d b0 04 25 09 ** ** 01 ff 08 03 02 0c 00 43 ** 0a"
    assert (
        F.redact(F.enrol_req(DC, "104", "6329", 13))
        == "0d b0 00 25 10 ** ** 01 ff 08 ff 09 31 30 34 36 33 32 39 0c 00 43 ** 0a"
    )
    assert (
        F.redact(F.partition_req(DC, 0x36, 13, 0x01)) == "0d b0 00 42 0c ** ** 01 ff 08 0c 05 36 00 0c 00 01 43 ** 0a"
    )


SENSITIVE = [(0x200, 0x21F), (0xA98, 0xB1F)]


@pytest.mark.parametrize("ftype", [0x3D, 0x3F, 0x3B])
@pytest.mark.parametrize(
    ("addr", "count"),
    [(0x20E, 2), (0x20F, 1), (0x200, 1), (0x21F, 1), (0x1F0, 0x20), (0x1FF, 2), (0x21F, 4), (0x180, 0xB0), (0xB1F, 1)],
)
def test_block_data_in_a_sensitive_range_is_masked(ftype: int, addr: int, count: int) -> None:
    data = bytes((0x51 + i) & 0xFF for i in range(count))
    frame = F.build(ftype, bytes([addr & 0xFF, addr >> 8, count]) + data)
    shown = tokens(F.redact(frame, SENSITIVE))
    assert shown[5 : 5 + count] == ["**"] * count  # no data byte at all
    assert shown[-2] == "**"
    assert shown[:5] == tokens(frame[:5].hex(" ")) and shown[-1] == "0a"
    assert len(shown) == len(frame)


@pytest.mark.parametrize("ftype", [0x3D, 0x3F])
@pytest.mark.parametrize(("addr", "count"), [(0x1FF, 1), (0x220, 1), (0x100, 0x10), (0x220, 0xB0), (0xB8EA, 10)])
def test_block_data_outside_the_sensitive_ranges_is_shown(ftype: int, addr: int, count: int) -> None:
    frame = F.build(ftype, bytes([addr & 0xFF, addr >> 8, count]) + bytes(range(count)))
    assert F.redact(frame, SENSITIVE) == frame.hex(" ")
    assert F.redact(frame) == frame.hex(" ")
    assert F.redact(frame, []) == frame.hex(" ")


def test_range_end_is_inclusive_so_half_open_ranges_are_safe() -> None:
    at_end = F.build(0x3F, bytes([0x10, 0x02, 1, 0x77]))  # address 0x210
    assert "77" not in tokens(F.redact(at_end, [(0x20E, 0x210)]))
    assert "77" in tokens(F.redact(at_end, [(0x20E, 0x20F)]))
    assert "77" not in tokens(F.redact(at_end, [(0x210, 0x20E)]))  # a reversed pair still counts
    assert "77" not in tokens(F.redact(at_end, iter([(0x210, 0x210)])))


def test_unknown_ranges_mask_all_block_data() -> None:
    for frame in (PANEL_FRAMES[1], PANEL_FRAMES[2], F.write_req(0x90C, b"\x00")):
        count = frame[4]
        shown = tokens(F.redact(frame, None))
        assert shown[5 : 5 + count] == ["**"] * count and shown[-2] == "**"
    assert F.redact(PANEL_FRAMES[2], None) == "0d 3f 44 0a 01 ** ** 0a"
    # A broken range list must fail closed as well.
    assert F.redact(PANEL_FRAMES[2], [("x", "y")]) == "** ** ** ** ** ** ** **"
    assert F.redact(PANEL_FRAMES[2], 5) == "** ** ** ** ** ** ** **"


def test_plain_frames_are_shown_as_they_are() -> None:
    for frame in (
        F.ACK,
        F.ACK_PL,
        F.LOGIN,
        F.LOGOUT,
        PANEL_FRAMES[0],
        PANEL_FRAMES[3],
        PANEL_FRAMES[4],
        PANEL_FRAMES[5],
        PANEL_FRAMES[13],
        F.read_req(0x20E, 2),  # a read request holds an address, not data
        F.b0_read_index(0x31),
    ):
        assert F.redact(frame) == frame.hex(" ")
        assert F.redact(frame, None) == frame.hex(" ")
        assert F.redact(bytearray(frame), SENSITIVE) == frame.hex(" ")


def test_login_frames_with_a_payload_are_fully_masked() -> None:
    legacy = F.build(0x24, h("00 00 56 78 00 00 00 00 00 00"))
    assert F.redact(legacy) == "0d 24 ** ** ** ** ** ** ** ** ** ** ** 0a"
    body = h("09 56 78")
    with_payload = b"\x0d" + body + bytes([F.checksum(body), 0x0A])
    assert F.redact(with_payload) == "0d 09 ** ** ** 0a"
    assert F.redact(F.LOGIN) == "0d 09 f6 0a"


def test_b0_setting_values_are_masked() -> None:
    assert F.redact(PANEL_FRAMES[8]) == "0d b0 03 35 09 ff 08 ff 04 58 00 04 ** ** 43 ** 0a"
    codes = F.build_b0(0x03, 0x42, bytes([0xFF, 0x08, 0xFF, 7, 0x08, 0x00, 0x00, 0x11, 0x22, 0x33, 0x44]) + b"\x05")
    shown = tokens(F.redact(codes))
    assert not {"11", "22", "33", "44"} & set(shown)
    assert shown[:12] == tokens(codes[:12].hex(" "))


def test_malformed_input_is_masked_and_never_raises() -> None:
    assert F.redact(b"") == ""
    assert F.redact(b"\x0d") == "0d"
    assert F.redact(h("0d 3f ea b8 0a b9 f8")) == "0d 3f ** ** ** ** **"  # cut short
    assert F.redact(h("0d 3f 44 0a 02 01 70 0a")) == "0d 3f ** ** ** ** ** 0a"  # wrong length byte
    assert F.redact(h("11 22 33 0a")) == "** ** ** **"  # does not even start like a frame
    assert F.redact(PANEL_FRAMES[1] + b"\x00") == "0d 3f " + " ".join(["**"] * 16)
    assert F.redact(object()) == "**"  # type: ignore[arg-type]
    rnd = random.Random(11)
    for _ in range(3000):
        blob = rnd.randbytes(rnd.randrange(0, 40))
        text = F.redact(blob, rnd.choice([(), None, SENSITIVE]))
        assert len(tokens(text)) == max(len(blob), 1)


def test_redaction_of_a_frame_that_is_not_valid_shows_at_most_start_type_and_end() -> None:
    rnd = random.Random(12)
    checked = 0
    for _ in range(5000):
        blob = bytes([0x0D]) + rnd.randbytes(rnd.randrange(0, 30))
        if F._structure_ok(blob):
            continue
        shown = tokens(F.redact(blob))
        middle = shown[2:-1] if blob[-1] == 0x0A else shown[2:]
        assert all(t == "**" for t in middle)
        checked += 1
    assert checked > 4000


# --------------------------------------------------------------------- package rules


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level > 1:
            found.add("<parent package>")
    return found


@pytest.mark.parametrize("module", ["frames.py", "transport.py"])
def test_pure_modules_import_only_the_standard_library(module: str) -> None:
    extra = _imports(PACKAGE_DIR / module) - set(sys.stdlib_module_names)
    assert not extra, f"{module} imports {sorted(extra)}"


def test_package_init_is_a_docstring_and_nothing_else() -> None:
    tree = ast.parse((PACKAGE_DIR / "__init__.py").read_text())
    assert len(tree.body) == 1
    assert isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant)
    assert isinstance(tree.body[0].value.value, str)
