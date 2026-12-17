"""Per-panel settings map: where each panel setting lives in the EEPROM and how to read it.

The map is a JSON file in ``maps/`` named ``pmax_<panel type>_<revision>.json``: a description
of the panel's settings, one entry per setting, with its EEPROM address, width, type, options
and menu path. One JSON object:

    {"panel_type": 8, "revision": 63, "source": "...", "title": "...",
     "settings": [ {...}, ... ],            in menu order
     "rf_classes": {"45": {"prefix": "104", "name": "Contact Vanish"}, ...},   zones
     "rf_classes_by_kind": {"zone": {...}, "keyfob": {...}, ...}}

    setting = {"key", "label", "path": [table names], "type", "addr", "bits", "bitoff",
               "options": {"<num>": "<label>"} | null, "min", "max", "default" (string | null),
               "show": bool, "sensitive": bool, "show_if": [[key, int], ...],
               "base", "device": {"kind", "number"} | null, "rf_class_addr": int | null}

``addr`` is a byte address in the panel EEPROM, ``bits`` a size in bits and ``bitoff`` the bit
offset of the field inside the byte(s) at ``addr`` (bit 0 = least significant).

Rules behind the fields:

* keys may carry stray whitespace (``"EE_KEYPAD_RFID+<n> "``, ``"EE_DET_TEMP_FREEZER <n>"``);
  ``get()`` tolerates lookups without it. Keys are not unique (``EE_BS8243_ABORT_TIME`` and
  ``EE_BS8243_ALARM_CANCEL_TIME`` occur twice), so "settings" is a list, never a dict.
* ``device`` comes from the menu path: the first table name that names a device ("Zone No. 13",
  "Keyfob Params 2", "User Description 2", ...) gives its kind and 1-based number; child tables
  inherit it.
* ``base`` is the key without its per-device part, so (kind, number, base) names one setting:
  EE_ZONE_TYPE+12 -> EE_ZONE_TYPE, PP_USER_CODE_2 -> PP_USER_CODE. Settings without a device
  keep base == key (stripped). Should one device have two different fields with the same base,
  the later ones get ``#2``, ``#3`` appended.
* ``sensitive`` is true for CODE, CODE_HEX, PIN and ACCOUNT, and for a free-form setting whose
  key or label names a secret (code, password, key, ...). When unsure a setting is flagged.
* ``rf_classes_by_kind`` maps class byte -> 3 digit enrolment prefix and subtype name per device
  kind (class bytes collide across kinds, so they are never merged); "rf_classes" is the zone
  table. An entry without a three digit prefix gets prefix null.

Maps for many panel versions: bases and overlays
------------------------------------------------
A map file is either a full map (it has ``settings``) or an overlay on another map file of the
same directory (it has ``extends`` and no ``settings``)::

    {"extends": "base_8", "panel_type": 8, "revision": 150, "source": "...", "title": "...",
     "remove": [id, ...],                     settings of the parent to leave out
     "change": [[[id, ...], {field: value, ...}], ...],   fields to replace in those settings
     "add": [[index, [setting, ...]], ...],   settings to insert, at that index of the result
     ...}                                     any other key replaces the parent's (rf_classes)

``extends`` is a bare name (``[a-z0-9_]``, no path): the parent is ``<name>.json`` or, for the
large full maps, ``<name>.json.gz``. A parent may itself be an overlay. Typically every panel
type has one full ``base_<type>.json.gz`` and each version is a small overlay on the base or on
a neighbouring version, whichever is smaller. ``id`` names a setting of the parent: its key, or
``key#2``, ``key#3`` for the second and later rows with the same key (see ``setting_ids``).
Removes and changes apply first and keep the parent's order; then the ``add`` blocks are
inserted in the order listed, each at its index in the result. A setting that moves is removed
and added again. An added setting may be written as a copy with some fields replaced:
``{"from": id, "addr": 1234}`` copies the parent's setting ``id``, ``{"from": -1, ...}`` the
setting just before it in the result.

Resolving happens once per map, in ``load`` / ``for_panel``, and the result is cached. The
chain is read with ``json`` only (nothing is evaluated), is at most 64 deep, and a loop, a
missing parent or a name that is not bare raises ``MapChainError``.

Standard library only: no Home Assistant, no pyvisonic, no imports from this package. Loading
reads a file, so call ``SettingsMap.load`` / ``for_panel`` from an executor when inside an event
loop. A loaded map is immutable and safe to share.

Encodings (``decode`` / ``encode``), with the evidence for each
---------------------------------------------------------------
Checked against a PowerMaster EEPROM image:

* BYTE, BITS         unsigned integer. BITS is ``bits`` wide at bit ``bitoff`` (bit 0 = least
                     significant) of the byte at ``addr``; writing is read-modify-write, so the
                     neighbouring bits are kept.
* CODE               BCD, two digits per byte in reading order: bytes 25 80 are the code "2580".
* CODE_HEX, ACCOUNT  hex digits in reading order: bytes 00 12 34 are the account "001234".
* TIME               two binary bytes, hour then minute: bytes 13 00 are "19:00".
* STRING             ASCII, padded with 0x00 to the full width (the empty default is all zero).
                     Encode keeps at least one 0x00, so the longest text is width - 1.
* RFID               little-endian unsigned integer (zone 1 of the image reads 27 1E 00 00).
                     Decode only: a device ID is written by the enrol command, never raw.

Not provable from that image, so handled conservatively:

* BYTES (16 bit)     little-endian, the same as RFID and as pyvisonic reads integers. The image
                     only holds FF FF for these, so the byte order is unverified.
* PHONE, PIN         decode returns the raw digits as lower-case hex in reading order, "f" for
                     an unused position (all the image holds). Digit order and padding of a real
                     number are unverified, so encode raises NotImplementedError.
* IP_STRING          six bytes read as twelve BCD digits "ddd.ddd.ddd.ddd". The image only holds
                     zeros, so this is inferred; encode raises NotImplementedError.

``decode`` never raises for a type listed above. ``encode`` raises ``NotImplementedError`` where
writing is not supported and ``ValueError`` for a value that is not acceptable.
"""

from __future__ import annotations

import gzip
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

__all__ = ["Device", "MapChainError", "Setting", "SettingsMap", "apply_overlay", "map_filename", "resolve_map", "setting_ids"]

_INT_TYPES = frozenset({"BYTE", "BITS", "BYTES", "RFID"})
_HEX_TYPES = frozenset({"CODE", "CODE_HEX", "ACCOUNT", "PIN", "PHONE"})
_NO_ENCODE = {
    "RFID": "RFID is the enrolled device ID; it is set by the enrol command, not by a raw write",
    "PHONE": "PHONE digit order and padding are not confirmed against a real panel",
    "PIN": "PIN digit order and padding are not confirmed against a real panel",
    "IP_STRING": "IP_STRING layout is inferred from an all-zero default and is not confirmed",
}
_KNOWN_TYPES = _INT_TYPES | _HEX_TYPES | {"STRING", "TIME", "IP_STRING"}
_INT_TEXT = re.compile(r"[+-]?(?:0[xX][0-9a-fA-F]+|\d+)")
_ORDINAL = re.compile(r"^\d+\s*\.(?:\s+|(?=\D))")  # "6. Perimeter", "12.Non-Alarm"; not "7.2V"
_SUFFIX = re.compile(r"[+_ ]\d+$")


def map_filename(panel_type: int, revision: int) -> str:
    """File name of the map for a panel, e.g. ``pmax_8_63.json``."""
    return f"pmax_{int(panel_type)}_{int(revision)}.json"


# ---------------------------------------------------------------- inheritance

_STEM = re.compile(r"[a-z0-9_]{1,64}")
_OVERLAY_KEYS = frozenset({"extends", "remove", "change", "add"})
_MAX_DEPTH = 64


class MapChainError(ValueError):
    """An overlay names a parent that is missing or not valid, or the chain loops."""


def setting_ids(rows: list[dict[str, Any]]) -> list[str]:
    """Stable identity of each setting row: its key, then ``key#2``, ``key#3`` for repeats."""
    seen: dict[str, int] = {}
    out: list[str] = []
    for row in rows:
        key = row["key"]
        n = seen[key] = seen.get(key, 0) + 1
        out.append(key if n == 1 else f"{key}#{n}")
    return out


def apply_overlay(parent: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """The full map an overlay describes, given its resolved parent. Neither input is changed.

    Order of work: ``remove`` and ``change`` name rows of the parent by ``setting_ids``; the
    remaining rows keep their order; then every ``add`` block is inserted at its index, in the
    order listed (indexes count rows of the result). Every other key of the overlay replaces
    the parent's.
    """
    rows = parent["settings"]
    index = {ident: n for n, ident in enumerate(setting_ids(rows))}

    def where(ident: Any) -> int:
        if not isinstance(ident, str) or ident not in index:
            raise MapChainError(f"overlay names a setting its parent does not have: {ident!r}")
        return index[ident]

    removed = {where(i) for i in overlay.get("remove") or ()}
    changed: dict[int, dict[str, Any]] = {}
    for group in overlay.get("change") or ():
        if not (isinstance(group, list) and len(group) == 2 and isinstance(group[0], list)):
            raise MapChainError("overlay 'change' entries are [[id, ...], {field: value}]")
        idents, fields = group
        if not isinstance(fields, dict) or "key" in fields:
            raise MapChainError("an overlay change must be an object without 'key'")
        for ident in idents:
            n = where(ident)
            changed[n] = {**changed.get(n, {}), **fields}
    if removed & changed.keys():
        raise MapChainError("overlay both removes and changes a setting")
    out = [({**row, **changed[n]} if n in changed else row) for n, row in enumerate(rows) if n not in removed]
    for block in overlay.get("add") or ():
        if not (isinstance(block, list) and len(block) == 2 and isinstance(block[0], int)):
            raise MapChainError("overlay 'add' entries are [index, [settings]]")
        at, new_rows = block
        if not (0 <= at <= len(out)) or not isinstance(new_rows, list):
            raise MapChainError(f"overlay 'add' index {at} is out of range")
        for offset, row in enumerate(new_rows):
            if not isinstance(row, dict):
                raise MapChainError("overlay 'add' rows must be objects")
            if "from" in row:
                # a copy of another setting with some fields replaced: of the parent's setting
                # with that id, or (-1) of the setting just before it in the result
                origin = row["from"]
                if origin == -1 and at + offset > 0:
                    model = out[at + offset - 1]
                elif isinstance(origin, str):
                    model = rows[where(origin)]
                else:
                    raise MapChainError(f"overlay 'from' must be a setting id or -1, got {origin!r}")
                row = {**model, **{k: v for k, v in row.items() if k != "from"}}
            if not isinstance(row.get("key"), str):
                raise MapChainError("overlay 'add' rows must be settings")
            out.insert(at + offset, row)
    result = {k: v for k, v in parent.items() if k != "settings"}
    result.update((k, v) for k, v in overlay.items() if k not in _OVERLAY_KEYS and k != "settings")
    result["settings"] = out
    return result


def _read_json(path: Path) -> Any:
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _parent_file(map_dir: Path, name: Any) -> Path:
    if not isinstance(name, str) or not _STEM.fullmatch(name):
        raise MapChainError(f"'extends' must be a bare map name, got {name!r}")
    for suffix in (".json", ".json.gz"):
        candidate = map_dir / f"{name}{suffix}"
        if candidate.is_file():
            return candidate
    raise MapChainError(f"parent map {name!r} is missing from {map_dir}")


def _resolve(path: Path) -> tuple[dict[str, Any], list[Path]]:
    """The full map in ``path`` and the files it was built from (the leaf first)."""
    chain = [path]
    docs = []
    current = path
    while True:
        data = _read_json(current)
        if not isinstance(data, dict):
            raise ValueError(f"{current} is not a settings map")
        docs.append(data)
        if "extends" not in data:
            break
        if "settings" in data:
            raise MapChainError(f"{current} has both 'extends' and 'settings'")
        if len(chain) > _MAX_DEPTH:
            raise MapChainError(f"{path}: the chain of parents is longer than {_MAX_DEPTH}")
        current = _parent_file(path.parent, data["extends"])
        if current in chain:
            raise MapChainError(f"{path}: the chain of parents loops at {current.name}")
        chain.append(current)
    full = docs.pop()
    if not isinstance(full.get("settings"), list):
        raise ValueError(f"{chain[-1]} is not a settings map")
    for overlay in reversed(docs):
        full = apply_overlay(full, overlay)
    return full, chain


def resolve_map(path: str | Path) -> dict[str, Any]:
    """The full map in a file, following ``extends`` (see the module docstring), as plain data."""
    return _resolve(Path(path))[0]


def _stamp(chain: list[Path]) -> tuple:
    out = []
    for p in chain:
        st = p.stat()
        out.append((str(p), st.st_mtime_ns, st.st_size))
    return tuple(out)


def _norm(text: str) -> str:
    """Case and whitespace insensitive form of a label."""
    return " ".join(str(text).split()).casefold()


def _squash(key: str) -> str:
    """A key with all whitespace removed (some map keys have stray spaces)."""
    return "".join(str(key).split())


class _IntKeyDict(dict):
    """A dict keyed by int that also answers lookups by the decimal string ("45").

    The JSON map has string keys; values read from the panel are integers. Both work.
    """

    __slots__ = ()

    @staticmethod
    def _k(key: Any) -> Any:
        if isinstance(key, str):
            try:
                return int(key.strip(), 10)
            except ValueError:
                return key
        return key

    def __getitem__(self, key: Any) -> Any:
        return dict.__getitem__(self, self._k(key))

    def get(self, key: Any, default: Any = None) -> Any:
        return dict.get(self, self._k(key), default)

    def __contains__(self, key: Any) -> bool:
        return dict.__contains__(self, self._k(key))


class Device(dict):
    """The device a setting belongs to: ``{"kind": "zone", "number": 13}`` (number is 1-based).

    A dict, as in the JSON, that also answers ``.kind`` and ``.number``.
    """

    __slots__ = ()

    @property
    def kind(self) -> str:
        return self["kind"]

    @property
    def number(self) -> int:
        return self["number"]

    def __hash__(self) -> int:  # type: ignore[override]
        return hash((self["kind"], self["number"]))


@dataclass(frozen=True, slots=True, eq=False)
class Setting:
    """One panel setting. Fields are those of the JSON map; compared and hashed by identity."""

    key: str                                # as in the map, may contain spaces
    label: str
    path: tuple[str, ...]                   # menu path (table names)
    type: str                               # BYTE BITS BYTES CODE CODE_HEX PIN PHONE STRING ...
    addr: int                               # EEPROM byte address
    bits: int                               # width in bits
    bitoff: int                             # bit offset inside the byte(s) at addr
    options: dict[int, str] | None          # value -> label, in menu order; None if free-form
                                            # (int keys; a lookup by "3" works as well)
    min: int | None
    max: int | None
    default: str | None                     # as written in the map ("8888", "12:00", "0")
    show: bool
    sensitive: bool                         # a code or other secret: never log, show or store
    show_if: tuple[tuple[str, int], ...]    # alternatives (OR); empty = always applies
    base: str                               # key without the per-device part
    device: Device | None
    rf_class_addr: int | None               # RFID only: address of the device class byte

    @property
    def nbytes(self) -> int:
        """Number of EEPROM bytes the setting touches."""
        return max(1, (self.bitoff + self.bits + 7) // 8)

    @property
    def end(self) -> int:
        """Address just past the last byte touched."""
        return self.addr + self.nbytes

    @property
    def mask(self) -> int:
        """Bit mask of the field inside the little-endian integer formed by its bytes."""
        return ((1 << self.bits) - 1) << self.bitoff

    @property
    def partial(self) -> bool:
        """True when the setting shares its byte(s) with other settings."""
        return self.bitoff != 0 or self.bits % 8 != 0

    @property
    def kind(self) -> str | None:
        return self.device["kind"] if self.device else None

    @property
    def number(self) -> int | None:
        return self.device["number"] if self.device else None

    @property
    def choices(self) -> dict[int, str]:
        """The options, or an empty dict when the setting is free-form."""
        return self.options or {}

    @property
    def writable(self) -> bool:
        """False for the types ``SettingsMap.encode`` refuses (RFID, PHONE, PIN, IP_STRING)."""
        return self.type in _KNOWN_TYPES and self.type not in _NO_ENCODE

    def as_dict(self) -> dict[str, Any]:
        """The setting in the shape of the JSON map."""
        return {
            "key": self.key,
            "label": self.label,
            "path": list(self.path),
            "type": self.type,
            "addr": self.addr,
            "bits": self.bits,
            "bitoff": self.bitoff,
            "options": None if self.options is None else {str(k): v for k, v in self.options.items()},
            "min": self.min,
            "max": self.max,
            "default": self.default,
            "show": self.show,
            "sensitive": self.sensitive,
            "show_if": [list(p) for p in self.show_if],
            "base": self.base,
            "device": dict(self.device) if self.device else None,
            "rf_class_addr": self.rf_class_addr,
        }

    def __repr__(self) -> str:
        where = f"0x{self.addr:04X}"
        if self.partial:
            where += f" bit {self.bitoff}" + (f"..{self.bitoff + self.bits - 1}" if self.bits > 1 else "")
        return f"<Setting {self.key!r} {self.type} @{where}{' sensitive' if self.sensitive else ''}>"


_CACHE: dict[str, tuple[tuple, "SettingsMap"]] = {}


class SettingsMap:
    """All settings of one panel type and revision, indexed by key, device and address."""

    def __init__(self, data: dict[str, Any], path: str | Path | None = None) -> None:
        self.path = None if path is None else Path(path)
        self.panel_type: int | None = data.get("panel_type")
        self.revision: int | None = data.get("revision")
        self.source: str = data.get("source") or ""
        self.title: str = data.get("title") or ""

        option_sets: dict[tuple, dict[int, str]] = {}
        devices: dict[tuple[str, int], Device] = {}
        settings: list[Setting] = []
        for row in data["settings"]:
            raw_options = row.get("options")
            options = None
            if raw_options:
                ident = tuple(raw_options.items())
                options = option_sets.get(ident)
                if options is None:
                    options = option_sets[ident] = _IntKeyDict((int(k), v) for k, v in raw_options.items())
            raw_device = row.get("device")
            device = None
            if raw_device:
                dkey = (raw_device["kind"], int(raw_device["number"]))
                device = devices.get(dkey)
                if device is None:
                    device = devices[dkey] = Device(kind=dkey[0], number=dkey[1])
            settings.append(
                Setting(
                    key=row["key"],
                    label=row.get("label") or "",
                    path=tuple(row.get("path") or ()),
                    type=row["type"],
                    addr=int(row["addr"]),
                    bits=int(row["bits"]),
                    bitoff=int(row.get("bitoff") or 0),
                    options=options,
                    min=row.get("min"),
                    max=row.get("max"),
                    default=row.get("default"),
                    show=bool(row.get("show", True)),
                    sensitive=bool(row.get("sensitive", False)),
                    show_if=tuple((k, int(v)) for k, v in (row.get("show_if") or ())),
                    base=row.get("base") or row["key"].strip(),
                    device=device,
                    rf_class_addr=row.get("rf_class_addr"),
                )
            )
        self.settings: tuple[Setting, ...] = tuple(settings)

        # Keys are not unique in the map (two keys occur twice): the first occurrence wins
        # for get(); get_all() returns every one.
        self._by_key: dict[str, Setting] = {}
        self._all_by_key: dict[str, list[Setting]] = {}
        self._by_device: dict[tuple[str, int], list[Setting]] = {}
        for s in self.settings:
            self._by_key.setdefault(s.key, s)
            self._all_by_key.setdefault(s.key, []).append(s)
            if s.device is not None:
                self._by_device.setdefault((s.device["kind"], s.device["number"]), []).append(s)
        # Lookups tolerate the stray whitespace some source keys carry ("EE_KEYPAD_RFID+10 ").
        self._by_squashed: dict[str, Setting] = {}
        for s in self.settings:
            squashed = _squash(s.key)
            if squashed != s.key and squashed not in self._by_key:
                self._by_squashed.setdefault(squashed, s)

        # Device classes: class byte -> {"prefix": "104" | None, "name": "Contact Vanish" | None}.
        # rf_classes is the zone table; class bytes mean different things for other kinds.
        self.rf_classes: dict[int, dict[str, Any]] = _IntKeyDict(
            (int(k), dict(v)) for k, v in (data.get("rf_classes") or {}).items()
        )
        self.rf_classes_by_kind: dict[str, dict[int, dict[str, Any]]] = {
            kind: _IntKeyDict((int(k), dict(v)) for k, v in table.items())
            for kind, table in (data.get("rf_classes_by_kind") or {}).items()
        }
        self.rf_classes_by_kind["zone"] = self.rf_classes

        self._by_addr: dict[int, list[Setting]] | None = None
        self._sensitive: list[tuple[int, int]] | None = None

    # ---------------------------------------------------------------- loading

    @classmethod
    def load(cls, path: str | Path) -> "SettingsMap":
        """Load a map file, following ``extends``. Raises OSError / ValueError (MapChainError
        for a broken chain of parents) if it is missing or not a map."""
        return cls._load_chain(Path(path))[0]

    @classmethod
    def _load_chain(cls, p: Path) -> tuple["SettingsMap", list[Path]]:
        data, chain = _resolve(p)
        return cls(data, p), chain

    @classmethod
    def for_panel(cls, map_dir: str | Path, ptype: int, rev: int) -> "SettingsMap | None":
        """The map for panel type ``ptype`` revision ``rev``, or None if ``map_dir`` has none.

        Maps are cached per file; the cache entry is reused while none of the files of its
        chain of parents has changed, so repeated calls do not parse the JSON again. Raises
        MapChainError when the file exists but a parent is missing or the chain loops.
        """
        p = Path(map_dir) / map_filename(ptype, rev)
        if not p.is_file():
            return None
        cached = _CACHE.get(str(p))
        if cached is not None:
            try:
                if _stamp([Path(f) for f, _, _ in cached[0]]) == cached[0]:
                    return cached[1]
            except OSError:
                pass
        loaded, chain = cls._load_chain(p)
        _CACHE[str(p)] = (_stamp(chain), loaded)
        return loaded

    # ---------------------------------------------------------------- lookup

    def get(self, key: str, default: Setting | None = None) -> Setting | None:
        """The setting with this key, or ``default`` (None). Stray whitespace is ignored.

        Where the map lists a key twice the first one is returned; see ``get_all``.
        """
        if isinstance(key, Setting):
            return key
        found = self._by_key.get(key)
        if found is None and isinstance(key, str):
            squashed = _squash(key)
            found = self._by_key.get(squashed) or self._by_squashed.get(squashed)
        return default if found is None else found

    def get_all(self, key: str) -> list[Setting]:
        """Every setting with this key (two keys occur twice at different addresses)."""
        first = self.get(key)
        return [] if first is None else list(self._all_by_key[first.key])

    def __getitem__(self, key: str) -> Setting:
        found = self.get(key)
        if found is None:
            raise KeyError(key)
        return found

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key) is not None

    def __len__(self) -> int:
        return len(self.settings)

    def __iter__(self) -> Iterator[Setting]:
        return iter(self.settings)

    def keys(self) -> list[str]:
        """The distinct keys, in map order."""
        return list(self._by_key)

    def duplicate_keys(self) -> list[str]:
        """Keys the map lists more than once."""
        return [k for k, v in self._all_by_key.items() if len(v) > 1]

    def by_addr(self, addr: int) -> list[Setting]:
        """Every setting that touches the byte at ``addr`` (several for a flags byte)."""
        if self._by_addr is None:
            index: dict[int, list[Setting]] = {}
            for s in self.settings:
                for a in range(s.addr, s.end):
                    index.setdefault(a, []).append(s)
            self._by_addr = index
        return list(self._by_addr.get(int(addr), ()))

    def in_range(self, addr: int, nbytes: int = 1) -> list[Setting]:
        """Every setting that touches any byte of ``[addr, addr + nbytes)``, in map order."""
        seen: dict[int, Setting] = {}
        for a in range(int(addr), int(addr) + max(1, int(nbytes))):
            for s in self.by_addr(a):
                seen.setdefault(id(s), s)
        return list(seen.values())

    # ---------------------------------------------------------------- devices

    def kinds(self) -> list[str]:
        """Device kinds present in the map (zone, keyfob, keypad, siren, pendant, user ...)."""
        return list(dict.fromkeys(kind for kind, _ in self._by_device))

    def device_numbers(self, kind: str) -> list[int]:
        """The 1-based numbers the map has for a device kind (zone -> 1..64)."""
        return sorted(n for k, n in self._by_device if k == kind)

    def for_device(self, kind: str, number: int) -> list[Setting]:
        """All settings of one device, e.g. ``for_device("zone", 13)``. Empty if unknown."""
        return list(self._by_device.get((str(kind).lower(), int(number)), ()))

    def for_zone(self, zone: int) -> list[Setting]:
        """All settings of a zone (1-based)."""
        return self.for_device("zone", zone)

    def device_setting(self, kind: str, number: int, base_or_label: str) -> Setting:
        """One setting of a device, named by base key, full key or label.

        ``device_setting("zone", 13, "EE_ZONE_CHIME")``, ``(..., "Chime")``. A base with a
        sub-index is written as in the map (``"EE_ZONES_ENROLLED_PARTITON+0"`` is partition 1).
        Raises KeyError if nothing matches and ValueError if the name fits several settings
        (labels such as "alarm led" repeat inside a zone).
        """
        items = self._by_device.get((str(kind).lower(), int(number)))
        if not items:
            raise KeyError(f"no {kind} {number} in the {self.source or 'settings'} map")
        name = str(base_or_label)
        squashed = _squash(name)
        for test in (
            lambda s: s.base == name or s.key == name,
            lambda s: _squash(s.base) == squashed or _squash(s.key) == squashed,
            lambda s: _squash(s.base).casefold() == squashed.casefold(),
            lambda s: _SUFFIX.sub("", s.base).casefold() == squashed.casefold(),
            lambda s: _norm(s.label) == _norm(name),
        ):
            hits = [s for s in items if test(s)]
            if len(hits) == 1:
                return hits[0]
            if hits:
                raise ValueError(
                    f"{name!r} is ambiguous for {kind} {number}: " + ", ".join(sorted(s.base for s in hits))
                )
        raise KeyError(f"{kind} {number} has no setting {name!r}")

    def zone(self, base_or_label: str, zone: int) -> Setting:
        """A zone's setting by base key or label: ``zone("EE_ZONE_CHIME", 13)``, ``zone("Chime", 13)``."""
        return self.device_setting("zone", zone, base_or_label)

    zone_setting = zone

    def zone_key(self, base: str, zone: int) -> str:
        """The full key of a zone setting, hiding the inconsistent key formats of the map."""
        return self.zone(base, zone).key

    # ---------------------------------------------------------------- addresses

    @staticmethod
    def span(setting: Setting) -> tuple[int, int]:
        """``(addr, nbytes)``: the EEPROM bytes to read or write for this setting."""
        return setting.addr, setting.nbytes

    def sensitive_ranges(self) -> list[tuple[int, int]]:
        """Merged ``(start, end_exclusive)`` byte ranges that hold codes or other secrets."""
        if self._sensitive is None:
            merged: list[list[int]] = []
            for start, end in sorted((s.addr, s.end) for s in self.settings if s.sensitive):
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            self._sensitive = [(a, b) for a, b in merged]
        return list(self._sensitive)

    def is_sensitive(self, addr: int, nbytes: int = 1) -> bool:
        """True if any byte of ``[addr, addr + nbytes)`` lies in a sensitive range."""
        lo, hi = int(addr), int(addr) + max(1, int(nbytes))
        return any(lo < end and start < hi for start, end in self.sensitive_ranges())

    # ---------------------------------------------------------------- values

    @staticmethod
    def _field_int(setting: Setting, raw: bytes) -> int:
        return (int.from_bytes(raw, "little") >> setting.bitoff) & ((1 << setting.bits) - 1)

    @staticmethod
    def _check_raw(setting: Setting, raw: Any, what: str) -> bytes:
        if not isinstance(raw, (bytes, bytearray, memoryview)):
            raise TypeError(f"{setting.key}: {what} must be bytes, got {type(raw).__name__}")
        raw = bytes(raw)
        if len(raw) != setting.nbytes:
            raise ValueError(f"{setting.key}: {what} must be {setting.nbytes} byte(s), got {len(raw)}")
        return raw

    def decode(self, setting: Setting, raw: bytes) -> int | str:
        """Turn the bytes of ``span(setting)`` into a value.

        Integer for BYTE, BITS, BYTES and RFID; a string for everything else (see the module
        docstring). ``raw`` must be exactly ``span(setting)[1]`` bytes.
        """
        raw = self._check_raw(setting, raw, "raw")
        t = setting.type
        if t in _INT_TYPES:
            return self._field_int(setting, raw)
        if t == "TIME":
            if len(raw) != 2 or setting.partial:
                raise NotImplementedError(f"{setting.key}: TIME is only understood as two whole bytes")
            return f"{raw[0]:02d}:{raw[1]:02d}"
        if t == "STRING":
            for stop in (b"\x00", b"\xff"):
                cut = raw.find(stop)
                if cut >= 0:
                    raw = raw[:cut]
            return raw.decode("ascii", errors="replace").rstrip()
        if t in _HEX_TYPES:
            return raw.hex()
        if t == "IP_STRING":
            digits = raw.hex()
            if len(digits) == 12 and digits.isdecimal():
                return ".".join(digits[i : i + 3] for i in range(0, 12, 3))
            return digits
        raise NotImplementedError(f"{setting.key}: no decoder for type {t}")

    def encode(self, setting: Setting, value: Any, current: bytes | None = None) -> bytes:
        """Return the bytes to write at ``span(setting)`` so the setting holds ``value``.

        ``current`` is what those bytes hold now. It is required when the setting shares its
        byte(s) with others (BITS): only the setting's own bits change. For whole-byte
        settings it may be None.

        ``value`` may be the number or, where the setting has options, an option label (case
        insensitive; "Perimeter" also finds "6. Perimeter"). Raises ValueError for a value the
        map does not allow and NotImplementedError for a type that cannot be written.
        """
        t = setting.type
        if t in _NO_ENCODE:
            raise NotImplementedError(f"{setting.key}: cannot encode {t}: {_NO_ENCODE[t]}")
        if t not in _KNOWN_TYPES:
            raise NotImplementedError(f"{setting.key}: no encoder for type {t}")
        nbytes = setting.nbytes
        if current is not None:
            current = self._check_raw(setting, current, "current")

        if t in _INT_TYPES:
            number = self._to_int(setting, value)
            if setting.partial:
                if current is None:
                    raise ValueError(
                        f"{setting.key}: current bytes are required, the setting shares its byte with others"
                    )
                whole = int.from_bytes(current, "little")
                whole = (whole & ~setting.mask) | (number << setting.bitoff)
                return whole.to_bytes(nbytes, "little")
            return number.to_bytes(nbytes, "little")

        if setting.partial:
            raise NotImplementedError(f"{setting.key}: {t} that is not whole bytes cannot be encoded")

        if t == "TIME":
            if nbytes != 2:
                raise NotImplementedError(f"{setting.key}: TIME is only understood as two bytes")
            hour, minute = self._to_time(setting, value)
            return bytes((hour, minute))

        if t == "STRING":
            if not isinstance(value, str):
                raise ValueError(f"{setting.key}: a string is required")
            if any(not (0x20 <= ord(ch) <= 0x7E) for ch in value):
                raise ValueError(f"{setting.key}: only printable ASCII characters are allowed")
            # one byte is always left as the 0x00 terminator: whether the panel needs it is
            # not known, and some of these fields sit directly in front of another one
            if len(value) > nbytes - 1:
                raise ValueError(f"{setting.key}: at most {nbytes - 1} characters fit, got {len(value)}")
            return value.encode("ascii").ljust(nbytes, b"\x00")

        # CODE, CODE_HEX, ACCOUNT: digits in reading order, two per byte
        width = nbytes * 2
        if t == "CODE":
            if isinstance(value, bool):
                raise ValueError(f"{setting.key}: a {width} digit code is required")
            if isinstance(value, int):
                if value < 0:
                    raise ValueError(f"{setting.key}: a code cannot be negative")
                text = f"{value:0{width}d}"
            elif isinstance(value, str):
                text = value.strip()
            else:
                raise ValueError(f"{setting.key}: a {width} digit code is required")
            if len(text) != width or not (text.isascii() and text.isdecimal()):
                raise ValueError(f"{setting.key}: exactly {width} decimal digits are required")
            self._check_range(setting, int(text))
            return bytes.fromhex(text)
        if not isinstance(value, str):
            raise ValueError(f"{setting.key}: {t} needs a string of {width} hex digits")
        text = value.strip().lower()
        if len(text) != width or any(ch not in "0123456789abcdef" for ch in text):
            raise ValueError(f"{setting.key}: exactly {width} hex digits are required")
        return bytes.fromhex(text)

    def _check_range(self, setting: Setting, number: int) -> None:
        if setting.min is not None and number < setting.min:
            raise ValueError(f"{setting.key}: {number} is below the minimum {setting.min}")
        if setting.max is not None and number > setting.max:
            raise ValueError(f"{setting.key}: {number} is above the maximum {setting.max}")

    def _to_int(self, setting: Setting, value: Any) -> int:
        if isinstance(value, bool):
            # True/False only for an on/off setting, never as 1/0 for a wider choice
            if setting.bits != 1 and not (setting.options and set(setting.options) <= {0, 1}):
                raise ValueError(f"{setting.key}: True/False is only accepted for an on/off setting")
            number = int(value)
        elif isinstance(value, int):
            number = value
        elif isinstance(value, str):
            text = value.strip()
            if _INT_TEXT.fullmatch(text):
                number = int(text, 0) if text.lower().lstrip("+-").startswith("0x") else int(text, 10)
            else:
                number = self.value_for_label(setting, text)
        else:
            raise ValueError(f"{setting.key}: a number or an option label is required, got {type(value).__name__}")
        if not 0 <= number < (1 << setting.bits):
            raise ValueError(f"{setting.key}: {number} does not fit in {setting.bits} bit(s)")
        if setting.options:
            if number not in setting.options:
                allowed = ", ".join(f"{n}={label}" for n, label in setting.options.items())
                raise ValueError(f"{setting.key}: {number} is not one of the options ({allowed})")
        else:
            self._check_range(setting, number)
        return number

    @staticmethod
    def _to_time(setting: Setting, value: Any) -> tuple[int, int]:
        if isinstance(value, str):
            m = re.fullmatch(r"\s*(\d{1,2})\s*:\s*(\d{1,2})\s*", value)
            if not m:
                raise ValueError(f"{setting.key}: time must look like HH:MM")
            hour, minute = int(m.group(1)), int(m.group(2))
        elif hasattr(value, "hour") and hasattr(value, "minute"):
            hour, minute = int(value.hour), int(value.minute)
        elif isinstance(value, (tuple, list)) and len(value) == 2:
            hour, minute = int(value[0]), int(value[1])
        else:
            raise ValueError(f"{setting.key}: time must look like HH:MM")
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"{setting.key}: {hour}:{minute:02d} is not a time of day")
        return hour, minute

    def value_for_label(self, setting: Setting, label: str) -> int:
        """The option number for a label (case insensitive). ValueError if unknown or ambiguous."""
        options = setting.options or {}
        wanted = _norm(label)
        hits = [n for n, text in options.items() if _norm(text) == wanted]
        if not hits:
            # "Perimeter" for "6. Perimeter": the zone type list carries menu numbers
            hits = [n for n, text in options.items() if _norm(_ORDINAL.sub("", text.strip())) == wanted]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ValueError(f"{setting.key}: label {label!r} fits more than one option")
        allowed = ", ".join(f"{n}={text}" for n, text in options.items()) or "none"
        raise ValueError(f"{setting.key}: {label!r} is not an option ({allowed})")

    def label_for(self, setting: Setting, value: Any) -> str:
        """The text to show for a decoded value: the option label if there is one, else the value."""
        if setting.options and isinstance(value, int) and not isinstance(value, bool):
            found = setting.options.get(value)
            if found is not None:
                return found
        return str(value)

    def applies(self, setting: Setting, lookup: Callable[[str], int | None]) -> bool:
        """Whether the setting is relevant right now, from its ``show_if`` conditions.

        ``lookup(key)`` returns the current integer value of another setting, or None when it
        is not known. No conditions means it applies. Otherwise any one matching condition is
        enough; a value that is not known matches nothing.
        """
        if not setting.show_if:
            return True
        cache: dict[str, int | None] = {}
        for key, wanted in setting.show_if:
            if key not in cache:
                cache[key] = lookup(key)
            if cache[key] is not None and cache[key] == wanted:
                return True
        return False

    # ---------------------------------------------------------------- device classes

    def rf_class_for_prefix(self, prefix: str | int, kind: str = "zone") -> int | None:
        """Class byte for a 3 digit enrolment prefix ("104" -> 45), or None if not in the map."""
        text = f"{prefix:03d}" if isinstance(prefix, int) else str(prefix).strip()
        for number, info in self.rf_classes_by_kind.get(kind, {}).items():
            if info.get("prefix") == text:
                return number
        return None

    def kind_for_prefix(self, prefix: str | int) -> str | None:
        """Device kind an enrolment prefix belongs to ("104" -> "zone", "300" -> "keyfob")."""
        text = f"{prefix:03d}" if isinstance(prefix, int) else str(prefix).strip()
        if text == "000":
            return None
        for kind, table in self.rf_classes_by_kind.items():
            if any(info.get("prefix") == text for info in table.values()):
                return kind
        return None

    def rf_class_info(self, class_byte: int, kind: str = "zone") -> dict[str, Any] | None:
        """``{"prefix", "name"}`` for a device class byte, or None."""
        info = self.rf_classes_by_kind.get(kind, {}).get(int(class_byte))
        return dict(info) if info else None

    def __repr__(self) -> str:
        return f"<SettingsMap {self.source or '?'} type={self.panel_type} rev={self.revision} settings={len(self.settings)}>"
