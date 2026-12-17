"""Tests for tools/panel_config/cli.py against the fake panel.

Most run the CLI in this process (with the engine's waits shrunk). Two start it the way a
person would, as a script in its own interpreter, which proves that it finds the package by
its own location and that nothing in the integration directory shadows the standard library.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.util
import json
import sys
from typing import Any

import pytest
from conftest import MAP_DIR, TOOLS_DIR
from fake_panel import FakePanel
from panel_config.engine import PanelConfigEngine
from panel_config.settings_map import SettingsMap

CLI_PATH = TOOLS_DIR / "cli.py"
DC = b"\x12\x34"
CHIME = "EE_ZONE_CHIME+12"
FAST = dict(idle_quiet=0.02, login_timeout=0.3, reply_timeout=0.3, b0_quiet=0.01, b0_timeout=0.3)


@pytest.fixture(scope="module")
def smap() -> SettingsMap:
    found = SettingsMap.for_panel(MAP_DIR, 8, 63)
    assert found is not None
    return found


@pytest.fixture(scope="module")
def index_map() -> dict[str, Any]:
    return json.loads((MAP_DIR / "b0_index_pmax_8_63.json").read_text())


@pytest.fixture
def cli(monkeypatch):
    spec = importlib.util.spec_from_file_location("panel_config_cli", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    path_before = list(sys.path)
    spec.loader.exec_module(module)
    assert sys.path == path_before  # the package is already imported here: no path games
    monkeypatch.setattr(module, "PanelConfigEngine", functools.partial(PanelConfigEngine, **FAST))
    return module


async def call(cli, capsys, panel: FakePanel, *argv: str) -> tuple[int, Any]:
    status = await cli.run(["--port", str(panel.port), "--session-gap", "0", *argv])
    await panel.settle()  # the panel handles the last logout a moment after the CLI is done
    captured = capsys.readouterr()
    assert "12 34" not in captured.out + captured.err and "1234" not in captured.out + captured.err
    return status, json.loads(captured.out)


async def test_identify_get_set(cli, capsys, smap, index_map) -> None:
    async with FakePanel(smap, index_map) as panel:
        panel.poke(smap[CHIME].addr, 1)
        status, out = await call(cli, capsys, panel, "identify")
        assert status == 0 and out["panel_type"] == 8 and out["revision"] == 63 and out["settings"] == 4200
        assert await call(cli, capsys, panel, "get", CHIME) == (0, {"key": CHIME, "value": 1, "label": "melody-chime"})
        status, out = await call(cli, capsys, panel, "set", CHIME, "chime OFF")
        assert status == 0 and out["old"] == 1 and out["new"] == 0 and out["verified"] is True and out["path"] == "b0"
        assert panel.peek(smap[CHIME].addr) == b"\x00"
        status, out = await call(cli, capsys, panel, "--no-b0", "set", CHIME, "2")
        assert status == 0 and out["path"] == "session" and panel.peek(smap[CHIME].addr) == b"\x02"
        assert not panel.in_session


async def test_read_index_table(cli, capsys, smap, index_map) -> None:
    async with FakePanel(smap, index_map) as panel:
        panel.poke(0x900, bytes(range(1, 65)))
        panel.poke(smap["EE_EXIT_DELAY"].addr, 30)
        assert await call(cli, capsys, panel, "read", "0x900", "4") == (
            0,
            {"addr": "0x0900", "len": 4, "hex": "01 02 03 04"},
        )
        assert await call(cli, capsys, panel, "index", "0x58") == (
            0,
            {"index": 0x58, "dtype": 4, "hex": "1e", "values": [30]},
        )
        status, out = await call(cli, capsys, panel, "table", "0x31", "12", "14")
        assert status == 0 and out["values"] == [13, 14, 15] and out["total"] == 64 and out["first"] == 12
        assert out["table"] == 0x31 and out["bits"] == 8 and out["count"] == 3


async def test_nothing_sensitive_is_printed(cli, capsys, smap, index_map) -> None:
    async with FakePanel(smap, index_map) as panel:
        panel.poke(smap["PP_USER_CODE_1"].addr, bytes.fromhex("9876"))
        for argv in (
            ("read", "0x20E", "2"),
            ("read", "0x200", "0x40"),
            ("get", "PP_DOWNLOAD_CODE"),
            ("get", "PP_USER_CODE_1"),
            ("index", "0x0F"),
            ("table", "8", "0", "3"),
        ):
            status, out = await call(cli, capsys, panel, *argv)
            assert status == 1 and out["error"] == "SensitiveRead", argv
        status, out = await call(cli, capsys, panel, "set", "PP_USER_CODE_1", "1111")
        assert status == 1 and out["error"] == "SensitiveWrite"
        assert panel.peek(smap["PP_USER_CODE_1"].addr, 2) == bytes.fromhex("9876")
        assert panel.read_log == [] and "index_read" not in panel.names() and "table_read" not in panel.names()


async def test_zone_enrol_remove(cli, capsys, smap, index_map) -> None:
    async with FakePanel(smap, index_map) as panel:
        status, out = await call(
            cli, capsys, panel, "enrol", "104-6329", "13",
            "--zone-type", "12", "--location", "Living room", "--chime", "1", "--partitions", "0x03",
        )  # fmt: skip
        assert status == 0 and out["complete"] is True and out["pre_enrolled"] is True and out["partitions"] == 3
        assert panel.peek(smap["EE_ZONE_TYPE+12"].addr) == b"\x0c"
        assert panel.peek(smap["EE_ZONE_DESCRIPT+12"].addr) == b"\x13"

        status, out = await call(cli, capsys, panel, "zone", "13")
        assert status == 0 and out["zone"] == 13 and out["device"]["enrol_id"] == "104-6329"
        assert out["EE_ZONE_TYPE"]["value"] == 12 and out["EE_ZONE_CHIME"]["options"]["1"] == "melody-chime"

        status, out = await call(cli, capsys, panel, "enrol", "104-0001", "13")
        assert status == 1 and out["error"] == "ZoneOccupied"

        status, out = await call(cli, capsys, panel, "remove", "zone", "13")
        assert status == 0 and out["removed"]["enrol_id"] == "104-6329" and out["removed"]["partitions"] == 3
        assert not any(panel.peek(panel.record_addr("zone", 13), 10)) and not panel.in_session


async def test_dump_to_a_file(cli, capsys, smap, index_map, tmp_path) -> None:
    async with FakePanel(smap, index_map) as panel:
        panel.poke(smap[CHIME].addr, 2)
        target = tmp_path / "dump.json"
        status, out = await call(cli, capsys, panel, "dump", "--json", str(target))
        written = json.loads(target.read_text())
        assert status == 0 and out == {"written": str(target), "settings": len(written)}
        assert written[CHIME] == 2 and "PP_DOWNLOAD_CODE" not in written and "PP_USER_CODE_1" not in written
        assert "1234" not in target.read_text()


async def test_download_code_file(cli, capsys, smap, index_map, tmp_path) -> None:
    code_file = tmp_path / "dc"
    code_file.write_text("12 34\n")
    async with FakePanel(smap, index_map) as panel:
        panel.poke(smap[CHIME].addr, 1)
        status, out = await call(cli, capsys, panel, "--download-code-file", str(code_file), "set", CHIME, "0")
        assert status == 0 and out["verified"] is True
        assert panel.read_log == []  # the code came from the file, not from a session

        for bad in ("12", "12345", "zz zz", ""):
            code_file.write_text(bad)
            status, out = await call(cli, capsys, panel, "--download-code-file", str(code_file), "set", CHIME, "1")
            assert status == 1 and out["error"] == "ValueError" and (not bad or bad not in out["message"].split())
        status, out = await call(cli, capsys, panel, "--download-code-file", str(tmp_path / "missing"), "get", CHIME)
        assert status == 1
        assert panel.peek(smap[CHIME].addr) == b"\x00"


async def test_errors_are_json_with_status_one(cli, capsys, smap, index_map) -> None:
    async with FakePanel(smap, index_map) as panel:
        panel.armed = True
        assert (await call(cli, capsys, panel, "identify"))[1]["error"] == "PanelDenied"
        panel.armed = False
        status, out = await call(cli, capsys, panel, "get", "EE_NO_SUCH_KEY")
        assert status == 1 and out["error"] == "UnknownSetting"
        status, out = await call(cli, capsys, panel, "set", CHIME, "no such label")
        assert status == 1 and out["error"] == "ValueError"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["remove", "repeater", "1"])
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args([])


async def _script(*argv: str, cwd) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(CLI_PATH), "--session-gap", "0", *argv,
        cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, err = await asyncio.wait_for(process.communicate(), 50)
    return process.returncode, out.decode(), err.decode()


@pytest.mark.async_timeout(60)
async def test_runs_as_a_script_from_anywhere(smap, index_map, tmp_path) -> None:
    async with FakePanel(smap, index_map) as panel:
        status, out, err = await _script("--port", str(panel.port), "identify", cwd=tmp_path)
        await panel.settle()
        assert status == 0, err
        assert json.loads(out)["panel_type"] == 8 and panel.names() == ["login", "logout"]
    status, out, _ = await _script("--help", cwd=tmp_path)
    assert status == 0 and "enrol" in out and "table" in out


@pytest.mark.async_timeout(120)  # two commands with the real line-idle waits
async def test_verbose_script_never_shows_the_download_code(smap, index_map, tmp_path) -> None:
    code_file = tmp_path / "dc"
    code_file.write_text(DC.hex())
    async with FakePanel(smap, index_map) as panel:
        panel.poke(smap[CHIME].addr, 1)
        status, out, err = await _script(
            "--port", str(panel.port), "-vv", "--download-code-file", str(code_file), "set", CHIME, "0", cwd=tmp_path
        )
        assert status == 0, err
        assert json.loads(out)["new"] == 0 and panel.peek(smap[CHIME].addr) == b"\x00"
        assert "TX 0d b0 00 42 0c ** ** 01 ff 08 0c 05 33 00 0c 00 00 43 ** 0a" in err  # logged, masked
        assert "12 34" not in err and "1234" not in err and "1234" not in out

        status, out, err = await _script("--port", str(panel.port), "-vv", "enrol", "104-6329", "13", cwd=tmp_path)
        assert status == 0, err  # this time the engine reads the code from 0x20E itself
        assert any("b0 03 35" in line and " 0f 00 " in line and "**" in line for line in err.splitlines()) and "** ** 01 ff 08 ff 09 31 30 34" in err
        assert "12 34" not in err and "1234" not in err and "1234" not in out
