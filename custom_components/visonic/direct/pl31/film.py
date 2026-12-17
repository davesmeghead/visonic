"""Camera images the cloud asked for: rebuild them from the panel's F4 frames and upload them (SPEC 13, 13b, 13j).

The cloud rejects raw F4 frames on the 5001 session (DUH), so the bridge never forwards them. A real
PowerLink 3.1 instead POSTs each file of the capture to https://<cloud host>:8443/scripts/pir_film.php,
one request per file, and this does the same.

F4 layout (full frame, 0d included; the same as pyvisonic _handle_msgtype_F4, checked on a live capture):
  f4 03 header: [4] sequence, [7] zone (BCD), [8] capture uid, [9] image id (0 = the audio clip),
                [13] last file of the capture, [14..15] size (little endian), [16] total files
                (ff in the first header of a capture, then the real count, 0b), [17..18] CRC-16 of the
                whole file, low byte first.
  f4 05 data:   [4] sequence (header sequence + 0x10 per chunk), [5] length, payload at [6:6+length].
The per-frame checksums are not usable (pyvisonic: 46 of 205 chunks fail theirs on a clean wire), so
frames are taken as they come and the header CRC over the finished file is the one integrity check.

A capture is up to 10 JPEGs then one RIFF/WAVE clip (image id 0, the last file), so MCV cameras do
send audio, and the real module uploads it with the pictures (fileType audio).

filesCount: the upload waits for the end of the capture (the last file, a new capture on the same
zone, or the image window closing), then posts every good file with index 0..N-1 and filesCount N,
N being the files actually rebuilt. This matches the proven upload (10 images + 1 audio, filesCount
11, all posted after the capture) and stays right when an image is lost or fails its CRC, where the
header total (11) would leave the server waiting for a file that never comes.

Plain asyncio streams, no threads, stdlib only: nothing here blocks the event loop or raises into
the arbiter.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import logging
import ssl
import urllib.parse

from .codec import mask_panel_id
from .keepalive import _read_reply, _unverified_context

log = logging.getLogger(__name__)

AUDIO_IMAGE_ID = 0
TOTAL_UNKNOWN = 0xFF
# pir_film.php answers that mean the rest of this film cannot be stored either
FATAL_REPLIES = ("4", "5", "6")


def f4_crc16(body: bytes) -> bytes:
    """CRC-16/CCITT (poly 0x1021, init 0), low byte first: the F4 checksum (pyvisonic f4_crc16)."""
    crc = 0
    for by in body:
        crc ^= by << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return bytes([crc & 0xFF, crc >> 8])


@dataclass
class FilmFile:
    """One rebuilt file of a capture."""

    zone_bcd: int
    uid: int
    image_id: int
    last: bool
    total: int
    data: bytes

    @property
    def file_type(self) -> str:
        return "audio" if self.image_id == AUDIO_IMAGE_ID or self.data[:4] == b"RIFF" else "image"


class F4Assembler:
    """Rebuild files from F4-03 headers and F4-05 data chunks (pyvisonic AlImageManager rules).

    A chunk out of sequence, or one that would overrun the declared size, drops the image: the
    panel resends whole images from a fresh header, never single chunks. A finished file whose
    CRC does not match its header is dropped too.
    """

    def __init__(self) -> None:
        self._cur: dict | None = None

    def feed(self, frame: bytes) -> FilmFile | None:
        """Take one F4 frame; return the file it completed, else None."""
        if len(frame) < 6 or frame[1] != 0xF4:
            return None
        sub = frame[2]
        if sub == 0x03:
            if len(frame) < 19:
                return None
            if self._cur is not None and self._cur["buf"]:
                log.info("[film] image %02x incomplete (%d of %d bytes) when the next header came", self._cur["id"], len(self._cur["buf"]), self._cur["size"])
            self._cur = {
                "zone": frame[7], "uid": frame[8], "id": frame[9], "last": frame[13] == 1,
                "size": frame[14] | (frame[15] << 8), "total": frame[16], "crc": bytes(frame[17:19]),
                "next": (frame[4] + 0x10) & 0xFF, "buf": bytearray(),
            }
            return None
        if sub != 0x05 or self._cur is None:
            return None
        cur, seq, length = self._cur, frame[4], frame[5]
        part = frame[6:6 + length]
        if seq != cur["next"] or len(part) != length or len(cur["buf"]) + length > cur["size"]:
            log.info("[film] image %02x dropped: chunk %02x out of sequence or too long (want %02x)", cur["id"], seq, cur["next"])
            self._cur = None
            return None
        cur["buf"] += part
        cur["next"] = (seq + 0x10) & 0xFF
        if len(cur["buf"]) < cur["size"]:
            return None
        self._cur = None
        data = bytes(cur["buf"])
        if f4_crc16(data) != cur["crc"]:
            log.warning("[film] image %02x (zone %02x) failed its CRC, not uploaded", cur["id"], cur["zone"])
            return None
        return FilmFile(cur["zone"], cur["uid"], cur["id"], cur["last"], cur["total"], data)

    def reset(self) -> None:
        self._cur = None


def camera_number(zone_bcd: int) -> int:
    """The 'camera' field: the header's BCD zone byte printed in decimal.

    Zone 16 is 0x16 in the header and goes as 'camera: 22', the form the cloud expects.
    """
    if zone_bcd >> 4 > 9 or zone_bcd & 0x0F > 9:
        raise ValueError(f"zone byte {zone_bcd:02x} is not BCD")
    return zone_bcd


def film_body(serial: str, zone_bcd: int, index: int, count: int, data: bytes, file_type: str, film_type: str = "live") -> bytes:
    """One pir_film.php request body (SPEC 13j, visonic-pl31/tools/mock/upload.sh)."""
    head = (
        f"version: 0\r\nserial: {serial.upper()}\r\ncamera: {camera_number(zone_bcd)}\r\ncameraTrigger: 0\r\n"
        f"film: 0\r\nfile: 0\r\nindex: {index}\r\nframeNum: 0\r\nframeRate: 0\r\n"
        f"fileType: {file_type}\r\nfilmType: {film_type}\r\nfilesCount: {count}\r\ndata: {len(data)}\r\n"
    )
    return head.encode("ascii") + data + b"\r\n"


class FilmCollector:
    """Gather the files of the cloud's capture and hand each finished capture to submit()."""

    def __init__(self, submit: Callable[[int, list[tuple[str, bytes]]], object]) -> None:
        self._submit = submit
        self._asm = F4Assembler()
        self._key: tuple[int, int] | None = None
        self._files: dict[int, FilmFile] = {}
        # captures already handed over: the panel may resend their files (even the last one), and a
        # resend must not start a second film that closes the first one's task early
        self._done: set[tuple[int, int]] = set()
        self.films = 0

    def feed(self, frame: bytes) -> None:
        if len(frame) >= 19 and frame[2] == 0x03 and self._key is not None and (frame[7], frame[8]) != self._key:
            self.flush("a new capture started")
        done = self._asm.feed(frame)
        if done is None:
            return
        if (done.zone_bcd, done.uid) in self._done:
            log.debug("[film] resend of image %02x from a capture already uploaded, ignored", done.image_id)
            return
        self._key = (done.zone_bcd, done.uid)
        self._files[done.image_id] = done  # a resend replaces the earlier copy
        total = done.total if done.total != TOTAL_UNKNOWN else None
        if done.last or (total is not None and len(self._files) >= total):
            self.flush("last file received")

    def forget(self) -> None:
        """The image window closed: a capture uid seen later is a new capture."""
        self._done.clear()

    def flush(self, why: str) -> None:
        """End the capture: submit what was rebuilt (pictures by id, the audio clip last)."""
        files, key = self._files, self._key
        self._files, self._key = {}, None
        self._asm.reset()
        if not files or key is None:
            return
        self._done.add(key)
        ordered = sorted(files.values(), key=lambda f: (f.file_type == "audio", f.image_id))
        payload = [(f.file_type, f.data) for f in ordered]
        self.films += 1
        log.info("[film] camera capture zone %02x uid %02x ended (%s): %d file(s) to upload", key[0], key[1], why, len(payload))
        try:
            self._submit(key[0], payload)
        except Exception:  # noqa: BLE001  an upload problem must never reach the arbiter
            log.exception("[film] could not start the upload")


class FilmUploader:
    """POST a capture's files to pir_film.php in the background. Never raises out of submit()."""

    def __init__(
        self,
        url: str,
        panel_id: str,
        *,
        verify_ssl: bool = False,
        timeout: float = 20.0,
        retry_delay: float = 2.0,
        film_type: str = "live",
    ) -> None:
        self.url = url
        self.panel_id = str(panel_id).upper()
        # The server's certificate does not match its IP: the real module (and curl -k) do not verify it.
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.retry_delay = retry_delay
        self.film_type = film_type
        self.uploaded = 0
        self.failed = 0
        self._tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()  # one film at a time: two films must never interleave
        self._closed = False
        self._ctx: ssl.SSLContext | None = None
        parsed = urllib.parse.urlsplit(url)
        self._https = parsed.scheme == "https"
        self._host = parsed.hostname or ""
        self._port = parsed.port or (443 if self._https else 80)
        self._path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        host_header = f"[{self._host}]" if ":" in self._host else self._host
        # curl's default Host (host:port). "Host: www.visonic.com" lands on nginx's default vhost: 405.
        self._host_header = host_header if parsed.port is None else f"{host_header}:{parsed.port}"

    def _mask(self, text: str) -> str:
        masked = mask_panel_id(self.panel_id)
        return text.replace(self.panel_id, masked).replace(self.panel_id.lower(), masked)

    async def _ssl_context(self) -> ssl.SSLContext | None:
        if not self._https:
            return None
        if self._ctx is None:
            if self.verify_ssl:
                self._ctx = await asyncio.get_running_loop().run_in_executor(None, ssl.create_default_context)
            else:
                self._ctx = _unverified_context()
        return self._ctx

    async def _post(self, body: bytes) -> str:
        ctx = await self._ssl_context()
        reader, writer = await asyncio.open_connection(self._host, self._port, ssl=ctx)
        try:
            request = (
                f"POST {self._path} HTTP/1.1\r\n"
                f"Host: {self._host_header}\r\n"
                "User-Agent: GPRS modem\r\n"
                "Accept: */*\r\n"
                "Content-Type: binary/octet-stream\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + body
            writer.write(request)
            await writer.drain()
            status, data = await _read_reply(reader)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 1.0)
        if status != 200:
            raise ValueError(f"HTTP {status}")
        return data.decode("utf-8", errors="replace").strip()

    async def _post_with_retry(self, body: bytes, what: str) -> str | None:
        for attempt in (1, 2):
            try:
                return await asyncio.wait_for(self._post(body), self.timeout)
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # noqa: BLE001
                why = self._mask(f"{type(ex).__name__}: {ex}" if str(ex) else type(ex).__name__)
                if attempt == 1:
                    log.info("[film] %s failed (%s), retrying once", what, why)
                    await asyncio.sleep(self.retry_delay)
                else:
                    log.warning("[film] %s failed again (%s)", what, why)
        return None

    async def upload(self, zone_bcd: int, files: list[tuple[str, bytes]]) -> list[str | None]:
        """Post every file in order; the replies so far. Stops at a file that cannot be stored."""
        n, replies = len(files), []
        panel = mask_panel_id(self.panel_id)
        for i, (file_type, data) in enumerate(files):
            body = film_body(self.panel_id, zone_bcd, i, n, data, file_type, self.film_type)
            reply = await self._post_with_retry(body, f"pir_film.php upload of file {i} ({file_type}, {len(data)} B)")
            replies.append(reply)
            if reply is None or reply.split(" ", 1)[0] in FATAL_REPLIES:
                break
        ok = sum(1 for r in replies if r == "0 OK")
        self.uploaded += ok
        self.failed += n - ok
        shown = "; ".join(sorted({self._mask(r or "no reply") for r in replies}))
        level = logging.INFO if ok == n else logging.WARNING
        log.log(level, "[film] panel %s camera zone %02x: %d of %d file(s) uploaded to the cloud (%s)", panel, zone_bcd, ok, n, shown)
        return replies

    async def _run(self, zone_bcd: int, files: list[tuple[str, bytes]]) -> None:
        try:
            async with self._lock:
                await self.upload(zone_bcd, files)
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # noqa: BLE001  never raise out of a background upload
            log.warning("[film] upload for zone %02x failed: %s", zone_bcd, self._mask(str(ex)))

    def submit(self, zone_bcd: int, files: list[tuple[str, bytes]]) -> asyncio.Task | None:
        """Start the upload of one capture in the background."""
        if self._closed:
            log.info("[film] uploader stopped, not uploading the capture for zone %02x", zone_bcd)
            return None
        try:
            camera_number(zone_bcd)
            task = asyncio.get_running_loop().create_task(self._run(zone_bcd, list(files)), name="pl31-film-upload")
        except Exception as ex:  # noqa: BLE001
            log.warning("[film] not uploading the capture for zone %02x: %s", zone_bcd, ex)
            return None
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop(self) -> None:
        self._closed = True
        tasks, self._tasks = list(self._tasks), set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
