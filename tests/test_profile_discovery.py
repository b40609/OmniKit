"""名冊缺漏只作診斷，舊快取不代表可用額度。"""
import hashlib
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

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


def test_permission_error_fails_closed(tmp_path):
    h = tmp_path / "h"
    with patch.dict(os.environ, homes.isolated_environ(h), clear=True):
        ud = accounts.t3_home()
        ud.mkdir(parents=True)
        (ud / "settings.json").write_text('{"providerInstances":{}}', encoding="utf-8")
        (ud.parent / "caches").mkdir(parents=True)
        (ud.parent / "caches" / "antigravity_t3.json").write_text("{}", encoding="utf-8")
        key = hashlib.sha256(b"antigravity_t3").hexdigest()
        (ud / "providers" / "antigravity" / key / "usage-home").mkdir(parents=True)
        suf = hashlib.sha256(b"ag:antigravity_desk").hexdigest()[:10]
        (Path(os.environ["APPDATA"]) / "t3-deskcat" / "agy-profiles" / f"antigravity_desk-{suf}").mkdir(parents=True)
        real_scandir = os.scandir

        def deny(names):
            def _fake(p=".", *a, **kw):
                if Path(p).name in names:
                    raise PermissionError("denied")
                return real_scandir(p, *a, **kw)
            return _fake

        with patch("os.scandir", side_effect=deny({"antigravity", "agy-profiles"})):
            assert accounts.unregistered_profiles() is None
        with patch("os.scandir", side_effect=deny({"caches"})):
            assert accounts.unregistered_profiles() is None


def test_default_antigravity_non_prefix_and_acp_only_dir(tmp_path):
    h = tmp_path / "h"
    with patch.dict(os.environ, homes.isolated_environ(h), clear=True):
        ud = accounts.t3_home()
        ud.mkdir(parents=True)
        (ud.parent / "caches").mkdir(parents=True)
        (ud / "settings.json").write_text(
            '{"providerInstances":{"antigravity_a":{"driver":"antigravity"}}}',
            encoding="utf-8",
        )
        desk = Path(os.environ["APPDATA"]) / "t3-deskcat" / "agy-profiles"
        for iid in ("antigravity", "ag_spare"):
            (ud.parent / "caches" / f"{iid}.json").write_text("{}", encoding="utf-8")
            suf = hashlib.sha256(("ag:" + iid).encode()).hexdigest()[:10]
            (desk / f"{iid}-{suf}").mkdir(parents=True)
            key = hashlib.sha256(iid.encode()).hexdigest()
            (ud / "providers" / "antigravity" / key / "usage-home").mkdir(parents=True)
        acp_key = hashlib.sha256(b"antigravity_acp").hexdigest()
        (ud / "providers" / "antigravity" / acp_key / "antigravity-acp").mkdir(parents=True)
        (ud.parent / "caches" / "antigravity_acp.json").write_text("{}", encoding="utf-8")
        anon_key = hashlib.sha256(b"ag_anon_only").hexdigest()
        (ud / "providers" / "antigravity" / anon_key / "antigravity-acp").mkdir(parents=True)
        got = accounts.unregistered_profiles()
        assert got == {
            "ag_spare": ["T3", "DeskCat"],
            "antigravity_acp": ["T3"],
            f"未識別目錄-{anon_key[:12]}": ["T3"],
        }


def test_unregistered_cache_never_hides_deskcat_profile(tmp_path):
    h = tmp_path / "h"
    with patch.dict(os.environ, homes.isolated_environ(h), clear=True):
        ud = accounts.t3_home()
        ud.mkdir(parents=True)
        (ud.parent / "caches").mkdir(parents=True)
        (ud / "settings.json").write_text('{"providerInstances":{}}', encoding="utf-8")
        iid = "antigravity_" + "a" * 35 + ".x"
        suf = hashlib.sha256(("ag:" + iid).encode()).hexdigest()[:10]
        desk = Path(os.environ["APPDATA"]) / "t3-deskcat" / "agy-profiles"
        alt_dir = desk / f"{iid.lower()[:48].rstrip('.')}-{suf}"
        alt_dir.mkdir(parents=True)
        cf = ud.parent / "caches" / f"{iid}.json"
        cf.write_text("{}", encoding="utf-8")
        with_cache = accounts.unregistered_profiles()
        cf.unlink()
        without_cache = accounts.unregistered_profiles()
        assert with_cache == {f"未識別目錄-{suf}": ["DeskCat"]}
        assert without_cache == {f"未識別目錄-{suf}": ["DeskCat"]}
        alt_dir.rmdir()
        exact_dir = desk / f"{iid.lower().strip('.')[:48]}-{suf}"
        exact_dir.mkdir(parents=True)
        cf.write_text("{}", encoding="utf-8")
        assert accounts.unregistered_profiles() == {iid: ["DeskCat"]}


def test_brief_and_show_unregistered_profile_contract(tmp_path, capsys, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    h = tmp_path / "h"
    env = homes.isolated_environ(h)
    ud, caches, st = h / ".t3" / "userdata", h / ".t3" / "caches", h / ".omnikit"
    ud.mkdir(parents=True)
    caches.mkdir(parents=True)
    (st / "profiles" / "ex").mkdir(parents=True)
    (st / "config.json").write_text(json.dumps({"profile": "ex", "repo": str(root)}), encoding="utf-8")
    (st / "profiles" / "ex" / "dispatch.md").write_text(
        "```yaml\ninstances:\n  ag_low:\n    driver: antigravity\n    owner: self\n"
        "    tos_ack: ok\n    classes: [gemini-carbon, gemini-pro]\n```\n",
        encoding="utf-8",
    )
    now = datetime.now(UTC)
    (ud / "settings.json").write_text(
        '{"providerInstances":{"ag_low":{"driver":"antigravity","enabled":true}}}',
        encoding="utf-8",
    )
    (caches / "ag_low.json").write_text(
        json.dumps({"usageLimits": {"checkedAt": now.isoformat(), "windows": [
            {"id": "gemini-weekly", "usedPercent": 98, "resetsAt": (now + timedelta(hours=70)).isoformat()},
            {"id": "gemini-5h", "usedPercent": 0, "resetsAt": (now + timedelta(hours=1)).isoformat()},
        ]}}),
        encoding="utf-8",
    )
    (caches / "ag_spare.json").write_text("{}", encoding="utf-8")
    (ud / "providers" / "antigravity" / hashlib.sha256(b"ag_spare").hexdigest() / "antigravity-acp").mkdir(parents=True)

    monkeypatch.setattr(homes, "HOME", h)
    monkeypatch.setattr(dispatch.profiles, "STATE", st)
    monkeypatch.setattr(dispatch, "test_tampering_alert_for", lambda *_: None)
    with patch.dict(os.environ, env, clear=True):
        capsys.readouterr()
        assert dispatch.main(["brief", "--task", "docs", "--author-class", "codex",
                              "--work", "ex", "--project", "Ex", "--json"]) == 0
        io_docs = capsys.readouterr()
        docs_doc = json.loads(io_docs.out)
        assert io_docs.err == ""
        assert docs_doc["review"].get("policy_missing") is True
        assert docs_doc["account_audit"] == []
        assert docs_doc["unregistered_profiles"] == {"ag_spare": ["T3"]}

        assert dispatch.main(["brief", "--task", "docs", "--author-class", "codex",
                              "--work", "ex", "--project", "Ex"]) == 0
        io_docs_txt = capsys.readouterr()
        assert io_docs_txt.err == ""
        assert "ag_spare" not in io_docs_txt.out

        verify_args = ["brief", "--agent", "codex", "--task", "verify", "--author-class", "codex",
                       "--work", "ex", "--project", "Ex"]
        assert dispatch.main(verify_args) == 0
        io_ver = capsys.readouterr()
        assert io_ver.err == ""
        assert "ag_low" in io_ver.out and "ag_spare" in io_ver.out
        assert len(io_ver.out.rstrip("\n").encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES

        with pytest.raises(SystemExit) as exc:
            dispatch.main([*verify_args, "--track"])
        io_track = capsys.readouterr()
        assert io_track.err == ""
        assert "ag_low" in str(exc.value) and "ag_spare" in str(exc.value)
        assert len(str(exc.value).encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES

        assert dispatch.main(["show", "--agent", "codex", "--json"]) == 0
        show_doc = json.loads(capsys.readouterr().out)
        assert show_doc["unregistered_profiles"] == {"ag_spare": ["T3"]}
        assert any("ag_spare" in h_line for h_line in show_doc["model_hints"])

        desk = Path(env["APPDATA"]) / "t3-deskcat" / "agy-profiles"
        for i in range(60):
            iid = f"antigravity_extra_{i:02d}"
            suf = hashlib.sha256(("ag:" + iid).encode()).hexdigest()[:10]
            (desk / f"{iid}-{suf}").mkdir(parents=True)
        assert dispatch.main(verify_args) == 0
        io_many = capsys.readouterr()
        assert io_many.err == ""
        assert len(io_many.out.rstrip("\n").encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
        assert "61 個" in io_many.out and "ag_low" in io_many.out

        with pytest.raises(SystemExit) as exc_many:
            dispatch.main([*verify_args, "--track"])
        assert len(str(exc_many.value).encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
        assert "61 個" in str(exc_many.value)

        (ud / "settings.json").write_text("broken", encoding="utf-8")
        assert dispatch.main(verify_args) == 0
        io_broken = capsys.readouterr()
        assert io_broken.err == ""
        assert "無法核對" in io_broken.out
        assert dispatch.main(["show", "--agent", "codex", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["unregistered_profiles"] is None
