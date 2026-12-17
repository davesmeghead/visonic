"""DC-09 AES: the standard's worked example, padding, timestamps, and an encrypted session.

Tests that need real AES skip when the 'cryptography' package is not installed (Home Assistant
always has it). Everything else runs with a stand-in cipher, so the framing, padding, timestamp
and NAK logic is exercised either way. No key here is a real one.
"""

import asyncio
from datetime import UTC, datetime, timedelta
import importlib.util
import logging

import pytest

from pl31 import CloudSession, dc09
from pl31.codec import (
    HELLO_PAYLOAD,
    PANEL_ACK,
    VIS_ACK,
    VIS_BBA,
    Pl31Reassembler,
    build_encrypted_frame,
    build_frame,
    crc16_arc,
    decrypt_frame,
    parse_frame,
)

HAS_AES = importlib.util.find_spec("cryptography") is not None
needs_aes = pytest.mark.skipif(not HAS_AES, reason="cryptography is not installed (Home Assistant has it)")

# ANSI/SIA DC-09-2013 Annex B.4 (a published test key, not a real one)
B4_KEY = "0123456789ABCDEF0123456789ABCDEF"
B4_PLAIN = b"p" * 13 + b"|12345A|NFA129]_13:14:15,02-15-2006"
B4_HEX = b"209c9d400b655df7a26aecb6a887e7ee6ed8103217079aae7cbd9dd7551e96823263460f7ef0514864897ae9789534f1"
B4_FRAME = b'\nD9760084"*SIA-DCS"9876R579BDFL789ABC#12345A[' + B4_HEX + b"\r"
FAKE_KEY = bytes(range(16))  # tests only
A2 = bytes.fromhex("0d a2 00 00 08 00 00 00 00 00 00 00 43 12 0a")


class XorCipher:
    """Stand-in block cipher: XOR with the key's first byte. Same interface as dc09.AesCbc."""

    def __init__(self, key: bytes) -> None:
        self.k = key[0] if key else 0x5A

    def encrypt(self, data: bytes) -> bytes:
        assert len(data) % 16 == 0
        return bytes(b ^ self.k for b in data)

    def decrypt(self, data: bytes) -> bytes:
        if len(data) % 16:
            raise dc09.Dc09Error("not whole blocks")
        return bytes(b ^ self.k for b in data)


def _p_pad(n):
    return b"p" * n


# ---------------------------------------------------------------- standard's worked example


@needs_aes
def test_annex_b4_decrypts():
    cipher = dc09.AesCbc(dc09.parse_key(B4_KEY))
    assert cipher.decrypt(bytes.fromhex(B4_HEX.decode())) == B4_PLAIN
    data, stamp = dc09.unseal(cipher, B4_HEX)
    assert data == b"12345A|NFA129"
    assert stamp == b"_13:14:15,02-15-2006"


@needs_aes
def test_annex_b4_encrypts_to_the_published_frame():
    cipher = dc09.AesCbc(dc09.parse_key(B4_KEY))
    stamp = b"_13:14:15,02-15-2006"
    assert dc09.seal(cipher, b"12345A|NFA129", stamp, rand=_p_pad, upper=False) == B4_HEX
    assert dc09.seal(cipher, b"12345A|NFA129", stamp, rand=_p_pad) == B4_HEX.upper()  # upper case by default
    frame = build_encrypted_frame("SIA-DCS", 9876, "789ABC", "12345A", b"12345A|NFA129", cipher, stamp, receiver="579BDF", rand=_p_pad, upper=False)
    assert frame == B4_FRAME


def test_annex_b4_crc_and_len_cover_the_lower_case_hex():
    # The standard's example CRC only verifies over lower case hex; seal() sends upper case by default.
    f = parse_frame(B4_FRAME)
    assert f.type == "*SIA-DCS" and f.msg_id == 9876 and f.payload == B4_HEX
    assert crc16_arc(B4_FRAME[9:-1]) == 0xD976


@needs_aes
def test_wrong_key_is_rejected():
    wrong = dc09.AesCbc(bytes(16))
    with pytest.raises(dc09.Dc09Error):
        dc09.unseal(wrong, B4_HEX)


@needs_aes
@pytest.mark.parametrize("hexlen", [32, 48, 64])
def test_aes_round_trip_all_key_lengths(hexlen):
    cipher = dc09.AesCbc(bytes(range(hexlen // 2)))
    payload = bytes(range(256))[:200] + b"]|[" + b"\x0d\x0a"
    stamp = dc09.format_timestamp(datetime(2026, 12, 17, 9, 8, 7, tzinfo=UTC))
    frame = parse_frame(build_encrypted_frame(VIS_BBA, 42, "000000", "1A2B3C", payload, cipher, stamp))
    clear = decrypt_frame(frame, cipher)
    assert (clear.type, clear.msg_id, clear.payload, clear.trailer) == (VIS_BBA, 42, payload, stamp)


@needs_aes
def test_cipher_repr_hides_the_key():
    assert "0123" not in repr(dc09.AesCbc(dc09.parse_key(B4_KEY)))


# ---------------------------------------------------------------- pure pieces (no AES needed)


@pytest.mark.parametrize(
    ("text", "err"),
    [
        ("", "missing"),
        (None, "missing"),
        ("00" * 15, "wrong length"),
        ("00" * 17, "wrong length"),
        ("zz" * 16, "not hex"),
        ("00" * 16, None),
        ("Ab" * 24, None),
        ("00" * 32, None),
        ("0011 2233 4455 6677 8899 aabb ccdd eeff", None),
    ],
)
def test_key_validation(text, err):
    assert dc09.key_error(text) == err


def test_parse_key_error_does_not_echo_the_key():
    with pytest.raises(ValueError) as ex:
        dc09.parse_key("abcdef12" * 3)
    assert "abcdef12" not in str(ex.value)


def test_timestamp_format_and_parse():
    when = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    stamp = dc09.format_timestamp(when)
    assert stamp == b"_04:05:06,02-03-2026" and len(stamp) == dc09.TIMESTAMP_LEN
    assert dc09.parse_timestamp(stamp) == when
    assert dc09.parse_timestamp("_13:14:15,02-15-2006") == datetime(2006, 2, 15, 13, 14, 15, tzinfo=UTC)
    for bad in (b"", b"_25:00:00,01-01-2026", b"_1:2:3,1-1-2026", b"13:14:15,02-15-2006x", b"_13:14:15,13-15-2006"):
        assert dc09.parse_timestamp(bad) is None


def test_skew_window_is_plus_20_minus_40():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert dc09.skew_ok(now + timedelta(seconds=20), now)
    assert not dc09.skew_ok(now + timedelta(seconds=21), now)
    assert dc09.skew_ok(now - timedelta(seconds=40), now)
    assert not dc09.skew_ok(now - timedelta(seconds=41), now)


@pytest.mark.parametrize("n", range(0, 40))
def test_padding_fills_whole_blocks_and_avoids_delimiters(n):
    region = 1 + n + 1 + dc09.TIMESTAMP_LEN
    pad = dc09.pad_length(region)
    assert 1 <= pad <= 16 and (pad + region) % 16 == 0
    if region % 16 == 0:
        assert pad == 16
    body = dc09.make_pad(pad, rand=lambda k: bytes([0x7C, 0x5B, 0x5D, 0x41] * k))
    assert body == b"A" * pad


def test_seal_unseal_with_binary_payload_holding_delimiters():
    c = XorCipher(FAKE_KEY + b"\x77")
    payload = b"\x0d|]][[|\x0a"
    stamp = b"_00:00:00,01-01-2027"
    text = dc09.seal(c, payload, stamp)
    assert len(text) % 32 == 0 and text == text.upper()
    assert dc09.unseal(c, text) == (payload, stamp)
    assert dc09.unseal(c, text.lower()) == (payload, stamp)


def test_pad_only_region_gives_empty_data():
    c = XorCipher(b"\x11")
    plain = b"x" * 11 + b"]" + b"_00:00:00,01-01-2027"
    assert dc09.unseal(c, c.encrypt(plain).hex().encode()) == (b"", b"_00:00:00,01-01-2027")


@pytest.mark.parametrize("text", [b"", b"abc", b"zz" * 16, b"00" * 15])
def test_unseal_rejects_malformed(text):
    with pytest.raises(dc09.Dc09Error):
        dc09.unseal(XorCipher(b"\x11"), text)


def test_unseal_rejects_garbage_plaintext():
    c = XorCipher(b"\x11")
    with pytest.raises(dc09.Dc09Error):
        dc09.unseal(c, c.encrypt(b"\x00" * 32).hex().encode())


# ---------------------------------------------------------------- encrypted session (stand-in cipher)


@pytest.fixture
def xor_aes(monkeypatch):
    monkeypatch.setattr(dc09, "AesCbc", XorCipher)
    return XorCipher(FAKE_KEY)


async def _raw_cloud():
    got, ev, conn = [], asyncio.Event(), {}

    async def client(r, w):
        conn["w"] = w
        reasm = Pl31Reassembler()
        while data := await r.read(4096):
            for f in reasm.feed(data):
                got.append(f)
                ev.set()

    srv = await asyncio.start_server(client, "127.0.0.1", 0)

    async def wait(n):
        while len(got) < n:
            ev.clear()
            await ev.wait()

    return srv, srv.sockets[0].getsockname()[1], got, wait, conn


def _enc(cipher, msg_type, msg_id, payload, when=None):
    stamp = dc09.format_timestamp(when or datetime.now(UTC))
    return build_encrypted_frame(msg_type, msg_id, "000000", "1A2B3C", payload, cipher, stamp)


@pytest.mark.asyncio
async def test_encrypted_session_both_directions(xor_aes, caplog):
    caplog.set_level(logging.DEBUG)
    srv, port, got, wait, conn = await _raw_cloud()
    requests, ids, states = [], [], []
    s = CloudSession(
        "127.0.0.1", port, "1A2B3C", aes_key=FAKE_KEY, ack_timeout=5, tick=0.02, start_id=6000, persist_ids=True,
        on_cloud_request=lambda p, i: requests.append((p, i)), on_msg_id=ids.append,
        on_state_change=lambda: states.append(s.state),
    )
    assert s.encrypted
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        hello = got[0]
        assert hello.type == "*VIS-BBA" and hello.msg_id == 6000
        clear = decrypt_frame(hello, xor_aes)
        assert clear.payload == HELLO_PAYLOAD
        sent = dc09.parse_timestamp(clear.trailer)
        assert abs((sent - datetime.now(UTC)).total_seconds()) < 5
        assert ids == [6000] and "connected" in states and s.state == "connected"

        w = conn["w"]
        w.write(_enc(xor_aes, "VIS-ACK", 6000, PANEL_ACK))
        w.write(_enc(xor_aes, "VIS-BBA", 6001, A2))
        await w.drain()
        await asyncio.wait_for(wait(2), 3)
        ack = decrypt_frame(got[1], xor_aes)
        assert got[1].type == "*VIS-ACK" and ack.msg_id == 6001
        assert requests == [(A2, 6001)] and not s._pending
        assert s.last_msg_id == 6001 and s.last_request_time is not None

        # a clear BBA is refused while encrypting, and garbage is dropped without closing the link
        w.write(build_frame(VIS_BBA, 6002, "000000", "1A2B3C", A2))
        w.write(b'\n' + b"0000" + b"0000")  # junk
        bad = _enc(XorCipher(b"\x99"), "VIS-BBA", 6003, A2)
        w.write(bad)
        await w.drain()
        await asyncio.sleep(0.2)
        assert requests == [(A2, 6001)] and len(got) == 2 and s.connected
    finally:
        await s.stop()
        srv.close()
    assert s.state == "disconnected"
    text = caplog.text
    assert FAKE_KEY.hex() not in text and FAKE_KEY.hex().upper() not in text


@pytest.mark.asyncio
async def test_nak_resyncs_clock_and_resends_same_id(xor_aes):
    srv, port, got, wait, conn = await _raw_cloud()
    s = CloudSession("127.0.0.1", port, "1A2B3C", aes_key=FAKE_KEY, ack_timeout=30, tick=0.02, start_id=10, persist_ids=True)
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        server_time = datetime.now(UTC) + timedelta(minutes=7)
        nak = b'"NAK"0000R0L0A0[]' + dc09.format_timestamp(server_time)
        conn["w"].write(b"\n" + f"{crc16_arc(nak):04X}{len(nak):04X}".encode() + nak + b"\r")
        await conn["w"].drain()
        await asyncio.wait_for(wait(2), 3)
        again = got[1]
        assert again.type == "*VIS-BBA" and again.msg_id == 10
        stamp = dc09.parse_timestamp(decrypt_frame(again, xor_aes).trailer)
        assert abs((stamp - server_time).total_seconds()) < 5
        assert s.nak_count == 1 and 400 < s._clock_offset < 440
        assert s._pending[10][2] == 2
    finally:
        await s.stop()
        srv.close()


@pytest.mark.asyncio
async def test_retry_reencrypts_with_fresh_timestamp(xor_aes):
    srv, port, got, wait, conn = await _raw_cloud()
    s = CloudSession("127.0.0.1", port, "1A2B3C", aes_key=FAKE_KEY, ack_timeout=1.1, tick=0.02, max_retries=5)
    s.start()
    try:
        await asyncio.wait_for(wait(2), 4)
        a, b = (decrypt_frame(f, xor_aes) for f in got[:2])
        assert a.msg_id == b.msg_id == 1 and a.payload == b.payload == HELLO_PAYLOAD
        assert got[0].raw != got[1].raw  # new pad and timestamp
    finally:
        await s.stop()
        srv.close()


@pytest.mark.asyncio
async def test_clear_session_unchanged_and_ignores_encrypted(caplog):
    srv, port, got, wait, conn = await _raw_cloud()
    s = CloudSession("127.0.0.1", port, "1A2B3C", ack_timeout=5, tick=0.02)
    requests = []
    s.on_cloud_request = lambda p, i: requests.append(i)
    assert not s.encrypted
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        assert got[0].type == VIS_BBA and got[0].payload == HELLO_PAYLOAD and got[0].trailer == b""
        conn["w"].write(_enc(XorCipher(b"\x01" * 16), "VIS-BBA", 5, A2))
        conn["w"].write(build_frame(VIS_ACK, 1, "000000", "1A2B3C", PANEL_ACK))
        await conn["w"].drain()
        await asyncio.sleep(0.2)
        assert requests == [] and not s._pending
    finally:
        await s.stop()
        srv.close()


def test_session_needs_cryptography_only_with_a_key(monkeypatch):
    def boom(key):
        raise ImportError("no cryptography")

    monkeypatch.setattr(dc09, "AesCbc", boom)
    CloudSession("127.0.0.1", 1, "1A2B3C")
    with pytest.raises(ImportError):
        CloudSession("127.0.0.1", 1, "1A2B3C", aes_key=FAKE_KEY)


@pytest.mark.asyncio
async def test_debug_logs_hide_panel_codes(caplog):
    """Frames that can hold user or installer codes are redacted in every log line."""
    from pl31 import Uplink
    from pl31.codec import PanelFrameReassembler, build_panel_frame

    caplog.set_level(logging.DEBUG)
    code = "9a 7c"  # a fake code, in hex as the logs would show it
    arm = build_panel_frame(bytes.fromhex(f"a1 00 00 00 {code} 00 00 00 00 00 43"))
    eprom = build_panel_frame(bytes.fromhex(f"3f 00 01 02 04 {code} 00 00"))

    srv, port, got, wait, conn = await _raw_cloud()
    s = CloudSession("127.0.0.1", port, "1A2B3C", ack_timeout=5, tick=0.02)

    class Panel:
        on_panel_frame = None
        connected = True

        def write(self, data):
            return True

    up = Uplink(s, Panel(), allow_arm=True, allow_download=True)
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        conn["w"].write(build_frame(VIS_BBA, 50, "000000", "1A2B3C", arm))
        await conn["w"].drain()
        await asyncio.sleep(0.2)
        up.on_panel_frame(eprom)
        s.send_bba(eprom)
        await asyncio.sleep(0.1)
    finally:
        await s.stop()
        srv.close()
    PanelFrameReassembler(max_gap=None).feed(bytes.fromhex(f"0d 3f 00 01 02 04 {code}"))
    PanelFrameReassembler(max_gap=None).feed(bytes.fromhex(f"0d ff {code}") + b"\x0a")
    assert "a1" in caplog.text  # the frames were logged
    assert code not in caplog.text and code.replace(" ", "") not in caplog.text.replace(" ", "").lower()


# ---------------------------------------------------------------- hardening while a key is set (review)


def _nak(when):
    body = b'"NAK"0000R0L0A0[]' + dc09.format_timestamp(when)
    return b"\n" + f"{crc16_arc(body):04X}{len(body):04X}".encode() + body + b"\r"


@pytest.mark.asyncio
async def test_clear_acks_and_duh_are_dropped_while_encrypting(xor_aes):
    srv, port, got, wait, conn = await _raw_cloud()
    s = CloudSession("127.0.0.1", port, "1A2B3C", aes_key=FAKE_KEY, ack_timeout=30, tick=0.02, start_id=10, persist_ids=True)
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        w = conn["w"]
        w.write(build_frame(VIS_ACK, 10, "000000", "1A2B3C", PANEL_ACK))
        for t in (b"ACK", b"DUH"):
            body = b'"' + t + b'"0010L000000#1A2B3C[]'
            w.write(b"\n" + f"{crc16_arc(body):04X}{len(body):04X}".encode() + body + b"\r")
        await w.drain()
        await asyncio.sleep(0.2)
        assert 10 in s._pending  # a clear ACK cannot clear an encrypted BBA
        w.write(_enc(xor_aes, "VIS-ACK", 10, PANEL_ACK))
        await w.drain()
        await asyncio.sleep(0.2)
        assert not s._pending
    finally:
        await s.stop()
        srv.close()


@pytest.mark.asyncio
async def test_frames_outside_the_timestamp_window_are_dropped_unacknowledged(xor_aes):
    srv, port, got, wait, conn = await _raw_cloud()
    requests = []
    s = CloudSession("127.0.0.1", port, "1A2B3C", aes_key=FAKE_KEY, ack_timeout=30, tick=0.02, start_id=10, persist_ids=True,
                     on_cloud_request=lambda p, i: requests.append(i))
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        w = conn["w"]
        w.write(_enc(xor_aes, "VIS-BBA", 20, A2, when=datetime.now(UTC) - timedelta(minutes=5)))
        w.write(_enc(xor_aes, "VIS-ACK", 10, PANEL_ACK, when=datetime.now(UTC) + timedelta(minutes=5)))
        await w.drain()
        await asyncio.sleep(0.2)
        assert requests == [] and len(got) == 1 and 10 in s._pending
    finally:
        await s.stop()
        srv.close()


@pytest.mark.asyncio
async def test_replayed_encrypted_frame_is_dropped_across_reconnects(xor_aes):
    srv, port, got, wait, conn = await _raw_cloud()
    requests = []
    s = CloudSession("127.0.0.1", port, "1A2B3C", aes_key=FAKE_KEY, ack_timeout=30, tick=0.02, start_id=10, persist_ids=True,
                     backoff_initial=0.05, backoff_max=0.05, on_cloud_request=lambda p, i: requests.append(i))
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        now = datetime.now(UTC)
        bba = _enc(xor_aes, "VIS-BBA", 20, A2, when=now)
        conn["w"].write(bba)
        conn["w"].write(bba)  # a DC-09 resend repeats id and timestamp: the arbiter dedupes it
        await conn["w"].drain()
        await asyncio.sleep(0.2)
        assert requests == [20, 20]
        first = conn["w"]
        first.close()
        while conn["w"] is first:
            await asyncio.sleep(0.02)
        conn["w"].write(bba)  # recorded on the old link, played into the new one
        await conn["w"].drain()
        await asyncio.sleep(0.2)
        assert requests == [20, 20] and s.connections == 2
        conn["w"].write(_enc(xor_aes, "VIS-BBA", 20, A2, when=now + timedelta(seconds=1)))  # same id, new time
        await conn["w"].drain()
        await asyncio.sleep(0.2)
        assert requests == [20, 20, 20]
    finally:
        await s.stop()
        srv.close()


@pytest.mark.asyncio
async def test_nak_clock_offset_needs_something_pending_and_a_sane_offset(xor_aes):
    s = CloudSession("127.0.0.1", 1, "1A2B3C", aes_key=FAKE_KEY)
    s._on_nak(parse_frame(_nak(datetime.now(UTC) + timedelta(minutes=7))))
    assert s._clock_offset == 0.0  # nothing of ours is waiting: an unsolicited NAK moves nothing
    s._pending[5] = [b"", 0.0, 1, A2]
    s._on_nak(parse_frame(_nak(datetime.now(UTC) + timedelta(hours=2))))
    assert s._clock_offset == 0.0  # more than an hour out: refused
    s._on_nak(parse_frame(_nak(datetime.now(UTC) + timedelta(minutes=7))))
    assert 400 < s._clock_offset < 440
