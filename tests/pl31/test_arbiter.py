"""Uplink arbitration: cloud command allowlist, write gating, ACK rules and panel-to-cloud routing."""

import asyncio
import logging

import pytest

from mocks import A2_STATUS, A5_STATUS
from pl31 import Uplink
from pl31.arbiter import DEFAULT_NEVER_FORWARD, DOWNLOAD_TYPES, classify_cloud_payload
from pl31.codec import PANEL_ACK, PANEL_ACK_PLINK, VIS_ACK, VIS_BBA, build_panel_frame, panel_checksum, panel_frame_valid
from test_uplink import rig

pytestmark = pytest.mark.asyncio

ARM = build_panel_frame(bytes.fromhex("a1 00 00 00 12 34 00 00 00 00 00 43"))
DOWNLOAD = bytes.fromhex("0d 09 f6 0a")
DOWNLOAD_24 = build_panel_frame(bytes.fromhex("24 00 00 12 34 00 00 00 00 00 00"))
ENROL = build_panel_frame(bytes.fromhex("ab 0a 00 00 12 34 00 00 00 00 00 43"))
EPROM_WRITE = build_panel_frame(bytes.fromhex("3d 00 01 02 00 05 00 00 00 00 00"))
EXIT = bytes.fromhex("0d 0f f0 0a")
B0_READ = bytes.fromhex("0d b0 01 24 01 05 43 e0 0a")
B0_WRITE = build_panel_frame(bytes.fromhex("b0 00 47 09 12 34 00 ff 08 0c 02 01 07 43"))
B0_DELETE = build_panel_frame(bytes.fromhex("b0 04 25 09 12 34 01 ff 08 03 02 0c 00 43"))
AD_IMAGE = build_panel_frame(bytes.fromhex("ad 0b 03 01 ff ff 00 00 00 00 00 43"))
A7 = build_panel_frame(bytes.fromhex("a7 ff 00 00 00 00 00 00 00 00 00 43"))
B0_EVENT = build_panel_frame(bytes.fromhex("b0 03 24 06 00 00 00 00 00 00 43"))


class FakePanel:
    connected = True

    def __init__(self, ok=True):
        self.on_panel_frame = None
        self.written = []
        self.ok = ok

    def write(self, d):
        self.written.append(d)
        return self.ok


class FakeSession:
    def __init__(self):
        self.auto_ack = True
        self.on_cloud_request = self.on_disconnected = None
        self.log = []
        self.connected = True

    def set_paused(self, *a, **k):
        pass

    def send_bba(self, p):
        self.log.append(("bba", p))
        return True

    def send_ack(self, i, p):
        self.log.append(("ack", i, p))

    def acks(self):
        return [e for e in self.log if e[0] == "ack"]

    def bbas(self):
        return [e[1] for e in self.log if e[0] == "bba"]


def _fake(**kw):
    s, p = FakeSession(), FakePanel(kw.pop("ok", True))
    return s, p, Uplink(s, p, **kw)


def _smuggled():
    body_a1 = ARM[1:-2]
    for g in range(256):
        payload = A2_STATUS + bytes([g]) + b"\x0d" + body_a1 + bytes([panel_checksum(body_a1)]) + b"\x0a"
        if panel_frame_valid(payload, tolerant=False):
            return payload
    raise AssertionError("no pad byte")


@pytest.mark.parametrize("payload", [DOWNLOAD, DOWNLOAD_24, ENROL, EPROM_WRITE, EXIT, ARM, B0_WRITE])
async def test_cloud_commands_outside_the_read_allowlist_are_refused(payload):
    s, p, u = _fake()
    s.on_cloud_request(payload, 2)
    await asyncio.sleep(0.6)
    assert p.written == [] and s.acks() == []
    assert u.refused == 1


@pytest.mark.parametrize("payload", [A2_STATUS, B0_READ, AD_IMAGE])
async def test_cloud_reads_are_written(payload):
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    s.on_cloud_request(payload, 2)
    await asyncio.sleep(0.3)
    assert p.written == [payload]
    assert [a[1] for a in s.acks()] == [2]


async def test_arm_and_write_need_their_own_flags():
    s, p, u = _fake(allow_arm=True, ack_wait=0.05, window=0.1)
    s.on_cloud_request(ARM, 2)
    s.on_cloud_request(B0_WRITE, 3)
    await asyncio.sleep(0.3)
    assert p.written == [ARM]
    s, p, u = _fake(allow_write=True, ack_wait=0.05, window=0.1)
    s.on_cloud_request(ARM, 2)
    s.on_cloud_request(B0_WRITE, 3)
    await asyncio.sleep(0.3)
    assert p.written == [B0_WRITE]


async def test_b0_delete_is_a_write():
    assert classify_cloud_payload(B0_DELETE) == ("write", "b0 04 25")
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    s.on_cloud_request(B0_DELETE, 4)
    await asyncio.sleep(0.2)
    assert p.written == []
    s, p, u = _fake(allow_write=True, ack_wait=0.05, window=0.1)
    s.on_cloud_request(B0_DELETE, 4)
    await asyncio.sleep(0.2)
    assert p.written == [B0_DELETE]


async def test_second_frame_smuggled_in_one_payload_is_refused():
    payload = _smuggled()
    assert classify_cloud_payload(payload)[0] is None
    s, p, u = _fake(allow_arm=True)
    s.on_cloud_request(payload, 2)
    await asyncio.sleep(0.1)
    assert p.written == [] and s.acks() == []


async def test_tolerated_checksum_is_written_and_bad_checksum_is_not_acked():
    plus_one = bytearray(A2_STATUS)
    plus_one[-2] = (plus_one[-2] + 1) & 0xFF
    bad = bytearray(A2_STATUS)
    bad[-2] = (bad[-2] + 7) & 0xFF
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    s.on_cloud_request(bytes(bad), 2)
    s.on_cloud_request(bytes(plus_one), 3)
    await asyncio.sleep(0.3)
    assert p.written == [bytes(plus_one)]
    assert [a[1] for a in s.acks()] == [3]


async def test_ack_goes_before_reply_when_panel_sends_no_ack():
    s, p, u = _fake(ack_wait=0.5)
    s.on_cloud_request(A2_STATUS, 2)
    await asyncio.sleep(0.05)
    p.on_panel_frame(A5_STATUS)
    await asyncio.sleep(0.6)
    assert [e[0] for e in s.log] == ["ack", "bba"]
    assert s.log[0] == ("ack", 2, PANEL_ACK_PLINK)


async def test_panel_ack_is_relayed_before_reply():
    s, p, u = _fake(ack_wait=0.5)
    s.on_cloud_request(A2_STATUS, 2)
    await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK)
    p.on_panel_frame(A5_STATUS)
    await asyncio.sleep(0.6)
    assert s.log == [("ack", 2, PANEL_ACK), ("bba", A5_STATUS)]


async def test_failed_panel_write_is_not_acked():
    s, p, u = _fake(ok=False, ack_wait=0.05)
    s.on_cloud_request(A2_STATUS, 2)
    await asyncio.sleep(0.2)
    assert p.written == [A2_STATUS] and s.acks() == []


async def test_no_unsolicited_events_forwarded_by_default():
    s, p, u = _fake()
    p.on_panel_frame(A7)
    p.on_panel_frame(A5_STATUS)
    p.on_panel_frame(B0_EVENT)
    assert s.bbas() == []


async def test_unsolicited_a7_forwarded_when_enabled():
    s, p, u = _fake(unsolicited_types=[0xA7])
    p.on_panel_frame(A7)
    p.on_panel_frame(A5_STATUS)
    assert s.bbas() == [A7]


async def test_only_expected_reply_classes_join_a_window():
    s, p, u = _fake(ack_wait=0.05, window=0.3)
    s.on_cloud_request(A2_STATUS, 2)
    await asyncio.sleep(0.01)
    p.on_panel_frame(B0_EVENT)
    p.on_panel_frame(A7)
    p.on_panel_frame(A5_STATUS)
    await asyncio.sleep(0.5)
    assert s.bbas() == [A5_STATUS]


async def test_b0_read_reply_must_match_subtype():
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    other = build_panel_frame(bytes.fromhex("b0 03 51 06 00 00 00 00 00 00 43"))
    s.on_cloud_request(B0_READ, 2)
    await asyncio.sleep(0.01)
    p.on_panel_frame(other)
    p.on_panel_frame(B0_EVENT)
    await asyncio.sleep(0.3)
    assert s.bbas() == [B0_EVENT]


async def test_b0_invalid_command_reply_counts_as_answer():
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    invalid = build_panel_frame(bytes.fromhex("b0 03 06 02 0d 00 43"))
    s.on_cloud_request(B0_READ, 2)
    await asyncio.sleep(0.01)
    p.on_panel_frame(invalid)
    await asyncio.sleep(0.3)
    assert s.bbas() == [invalid]


async def test_dry_run_forwards_acks_and_writes_nothing():
    s, p, u = _fake(dry_run=True, unsolicited_types=[0xA5, 0xA7])
    s.on_cloud_request(A2_STATUS, 2)
    p.on_panel_frame(A5_STATUS)
    p.on_panel_frame(A7)
    await asyncio.sleep(0.6)
    assert s.log == [] and p.written == []


async def test_queue_is_bounded_and_acks_follow_writes():
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    for i in range(30):
        s.on_cloud_request(A2_STATUS, 100 + i)
    await asyncio.sleep(0.1)
    assert len(p.written) == 1 and len(u._queue) == 2
    assert [a[1] for a in s.acks()] == [100]
    await asyncio.sleep(1.0)
    assert len(p.written) == 3
    assert [a[1] for a in s.acks()] == [100, 101, 102]


async def test_resent_arm_is_reacked_not_rewritten():
    async with rig(cloud_kwargs=dict(resends=0), esp_kwargs=dict(answer_a2=False), uplink_kwargs=dict(allow_arm=True)) as (cloud, esp, s, u):
        cloud.poll_after_hello = False
        await cloud.wait_for(lambda: cloud.conns and cloud.frames(VIS_BBA))
        conn = cloud.conns[0]
        await conn.send(VIS_BBA, 5, ARM)
        await asyncio.sleep(0.6)
        await conn.send(VIS_BBA, 5, ARM)
        await asyncio.sleep(0.6)
        assert bytes(esp.written) == ARM
        assert len([f for f in cloud.frames(VIS_ACK) if f.msg_id == 5]) == 2


async def test_write_waits_for_panel_line_to_go_quiet():
    async with rig(
        cloud_kwargs=dict(resends=0), esp_kwargs=dict(answer_a2=False), uplink_kwargs=dict(quiet_rx=0.3, quiet_after_frame=0.3)
    ) as (cloud, esp, s, u):
        cloud.poll_after_hello = False
        await cloud.wait_for(lambda: cloud.conns and cloud.frames(VIS_BBA))
        await asyncio.sleep(0.4)
        await esp.broadcast(A5_STATUS[:6])
        await asyncio.sleep(0.05)
        await cloud.conns[0].send(VIS_BBA, 9, A2_STATUS)
        await asyncio.sleep(0.1)
        assert bytes(esp.written) == b""
        assert not [f for f in cloud.frames(VIS_ACK) if f.msg_id == 9]
        await esp.broadcast(A5_STATUS[6:])
        await asyncio.sleep(0.1)
        assert bytes(esp.written) == b""
        await asyncio.sleep(0.5)
        assert bytes(esp.written) == A2_STATUS


async def test_busy_panel_line_drops_request_unacked():
    s, p, u = _fake(quiet_after_frame=0.2, max_defer=0.5)

    async def chatter():
        for _ in range(12):
            p.on_panel_frame(A5_STATUS)
            await asyncio.sleep(0.1)

    task = asyncio.create_task(chatter())
    await asyncio.sleep(0.05)
    s.on_cloud_request(A2_STATUS, 2)
    await task
    await asyncio.sleep(0.2)
    assert p.written == [] and s.acks() == [] and not u._queue


async def test_cloud_user_code_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    async with rig(cloud_kwargs=dict(resends=0), esp_kwargs=dict(answer_a2=False), uplink_kwargs=dict(allow_arm=True)) as (cloud, esp, s, u):
        cloud.poll_after_hello = False
        await cloud.wait_for(lambda: cloud.conns and cloud.frames(VIS_BBA))
        await cloud.conns[0].send(VIS_BBA, 5, ARM)
        await asyncio.sleep(0.6)
        assert bytes(esp.written) == ARM
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "12 34" not in text and "1234" not in text.replace("1A2B3C", "")
    assert [r for r in caplog.records if r.levelno == logging.WARNING and "a1" in r.getMessage() and "-> panel" in r.getMessage()]


async def test_b0_ask_list_replies_reach_cloud():
    ask = bytes.fromhex("0d b0 01 17 08 01 ff 08 ff 02 51 0f 00 43 80 0a")
    assert classify_cloud_payload(ask)[0] == "read"
    r51 = build_panel_frame(bytes.fromhex("b0 03 51 06 00 00 00 00 00 00 43"))
    r0f = build_panel_frame(bytes.fromhex("b0 03 0f 06 00 00 00 00 00 00 43"))
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    s.on_cloud_request(ask, 2)
    await asyncio.sleep(0.01)
    p.on_panel_frame(r51)
    p.on_panel_frame(r0f)
    await asyncio.sleep(0.4)
    assert p.written == [ask] and s.bbas() == [r51, r0f]


async def test_access_denied_in_window_goes_to_cloud():
    denied = bytes.fromhex("0d 08 f7 0a")
    s, p, u = _fake(allow_arm=True, ack_wait=0.5, window=0.2)
    s.on_cloud_request(ARM, 2)
    await asyncio.sleep(0.01)
    p.on_panel_frame(PANEL_ACK)
    p.on_panel_frame(denied)
    await asyncio.sleep(0.4)
    assert s.log == [("ack", 2, PANEL_ACK), ("bba", denied)]


async def test_b0_chunked_02_reply_counts_as_answer():
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    req = build_panel_frame(bytes.fromhex("b0 01 42 0b 02 ff 08 0c 06 0d 00 00 00 ff ff 43"))
    chunk1 = build_panel_frame(bytes.fromhex("b0 02 42 06 01 08 ff 01 0d 43"))
    chunk2 = build_panel_frame(bytes.fromhex("b0 02 42 06 02 08 ff 01 0e 43"))
    s.on_cloud_request(req, 2)
    await asyncio.sleep(0.01)
    p.on_panel_frame(chunk1)
    p.on_panel_frame(chunk2)
    await asyncio.sleep(0.8)
    assert s.bbas() == [chunk1, chunk2]


F4_HEAD = bytes.fromhex("0d f4 03 00 10 15 00 16 0e 01 00 00 00 00 85 01 ff 1e 1d 05 07 00 00 ee 58 ff 01 84 5e 0a")  # 0x0185 = 389 bytes
F4_DATA = bytes.fromhex("0d f4 05 00 20 c0") + bytes(192) + bytes.fromhex("00 00 0a")
F4_TAIL = bytes.fromhex("0d f4 05 00 40 05") + bytes(5) + bytes.fromhex("00 00 0a")
ACK07 = bytes.fromhex("0d f4 07 00 01 04 16 0e 01 00 36 97 0a")
ACK10 = bytes.fromhex("0d f4 10 00 01 04 00 16 0e 01 79 bb 0a")


async def _capture(**kw):
    s, p, u = _fake(ack_wait=0.05, window=0.1, **kw)
    s.on_cloud_request(AD_IMAGE, 2)
    await asyncio.sleep(0.3)
    for f in (F4_HEAD, F4_DATA, F4_DATA, F4_TAIL):
        p.on_panel_frame(f)
    await asyncio.sleep(0.3)
    return s, p, u


async def test_cloud_requested_image_is_acked_to_panel_not_forwarded():
    s, p, u = await _capture()
    assert p.written[-1] == ACK07  # F4-10 waits for the panel to ACK the F4-07
    p.on_panel_frame(PANEL_ACK)
    assert p.written[-2:] == [ACK07, ACK10]
    assert u.images_acked == 1
    assert not any(b[1] == 0xF4 for b in s.bbas())


async def test_f4_10_is_not_glued_to_the_f4_07():
    """Live 17 Dec: with F4-07 and F4-10 written back to back the panel resent every image
    three times (about 2 min an image). pyvisonic sends F4-10 only after the panel ACKs F4-07."""
    s, p, u = await _capture()
    assert ACK10 not in p.written
    await asyncio.sleep(1.7)  # no ACK from the panel: F4-10 goes after the fallback wait
    assert p.written[-2:] == [ACK07, ACK10]


async def test_image_not_acked_until_complete():
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    s.on_cloud_request(AD_IMAGE, 2)
    await asyncio.sleep(0.3)
    p.on_panel_frame(F4_HEAD)
    p.on_panel_frame(F4_DATA)
    await asyncio.sleep(0.3)
    assert ACK07 not in p.written


async def test_images_ha_asked_for_are_left_to_ha():
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    for f in (F4_HEAD, F4_DATA, F4_DATA, F4_TAIL):
        p.on_panel_frame(f)
    await asyncio.sleep(0.3)
    assert p.written == [] and s.bbas() == []


async def test_image_acks_off_when_disabled():
    s, p, u = await _capture(forward_images=False)
    assert ACK07 not in p.written


async def test_off_by_one_panel_ack_is_relayed_canonical():
    s, p, u = _fake(ack_wait=0.5, window=0.3)
    s.on_cloud_request(B0_READ, 4)
    await asyncio.sleep(0.05)
    p.on_panel_frame(bytes.fromhex("0d 02 43 bb 0a"))
    assert s.acks() == [("ack", 4, PANEL_ACK_PLINK)]


DL_09 = build_panel_frame(bytes.fromhex("09"))
DL_3E = build_panel_frame(bytes.fromhex("3e e0 01 01 00 b0 00 00 00 00 00"))
DL_0F = build_panel_frame(bytes.fromhex("0f"))
DL_3C = bytes.fromhex("0d 3c fd 0a 00 00 3f 08 01 00 00 00 73 0a")
DL_3F = bytes.fromhex("0d 3f e0 01 01 02 db 0a")


async def _real_cycle(s, p, ids):
    s.on_cloud_request(DL_09, ids[0]); await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK); p.on_panel_frame(DL_3C); await asyncio.sleep(1.3)
    s.on_cloud_request(DL_3E, ids[1]); await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK); p.on_panel_frame(DL_3F); await asyncio.sleep(1.3)
    s.on_cloud_request(DL_0F, ids[2]); await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK); await asyncio.sleep(1.3)


async def test_download_cycle_served_from_cache_after_first_real_one():
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False, never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    await _real_cycle(s, p, (10, 12, 14))
    written = len(p.written)
    assert written == 3
    for pl, i in ((DL_09, 20), (DL_3E, 22), (DL_0F, 24)):
        s.on_cloud_request(pl, i)
        await asyncio.sleep(0.2)
    assert len(p.written) == written  # panel untouched
    assert [a[1] for a in s.acks()][-3:] == [20, 22, 24]
    assert s.bbas()[-2:] == [DL_3C, DL_3F]
    assert u.download_cache_hits == 3


async def test_download_cache_miss_on_3e_falls_back_next_cycle():
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False, never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    await _real_cycle(s, p, (10, 12, 14))
    other_3e = build_panel_frame(bytes.fromhex("3e 00 02 01 00 b0 00 00 00 00 00"))
    s.on_cloud_request(DL_09, 20); await asyncio.sleep(0.2)
    s.on_cloud_request(other_3e, 22); await asyncio.sleep(0.2)
    assert 22 not in [a[1] for a in s.acks()]
    s.on_cloud_request(other_3e, 22); await asyncio.sleep(0.2)  # resend must not reach the panel
    assert other_3e not in p.written
    s.on_cloud_request(DL_0F, 24); await asyncio.sleep(0.2)
    s.on_cloud_request(DL_09, 30); await asyncio.sleep(0.2)
    assert p.written[-1] == DL_09  # went to the panel


# --- HA's own download while cloud downloads are allowed (seen live 16 Dec 2026) ---

_FOREIGN = dict(ack_wait=0.05, window=0.3, allow_download=True, auto_stealth=False, foreign_download_stealth=True,
                never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)


async def test_foreign_download_silences_the_cloud_link_until_the_panel_exits():
    s, p, u = _fake(**_FOREIGN)
    p.on_panel_frame(DL_3C)  # nobody here asked for it: HA is reading the EPROM
    assert u.stealth
    p.on_panel_frame(DL_3F)
    s.on_cloud_request(A2_STATUS, 7)
    await asyncio.sleep(0.15)
    assert p.written == [] and s.bbas() == []  # nothing goes to the panel, nothing of HA's download to the cloud
    p.on_panel_frame(DL_0F)
    assert not u.stealth


async def test_the_clouds_own_download_is_not_taken_for_a_foreign_one():
    s, p, u = _fake(**_FOREIGN)
    await _real_cycle(s, p, (10, 12, 14))
    assert not u.stealth
    assert len(p.written) == 3 and s.bbas()[-2:] == [DL_3C, DL_3F]


async def test_download_frames_long_after_the_clouds_request_count_as_foreign():
    s, p, u = _fake(**_FOREIGN)
    s.on_cloud_request(DL_09, 10); await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK); p.on_panel_frame(DL_3C); await asyncio.sleep(1.3)  # the request has finished
    assert not u.stealth and u._txn is None
    p.on_panel_frame(DL_3F)
    assert u.stealth


# --- one cloud payload must be exactly one panel frame (review: smuggling) ---


def _wrap(*frames, cls=None):
    """One outer 0d .. cs 0a holding several inner frames (the reviewer's smuggle.py and e2e.py)."""
    body = b"".join(frames)
    inner = body[1:] + b"\x00"
    if cls is not None:
        inner = bytes([cls]) + inner[1:]
    return b"\x0d" + inner + bytes([panel_checksum(inner), 0x0A])


SMUGGLE_EXIT = build_panel_frame(b"\x0f")
SMUGGLE_DISARM = build_panel_frame(bytes([0xA1, 0, 0, 0, 0x12, 0x34, 0, 0, 0, 0, 0, 0x43]))
SMUGGLE_B0W = build_panel_frame(bytes.fromhex("b0 00 35 02 ff 08 43"))
SMUGGLE_3D = build_panel_frame(bytes.fromhex("3d e0 01 01 05"))


async def test_download_payload_carrying_disarm_writes_and_eeprom_writes_is_refused():
    """smuggle.py: 0F + A1 disarm + B0 00 write + 3D write in one 'download' payload."""
    payload = _wrap(SMUGGLE_EXIT, SMUGGLE_DISARM, SMUGGLE_B0W, SMUGGLE_3D)
    assert panel_frame_valid(payload) and classify_cloud_payload(payload)[0] is None
    s, p, u = _fake(allow_download=True, auto_stealth=False, foreign_download_stealth=True, ack_wait=0.05, window=0.1)
    s.on_cloud_request(payload, 7)
    await asyncio.sleep(0.1)
    assert p.written == [] and s.acks() == [] and u.refused == 1


async def test_download_payload_carrying_a_disarm_is_refused():
    """e2e.py: 0F + A1 disarm."""
    assert classify_cloud_payload(_wrap(SMUGGLE_EXIT, SMUGGLE_DISARM))[0] is None


@pytest.mark.parametrize(
    ("payload", "label"),
    [
        (bytes.fromhex("0d 09 f6 0a"), "09 (download)"),
        (bytes.fromhex("0d 0f f0 0a"), "0f (download)"),
        (bytes.fromhex("0d 0a f5 0a"), "0a (download)"),
        (build_panel_frame(bytes.fromhex("3e e0 01 01 00 b0 00 00 00 00 00")), "3e (download)"),
        (build_panel_frame(bytes.fromhex("24 00 00 12 34 00 00 00 00 00 00")), "24 (download)"),
    ],
)
async def test_download_requests_have_fixed_lengths(payload, label):
    assert classify_cloud_payload(payload) == ("download", label)
    longer = build_panel_frame(payload[1:-2] + b"\x00")
    assert classify_cloud_payload(longer)[0] is None


async def test_same_length_payload_hiding_a_second_frame_is_refused():
    """A 14 byte 3E whose bytes hold a complete B0 00 write: the length is right, the content is two frames."""
    hidden = build_panel_frame(bytes.fromhex("b0 00 35 01 05 43"))
    assert len(hidden) == 9
    inner = bytes([0x3E, 0x00]) + hidden
    payload = b"\x0d" + inner + bytes([panel_checksum(inner), 0x0A])
    assert len(payload) == 14 and panel_frame_valid(payload, tolerant=False)
    assert classify_cloud_payload(payload)[0] is None


# --- own versus foreign download traffic (review: overlap of HA's and the cloud's downloads) ---


async def test_is_reply_3f_must_match_the_requested_address_and_length():
    from pl31.arbiter import is_reply

    assert is_reply(DL_3E, DL_3F)
    other = bytes.fromhex("0d 3f 00 02 01 07") + b"\x00\x0a"
    assert not is_reply(DL_3E, other)
    longer = bytes.fromhex("0d 3f e0 01 02 02 03") + b"\x00\x0a"
    assert not is_reply(DL_3E, longer)


async def test_ha_download_overlapping_a_cloud_3e_triggers_stealth_and_is_not_forwarded():
    s, p, u = _fake(**_FOREIGN)
    s.on_cloud_request(DL_3E, 12)
    await asyncio.sleep(0.05)
    assert u._txn is not None
    ha_3f = build_panel_frame(bytes.fromhex("3f 00 02 08 00 00 00 00 00 00 00 00"))
    p.on_panel_frame(ha_3f)  # HA reading other addresses while the cloud's 3E is in flight
    assert u.stealth
    assert ha_3f not in s.bbas() and s.bbas() == []


async def test_second_3c_after_a_cloud_09_is_foreign():
    s, p, u = _fake(**_FOREIGN)
    s.on_cloud_request(DL_09, 10)
    await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK)
    p.on_panel_frame(DL_3C)
    assert not u.stealth and s.bbas() == [DL_3C]
    p.on_panel_frame(DL_3C)  # HA's own 09 answered inside the cloud's reply tail
    assert u.stealth and s.bbas() == [DL_3C]


async def test_download_frame_just_after_the_clouds_transaction_is_foreign():
    """No grace period: once the cloud's download transaction is over, download traffic is HA's."""
    s, p, u = _fake(**_FOREIGN)
    s.on_cloud_request(DL_3E, 12)
    await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK)
    p.on_panel_frame(DL_3F)
    await asyncio.sleep(0.8)  # reply tail over
    assert u._txn is None and not u.stealth
    p.on_panel_frame(DL_3F)
    assert u.stealth


async def test_3c_answering_a_cloud_24_is_own():
    s, p, u = _fake(**_FOREIGN)
    s.on_cloud_request(DOWNLOAD_24, 10)
    await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK)
    p.on_panel_frame(DL_3C)
    assert not u.stealth and s.bbas() == [DL_3C]


# --- image acks only while the panel link is ours to use (review) ---


@pytest.mark.parametrize("interrupt", ["stealth", "panel_down"])
async def test_no_image_ack_after_stealth_or_panel_link_loss(interrupt):
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    s.on_cloud_request(AD_IMAGE, 2)
    await asyncio.sleep(0.3)
    for f in (F4_HEAD, F4_DATA, F4_DATA, F4_TAIL):
        p.on_panel_frame(f)
    if interrupt == "stealth":
        u.set_stealth(True, "HA download")
    else:
        u.on_panel_connection(False)
    await asyncio.sleep(0.3)
    assert ACK07 not in p.written and ACK10 not in p.written and u.images_acked == 0


async def test_image_ack_skipped_if_stealth_is_on_when_it_fires():
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    u.stealth = True  # as if stealth began without going through set_stealth
    u._ack_image(0x16, 0x0E, 0x01)
    assert p.written == []


async def test_cloud_write_expires_the_download_cache():
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, allow_write=True, download_cache_ttl=3600, auto_stealth=False,
                    never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    await _real_cycle(s, p, (10, 12, 14))
    s.on_cloud_request(B0_WRITE, 16)
    await asyncio.sleep(0.5)
    assert p.written[-1] == B0_WRITE
    s.on_cloud_request(DL_09, 20)
    await asyncio.sleep(0.1)
    assert p.written[-1] == DL_09 and u.download_cache_hits == 0  # the settings may have changed: ask the panel


async def test_download_busy_answer_to_the_clouds_request_is_not_foreign():
    s, p, u = _fake(**_FOREIGN)
    s.on_cloud_request(DL_09, 10)
    await asyncio.sleep(0.05)
    p.on_panel_frame(build_panel_frame(bytes([0x25]) + bytes(11)))  # 14 bytes, as pyvisonic expects
    assert not u.stealth


# --- B0 reply matching, from the real cloud read requests (run2 logs, 16 Dec 2026) ---------------

REQ_35_MANY = bytes.fromhex(
    "0d b0 01 35 21 02 ff 08 ff 1c 24 00 30 00 29 00 2d 00 3c 00 3d 00 3e 00 00 00 0e 00 10 00 2c 00 07 00 5b 00 5c 00 43 23 0a"
)
REQ_35_CODES = bytes.fromhex("0d b0 01 35 0d 02 ff 08 ff 08 0f 00 55 00 54 00 06 01 43 f6 0a")
REQ_35_ONE = bytes.fromhex("0d b0 01 35 07 02 ff 08 ff 02 58 00 43 6a 0a")
REQ_42_RANGE = bytes.fromhex("0d b0 01 42 0b 02 ff 08 0c 06 0d 00 00 00 ff ff 43 94 0a")
REQ_42_ONE = bytes.fromhex("0d b0 01 42 0b 02 ff 08 0c 06 1e 01 01 00 01 00 43 80 0a")
REQ_42_LIST = bytes.fromhex("0d b0 01 42 0d 06 ff 08 0c 08 a4 00 a5 00 18 01 19 01 43 1c 0a")
REQ_17 = bytes.fromhex("0d b0 01 17 08 01 ff 08 ff 02 51 0f 00 43 80 0a")  # no 17 in the logs: the shape test_b0_ask_list uses


def r35(index: int, value: int = 1, counter: int = 0xB9) -> bytes:
    """A B0 03 35 reply for one index (B0 03 35 reply layout)."""
    data = bytes([0xFF, 0x08, 0xFF, 0x04, index & 0xFF, index >> 8, 0x04, value, counter])
    return build_panel_frame(bytes([0xB0, 0x03, 0x35, len(data)]) + data + b"\x43")


def r42(table: int, first: int = 0, count: int = 1, counter: int = 0x11) -> bytes:
    """A B0 03 42 reply (B0 03 42 reply layout)."""
    p = bytes([table & 0xFF, table >> 8, 0x20, 0, 8, 0, 0, 0, 4, 0, first & 0xFF, first >> 8, count & 0xFF, count >> 8]) + bytes(count)
    data = bytes([0xFF, 0x08, 0x0C, len(p)]) + p + bytes([counter])
    return build_panel_frame(bytes([0xB0, 0x03, 0x42, len(data)]) + data + b"\x43")


async def _b0_exchange(request: bytes, replies: list[bytes]) -> list[bytes]:
    assert classify_cloud_payload(request)[0] == "read", request.hex(" ")
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    s.on_cloud_request(request, 2)
    await asyncio.sleep(0.01)
    assert p.written == [request]
    for frame in replies:
        p.on_panel_frame(frame)
    await asyncio.sleep(1.8)
    assert u._txn is None
    return s.bbas()


async def test_b0_35_many_indexes_all_go_up():
    listed = [0x24, 0x30, 0x29, 0x2D, 0x3C, 0x3D, 0x3E, 0x00, 0x0E, 0x10, 0x2C, 0x07, 0x5B, 0x5C]
    replies = [r35(i) for i in listed]
    assert await _b0_exchange(REQ_35_MANY, replies) == replies


async def test_b0_35_reply_for_an_index_not_asked_for_stays_local():
    ours, foreign = r35(0x24), r35(0x12D)  # 0x12d: somebody else's read (HA or another local client)
    assert await _b0_exchange(REQ_35_MANY, [ours, foreign, r35(0x30)]) == [ours, r35(0x30)]


async def test_b0_35_code_indexes_go_up_only_when_the_cloud_listed_them():
    asked = [r35(0x0F), r35(0x55), r35(0x54), r35(0x106)]
    assert await _b0_exchange(REQ_35_CODES, asked + [r35(0x08)]) == asked
    # a single-index read of 0x58 must not carry the download code (0x0f) read by someone else up
    assert await _b0_exchange(REQ_35_ONE, [r35(0x0F), r35(0x58)]) == [r35(0x58)]


async def test_b0_42_table_range_and_list():
    assert await _b0_exchange(REQ_42_RANGE, [r42(0x42), r42(0x0D, 0, 32)]) == [r42(0x0D, 0, 32)]
    assert await _b0_exchange(REQ_42_ONE, [r42(0x11E, 5, 1), r42(0x11E, 1, 1)]) == [r42(0x11E, 1, 1)]
    assert await _b0_exchange(REQ_42_LIST, [r42(0x0D), r42(0xA5), r42(0x119)]) == [r42(0xA5), r42(0x119)]


async def test_b0_ask_list_only_the_sub_commands_it_asks_for():
    r51 = build_panel_frame(bytes.fromhex("b0 03 51 06 00 00 00 00 00 00 43"))
    r24 = build_panel_frame(bytes.fromhex("b0 03 24 06 00 00 00 00 00 00 43"))
    assert await _b0_exchange(REQ_17, [r24, r35(0x0F), r51]) == [r51]


# --- hold(): another local master owns the line for one attempt ----------------------------------

async def test_busy_while_a_cloud_request_is_open_or_queued():
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    assert u.busy is None
    s.on_cloud_request(A2_STATUS, 2)
    s.on_cloud_request(B0_READ, 3)
    assert u.busy == "a cloud request is in flight"
    p.on_panel_frame(A5_STATUS)
    await asyncio.sleep(1.3)  # A5 is acked by HA: quiet_after_frame before the queued read
    assert p.written == [A2_STATUS, B0_READ]
    await asyncio.sleep(0.5)
    assert u.busy is None


async def test_busy_while_the_gate_timer_is_pending():
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    p.on_panel_frame(A5_STATUS)  # HA acks this one: the line is not quiet for quiet_after_frame
    s.on_cloud_request(A2_STATUS, 2)
    assert p.written == [] and u.busy is not None


async def test_busy_while_a_cloud_image_window_is_open():
    s, p, u = _fake(ack_wait=0.05, window=0.1)
    s.on_cloud_request(AD_IMAGE, 2)
    await asyncio.sleep(0.3)
    assert u._txn is None and u.busy == "a camera image the cloud asked for is on its way"


async def test_busy_during_a_real_cloud_download_cycle_until_its_0f():
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False,
                    never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    s.on_cloud_request(DL_09, 10); await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK); p.on_panel_frame(DL_3C); await asyncio.sleep(1.3)
    assert u._txn is None and u.busy == "the cloud is in a download cycle"  # between the cloud's 09 and 3E
    s.on_cloud_request(DL_0F, 12); await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK); await asyncio.sleep(1.3)
    assert u.busy is None


async def test_busy_during_a_download_cycle_served_from_cache():
    """Review loop 4: between a cached 09 and its 0F the cloud is in a cycle the panel knows
    nothing of; another master must not take the line then."""
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False,
                    never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    await _real_cycle(s, p, (10, 12, 14))
    assert u.busy is None
    s.on_cloud_request(DL_09, 20)
    await asyncio.sleep(0.2)
    assert u.download_cache_hits == 1 and u._txn is None
    u._dl_cycle_last = None  # the cached cycle alone must say busy, whatever the real-cycle timer does
    assert u.busy is not None
    s.on_cloud_request(DL_0F, 24)
    await asyncio.sleep(0.2)
    assert u.busy is None


async def test_download_cycle_busy_lapses_without_a_0f():
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False,
                    never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    s.on_cloud_request(DL_09, 10); await asyncio.sleep(0.05)
    p.on_panel_frame(PANEL_ACK); p.on_panel_frame(DL_3C)
    u._dl_cycle_last -= 3.0  # as if the cloud went quiet 3 s ago
    await asyncio.sleep(1.3)
    assert u.busy is None


async def test_cached_cycle_busy_lapses_when_the_cloud_abandons_it():
    """A cloud that hangs up between a cached 09 and its 0F must not keep the line busy for ever."""
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False,
                    never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    await _real_cycle(s, p, (10, 12, 14))
    s.on_cloud_request(DL_09, 20)
    await asyncio.sleep(0.2)
    u._dl_cycle_last = None
    assert u.busy is not None
    u._dl_local_last -= 10.0  # as if the cloud went away 10 s ago without its 0F
    assert u._dl_local and u.busy is None


async def test_hold_keeps_cloud_requests_queued_until_release():
    s, p, u = _fake(ack_wait=0.05, window=0.2)
    u.hold(True)
    s.on_cloud_request(A2_STATUS, 2)
    await asyncio.sleep(0.2)
    assert p.written == [] and s.acks() == [] and len(u._queue) == 1
    u.hold(False)
    assert p.written == [A2_STATUS]


async def test_hold_release_drops_requests_older_than_max_defer():
    s, p, u = _fake(ack_wait=0.05, window=0.2, max_defer=0.3)
    u.hold(True)
    s.on_cloud_request(A2_STATUS, 2)
    await asyncio.sleep(0.5)
    u.hold(False)
    await asyncio.sleep(0.1)
    assert p.written == [] and s.acks() == [] and not u._queue  # unacknowledged: the cloud resends


async def test_held_uplink_ignores_the_other_masters_download_and_forwards_nothing():
    s, p, u = _fake(ack_wait=0.05, window=0.2, unsolicited_types={0xA5})
    u.hold(True)
    for frame in (DL_3C, DL_3F, A5_STATUS, r35(0x0F)):
        p.on_panel_frame(frame)
    assert not u.stealth and s.bbas() == []
    assert u._last_host_ack_frame is not None  # HA still acks these: the quiet-line gate counts them
    u.hold(False)
    p.on_panel_frame(A5_STATUS)
    assert s.bbas() == [A5_STATUS]


async def test_foreign_download_keeps_the_download_cache():
    """Review loop 4: HA's own EPROM read (stealth) changes no setting, so the cache stays."""
    s, p, u = _fake(**_FOREIGN, download_cache_ttl=3600)
    await _real_cycle(s, p, (10, 12, 14))
    written = len(p.written)
    p.on_panel_frame(DL_3C)  # HA starts its own download
    assert u.stealth
    u.set_stealth(False, "test")
    s.on_cloud_request(DL_09, 20)
    await asyncio.sleep(1.2)  # the 3C is a frame HA acks: quiet_after_frame
    assert len(p.written) == written and u.download_cache_hits == 1


async def test_expire_download_cache_is_public():
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False,
                    never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    await _real_cycle(s, p, (10, 12, 14))
    u.expire_download_cache("a local client changed a setting")
    s.on_cloud_request(DL_09, 20)
    await asyncio.sleep(0.1)
    assert p.written[-1] == DL_09 and u.download_cache_hits == 0


# --- local_busy: HA's own command goes first (review F7) ------------------------------------------

async def test_cloud_arm_waits_while_ha_sends_a_command():
    busy = {"on": True}
    s, p, u = _fake(allow_arm=True, ack_wait=0.05, window=0.2, local_busy=lambda: busy["on"])
    s.on_cloud_request(ARM, 2)
    await asyncio.sleep(0.5)
    assert p.written == []
    busy["on"] = False
    await asyncio.sleep(0.3)
    assert p.written == [ARM]


async def test_cloud_read_does_not_wait_for_ha_commands():
    s, p, u = _fake(ack_wait=0.05, window=0.2, local_busy=lambda: True)
    s.on_cloud_request(A2_STATUS, 2)
    assert p.written == [A2_STATUS]


async def test_cloud_arm_behind_a_long_ha_command_is_dropped_after_max_defer():
    s, p, u = _fake(allow_arm=True, ack_wait=0.05, window=0.2, max_defer=0.5, local_busy=lambda: True)
    s.on_cloud_request(ARM, 2)
    await asyncio.sleep(1.0)
    assert p.written == [] and s.acks() == [] and not u._queue and u._gate_timer is None


@pytest.mark.parametrize("held", [False, True])
async def test_cache_expiry_inside_a_cached_cycle_keeps_the_rest_of_it_off_the_panel(held):
    """A local client expires the cache between the cloud's cached 09 and its 3E: the panel is not
    in download mode, so the 3E and the 0F must not be written to it."""
    s, p, u = _fake(ack_wait=0.05, window=0.3, allow_download=True, download_cache_ttl=60, auto_stealth=False,
                    never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES)
    await _real_cycle(s, p, (10, 12, 14))
    written = len(p.written)
    s.on_cloud_request(DL_09, 20)
    await asyncio.sleep(0.2)
    assert len(p.written) == written and u.download_cache_hits == 1  # from cache
    if held:
        u.hold(True)
    u.expire_download_cache("a local client used the panel")
    if held:
        u.hold(False)
    s.on_cloud_request(DL_3E, 22)
    await asyncio.sleep(1.2)
    s.on_cloud_request(DL_0F, 24)
    await asyncio.sleep(1.2)
    assert len(p.written) == written  # neither went to the panel
    assert 22 not in [a[1] for a in s.acks()]  # the 3E goes unanswered: this cycle fails, the cloud retries
    s.on_cloud_request(DL_09, 30)
    await asyncio.sleep(0.2)
    assert p.written[-1] == DL_09  # the next cycle asks the panel


async def test_a_late_reply_just_after_a_hold_is_not_taken_for_a_foreign_download():
    """Live 17 Dec 07:39: a local master's 3F arrived 1.2 s after its hold was released and the
    uplink went into stealth (cloud dropped for 105 s). Download frames in the grace after a
    hold belong to that master."""
    s, p, u = _fake(**_FOREIGN)
    u.hold(True)
    u.hold(False)
    p.on_panel_frame(DL_3F)
    assert not u.stealth and s.bbas() == []


async def test_a_foreign_download_after_the_hold_grace_still_triggers_stealth():
    s, p, u = _fake(**_FOREIGN)
    u.hold(True)
    u.hold(False)
    u._hold_grace_until -= 10.0  # the grace has passed
    p.on_panel_frame(DL_3F)
    assert u.stealth
