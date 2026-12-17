"""Settings map: the shipped map (panel_config/maps/pmax_8_63.json) and the runtime loader
(panel_config/settings_map.py).

The loader is loaded by file path, so nothing here needs Home Assistant or depends on
conftest.py.

Run with:  python3 -m pytest tests/panel_config/test_settings_map.py -q
"""

import importlib.util
import json
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
MAP_DIR = REPO / "custom_components/visonic/panel_config/maps"
MAP_FILE = MAP_DIR / "pmax_8_63.json"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses needs the module registered before exec
    spec.loader.exec_module(mod)
    return mod


sm = _load("_visonic_settings_map_under_test", REPO / "custom_components/visonic/panel_config/settings_map.py")


@pytest.fixture(scope="module")
def doc():
    """The shipped map as plain data (an overlay, resolved)."""
    return sm.resolve_map(MAP_FILE)


@pytest.fixture(scope="module")
def smap():
    return sm.SettingsMap.load(MAP_FILE)


def in_ranges(addr, ranges):
    return any(start <= addr < end for start, end in ranges)


# ---------------------------------------------------------------- the shipped map (always run)


def test_header_and_counts(doc, smap):
    assert doc["panel_type"] == 8 and doc["revision"] == 63
    assert doc["source"] == "PowerMaster-30 type 8 revision 63"
    assert doc["title"] == "PM30 ver 18.0xx Rev2"
    assert len(doc["settings"]) == 4200
    assert set(doc["settings"][0]) == {
        "key", "label", "path", "type", "addr", "bits", "bitoff", "options", "min", "max", "default",
        "show", "sensitive", "show_if", "base", "device", "rf_class_addr",
    }  # fmt: skip
    assert (smap.panel_type, smap.revision, smap.title) == (8, 63, "PM30 ver 18.0xx Rev2")
    assert smap.source == "PowerMaster-30 type 8 revision 63"
    assert len(smap) == len(smap.settings) == 4200
    assert len(smap.keys()) == 4198  # two keys are listed twice in the map
    assert [s.as_dict() for s in smap.settings] == doc["settings"]


def test_for_panel(tmp_path):
    found = sm.SettingsMap.for_panel(MAP_DIR, 8, 63)
    assert isinstance(found, sm.SettingsMap) and found.revision == 63
    assert sm.SettingsMap.for_panel(MAP_DIR, 8, 63) is found  # cached
    assert sm.SettingsMap.for_panel(str(MAP_DIR), 8, 9999) is None
    assert sm.SettingsMap.for_panel(tmp_path, 8, 63) is None
    assert sm.SettingsMap.for_panel(tmp_path / "missing", 8, 63) is None
    assert sm.map_filename(8, 63) == "pmax_8_63.json"
    (tmp_path / "pmax_1_1.json").write_text("[]")
    with pytest.raises(ValueError):
        sm.SettingsMap.for_panel(tmp_path, 1, 1)


def test_spot_checks(smap):
    ztype = smap.get("EE_ZONE_TYPE+12")
    assert (ztype.addr, ztype.type, ztype.bits, ztype.bitoff) == (0x90C, "BYTE", 8, 0)
    assert "Non-Alarm" in ztype.options[0]
    assert smap.label_for(ztype, 0) == "12.Non-Alarm"
    assert ztype.options[7] == "6. Perimeter"

    chime = smap.get("EE_ZONE_CHIME+12")
    assert chime.addr == 0xA44 and chime.type == "BYTE"
    assert set(chime.options) == {0, 1, 2}
    assert chime.options == {0: "chime OFF", 1: "melody-chime", 2: "zone name-chime"}
    assert chime.show_if[0] == ("EE_ZONE_SUBTYPE+120", 41) and len(chime.show_if) == 11

    assert smap.get("EE_ZONE_DESCRIPT+12").addr == 0x96C
    assert smap.get("EE_ZONE_DESCRIPT+12").label == "Location"

    rfid = smap.get("EE_ZONE_RFID+120")
    assert (rfid.addr, rfid.type, rfid.bits, rfid.rf_class_addr) == (0xB8EA, "RFID", 32, 0xB8EF)
    assert smap.span(rfid) == (0xB8EA, 4)
    assert smap.get("EE_ZONE_SUBTYPE+120").addr == rfid.rf_class_addr
    assert chime.rf_class_addr is None

    part = smap.get("EE_ZONES_ENROLLED_PARTITON+12+0")
    assert (part.type, part.addr, part.bits, part.bitoff) == ("BITS", 0x31D, 1, 0)
    assert part.show_if == (("EE_PARTITIONIG_SET", 1),)
    assert part.path == ("ZONES DEFINITION", "Zone No. 13", "Zone Partition")
    assert smap.span(part) == (0x31D, 1)

    enrolled = smap.get("EE_ZONE_ENROLLED+120")
    assert (enrolled.addr, enrolled.bits, enrolled.bitoff) == (0xB8F3, 2, 0)
    assert enrolled.options[2] == "Pre-Enrolled"

    assert smap.get("EE_ENTRY_DELAY1").addr == 0x101
    assert smap.get("PP_INSTALLER_CODE").default == "8888"  # defaults stay strings
    assert smap.get("PP_G_CODE_1").default == "0000"
    assert smap.get("EE_X10_ACT_BY_ZONES_A").min == 0 and smap.get("EE_X10_ACT_BY_ZONES_A").max == 64
    assert smap.get("EE_X10_ACT_BY_ZONES_A").options is None
    assert smap.get("no such key") is None
    assert "EE_ZONE_TYPE+12" in smap and "nope" not in smap
    with pytest.raises(KeyError):
        smap["nope"]
    assert smap["EE_ZONE_TYPE+12"] is ztype


def test_duplicate_keys_first_one_wins(smap):
    assert smap.duplicate_keys() == ["EE_BS8243_ABORT_TIME", "EE_BS8243_ALARM_CANCEL_TIME"]
    assert smap.get("EE_BS8243_ABORT_TIME").addr == 3030
    assert smap.get("EE_BS8243_ALARM_CANCEL_TIME").addr == 3031
    both = smap.get_all("EE_BS8243_ABORT_TIME")
    assert [s.addr for s in both] == [3030, 3032]
    assert both[0].path[-1] == "BS8243 SETUP" and both[1].path[-1] == "DD243 SETUP"
    assert smap.by_addr(3032) == [both[1]]
    assert smap.get_all("nope") == []


def test_keys_with_stray_spaces(doc, smap):
    keys = [s["key"] for s in doc["settings"]]
    assert "EE_KEYPAD_RFID+10 " in keys  # kept exactly as the map has it
    assert "EE_DET_TEMP_FREEZER 5" in keys
    exact = smap.get("EE_KEYPAD_RFID+10 ")
    assert smap.get("EE_KEYPAD_RFID+10") is exact and exact.base == "EE_KEYPAD_RFID"
    assert exact.device == {"kind": "keypad", "number": 2}
    assert smap.get("EE_DET_TEMP_FREEZER5") is smap.get("EE_DET_TEMP_FREEZER 5")
    assert all(s.base == s.base.strip() for s in smap)


def test_show_if_targets_exist(smap):
    for s in smap:
        for key, value in s.show_if:
            assert smap.get(key) is not None, (s.key, key)
            assert isinstance(value, int)
        assert len({k for k, _ in s.show_if}) <= 1


def test_device_attribution(smap):
    counts = {}
    for s in smap:
        if s.device is not None:
            counts.setdefault(s.device.kind, {}).setdefault(s.device.number, 0)
            counts[s.device.kind][s.device.number] += 1
    assert set(counts) == {"zone", "keyfob", "pendant", "keypad", "siren", "user"}
    assert counts["zone"] == {n: 44 for n in range(1, 65)}
    assert counts["keyfob"] == {n: 7 for n in range(1, 33)}
    assert counts["pendant"] == {n: 9 for n in range(1, 16)}
    assert counts["keypad"] == {n: 17 for n in range(1, 33)}
    assert counts["siren"] == {n: 13 for n in range(1, 9)}
    assert counts["user"] == {1: 1, **{n: 4 for n in range(2, 49)}}
    assert sum(1 for s in smap if s.device is None) == 188
    assert smap.device_numbers("zone") == list(range(1, 65))
    assert set(smap.kinds()) == set(counts)
    # nothing outside a device table is attributed, whatever its key looks like
    for key in ("EE_PARTITIONIG_SET", "PP_G_CODE_1", "EE_ACCOUNT_TEL1", "EE_ENTRY_DELAY1", "EE_X10_BY_KEYFOB_T"):
        s = smap.get(key)
        assert s.device is None and s.base == key and s.kind is None and s.number is None


def test_base_keys(smap):
    def base(key):
        return smap.get(key).base

    assert base("EE_ZONE_TYPE+12") == "EE_ZONE_TYPE"
    assert base("EE_ZONE_RFID+120") == "EE_ZONE_RFID"
    assert base("EE_DETECTOR_MOTION_DISARM_ACTIVITY+24") == "EE_DETECTOR_MOTION_DISARM_ACTIVITY"
    assert base("EE_ZONES_ENROLLED_PARTITON+12+0") == "EE_ZONES_ENROLLED_PARTITON+0"
    assert base("EE_ZONES_ENROLLED_PARTITON+12+2") == "EE_ZONES_ENROLLED_PARTITON+2"
    assert base("EE_DETECTOR_MOTION_CAM_MICROPFONE12") == "EE_DETECTOR_MOTION_CAM_MICROPFONE"
    assert base("EE_DETECTOR_CONTACT_INPUT_112") == "EE_DETECTOR_CONTACT_INPUT_1"  # the 1 is part of the name
    assert base("EE_DET_CONT_REED_SWITCH_N1+12") == "EE_DET_CONT_REED_SWITCH_N1"
    assert base("EE_DET_TEMP_FREEZING 12") == "EE_DET_TEMP_FREEZING"
    assert base("PP_USER_CODE_1") == "PP_USER_CODE"  # literal key outside the repeat
    assert base("PP_USER_CODE_48") == "PP_USER_CODE"
    assert base("EE_USER_PARTITION_LIST+47+1") == "EE_USER_PARTITION_LIST+1"
    assert base("EE_KEYFOBS_AUX_A+3") == "EE_KEYFOBS_AUX_A"
    assert smap.get("PP_USER_CODE_1").device == {"kind": "user", "number": 1}
    assert smap.get("PP_USER_CODE_48").device == {"kind": "user", "number": 48}

    # (kind, number, base) names exactly one setting, and every device of a kind has the same bases
    seen = set()
    per_kind = {}
    for s in smap:
        if s.device is None:
            continue
        ident = (s.device.kind, s.device.number, s.base)
        assert ident not in seen, ident
        seen.add(ident)
        per_kind.setdefault(s.device.kind, {}).setdefault(s.device.number, set()).add(s.base)
    for kind, devices in per_kind.items():
        numbers = sorted(devices)
        reference = devices[numbers[-1]]
        for n in numbers:
            if (kind, n) != ("user", 1):  # user 1 has a code but no partition list in the map
                assert devices[n] == reference, (kind, n)


def test_for_device(smap):
    zone13 = smap.for_device("zone", 13)
    assert len(zone13) == 44
    keys = {s.key for s in zone13}
    assert {"EE_ZONE_CHIME+12", "EE_ZONE_TYPE+12", "EE_ZONE_DESCRIPT+12", "EE_ZONE_RFID+120"} <= keys
    assert {"EE_ZONES_ENROLLED_PARTITON+12+0", "EE_ZONE_ENROLLED+120", "EE_ZONE_SUBTYPE+120"} <= keys
    assert all(s.device.kind == "zone" and s.device.number == 13 and s.device["number"] == 13 for s in zone13)
    assert smap.for_zone(13) == zone13
    assert smap.for_device("ZONE", "13") == zone13
    assert smap.for_device("zone", 65) == [] and smap.for_device("zone", 0) == []
    assert smap.for_device("repeater", 1) == []
    assert len(smap.for_device("keyfob", 32)) == 7 and len(smap.for_device("user", 1)) == 1


def test_zone_convenience(smap):
    chime = smap.zone("EE_ZONE_CHIME", 13)
    assert chime.key == "EE_ZONE_CHIME+12" and chime.addr == 0xA44
    assert smap.zone_setting("EE_ZONE_CHIME", 13) is chime
    assert smap.zone("Chime", 13) is chime and smap.zone("chime", 13) is chime
    assert smap.zone("EE_ZONE_CHIME+12", 13) is chime  # a full key is accepted too
    assert smap.zone("Type", 13).addr == 0x90C
    assert smap.zone("Location", 13).addr == 0x96C
    assert smap.zone("EE_ZONE_RFID", 13).key == "EE_ZONE_RFID+120"
    assert smap.zone("EE_DET_TEMP_FREEZER", 6).key == "EE_DET_TEMP_FREEZER 5"
    assert smap.zone("EE_ZONES_ENROLLED_PARTITON+0", 13).addr == 0x31D
    assert smap.zone("Partition 2", 13).bitoff == 1
    assert smap.zone_key("EE_ZONE_RFID", 13) == "EE_ZONE_RFID+120"
    assert smap.zone_key("EE_ZONE_TYPE", 1) == "EE_ZONE_TYPE+0"
    assert smap.zone_key("EE_ZONE_TYPE", 64) == "EE_ZONE_TYPE+63"
    assert smap.device_setting("keypad", 2, "EE_KEYPAD_RFID").key == "EE_KEYPAD_RFID+10 "
    assert smap.device_setting("user", 1, "Code").key == "PP_USER_CODE_1"
    with pytest.raises(KeyError):
        smap.zone("EE_NOT_A_SETTING", 13)
    with pytest.raises(KeyError):
        smap.zone("EE_ZONE_CHIME", 65)
    with pytest.raises(ValueError):
        smap.zone("alarm led", 13)  # motion, contact and shock detectors each have one
    with pytest.raises(ValueError):
        smap.zone("EE_ZONES_ENROLLED_PARTITON", 13)  # three partitions


def test_by_addr_and_in_range(smap):
    flags7 = {s.key for s in smap.by_addr(0x11B)}
    assert {"EE_FLAGS7_QUICK_ARM", "EE_FLAGS7_LATCH_KEY", "EE_FLAGS7_BACK_LIGHT"} <= flags7
    assert [s.key for s in smap.by_addr(0xA44)] == ["EE_ZONE_CHIME+12"]
    assert [s.key for s in smap.by_addr(0xB8EC)] == ["EE_ZONE_RFID+120"]  # inside the 4 byte ID
    assert smap.by_addr(0xFFFF) == []
    record = {s.key for s in smap.in_range(0xB8EA, 10)}
    assert record == {"EE_ZONE_RFID+120", "EE_ZONE_SUBTYPE+120", "EE_ZONE_ENROLLED+120"}


# ---------------------------------------------------------------- sensitive settings


def test_codes_are_sensitive_and_inside_the_ranges(smap):
    ranges = smap.sensitive_ranges()
    assert ranges == sorted(ranges)
    assert all(start < end for start, end in ranges)
    assert all(a[1] < b[0] for a, b in zip(ranges, ranges[1:]))  # merged: no overlap, no touching

    codes = ["PP_INSTALLER_CODE", "PP_MASTER_INSTALLER_CODE", "PP_DOWNLOAD_CODE", "PP_INSTALLER_DOWNLOAD_CODE",
             "PP_G_CODE_1", "EE_DURES_LOW", "EE_PIN_CODE_NUMBER", "EE_CELL_NET_PASS", "EE_ACCOUNT_TEL1"]  # fmt: skip
    codes += [f"PP_USER_CODE_{n}" for n in range(1, 49)]
    for key in codes:
        s = smap.get(key)
        assert s.sensitive, key
        addr, nbytes = smap.span(s)
        for a in range(addr, addr + nbytes):
            assert in_ranges(a, ranges), (key, hex(a))
        assert smap.is_sensitive(addr, nbytes)

    assert (0x20A, 0x212) in ranges  # installer, master installer and both download codes, merged
    assert (0xA98, 0xA98 + 96) in ranges  # 48 user codes
    assert (0x1F8, 0x1FA) in ranges  # guard code
    assert smap.get("PP_DOWNLOAD_CODE").addr == 0x20E and smap.span(smap.get("PP_DOWNLOAD_CODE")) == (0x20E, 2)

    for s in smap:
        if s.type in ("CODE", "CODE_HEX", "PIN", "ACCOUNT"):
            assert s.sensitive, s.key
    # every range is made of sensitive settings only: nothing ordinary gets masked by accident
    for start, end in ranges:
        for a in range(start, end):
            touching = smap.by_addr(a)
            assert touching and all(s.sensitive for s in touching), hex(a)


def test_ordinary_settings_are_not_sensitive(smap):
    ranges = smap.sensitive_ranges()
    for addr in (0xA44, 0x90C, 0x96C, 0x31D, 0xB8EA, 0x101, 0x118, 0x11B, 0x2EE):
        assert not in_ranges(addr, ranges), hex(addr)
        assert not smap.is_sensitive(addr)
    assert not smap.is_sensitive(0x208, 2) and smap.is_sensitive(0x209, 2)
    # "key" as a word is a secret, KEYFOB is not
    for s in smap:
        if s.device is not None and s.device.kind in ("keyfob", "keypad", "zone", "siren", "pendant"):
            assert not s.sensitive, s.key
    for key in ("EE_X10_BY_KEYFOB_T", "EE_FLAGS8_BYPASS_MODE", "EE_CELL_NET_APN", "EE_ZONE_TYPE+12"):
        assert not smap.get(key).sensitive, key
    # option lists cannot hold a secret; these share a flags byte with ordinary settings
    for key in ("EE_FLAGS7_LATCH_KEY", "EE_ARMING_KEY_OPTIONS", "EE_FLAGS4_SEND_CS_WAS_ALARM"):
        assert smap.get(key).options and not smap.get(key).sensitive, key
    assert sum(1 for s in smap if s.sensitive) == 62


# ---------------------------------------------------------------- decode / encode


def test_bits_encode_keeps_neighbouring_bits(smap):
    part1 = smap.get("EE_ZONES_ENROLLED_PARTITON+12+0")
    part2 = smap.get("EE_ZONES_ENROLLED_PARTITON+12+1")
    assert smap.encode(part1, 1, b"\xf4") == b"\xf5"
    assert smap.encode(part1, 0, b"\xff") == b"\xfe"
    assert smap.encode(part2, 1, b"\x00") == b"\x02"
    assert smap.encode(part2, 0, b"\xff") == b"\xfd"
    assert smap.encode(part1, "enable", b"\x00") == b"\x01"
    assert smap.encode(part1, "DISABLE", b"\xab") == b"\xaa"
    assert smap.encode(part1, True, b"\x00") == b"\x01"
    assert smap.decode(part1, b"\xf5") == 1 and smap.decode(part2, b"\xf5") == 0

    bypass = smap.get("EE_FLAGS8_BYPASS_MODE")  # two bits at bit 6
    assert (bypass.bits, bypass.bitoff, bypass.mask) == (2, 6, 0xC0)
    for current in (0x00, 0x3F, 0xFF, 0xA5):
        for value in bypass.options:
            new = smap.encode(bypass, value, bytes([current]))
            assert len(new) == 1
            assert new[0] & 0x3F == current & 0x3F  # the other six bits are untouched
            assert smap.decode(bypass, new) == value

    with pytest.raises(ValueError):
        smap.encode(part1, 1)  # a shared byte needs its current content
    with pytest.raises(ValueError):
        smap.encode(part1, 1, b"\x00\x00")
    with pytest.raises(ValueError):
        smap.encode(part1, 2, b"\x00")
    with pytest.raises(ValueError):
        smap.encode(part1, -1, b"\x00")
    with pytest.raises(ValueError):
        smap.encode(part1, "maybe", b"\x00")


def test_every_flag_write_only_changes_its_own_bits(smap):
    checked = 0
    for s in smap:
        if s.type != "BITS" or not s.options:
            continue
        for current in (b"\x00", b"\xff", b"\x5a"):
            for value in s.options:
                new = smap.encode(s, value, current)
                assert (new[0] ^ current[0]) & ~s.mask & 0xFF == 0, s.key
                assert smap.decode(s, new) == value, s.key
        checked += 1
    assert checked == 778


def test_byte_encode_and_labels(smap):
    ztype = smap.get("EE_ZONE_TYPE+12")
    assert smap.encode(ztype, 0) == b"\x00"
    assert smap.encode(ztype, 7, b"\x00") == b"\x07"
    assert smap.encode(ztype, "7") == b"\x07"
    assert smap.encode(ztype, "12.Non-Alarm") == b"\x00"
    assert smap.encode(ztype, "12.non-alarm") == b"\x00"
    assert smap.encode(ztype, "Non-Alarm") == b"\x00"  # menu number left out
    assert smap.encode(ztype, "perimeter") == b"\x07"
    assert smap.encode(ztype, "  6.  Perimeter ") == b"\x07"
    assert smap.value_for_label(ztype, "Exit/Entry 1") == 4
    assert smap.decode(ztype, b"\x07") == 7
    assert smap.label_for(ztype, 7) == "6. Perimeter"
    assert smap.label_for(ztype, 99) == "99"
    for bad in (99, 256, -1, "Nonsense", "", None, 1.5, b"\x01", True, False):
        with pytest.raises(ValueError):
            smap.encode(ztype, bad)
    assert smap.value_for_label(ztype, "24h silent") == 9  # "8. 24h silent"
    with pytest.raises(ValueError):
        smap.value_for_label(ztype, "8. 24h")
    with pytest.raises(ValueError):
        smap.encode(ztype, 7, b"\x00\x00")
    with pytest.raises(ValueError):
        smap.decode(ztype, b"")
    with pytest.raises(TypeError):
        smap.decode(ztype, "07")

    chime = smap.get("EE_ZONE_CHIME+12")
    assert smap.encode(chime, "Melody-Chime") == b"\x01"
    assert smap.label_for(chime, smap.decode(chime, b"\x02")) == "zone name-chime"
    with pytest.raises(ValueError):
        smap.encode(chime, 3)

    ranged = smap.get("EE_X10_ACT_BY_ZONES_A")  # no options, min 0 max 64
    assert smap.encode(ranged, 64) == b"\x40" and smap.encode(ranged, "0x10") == b"\x10"
    with pytest.raises(ValueError):
        smap.encode(ranged, 65)

    activity = smap.get("EE_DETECTOR_MOTION_DISARM_ACTIVITY+24")  # 16 bit, little-endian
    assert smap.span(activity) == (0xC19E, 2)
    assert smap.encode(activity, 300) == b"\x2c\x01"
    assert smap.decode(activity, b"\x2c\x01") == 300
    assert smap.decode(activity, b"\xff\xff") == 65535
    assert smap.label_for(activity, 65535) == "NOT Active"
    assert smap.encode(activity, "yes + 5m delay") == b"\x2c\x01"
    with pytest.raises(ValueError):
        smap.encode(activity, 301)


def test_code_types_use_the_proven_byte_order(smap):
    duress = smap.get("EE_DURES_LOW")  # a panel EEPROM image holds 25 80 here
    assert smap.decode(duress, bytes.fromhex("2580")) == "2580"
    assert smap.encode(duress, "2580") == bytes.fromhex("2580")
    user = smap.get("PP_USER_CODE_3")
    assert smap.encode(user, "0042") == b"\x00\x42"
    assert smap.encode(user, 42) == b"\x00\x42"
    assert smap.encode(user, 9999) == b"\x99\x99"
    assert smap.decode(user, b"\x12\x34") == "1234"
    for bad in ("123", "12345", "12a4", "abcd", -1, 10000, None, True, 1.0):
        with pytest.raises(ValueError):
            smap.encode(user, bad)

    download = smap.get("PP_DOWNLOAD_CODE")
    assert smap.decode(download, b"\xaa\xaa") == "aaaa" == download.default
    assert smap.decode(download, b"\x56\x50") == "5650"
    assert smap.encode(download, "5650") == b"\x56\x50"
    assert smap.encode(download, "AaBb") == b"\xaa\xbb"
    for bad in ("aaa", "aaaaa", "gggg", 0xAAAA):
        with pytest.raises(ValueError):
            smap.encode(download, bad)

    account = smap.get("EE_ACCOUNT_TEL1")  # a panel EEPROM image holds 00 12 34 here
    assert smap.decode(account, bytes.fromhex("001234")) == "001234" == account.default
    assert smap.encode(account, "00B234") == bytes.fromhex("00b234")
    with pytest.raises(ValueError):
        smap.encode(account, "1234")


def test_time_and_string(smap):
    lockout = smap.get("PP_X10_STOP_HOUR_MIN")  # a panel EEPROM image holds 13 00 here
    assert smap.decode(lockout, b"\x13\x00") == "19:00" == lockout.default
    assert smap.encode(lockout, "19:00") == b"\x13\x00"
    assert smap.encode(lockout, "7:05") == b"\x07\x05"
    assert smap.encode(lockout, (23, 59)) == b"\x17\x3b"
    for bad in ("24:00", "12:60", "noon", 1200, None):
        with pytest.raises(ValueError):
            smap.encode(lockout, bad)

    apn = smap.get("EE_CELL_NET_APN")
    assert smap.span(apn) == (1135, 40)
    assert smap.decode(apn, bytes(40)) == "" == apn.default
    raw = smap.encode(apn, "internet")
    assert raw == b"internet" + bytes(32)
    assert smap.decode(apn, raw) == "internet"
    assert smap.decode(apn, b"abc" + b"\xff" * 37) == "abc"
    assert smap.encode(apn, "x" * 39) == b"x" * 39 + b"\x00"  # a terminator always remains
    for bad in ("x" * 40, "caf\xe9", "tab\there", 5, None):
        with pytest.raises(ValueError):
            smap.encode(apn, bad)


def test_unproven_types_decode_but_refuse_to_encode(smap):
    rfid = smap.get("EE_ZONE_RFID+120")
    assert smap.decode(rfid, bytes.fromhex("271e0000")) == 0x1E27  # little-endian
    phone = smap.get("EE_PRIVTEL1")
    assert smap.decode(phone, b"\xff" * 8) == "ffffffffffffffff" == phone.default
    pin = smap.get("EE_PIN_CODE_NUMBER")
    assert smap.decode(pin, b"\xff" * 4) == "ffffffff" == pin.default
    assert smap.decode(smap.get("EE_OUTSIDE_ACCESS_DIGIT"), b"\xff") == "ff"
    ip = smap.get("EE_FIRST_RCVR_IP")
    assert smap.decode(ip, bytes(6)) == "000.000.000.000" == ip.default
    assert smap.decode(ip, b"\xff" * 6) == "ffffffffffff"
    for s, value in ((rfid, 1), (phone, "0123456789"), (pin, "1234"), (ip, "192.168.000.001")):
        assert not s.writable
        with pytest.raises(NotImplementedError):
            smap.encode(s, value, bytes(s.nbytes))
    assert smap.get("EE_ZONE_TYPE+12").writable and smap.get("PP_USER_CODE_3").writable


def test_every_setting_decodes_and_writable_ones_round_trip(smap):
    types = set()
    for s in smap:
        types.add(s.type)
        addr, nbytes = smap.span(s)
        assert addr == s.addr and nbytes == s.nbytes >= 1
        for fill in (b"\x00", b"\xff"):
            value = smap.decode(s, fill * nbytes)
            assert isinstance(value, (int, str)), s.key
            assert isinstance(smap.label_for(s, value), str)
        if s.options:
            for number, label in s.options.items():
                current = b"\xa5" * nbytes
                raw = smap.encode(s, number, current)
                assert len(raw) == nbytes and smap.decode(s, raw) == number, s.key
                assert smap.encode(s, label, current) == raw, (s.key, label)
    assert types == {"BYTE", "BITS", "BYTES", "RFID", "CODE", "CODE_HEX", "PIN", "PHONE", "ACCOUNT",
                     "IP_STRING", "STRING", "TIME"}  # fmt: skip


def test_applies(smap):
    chime = smap.get("EE_ZONE_CHIME+12")
    asked = []

    def lookup_as(value):
        def lookup(key):
            asked.append(key)
            return value

        return lookup

    assert smap.applies(chime, lookup_as(45)) is True  # contact vanish
    assert set(asked) == {"EE_ZONE_SUBTYPE+120"}
    assert smap.applies(chime, lookup_as(21)) is False  # smoke detector: no chime
    assert smap.applies(chime, lookup_as(None)) is False  # unknown matches nothing
    part = smap.get("EE_ZONES_ENROLLED_PARTITON+12+0")
    assert smap.applies(part, {"EE_PARTITIONIG_SET": 1}.get) is True
    assert smap.applies(part, {"EE_PARTITIONIG_SET": 0}.get) is False
    always = smap.get("EE_ZONE_TYPE+12")
    assert always.show_if == ()

    def boom(key):
        raise AssertionError("lookup must not be called when there is no show_if")

    assert smap.applies(always, boom) is True


def test_rf_classes(doc, smap):
    assert doc["rf_classes"]["45"] == {"prefix": "104", "name": "Contact Vanish"}
    assert doc["rf_classes"]["1"] == {"prefix": "120", "name": "Motion"}  # not a keyfob, pendant or siren
    assert doc["rf_classes"]["255"]["prefix"] is None  # "Invalid Subtype" is not a prefix
    assert doc["rf_classes"]["43"] == {"prefix": None, "name": "Universal"}
    assert doc["rf_classes"] == doc["rf_classes_by_kind"]["zone"]
    assert doc["rf_classes_by_kind"]["keyfob"]["1"]["prefix"] == "300"
    assert doc["rf_classes_by_kind"]["pendant"]["1"]["prefix"] == "320"
    assert doc["rf_classes_by_kind"]["keypad"]["1"]["prefix"] == "370"
    assert doc["rf_classes_by_kind"]["siren"]["1"] == {"prefix": "410", "name": "Siren Outdoor"}

    assert smap.rf_classes["45"]["prefix"] == "104"
    assert smap.rf_classes[45] == {"prefix": "104", "name": "Contact Vanish"}
    assert smap.rf_classes.get(45)["name"] == "Contact Vanish" and smap.rf_classes.get(9) is None
    assert 45 in smap.rf_classes and "45" in smap.rf_classes and 9 not in smap.rf_classes
    assert smap.rf_class_for_prefix("104") == 45 and smap.rf_class_for_prefix(104) == 45
    assert smap.rf_class_for_prefix("120") == 1
    assert smap.rf_class_for_prefix("300") is None  # a keyfob prefix is not a zone class
    assert smap.rf_class_for_prefix("300", "keyfob") == 1
    assert smap.rf_class_for_prefix("999") is None
    assert smap.kind_for_prefix("104") == "zone" and smap.kind_for_prefix("410") == "siren"
    assert smap.kind_for_prefix("000") is None and smap.kind_for_prefix("999") is None
    assert smap.rf_class_info(45) == {"prefix": "104", "name": "Contact Vanish"}
    assert smap.rf_class_info(2, "siren")["prefix"] == "400"
    assert smap.rf_class_info(200) is None
    prefixes = [v["prefix"] for v in smap.rf_classes.values() if v["prefix"]]
    assert len(prefixes) == len(set(prefixes)) == 25


def test_options_answer_int_and_string_keys(smap):
    chime = smap.get("EE_ZONE_CHIME+12")
    assert chime.options[1] == chime.options["1"] == "melody-chime"
    assert list(chime.options) == [0, 1, 2]
    assert chime.choices is chime.options
    assert smap.get("PP_USER_CODE_3").options is None and smap.get("PP_USER_CODE_3").choices == {}
    # identical option lists are shared between the 64 zones rather than copied
    assert smap.get("EE_ZONE_CHIME+0").options is chime.options

