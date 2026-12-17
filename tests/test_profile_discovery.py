"""名冊缺漏只作診斷，舊快取不代表可用額度。"""
import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine" / "scripts"))
import accounts
import dispatch
import homes


def test_profile_sources_and_registration(tmp_path):
    with patch.dict(os.environ, homes.isolated_environ(tmp_path), clear=True):
        home = accounts.t3_home()
        assert home == tmp_path / ".t3" / "userdata"
        cache = home.parent / "caches"
        cache.mkdir(parents=True)
        desk = Path(os.environ["APPDATA"]) / "t3-deskcat" / "agy-profiles"
        for name in ("both", "disabled", "active", "desk", "cache", "bad", "t3"):
            iid = "antigravity_" + name
            if name != "desk":
                (cache / (iid + ".json")).write_text("stale")
            if name in ("both", "disabled", "active", "t3"):
                key = hashlib.sha256(iid.encode()).hexdigest()
                (home / "providers" / "antigravity" / key / "usage-home").mkdir(parents=True)
            if name not in ("cache", "t3"):
                suffix = hashlib.sha256(("ag:" + iid).encode()).hexdigest()[:10]
                (desk / (iid + "-" + ("invalid" if name == "bad" else suffix))).mkdir(parents=True)
        settings = home / "settings.json"
        settings.write_text("invalid")
        assert accounts.unregistered_profiles() is None
        assert "無法核對" in dispatch.profile_notice(None)
        settings.write_text(json.dumps({"providerInstances": {
            "antigravity_active": {}, "antigravity_disabled": {"enabled": False}}}))
        found = accounts.unregistered_profiles()
        assert found == {"antigravity_both": ["T3", "DeskCat"], "antigravity_desk": ["DeskCat"],
                         "antigravity_t3": ["T3"]}
        assert "不派工" in dispatch.profile_notice(found)
        assert dispatch.profile_notice({}) == ""
        os.environ["T3CODE_HOME"] = str(home.parent)
        assert accounts.unregistered_profiles() == {"antigravity_both": ["T3"], "antigravity_t3": ["T3"]}


def test_missing_settings_and_cache_without_host_appdata(tmp_path):
    home = tmp_path / "isolated"
    with patch.dict(os.environ, homes.isolated_environ(home), clear=True):
        assert accounts.unregistered_profiles() == {}
        os.environ["APPDATA"] = str(tmp_path / "outside")
        for base, iid in ((tmp_path / "outside", "antigravity_outside"), (home / ".config", "antigravity_Work")):
            suffix = hashlib.sha256(("ag:" + iid).encode()).hexdigest()[:10]
            (base / "t3-deskcat" / "agy-profiles" / (iid + "-" + suffix)).mkdir(parents=True)
        assert accounts.unregistered_profiles() == {"antigravity_Work": ["DeskCat"]}
        del os.environ["APPDATA"]
        key = hashlib.sha256(b"antigravity_unknown").hexdigest()
        (accounts.t3_home() / "providers" / "antigravity" / key / "usage-home").mkdir(parents=True)
        assert accounts.unregistered_profiles() == {"antigravity_Work": ["DeskCat"],
                                                    "未識別目錄-" + key[:12]: ["T3"]}
        suffix = hashlib.sha256(b"ag:antigravity_Mixed").hexdigest()[:10]
        desk = home / ".config" / "t3-deskcat" / "agy-profiles"
        (desk / ("antigravity_mixed-" + suffix)).mkdir()
        assert accounts.unregistered_profiles()["未識別目錄-" + suffix] == ["DeskCat"]
