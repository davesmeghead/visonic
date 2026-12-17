"""Settings maps for every panel version: bases, overlays and the loader that resolves them
(panel_config/settings_map.py). Uses only the shipped maps."""

import gzip
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
MAP_DIR = REPO / "custom_components/visonic/panel_config/maps"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sm = _load("_visonic_settings_map_overlays", REPO / "custom_components/visonic/panel_config/settings_map.py")

# sha256 of the type 8 revision 63 map as it was shipped as one full file (canonical JSON)
PM30_63_SHA = "6c246996e4623cd14201609178cd73278aacef46c8c84de72340611319c5aeca"
LEAVES = sorted(MAP_DIR.glob("pmax_*_*.json"))


def canonical_sha(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def row(key, addr, **extra):
    return {"key": key, "label": key.lower(), "type": "BYTE", "addr": addr, "bits": 8, **extra}


def write(path, doc):
    path.write_text(json.dumps(doc), encoding="utf-8")


# ---------------------------------------------------------------- the shipped set


def test_every_panel_version_is_shipped():
    assert len(LEAVES) == 286
    types = {int(re.match(r"pmax_(\d+)_", p.name).group(1)) for p in LEAVES}
    assert types == {4, 5, 6, 7, 8, 10, 11, 13, 15, 16}


@pytest.mark.parametrize("path", LEAVES, ids=lambda p: p.stem)
def test_every_shipped_map_resolves(path):
    ptype, rev = (int(x) for x in re.fullmatch(r"pmax_(\d+)_(\d+)\.json", path.name).groups())
    smap = sm.SettingsMap.load(path)
    assert (smap.panel_type, smap.revision) == (ptype, rev)
    assert len(smap) > 100
    assert f"type {ptype} revision {rev}" in smap.source
    for s in smap.settings[:50]:
        assert isinstance(s.addr, int) and s.bits > 0


def test_pm30_63_resolves_to_the_map_shipped_before():
    assert canonical_sha(sm.resolve_map(MAP_DIR / "pmax_8_63.json")) == PM30_63_SHA


def test_files_are_overlays_or_gzip_bases():
    for path in MAP_DIR.iterdir():
        if path.name.startswith("b0_index_"):
            continue
        if path.name.endswith(".json.gz"):
            assert path.name.startswith("base_")
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                assert isinstance(json.load(fh)["settings"], list)
        else:
            assert path.name.startswith("pmax_") and path.suffix == ".json", path.name
            assert "extends" in json.loads(path.read_text(encoding="utf-8"))


def test_total_size_stays_small():
    total = sum(p.stat().st_size for p in MAP_DIR.iterdir())
    assert total < 5_000_000


def test_for_panel_picks_the_version():
    for ptype, rev in ((7, 150), (8, 63), (8, 175), (4, 85), (16, 147)):
        found = sm.SettingsMap.for_panel(MAP_DIR, ptype, rev)
        assert (found.panel_type, found.revision) == (ptype, rev)
        assert sm.SettingsMap.for_panel(MAP_DIR, ptype, rev) is found  # cached
    assert sm.SettingsMap.for_panel(MAP_DIR, 8, 9999) is None


# ---------------------------------------------------------------- the overlay format


BASE = {
    "panel_type": 1, "revision": 1, "source": "s", "title": "t",
    "settings": [row("A", 1), row("B", 2), row("C", 3), row("C", 4), row("D", 5)],
    "rf_classes": {"1": {"prefix": "101", "name": "x"}},
}  # fmt: skip


def test_ids_number_repeated_keys():
    assert sm.setting_ids(BASE["settings"]) == ["A", "B", "C", "C#2", "D"]


def test_apply_overlay():
    overlay = {
        "extends": "base_1", "revision": 2, "remove": ["B", "C#2"],
        "change": [[["A", "D"], {"bits": 4}], [["C"], {"label": "see"}]],
        "add": [[0, [row("Z", 9)]], [3, [{"from": "B", "addr": 22}, {"from": -1, "key": "B2"}]]],
        "rf_classes": {},
    }  # fmt: skip
    out = sm.apply_overlay(BASE, overlay)
    assert [(r["key"], r["addr"], r["bits"]) for r in out["settings"]] == [
        ("Z", 9, 8), ("A", 1, 4), ("C", 3, 8), ("B", 22, 8), ("B2", 22, 8), ("D", 5, 4),
    ]  # fmt: skip
    assert out["settings"][2]["label"] == "see"
    assert out["revision"] == 2 and out["rf_classes"] == {} and "extends" not in out
    assert [r["key"] for r in BASE["settings"]] == ["A", "B", "C", "C", "D"]  # parent untouched


@pytest.mark.parametrize(
    "overlay",
    [
        {"remove": ["nope"]},
        {"change": [[["nope"], {"bits": 1}]]},
        {"change": {"A": {"bits": 1}}},
        {"change": [[["A"], {"key": "renamed"}]]},
        {"remove": ["A"], "change": [[["A"], {"bits": 1}]]},
        {"add": [[99, [row("Z", 1)]]]},
        {"add": [[0, [{"from": -1}]]]},
        {"add": [[0, [{"from": "nope"}]]]},
        {"add": [[0, [{"label": "no key"}]]]},
    ],
)
def test_apply_overlay_refuses_nonsense(overlay):
    with pytest.raises(sm.MapChainError):
        sm.apply_overlay(BASE, overlay)


def test_chain_of_overlays_and_gzip_base(tmp_path):
    with gzip.open(tmp_path / "base_1.json.gz", "wt", encoding="utf-8") as fh:
        json.dump(BASE, fh)
    write(tmp_path / "pmax_1_1.json", {"extends": "base_1", "panel_type": 1, "revision": 1})
    write(tmp_path / "pmax_1_2.json", {"extends": "pmax_1_1", "revision": 2, "remove": ["D"]})
    write(tmp_path / "pmax_1_3.json", {"extends": "pmax_1_2", "revision": 3, "add": [[0, [row("Y", 7)]]]})
    found = sm.SettingsMap.for_panel(tmp_path, 1, 3)
    assert (found.revision, [s.key for s in found]) == (3, ["Y", "A", "B", "C", "C"])
    assert sm.SettingsMap.for_panel(tmp_path, 1, 1).revision == 1
    # the cache follows a change of any file in the chain, not only of the leaf
    write(tmp_path / "pmax_1_2.json", {"extends": "pmax_1_1", "revision": 2, "remove": ["A"]})
    os.utime(tmp_path / "pmax_1_2.json", ns=(1, 1))
    again = sm.SettingsMap.for_panel(tmp_path, 1, 3)
    assert again is not found and [s.key for s in again] == ["Y", "B", "C", "C", "D"]


def test_loops_missing_parents_and_paths_are_refused(tmp_path):
    write(tmp_path / "pmax_1_1.json", {"extends": "pmax_1_2"})
    write(tmp_path / "pmax_1_2.json", {"extends": "pmax_1_1"})
    write(tmp_path / "pmax_1_3.json", {"extends": "pmax_1_3"})
    write(tmp_path / "pmax_1_4.json", {"extends": "base_404"})
    write(tmp_path / "pmax_1_5.json", {"extends": "../maps/base_1"})
    write(tmp_path / "pmax_1_6.json", {"extends": "base_1", "settings": []})
    write(tmp_path / "base_1.json", BASE)
    for rev in (1, 2, 3, 4, 5, 6):
        with pytest.raises(sm.MapChainError):
            sm.SettingsMap.for_panel(tmp_path, 1, rev)
    assert issubclass(sm.MapChainError, ValueError)


def test_deep_chain_is_refused(tmp_path):
    write(tmp_path / "base_1.json", BASE)
    write(tmp_path / "m_0.json", {"extends": "base_1"})
    for n in range(1, 70):
        write(tmp_path / f"m_{n}.json", {"extends": f"m_{n - 1}"})
    write(tmp_path / "pmax_1_1.json", {"extends": "m_69"})
    with pytest.raises(sm.MapChainError, match="longer"):
        sm.SettingsMap.for_panel(tmp_path, 1, 1)


def test_full_map_without_extends_still_loads(tmp_path):
    write(tmp_path / "pmax_1_1.json", BASE)
    assert len(sm.SettingsMap.for_panel(tmp_path, 1, 1)) == 5
