"""SIA DC-09 (ANSI/SIA DC-09-2013) AES encryption for PL3.1 frames.

Section 5.4 of the standard, applied to Visonic's VIS-* frames:

* an encrypted frame marks its id token with '*' ("*VIS-BBA", "*VIS-ACK", "*ACK");
* everything after the opening '[' up to the final CR is encrypted: the pad, the '|' that ends
  the pad, the data, the closing ']' and the 20 character GMT timestamp "_HH:MM:SS,MM-DD-YYYY";
* the pad is pseudo-random bytes, never '|', '[' or ']', sized so the encrypted region is a
  multiple of 16 bytes (16 pad bytes when it already is);
* AES-CBC, zero IV, a 128, 192 or 256 bit key shared with the receiver;
* the ciphertext goes on the wire as hex ASCII, and the CRC and LEN cover the hex text.

Further rules this module follows:

* the '*' goes straight after the opening '"' and before the id token;
* the timestamp field order is the standard's HH:MM:SS,MM-DD-YYYY;
* the ciphertext is sent as upper case hex and decoded in either case;
* AES-128 (32 hex digits) is the default key size; 48 and 64 digits are accepted too.

The standard's worked example (Annex B.4) sends lower case hex (its CRC only verifies that way),
so seal() can produce lower case for that test.

UNTESTED against Visonic: whether the receiver accepts encrypted VIS-* frames for a panel, and
with which key, is unknown. It can only work if the receiver holds the same key.

The AES primitive comes from the 'cryptography' package (a Home Assistant core dependency),
imported only when a cipher is created, so nothing here needs it while encryption is off.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
import re

TIMESTAMP_LEN = 20
BLOCK = 16
KEY_HEX_LENGTHS = (32, 48, 64)
PAD_END = 0x7C  # '|'
PAD_FORBIDDEN = frozenset({0x7C, 0x5B, 0x5D})  # '|', '[' and ']'
# DC-09 5.5.1.9: a receiver rejects more than 20 s ahead or 40 s behind its own clock.
SKEW_AHEAD = 20.0
SKEW_BEHIND = 40.0

_TS_RE = re.compile(rb"_(\d\d):(\d\d):(\d\d),(\d\d)-(\d\d)-(\d{4})")
_HEX_RE = re.compile(r"[0-9A-Fa-f]*")


class Dc09Error(ValueError):
    """An encrypted frame that cannot be decrypted or is malformed."""


def key_error(text: str | None) -> str | None:
    """Why a hex key is unusable, or None when it is a valid 128, 192 or 256 bit key."""
    value = "".join((text or "").split())
    if not value:
        return "missing"
    if not _HEX_RE.fullmatch(value):
        return "not hex"
    if len(value) not in KEY_HEX_LENGTHS:
        return "wrong length"
    return None


def parse_key(text: str) -> bytes:
    """Hex key (whitespace ignored) to bytes. Raises ValueError without echoing the key."""
    err = key_error(text)
    if err is not None:
        raise ValueError(f"AES key is invalid ({err}): 32, 48 or 64 hex digits are needed")
    return bytes.fromhex("".join(text.split()))


def format_timestamp(when: datetime) -> bytes:
    """DC-09 timestamp, GMT: b"_HH:MM:SS,MM-DD-YYYY"."""
    when = when.astimezone(UTC)
    return when.strftime("_%H:%M:%S,%m-%d-%Y").encode("ascii")


def parse_timestamp(text: bytes | bytearray | str) -> datetime | None:
    """A DC-09 timestamp (exactly 20 characters) as an aware UTC datetime, or None."""
    if isinstance(text, str):
        text = text.encode("ascii", errors="replace")
    m = _TS_RE.fullmatch(bytes(text))
    if not m:
        return None
    hh, mi, ss, mo, dd, yyyy = (int(g) for g in m.groups())
    try:
        return datetime(yyyy, mo, dd, hh, mi, ss, tzinfo=UTC)
    except ValueError:
        return None


def skew_ok(stamp: datetime, now: datetime) -> bool:
    """True when a timestamp is inside the DC-09 window (+20/-40 s) of now."""
    diff = (stamp - now).total_seconds()
    return -SKEW_BEHIND <= diff <= SKEW_AHEAD


def make_pad(length: int, rand=os.urandom) -> bytes:
    """length pseudo-random pad bytes, none of them '|', '[' or ']'."""
    out = bytearray()
    while len(out) < length:
        out.extend(b for b in rand(length * 2) if b not in PAD_FORBIDDEN)
    return bytes(out[:length])


def pad_length(region_len: int) -> int:
    """Pad bytes needed in front of a region of region_len bytes ('|' onwards)."""
    return (-region_len) % BLOCK or BLOCK


class AesCbc:
    """AES-CBC with a zero IV, as DC-09 5.4.6 requires. Never logs or exposes the key."""

    def __init__(self, key: bytes) -> None:
        if len(key) * 2 not in KEY_HEX_LENGTHS:
            raise ValueError("AES key must be 16, 24 or 32 bytes")
        from cryptography.hazmat.primitives.ciphers import (  # noqa: PLC0415  only when encryption is on
            Cipher,
            algorithms,
            modes,
        )

        self._cipher = Cipher(algorithms.AES(key), modes.CBC(bytes(BLOCK)))

    def __repr__(self) -> str:
        return "AesCbc(<key hidden>)"

    def encrypt(self, data: bytes) -> bytes:
        if len(data) % BLOCK:
            raise ValueError("plaintext is not a whole number of blocks")
        enc = self._cipher.encryptor()
        return enc.update(data) + enc.finalize()

    def decrypt(self, data: bytes) -> bytes:
        if len(data) % BLOCK:
            raise Dc09Error("ciphertext is not a whole number of blocks")
        dec = self._cipher.decryptor()
        return dec.update(data) + dec.finalize()


def seal(cipher, data: bytes, timestamp: bytes, rand=os.urandom, upper: bool = True) -> bytes:
    """Hex text for the encrypted region: pad | data ] timestamp (DC-09 5.4.3 to 5.4.7).

    Upper case hex by default; upper=False gives the standard's B.4 example.
    """
    if len(timestamp) != TIMESTAMP_LEN:
        raise ValueError("timestamp must be 20 characters")
    region = b"|" + bytes(data) + b"]" + bytes(timestamp)
    plain = make_pad(pad_length(len(region)), rand) + region
    text = cipher.encrypt(plain).hex()
    return (text.upper() if upper else text).encode("ascii")


def unseal(cipher, text: bytes | bytearray) -> tuple[bytes, bytes]:
    """Decrypt hex text from after '['; returns (data, timestamp).

    The data is read from the end (the timestamp is the last 20 bytes, ']' comes before it), since
    a binary panel payload can itself hold ']' or '|'. The pad ends at the first '|', which the pad
    never contains. An encrypted ACK may carry only a pad: its data is then empty.
    """
    text = bytes(text).strip()
    if not text or len(text) % 2:
        raise Dc09Error("encrypted region is not whole hex bytes")
    try:
        raw = bytes.fromhex(text.decode("ascii"))
    except (UnicodeDecodeError, ValueError) as ex:
        raise Dc09Error("encrypted region is not hex") from ex
    plain = cipher.decrypt(raw)
    if len(plain) < TIMESTAMP_LEN + 1:
        raise Dc09Error("decrypted region too short")
    stamp = plain[-TIMESTAMP_LEN:]
    if parse_timestamp(stamp) is None:
        raise Dc09Error("no valid timestamp (wrong key?)")
    if plain[-TIMESTAMP_LEN - 1] != 0x5D:
        raise Dc09Error("no ']' before the timestamp (wrong key?)")
    body = plain[: -TIMESTAMP_LEN - 1]
    bar = body.find(PAD_END)
    return (body[bar + 1 :] if bar >= 0 else b""), stamp


def now_utc(offset: float = 0.0) -> datetime:
    """Current GMT, corrected by a receiver clock offset in seconds."""
    return datetime.now(UTC) + timedelta(seconds=offset)
