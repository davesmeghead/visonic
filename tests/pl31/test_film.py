"""Camera images the cloud asked for: F4 assembly in the bridge and the pir_film.php upload (SPEC 13, 13b, 13j).

All F4 data here is synthetic. The offsets and the whole-image CRC were checked against a real
capture (live-20261216-run11.log, zone 16 as BCD 0x16, images 01-03, CRC matched every time),
which is not committed because it is a real camera picture.
"""

import asyncio
import contextlib
import logging

import pytest

from pl31 import film
from pl31.arbiter import f4_crc16
from test_arbiter import AD_IMAGE, _fake

PANEL = "1A2B3C"
ZONE = 0x16  # zone 16 in BCD, as the F4-03 header carries it
UID = 0x0E
JPEG1 = b"\xff\xd8\xff\xdb" + bytes(range(200)) + b"\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xdb" + bytes(range(255, 55, -1)) * 2 + b"\xff\xd9"
WAV = b"RIFF\x24\x01\x00\x00WAVEfmt " + bytes(300)


def header(seq, image_id, data, *, last=False, total=0x0B, index=0, zone=ZONE, uid=UID, crc=None):
    """An F4-03 header frame as the panel sends it (layout from the live capture)."""
    crc = f4_crc16(data) if crc is None else crc
    size = len(data)
    body = bytes([0xF4, 0x03, 0x00, seq, 0x15, 0x00, zone, uid, image_id, 0x00, 0x00, index, 1 if last else 0,
                  size & 0xFF, size >> 8, total]) + crc + bytes.fromhex("05 07 00 00 ee 58 ff 01")
    return b"\x0d" + body + b"\x99\x99\x0a"  # per-frame checksum deliberately wrong: it is not used


def chunks(seq, data, n=64):
    """F4-05 data frames following a header sent with sequence seq."""
    out = []
    for i, off in enumerate(range(0, len(data), n)):
        part = data[off:off + n]
        s = (seq + 0x10 * (i + 1)) & 0xFF
        out.append(b"\x0d" + bytes([0xF4, 0x05, 0x00, s, len(part)]) + part + b"\x00\x00\x0a")
    return out


def image_frames(seq, image_id, data, **kw):
    return [header(seq, image_id, data, **kw), *chunks(seq, data)]


# ------------------------------------------------------------------ assembler


def test_assembler_rebuilds_an_image_from_header_and_data_chunks():
    a = film.F4Assembler()
    done = [f for fr in image_frames(0x10, 1, JPEG1) if (f := a.feed(fr))]
    assert len(done) == 1
    f = done[0]
    assert (f.zone_bcd, f.uid, f.image_id, f.last, f.total, f.data) == (ZONE, UID, 1, False, 0x0B, JPEG1)
    assert f.file_type == "image"


def test_assembler_marks_the_audio_clip():
    a = film.F4Assembler()
    done = [f for fr in image_frames(0x30, 0, WAV, last=True) if (f := a.feed(fr))]
    assert done[0].file_type == "audio" and done[0].last


def test_out_of_sequence_chunk_drops_the_image_and_a_resend_assembles():
    a = film.F4Assembler()
    frames = image_frames(0x10, 1, JPEG1)
    for fr in frames[:2] + frames[3:]:  # chunk 2 lost
        assert a.feed(fr) is None
    done = [f for fr in image_frames(0x50, 1, JPEG1) if (f := a.feed(fr))]
    assert [f.data for f in done] == [JPEG1]


def test_an_image_failing_its_header_crc_is_not_returned(caplog):
    a = film.F4Assembler()
    with caplog.at_level(logging.WARNING):
        assert not [f for fr in image_frames(0x10, 1, JPEG1, crc=b"\x00\x00") if a.feed(fr)]
    assert "crc" in caplog.text.lower()


def test_oversized_chunk_drops_the_image():
    a = film.F4Assembler()
    h = header(0x10, 1, JPEG1)
    big = b"\x0d" + bytes([0xF4, 0x05, 0x00, 0x20, 0xFF]) + bytes(255) + b"\x00\x00\x0a"
    assert a.feed(h) is None and a.feed(big) is None
    assert a.feed(chunks(0x10, JPEG1)[0]) is None  # nothing in progress any more


# ------------------------------------------------------------------ body format


def test_camera_is_the_bcd_zone_byte_in_decimal():
    assert film.camera_number(0x02) == 2
    assert film.camera_number(0x16) == 22  # zone 16: the BCD byte printed in decimal
    with pytest.raises(ValueError):
        film.camera_number(0x1A)


def test_film_body_matches_the_proven_format():
    body = film.film_body("1a2b3c", 0x16, 3, 11, JPEG1, "image")
    head = (
        "version: 0\r\nserial: 1A2B3C\r\ncamera: 22\r\ncameraTrigger: 0\r\nfilm: 0\r\nfile: 0\r\nindex: 3\r\n"
        "frameNum: 0\r\nframeRate: 0\r\nfileType: image\r\nfilmType: live\r\nfilesCount: 11\r\n"
        f"data: {len(JPEG1)}\r\n"
    ).encode()
    assert body == head + JPEG1 + b"\r\n"


# ------------------------------------------------------------------ uploader against a fake pir_film.php


class FakePirFilm:
    """Records each POST; answers with the next canned (status, text) or drops the connection."""

    def __init__(self, replies=None):
        self.requests = []
        self.replies = list(replies or [])
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    @property
    def port(self):
        return self.server.sockets[0].getsockname()[1]

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/scripts/pir_film.php"

    async def _handle(self, r, w):
        try:
            head = await r.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ":" in ln)}
            body = await r.readexactly(int(headers.get("content-length", "0")))
            self.requests.append((lines[0], headers, body))
            reply = self.replies.pop(0) if self.replies else (200, "0 OK")
            if reply == "drop":
                return
            status, text = reply
            data = text.encode()
            w.write(f"HTTP/1.1 {status} X\r\nContent-Type: text/xml\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
            await w.drain()
        finally:
            w.close()

    def fields(self, i):
        body = self.requests[i][2]
        head, _, _ = body.partition(b"data: ")
        return dict(ln.split(": ", 1) for ln in head.decode().split("\r\n") if ln)

    def close(self):
        self.server.close()


@pytest.mark.asyncio
async def test_uploader_posts_each_file_with_index_and_files_count(caplog):
    srv = await FakePirFilm().start()
    up = film.FilmUploader(srv.url, PANEL, retry_delay=0)
    try:
        with caplog.at_level(logging.INFO):
            result = await up.upload(ZONE, [("image", JPEG1), ("image", JPEG2), ("audio", WAV)])
        assert result == ["0 OK"] * 3
        assert len(srv.requests) == 3
        line, headers, body = srv.requests[0]
        assert line == "POST /scripts/pir_film.php HTTP/1.1"
        assert headers["user-agent"] == "GPRS modem"
        assert headers["content-type"] == "binary/octet-stream"
        assert headers["host"] == f"127.0.0.1:{srv.port}"
        assert "expect" not in headers
        assert body == film.film_body(PANEL, ZONE, 0, 3, JPEG1, "image")
        assert [srv.fields(i)["index"] for i in range(3)] == ["0", "1", "2"]
        assert {srv.fields(i)["filesCount"] for i in range(3)} == {"3"}
        assert [srv.fields(i)["fileType"] for i in range(3)] == ["image", "image", "audio"]
        assert srv.requests[2][2].endswith(WAV + b"\r\n")
        assert PANEL not in caplog.text and PANEL.lower() not in caplog.text
        assert "3 of 3" in caplog.text
    finally:
        await up.stop()
        srv.close()


@pytest.mark.asyncio
async def test_uploader_retries_a_failed_post_once():
    srv = await FakePirFilm(["drop", (500, "oops"), (200, "0 OK")]).start()
    up = film.FilmUploader(srv.url, PANEL, retry_delay=0)
    try:
        result = await up.upload(ZONE, [("image", JPEG1), ("image", JPEG2)])
        # file 0: dropped then 500 -> given up after one retry, and the film stops there
        assert result == [None]
        assert len(srv.requests) == 2
    finally:
        await up.stop()
        srv.close()


@pytest.mark.asyncio
async def test_uploader_retry_succeeds():
    srv = await FakePirFilm([(502, "bad gateway")]).start()
    up = film.FilmUploader(srv.url, PANEL, retry_delay=0)
    try:
        assert await up.upload(ZONE, [("image", JPEG1)]) == ["0 OK"]
        assert len(srv.requests) == 2 and srv.fields(1)["index"] == "0"
    finally:
        await up.stop()
        srv.close()


@pytest.mark.asyncio
async def test_uploader_stops_the_film_on_no_open_task(caplog):
    srv = await FakePirFilm([(200, "4 Couldn't store data")]).start()
    up = film.FilmUploader(srv.url, PANEL, retry_delay=0)
    try:
        with caplog.at_level(logging.INFO):
            assert await up.upload(ZONE, [("image", JPEG1), ("image", JPEG2)]) == ["4 Couldn't store data"]
        assert len(srv.requests) == 1
        assert "Couldn't store data" in caplog.text
    finally:
        await up.stop()
        srv.close()


@pytest.mark.asyncio
async def test_submit_runs_in_the_background_and_stop_cancels():
    srv = await FakePirFilm().start()
    up = film.FilmUploader(srv.url, PANEL, retry_delay=0)
    try:
        task = up.submit(ZONE, [("image", JPEG1)])
        assert isinstance(task, asyncio.Task)
        await asyncio.wait_for(task, 5)
        assert len(srv.requests) == 1
        hang = await asyncio.start_server(lambda r, w: asyncio.sleep(30), "127.0.0.1", 0)  # never answers
        slow = film.FilmUploader(f"http://127.0.0.1:{hang.sockets[0].getsockname()[1]}/scripts/pir_film.php", PANEL, timeout=30)
        t2 = slow.submit(ZONE, [("image", JPEG1)])
        await asyncio.sleep(0.1)
        await slow.stop()
        assert t2.done()
        hang.close()
    finally:
        await up.stop()
        srv.close()


@pytest.mark.asyncio
async def test_submit_never_raises():
    up = film.FilmUploader("http://127.0.0.1:1/scripts/pir_film.php", PANEL, retry_delay=0, timeout=1)
    task = up.submit(0x1A, [("image", JPEG1)])  # not a BCD zone: refused, logged, no exception
    if task is not None:
        await asyncio.wait_for(task, 5)
    await up.stop()


# ------------------------------------------------------------------ in the arbiter


class FakeUploader:
    def __init__(self, fail=False):
        self.films = []
        self.fail = fail

    def submit(self, zone_bcd, files):
        if self.fail:
            raise RuntimeError("boom")
        self.films.append((zone_bcd, files))


def _capture_frames():
    return (
        image_frames(0x10, 1, JPEG1, total=0xFF)
        + image_frames(0x40, 1, JPEG1)  # a resend of image 1: must not become a second file
        + image_frames(0x80, 2, JPEG2, index=1)
        + image_frames(0xC0, 0, WAV, last=True, index=2)
    )


async def _cloud_capture(frames, **kw):
    up = kw.pop("uploader", FakeUploader())
    s, p, u = _fake(ack_wait=0.05, window=0.1, film_uploader=up, **kw)
    s.on_cloud_request(AD_IMAGE, 2)
    await asyncio.sleep(0.3)
    for f in frames:
        p.on_panel_frame(f)
    await asyncio.sleep(0.3)
    return s, p, u, up


@pytest.mark.asyncio
async def test_cloud_capture_is_uploaded_when_the_last_file_arrives():
    s, p, u, up = await _cloud_capture(_capture_frames())
    assert up.films == [(ZONE, [("image", JPEG1), ("image", JPEG2), ("audio", WAV)])]
    assert not any(b[1] == 0xF4 for b in s.bbas())  # raw F4 never goes to the cloud (DUH)
    assert u.images_acked == 4  # acks unchanged: every finished image, resends included


@pytest.mark.asyncio
async def test_a_resent_last_file_does_not_start_a_second_film():
    frames = _capture_frames() + image_frames(0x20, 0, WAV, last=True, index=2)
    s, p, u, up = await _cloud_capture(frames)
    assert up.films == [(ZONE, [("image", JPEG1), ("image", JPEG2), ("audio", WAV)])]


@pytest.mark.asyncio
async def test_same_uid_after_the_window_closed_is_a_new_film(monkeypatch):
    from pl31 import arbiter

    monkeypatch.setattr(arbiter, "IMAGE_GAP", 0.3)
    s, p, u, up = await _cloud_capture(_capture_frames())
    await asyncio.sleep(0.4)
    s.on_cloud_request(AD_IMAGE, 3)
    await asyncio.sleep(0.3)
    for f in image_frames(0x10, 0, WAV, last=True):
        p.on_panel_frame(f)
    assert len(up.films) == 2 and up.films[1] == (ZONE, [("audio", WAV)])


@pytest.mark.asyncio
async def test_two_films_are_uploaded_one_after_the_other():
    srv = await FakePirFilm().start()
    up = film.FilmUploader(srv.url, PANEL, retry_delay=0)
    try:
        t1 = up.submit(ZONE, [("image", JPEG1), ("audio", WAV)])
        t2 = up.submit(0x02, [("image", JPEG2), ("audio", WAV)])
        await asyncio.wait_for(asyncio.gather(t1, t2), 5)
        assert [srv.fields(i)["camera"] for i in range(4)] == ["22", "22", "2", "2"]
    finally:
        await up.stop()
        srv.close()


@pytest.mark.asyncio
async def test_partial_capture_is_uploaded_when_the_image_window_closes(monkeypatch):
    from pl31 import arbiter

    monkeypatch.setattr(arbiter, "IMAGE_GAP", 0.6)
    s, p, u, up = await _cloud_capture(image_frames(0x10, 1, JPEG1) + image_frames(0x40, 2, JPEG2))
    assert up.films == []
    await asyncio.sleep(0.6)
    assert up.films == [(ZONE, [("image", JPEG1), ("image", JPEG2)])]


@pytest.mark.asyncio
async def test_a_new_capture_uid_closes_the_previous_one():
    frames = image_frames(0x10, 1, JPEG1) + image_frames(0x40, 1, JPEG2, uid=UID + 1)
    s, p, u, up = await _cloud_capture(frames)
    assert up.films == [(ZONE, [("image", JPEG1)])]


@pytest.mark.asyncio
async def test_images_ha_asked_for_are_not_uploaded():
    up = FakeUploader()
    s, p, u = _fake(ack_wait=0.05, window=0.1, film_uploader=up)
    for f in _capture_frames():
        p.on_panel_frame(f)
    await asyncio.sleep(0.3)
    assert up.films == [] and s.bbas() == []


@pytest.mark.asyncio
async def test_no_upload_when_images_are_off():
    up = FakeUploader()
    await _cloud_capture(_capture_frames(), uploader=up, forward_images=False)
    assert up.films == []


@pytest.mark.asyncio
async def test_a_failing_uploader_never_reaches_the_arbiter(caplog):
    with caplog.at_level(logging.ERROR):
        s, p, u, up = await _cloud_capture(_capture_frames(), uploader=FakeUploader(fail=True))
    assert u.images_acked == 4
    assert "boom" in caplog.text


@pytest.mark.asyncio
async def test_end_to_end_arbiter_to_fake_pir_film():
    srv = await FakePirFilm().start()
    up = film.FilmUploader(srv.url, PANEL, retry_delay=0)
    try:
        await _cloud_capture(_capture_frames(), uploader=up)
        for _ in range(50):
            if len(srv.requests) == 3:
                break
            await asyncio.sleep(0.05)
        assert [srv.fields(i)["fileType"] for i in range(3)] == ["image", "image", "audio"]
        assert {srv.fields(i)["camera"] for i in range(3)} == {"22"}
        assert srv.requests[1][2].endswith(JPEG2 + b"\r\n")
    finally:
        with contextlib.suppress(Exception):
            await up.stop()
        srv.close()


# ------------------------------------------------------------------ Home Assistant wiring


from test_cloud_uplink import _entry, _options, _reset, _servers, cu, FakeHass  # noqa: E402,F401  fixtures


@pytest.mark.asyncio
async def test_film_url_comes_from_the_cloud_host(cu):
    assert cu.FILM_URL.format(host="visonic.tycomonitor.com") == "https://visonic.tycomonitor.com:8443/scripts/pir_film.php"


@pytest.mark.asyncio
@pytest.mark.parametrize("images", [True, False])
async def test_uplink_uploads_only_with_the_images_option(cu, monkeypatch, images):
    monkeypatch.setattr(cu, "KEEPALIVE_URL", "http://{host}:9/scripts/update.php")
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    opts = _options(cu, cloud_port, **{cu.CONF_CLOUD_UPLINK_IMAGES: images})
    up = cu.VisonicCloudUplink(FakeHass(), _entry(esp_port, opts), "x")
    try:
        assert await up.async_start()
        film_up = up._film
        if images:
            assert film_up is not None and up._uplink._film is not None
            assert film_up.url == "https://127.0.0.1:8443/scripts/pir_film.php"
            assert film_up.panel_id == PANEL
        else:
            assert film_up is None and up._uplink._film is None
        await up.async_stop()
        assert up._film is None
        if images:
            assert film_up.submit(ZONE, [("image", JPEG1)]) is None  # stopped: no late uploads
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()
