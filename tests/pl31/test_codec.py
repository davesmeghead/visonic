"""PL3.1 and panel frame codec vectors."""

import importlib.util
import os
import pathlib
import sys
import types

import pytest

from pl31.codec import (
    ADM_CID,
    DISCONNECT_PAYLOAD,
    HELLO_PAYLOAD,
    NAK,
    PANEL_ACK,
    PANEL_ACK_PLINK,
    PANEL_F4_LENGTHS,
    PANEL_LENGTHS,
    VIS_ACK,
    VIS_BBA,
    PanelFrameReassembler,
    Pl31Error,
    Pl31Reassembler,
    build_frame,
    build_panel_frame,
    crc16_arc,
    msg_id_ahead,
    next_msg_id,
    panel_checksum,
    panel_frame_valid,
    parse_frame,
)
from pl31.session import is_disconnect, parse_update_reply, synth_ack

CAPTURE = pathlib.Path(os.environ.get("PL31_CAPTURE", "/nonexistent/live-capture.bin"))  # optional local capture
CAPTURE_HEX = (
    "0a4145463030303143225649532d41434b22303030314c30233141324233435b0d02fd0a5d0d"
    "0a3237463730303237225649532d42424122303030324c30233141324233435b0da200000800"
    "00000000000043120a5d0d0a3237463730303237225649532d42424122303030324c30233141"
    "324233435b0da20000080000000000000043120a5d0d0a3237463730303237225649532d4242"
    "4122303030324c30233141324233435b0da20000080000000000000043120a5d0d"
)
A2 = bytes.fromhex("0d a2 00 00 08 00 00 00 00 00 00 00 43 12 0a")
HELLO = bytes.fromhex(
    "0a 30 41 38 44 30 30 32 31 22 56 49 53 2d 42 42 41 22 30 30 30 31 4c 30 30 30 30 30 30 23 31 41 32 42 33 43"
    " 5b 0d 06 f9 0a 5d 0d"
)
DOCSTRING = b'\n6BAF001D"VIS-ACK"5564L0#2A4CC3[\r\x02C\xba\n]\r'
NAK_SAMPLE = b'\nE5630025"NAK"0000R0L0A0[]_10:10:18,07-30-2024\r'


def capture_bytes() -> bytes:
    return bytes.fromhex(CAPTURE_HEX)


def test_crc16_arc_check_value():
    assert crc16_arc(b"123456789") == 0xBB3D


def test_docstring_vector():
    assert build_frame(VIS_ACK, 5564, "0", "2A4CC3", PANEL_ACK_PLINK) == DOCSTRING
    f = parse_frame(DOCSTRING)
    assert (f.type, f.msg_id, f.account, f.panel_id, f.payload) == (VIS_ACK, 5564, "0", "2A4CC3", PANEL_ACK_PLINK)
    assert DOCSTRING[1:9] == b"6BAF001D"


def test_hello_vector():
    raw = build_frame(VIS_BBA, 1, "000000", "1A2B3C", HELLO_PAYLOAD)
    assert raw == HELLO
    assert raw[1:9] == b"0A8D0021"


@pytest.mark.parametrize(
    ("msg_type", "msg_id", "payload", "header"),
    [
        (VIS_ACK, 2, PANEL_ACK_PLINK, b"16D00022"),
        (VIS_ACK, 2, PANEL_ACK, b"4A3F0021"),
        (VIS_BBA, 3, bytes.fromhex("0d b0 01 6a 00 43 a0 0a"), b"DF640025"),
    ],
)
def test_spec_worked_examples(msg_type, msg_id, payload, header):
    assert build_frame(msg_type, msg_id, "000000", "1A2B3C", payload)[1:9] == header


def test_capture_matches_file():
    if not CAPTURE.exists():
        pytest.skip("capture file not present")
    # The fixture carries a made-up panel id, so re-frame the live capture under it before comparing.
    live = Pl31Reassembler().feed(CAPTURE.read_bytes())
    reframed = b"".join(build_frame(f.type, f.msg_id, f.account, "1A2B3C", f.payload) for f in live)
    assert reframed == capture_bytes()


def test_capture_frames_decode_with_valid_crc():
    frames = Pl31Reassembler().feed(capture_bytes())
    assert len(frames) == 4
    ack, *bbas = frames
    assert ack.raw[1:9] == b"AEF0001C"
    assert (ack.type, ack.msg_id, ack.account, ack.panel_id, ack.payload) == (VIS_ACK, 1, "0", "1A2B3C", PANEL_ACK)
    for f in bbas:
        assert f.raw[1:9] == b"27F70027"
        assert (f.type, f.msg_id, f.account, f.panel_id, f.payload) == (VIS_BBA, 2, "0", "1A2B3C", A2)
        assert build_frame(VIS_BBA, 2, "0", "1A2B3C", A2) == f.raw
    assert panel_frame_valid(A2, tolerant=False)


@pytest.mark.parametrize("step", [1, 2, 3, 5, 7, 13, 1000])
def test_split_and_merged_reads(step):
    data = capture_bytes() + HELLO + DOCSTRING
    r = Pl31Reassembler()
    out = []
    for i in range(0, len(data), step):
        out += r.feed(data[i : i + step])
    assert [f.msg_id for f in out] == [1, 2, 2, 2, 1, 5564]


def test_embedded_delimiters_in_payload():
    payload = build_panel_frame(bytes.fromhex("b0 03 24 05 0a 5d 0d 0a 0d 43"))
    assert b"]\r\n" in payload
    raw = build_frame(VIS_BBA, 7, "000000", "1A2B3C", payload)
    r = Pl31Reassembler()
    out = []
    for b in raw + raw:
        out += r.feed(bytes([b]))
    assert [f.payload for f in out] == [payload, payload]


def test_garbage_and_bad_crc_resync():
    good = build_frame(VIS_BBA, 9, "000000", "1A2B3C", HELLO_PAYLOAD)
    bad = bytearray(good)
    bad[1:5] = b"0000"
    r = Pl31Reassembler()
    out = r.feed(b"\x0a\x0d junk \x0aZZZZ" + bytes(bad) + b"\x00\x0a" + good)
    assert [f.msg_id for f in out] == [9]
    assert r.dropped > 0
    with pytest.raises(Pl31Error):
        parse_frame(bytes(bad))


def test_nak_and_adm_cid():
    f = parse_frame(NAK_SAMPLE)
    assert (f.type, f.msg_id, f.payload, f.trailer) == (NAK, 0, b"", b"_10:10:18,07-30-2024")
    span = b'"*ADM-CID"0278L000000#001234[3FDFE5EB00FF14FF56'
    raw = b"\n" + f"{crc16_arc(span):04X}{len(span):04X}".encode() + span + b"\r"
    f = parse_frame(raw)
    assert (f.type, f.msg_id, f.payload) == (ADM_CID, 278, b"3FDFE5EB00FF14FF56")


def test_msg_ids():
    assert next_msg_id(1) == 2
    assert next_msg_id(9999) == 1
    assert msg_id_ahead(2, 1)
    assert msg_id_ahead(1, 9999)
    assert not msg_id_ahead(1, 2)
    assert not msg_id_ahead(5, 5)


def test_panel_checksums():
    assert panel_checksum(bytes([0x06])) == 0xF9
    assert panel_checksum(bytes([0x02, 0x43])) == 0xBA
    assert panel_checksum(bytes([0xAD, 0x0A, 0x43])) == 0x05
    assert panel_frame_valid(DISCONNECT_PAYLOAD, tolerant=False)
    assert is_disconnect(DISCONNECT_PAYLOAD)
    assert not is_disconnect(bytes.fromhex("0d ad 0b 01 01 ff ff 00 00 00 00 00 43 00 0a"))
    assert synth_ack(A2) == PANEL_ACK_PLINK
    assert synth_ack(HELLO_PAYLOAD) == PANEL_ACK


A5 = build_panel_frame(bytes.fromhex("a5 00 04 00 61 0a 0d 00 00 00 00 43"))
B0 = build_panel_frame(bytes.fromhex("b0 03 24 0b 55 0a 0d 0a 00 00 00 00 00 00 00 43"))


@pytest.mark.parametrize("step", [1, 2, 4, 9, 100])
def test_panel_reassembly_split(step):
    stream = b"\xff\x0a" + PANEL_ACK + A5 + PANEL_ACK_PLINK + b"\x0d\x13" + B0 + A2 + A5
    r = PanelFrameReassembler(max_gap=None)
    out = []
    for i in range(0, len(stream), step):
        out += r.feed(stream[i : i + step])
    assert out == [PANEL_ACK, A5, PANEL_ACK_PLINK, B0, A2, A5]


def test_panel_bad_checksum_resync():
    bad = bytearray(A5)
    bad[-2] ^= 0x55
    r = PanelFrameReassembler(max_gap=None)
    assert r.feed(bytes(bad) + A5) == [A5]


def test_panel_stale_partial_dropped():
    t = [0.0]
    r = PanelFrameReassembler(max_gap=2.0, clock=lambda: t[0])
    assert r.feed(A5[:6]) == []
    t[0] = 3.0
    assert r.feed(A5) == [A5]


def test_panel_f4_image_frames_use_length_byte():
    f4 = bytes.fromhex("0d f4 05 00 00 04") + bytes.fromhex("0a 0d 0a 0d") + bytes.fromhex("12 34 0a")
    assert len(f4) == 9 + 4
    r = PanelFrameReassembler(max_gap=None)
    assert r.feed(f4 + A5) == [f4, A5]


def _pyvisonic_dir() -> pathlib.Path | None:
    """The pyvisonic sources: vendored under direct/ (older releases) or the installed package."""
    vendored = pathlib.Path(__file__).resolve().parents[2] / "custom_components/visonic/direct/pyvisonic"
    if (vendored / "py_types_receiving.py").is_file():
        return vendored
    spec = importlib.util.find_spec("pyvisonic")
    if spec is not None and spec.submodule_search_locations:
        installed = pathlib.Path(next(iter(spec.submodule_search_locations)))
        if (installed / "py_types_receiving.py").is_file():
            return installed
    return None


def _load_pyvisonic():
    pkg_dir = _pyvisonic_dir()
    if pkg_dir is None:
        pytest.skip("pyvisonic is a pip requirement of this release and is not installed here")
    pkg = types.ModuleType("pv_pl31")
    pkg.__path__ = [str(pkg_dir)]
    sys.modules["pv_pl31"] = pkg
    for name in ("py_const", "py_enum", "py_utils", "py_types_receiving", "py_checksum"):
        spec = importlib.util.spec_from_file_location(f"pv_pl31.{name}", pkg_dir / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"pv_pl31.{name}"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["pv_pl31.py_types_receiving"], sys.modules["pv_pl31.py_checksum"]


def test_length_table_matches_pyvisonic():
    recv, checksum = _load_pyvisonic()
    for msg_type, cb in recv.pmReceiveMsg.items():
        if msg_type == 0:
            continue
        if isinstance(cb, dict):
            for sub, scb in cb.items():
                ours = PANEL_F4_LENGTHS[sub]
                assert ours.length == scb.length
                assert ours.varlenbytepos == (scb.varlenbytepos if scb.isvariablelength else 0)
            continue
        ours = PANEL_LENGTHS[int(msg_type)]
        assert ours.length == cb.length, hex(msg_type)
        if cb.isvariablelength and cb.varlenbytepos:
            assert ours.varlenbytepos == cb.varlenbytepos, hex(msg_type)
    calc = checksum.MyChecksumCalc()
    for frame in (A2, A5, B0, PANEL_ACK, PANEL_ACK_PLINK, DISCONNECT_PAYLOAD):
        assert calc._calculateCRC(frame[1:-2])[0] == panel_checksum(frame[1:-2])
        assert calc._validatePDU(recv.ChecksumType.NORMAL, bytearray(frame))


def test_parse_update_reply():
    r = parse_update_reply("status =4&ka_time =5&request_for_connection =SCM&allow =0&")
    assert r == {"status": "4", "ka_time": "5", "request_for_connection": "SCM", "allow": "0"}
    assert parse_update_reply("status =0&request_for_connection =SCM&allow =0&\n")["status"] == "0"


def _short_3f(data: bytes | None = None, n: int = 16) -> tuple[bytes, bytes]:
    body = bytes([0x3F, 0x00, 0x01, n]) + (data or bytes(range(0x10, 0x10 + n)))
    return build_panel_frame(body[:-2]), build_panel_frame(body)


A5_NEXT = build_panel_frame(bytes.fromhex("a5 00 04 00 00 00 00 00 00 00 00 43"))


def _panel_run(chunks) -> list[bytes]:
    r = PanelFrameReassembler(clock=lambda: 0.0)
    out = []
    for c in chunks:
        out += r.feed(c)
    return out


def test_short_3f_same_split_or_merged():
    short, _ = _short_3f()
    want = [short, A5_NEXT]
    assert _panel_run([short, A5_NEXT]) == want
    assert _panel_run([short + A5_NEXT]) == want
    assert _panel_run([bytes([b]) for b in short + A5_NEXT]) == want


def test_short_3f_data_never_yields_phantom_exit_download():
    data = bytes([0x11] * 4) + bytes.fromhex("0d0ff00a") + bytes([0x22] * 8)
    short, _ = _short_3f(data)
    assert _panel_run([short + A5_NEXT]) == [short, A5_NEXT]


def test_panel_stream_independent_of_chunking():
    short, _ = _short_3f()
    frames = [
        PANEL_ACK,
        build_panel_frame(bytes.fromhex("a5 00 04 00 61 0a 0d 00 00 00 00 43")),
        build_panel_frame(bytes.fromhex("b0 03 24 06 0a 0d 0a 0d 02 fd 43")),
        build_panel_frame(bytes.fromhex("ab 03 00 1e 00 31 2e 30 00 00 43 2a")),
        short,
        A5_NEXT,
        PANEL_ACK,
    ]
    stream = b"".join(frames)
    assert _panel_run([stream]) == frames
    assert _panel_run([bytes([b]) for b in stream]) == frames
    for i in range(1, len(stream)):
        assert _panel_run([stream[:i], stream[i:]]) == frames, i


@pytest.mark.parametrize("frame", ["0d 02 fe 0a", "0d 02 fc 0a", "0d 06 fa 0a"])
def test_zero_length_types_take_pyvisonic_tolerant_checksums(frame):
    fr = bytes.fromhex(frame)
    assert _panel_run([fr + A5_NEXT]) == [fr, A5_NEXT]


def test_zero_length_bad_checksum_still_dropped():
    assert _panel_run([bytes.fromhex("0d 02 77 0a") + A5_NEXT]) == [A5_NEXT]


def test_unknown_type_with_embedded_0a_kept():
    fr = build_panel_frame(bytes.fromhex("a9 01 0a 02 03"))
    assert _panel_run([fr + A5_NEXT]) == [fr, A5_NEXT]
    assert _panel_run([bytes([b]) for b in fr + A5_NEXT]) == [fr, A5_NEXT]


def test_stray_unknown_start_does_not_hold_back_known_frames():
    assert _panel_run([bytes.fromhex("0d a9 01 0a 77") + A5_NEXT]) == [A5_NEXT]


def test_bogus_vis_len_does_not_stall_following_frames():
    frames = Pl31Reassembler().feed(b'\n0000FFF0"' + capture_bytes())
    assert len(frames) == 4
    r = Pl31Reassembler()
    out = r.feed(b'\n000003FF"VIS-BBA"0001')
    for b in capture_bytes():
        out += r.feed(bytes([b]))
    assert len(out) == 4


def test_vis_len_capped():
    span = b'"VIS-BBA"0001L0#1A2B3C[' + bytes(0x400) + b"]"
    raw = b"\n" + f"{crc16_arc(span):04X}{len(span):04X}".encode() + span + b"\r"
    assert Pl31Reassembler().feed(raw + capture_bytes())[0].type == VIS_ACK


def _vis_raw(span: bytes, crc_text: bytes | None = None, len_text: bytes | None = None) -> bytes:
    crc = crc_text or f"{crc16_arc(span):04X}".encode()
    ln = len_text or f"{len(span):04X}".encode()
    return b"\n" + crc + ln + span + b"\r"


def _lax_variants():
    span = b'"VIS-ACK"0001L0#1A2B3C[\r\x02\xfd\n]'
    out = [
        ("len 0x", _vis_raw(span, len_text=b"0x" + f"{len(span):02X}".encode())),
        ("len +", _vis_raw(span, len_text=b" +" + f"{len(span):02X}".encode())),
    ]
    for sign in (b"+", b" ", b"_"):
        idspan = span.replace(b"0001", sign + b"001")
        out.append((f"id {sign!r}", _vis_raw(idspan)))
    for n in range(1, 9999):
        sp = span.replace(b"0001", f"{n:04d}".encode())
        crc = crc16_arc(sp)
        if crc < 0x1000:
            out.append(("crc +", _vis_raw(sp, crc_text=b"+" + f"{crc:03X}".encode())))
            out.append(("crc space", _vis_raw(sp, crc_text=b" " + f"{crc:03X}".encode())))
            break
    return out


@pytest.mark.parametrize("name,raw", _lax_variants(), ids=lambda v: v if isinstance(v, str) else "")
def test_lax_hex_header_rejected(name, raw):
    with pytest.raises(Pl31Error):
        parse_frame(raw)
    assert Pl31Reassembler().feed(raw) == []


@pytest.mark.parametrize("msg_type", [ADM_CID, NAK, "*ACK"])
def test_build_frame_only_builds_vis(msg_type):
    with pytest.raises(ValueError):
        build_frame(msg_type, 278, "000000", "001234", b"3FDF")


def test_redact_panel_hides_codes():
    from pl31.codec import redact_panel

    arm = build_panel_frame(bytes.fromhex("a1 00 00 00 12 34 00 00 00 00 00 43"))
    assert "12 34" not in redact_panel(arm) and redact_panel(arm).startswith("0d a1")
    assert redact_panel(A2) == A2.hex(" ")
    b0_read = bytes.fromhex("0d b0 01 24 01 05 43 e0 0a")
    assert redact_panel(b0_read) == b0_read.hex(" ")


def test_no_host_ack_set_matches_pyvisonic():
    from pl31.arbiter import NO_HOST_ACK

    recv, _ = _load_pyvisonic()
    want = set()
    for msg_type, cb in recv.pmReceiveMsg.items():
        if msg_type == 0:
            continue
        if isinstance(cb, dict):
            if not any(scb.ackneeded for scb in cb.values()):
                want.add(int(msg_type))
        elif not cb.ackneeded:
            want.add(int(msg_type))
    assert NO_HOST_ACK == want
