#!/usr/bin/env python3
"""Command line over the panel configuration engine, for live tests from a workstation.

    python3 tools/panel_config/cli.py [--host H] [--port P] [-v] COMMAND ...

    identify                     panel type, revision and the map that goes with it
    get KEY                      one setting (codes are refused)
    set KEY VALUE                change one setting; VALUE is a number or an option label
    zone N                       the settings and the device of zone N
    dump [--json FILE]           every setting the map shows, without the codes
    enrol ENROL_ID ZONE          pre-enrol "104-6329" on an empty zone
          [--zone-type V] [--location V] [--chime V] [--partitions MASK]
    remove KIND NUMBER           delete a zone, keyfob, keypad, siren or pendant
    read ADDR LEN                raw EEPROM bytes (the code ranges are refused)
    index IDX                    read a B0 settings index, no session
    table TBL FIRST LAST         read elements FIRST..LAST (0-based) of a B0 table, no session

The result is printed as JSON on stdout; a failure is ``{"error": ..., "message": ...}`` and
exit status 1. Nothing sensitive is printed: codes are refused by the engine, the download
code is never shown, and the frame log of ``-vv`` goes through the engine's redaction.

``get`` and ``set`` use the session-less B0 path where the panel's index is proven and a
download session otherwise (``--no-b0`` forces sessions). The download code is read from the
panel when it is needed, or taken from ``--download-code-file`` (a file with the two bytes
as four hex digits).

The panel must be disarmed for anything that needs a session. Standard library only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

_PACKAGE_PARENT = Path(__file__).resolve().parents[2] / "custom_components" / "visonic"

# The integration directory goes at the END of sys.path: it has modules named ``select``
# and ``image``, and in front it would shadow the standard library (asyncio needs select).
# ``panel_config`` is then imported as a top-level package, without Home Assistant.
if "panel_config" not in sys.modules and str(_PACKAGE_PARENT) not in sys.path:
    sys.path.append(str(_PACKAGE_PARENT))

from panel_config.engine import PanelConfigEngine, PanelConfigError  # noqa: E402

DEFAULT_MAP_DIR = _PACKAGE_PARENT / "panel_config" / "maps"


def _number(text: str) -> int:
    """An integer, decimal or 0x hex."""
    return int(text, 0)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli.py", description="Read and change PowerMaster panel settings.")
    parser.add_argument("--host", default="127.0.0.1", help="host of the ESP serial stream (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=10079, help="TCP port (default 10079)")
    parser.add_argument("--map-dir", type=Path, default=DEFAULT_MAP_DIR, help="directory with the settings maps")
    parser.add_argument("--download-code-file", type=Path, help="file with the download code as four hex digits")
    parser.add_argument("--no-b0", action="store_true", help="use download sessions only, never the B0 index path")
    parser.add_argument("--session-gap", type=float, default=10.0, help="seconds between download sessions (default 10)")
    parser.add_argument("-v", "--verbose", action="count", default=0, help="-v progress, -vv redacted frames")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    commands.add_parser("identify", help="panel type, revision and map")
    get = commands.add_parser("get", help="read one setting")
    get.add_argument("key")
    change = commands.add_parser("set", help="change one setting")
    change.add_argument("key")
    change.add_argument("value", help="a number or an option label")
    zone = commands.add_parser("zone", help="settings and device of a zone")
    zone.add_argument("zone", type=_number)
    dump = commands.add_parser("dump", help="all settings the map shows, without codes")
    dump.add_argument("--json", type=Path, metavar="FILE", help="write the settings to FILE")
    enrol = commands.add_parser("enrol", help="pre-enrol a device on an empty zone")
    enrol.add_argument("enrol_id", help="the number on the device, e.g. 104-6329")
    enrol.add_argument("zone", type=_number)
    enrol.add_argument("--zone-type", help="number or label")
    enrol.add_argument("--location", help="number or label")
    enrol.add_argument("--chime", help="number or label")
    enrol.add_argument("--partitions", type=_number, default=0x01, metavar="MASK", help="bit mask, default 1")
    remove = commands.add_parser("remove", help="delete a device")
    remove.add_argument("kind", choices=["zone", "keyfob", "keypad", "siren", "pendant"])
    remove.add_argument("number", type=_number)
    read = commands.add_parser("read", help="raw EEPROM bytes, code ranges refused")
    read.add_argument("addr", type=_number)
    read.add_argument("len", type=_number)
    index = commands.add_parser("index", help="read a B0 settings index")
    index.add_argument("idx", type=_number)
    table = commands.add_parser("table", help="read elements of a B0 table")
    table.add_argument("tbl", type=_number)
    table.add_argument("first", type=_number)
    table.add_argument("last", type=_number)
    return parser


def _download_code(path: Path) -> bytes:
    """The two download code bytes from a file of four hex digits. The content is never quoted."""
    try:
        code = bytes.fromhex(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        code = b""
    if len(code) != 2:
        raise ValueError(f"{path} must hold the download code as four hex digits")
    return code


async def _command(engine: PanelConfigEngine, args: argparse.Namespace) -> Any:
    command = args.command
    if command == "identify":
        ptype, rev = await engine.identify()
        smap = engine.settings_map
        return {"panel_type": ptype, "revision": rev, "map": smap.source, "title": smap.title, "settings": len(smap)}
    if command == "get":
        await engine.identify()
        setting = engine.settings_map.get(args.key)
        value = await engine.get(args.key)
        label = engine.settings_map.label_for(setting, value) if setting is not None else None
        return {"key": args.key, "value": value, "label": label}
    if command == "set":
        return await engine.set(args.key, args.value)
    if command == "zone":
        return {"zone": args.zone, **(await engine.zone_snapshot(args.zone))}
    if command == "dump":
        settings = await engine.dump(include_sensitive=False)
        if args.json is None:
            return settings
        args.json.write_text(json.dumps(settings, indent=1) + "\n", encoding="utf-8")
        return {"written": str(args.json), "settings": len(settings)}
    if command == "enrol":
        return await engine.enrol_device(
            args.enrol_id,
            args.zone,
            partitions=args.partitions,
            zone_type=args.zone_type,
            location=args.location,
            chime=args.chime,
        )
    if command == "remove":
        return await engine.remove_device(args.kind, args.number)
    if command == "read":
        data = await engine.read(args.addr, args.len)  # the engine refuses the sensitive ranges
        return {"addr": f"0x{args.addr:04X}", "len": len(data), "hex": data.hex(" ")}
    if command == "index":
        dtype, value = await engine.index_read(args.idx)
        return {"index": args.idx, "dtype": dtype, "hex": value.hex(" "), "values": list(value)}
    if command == "table":
        reply = await engine.table_read(args.tbl, args.first, args.last)
        return {**reply._asdict(), "values": list(reply.values), "hex": reply.values.hex(" ")}
    raise ValueError(f"unknown command {command}")


async def run(argv: list[str] | None = None) -> int:
    """Run one command. Returns the exit status."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=(logging.WARNING, logging.INFO, logging.DEBUG)[min(args.verbose, 2)],
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    def progress(done: int, total: int, what: str) -> None:
        if args.verbose:
            print(f"  {done}/{total} {what}", file=sys.stderr)

    try:
        code = _download_code(args.download_code_file) if args.download_code_file else None
        engine = PanelConfigEngine(
            args.host,
            args.port,
            map_dir=args.map_dir,
            download_code=code,
            use_b0=not args.no_b0,
            session_gap=args.session_gap,
            shared_line=True,
            command_delay=0.2,
            progress=progress,
        )
        try:
            result = await _command(engine, args)
        finally:
            await engine.close()
            if args.verbose:
                print(f"  engine: {engine.stats}", file=sys.stderr)
    except (PanelConfigError, ValueError, KeyError, NotImplementedError, OSError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, indent=2))
        return 1
    print(json.dumps(result, indent=2, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(argv))


if __name__ == "__main__":
    sys.exit(main())
