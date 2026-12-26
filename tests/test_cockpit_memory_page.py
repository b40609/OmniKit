"""Q2／Q16：Cockpit 收斂為三頁（環境設定、健康診斷、記憶瀏覽）與記憶瀏覽頁的 API 契約、安全邊界。"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.cockpit import memory_view, server

sys.path.insert(0, str(ROOT / "engine" / "scripts"))  # memory_view 已加過；這裡寫明，下面的 import 不靠副作用

import mem
import mem_gate
import mem_notes

TOKEN = "mem-page-token"
PID = "DemoProj"
STATIC = ROOT / "engine" / "cockpit" / "static"


def http_json(url: str, *, method: str = "GET", payload: dict | None = None, headers: dict | None = None,
              token: str | None = TOKEN) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token and method != "GET":
        req.add_header("X-OmniKit-Token", token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def _serve(app: server.CockpitApp):
    httpd = server.create_server("127.0.0.1", 0, app=app)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


@pytest.fixture()
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: [str(tmp_path / "no-such-temp")])
    state, home, proj = tmp_path / "state", tmp_path / "home", tmp_path / "work" / PID
    for p in (state / "cockpit", home, proj / ".git"):
        p.mkdir(parents=True, exist_ok=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": PID, "name": PID, "path": str(proj)}]}), encoding="utf-8")
    env = {"OMNIKIT_DOMAIN_RULES": "", "PATH": ""}
    pit = mem_notes.write_note(state, PID, "pitfall", "Windows 的 pytest 暫存目錄權限衝突，改用 basetemp", title="pytest 暫存權限",
                               written_by="agent", session="sess-alpha-0001", domain="personal", env=env)
    summ = mem_notes.write_note(state, PID, "summary", "完成記憶頁三清單與搜尋", written_by="user",
                                session="sess-alpha-0001", domain="personal", env=env)
    foreign = mem_notes.write_note(state, PID, "pitfall", "公司機密專案的暫存目錄規則", title="別領域的踩坑",
                                   written_by="agent", domain="work", env=env)
    dec = mem.decide(state, PID, title="記憶頁只做看搜忘", why="Q16 定案", revisit_when="要線上編輯時",
                     domain="personal", decided_by="user", source="使用者原話：第一版只做看、搜、忘", env=env)
    assert pit["ok"] and summ["ok"] and foreign["ok"] and dec["ok"], (pit, summ, foreign, dec)
    app = server.CockpitApp(state_dir=state, home_dir=home, default_repo_root=None, t3_runner=lambda _p: [],
                            cache_ttl=0, allowed_hosts={"box.example.ts.net"}, token=TOKEN, mem_env=env)
    httpd, base = _serve(app)
    try:
        yield {"state": state, "home": home, "env": env, "base": base,
               "pit": pit["id"], "summ": summ["id"], "foreign": foreign["id"], "dec": dec["id"]}
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_memory_lists_show_date_session_author_status_and_hide_other_domain(box):
    st, projects = http_json(f"{box['base']}/api/memory")
    assert st == 200 and projects["isolated"] is False and [p["id"] for p in projects["projects"]] == [PID]
    st, view = http_json(f"{box['base']}/api/memory/{PID}")
    assert st == 200 and view["domain"] == "personal"
    lists = view["lists"]
    assert set(lists) == {"decision", "pitfall", "summary"}
    assert view["counts"] == {"decision": 1, "pitfall": 1, "summary": 1}
    pit = lists["pitfall"][0]
    assert pit["id"] == box["pit"] and pit["session"] == "sess-alpha-0001" and pit["by"] == "agent"
    assert pit["status"] == "active" and pit["label"] == "未驗證，用前先查" and pit["date"] and pit["editable"] is True
    assert pit["domain"] == "personal"
    summ = lists["summary"][0]
    assert summ["by"] == "user" and summ["label"] == "" and summ["verified"] is True
    dec = lists["decision"][0]
    assert dec["id"] == box["dec"] and dec["editable"] is False and dec["by"] == "user"
    dumped = json.dumps(view, ensure_ascii=False)
    assert box["foreign"] not in dumped and "公司機密" not in dumped  # 領域硬隔離
    assert view["optional"]["status"] == "實驗中" and view["optional"]["enabled_any"] is False


def test_memory_search_is_domain_scoped(box):
    st, res = http_json(f"{box['base']}/api/memory/{PID}/search?q=" + urllib.parse.quote("暫存目錄"))
    assert st == 200 and res["domain"] == "personal"
    ids = [r["id"] for r in res["results"]]
    assert box["pit"] in ids and box["foreign"] not in ids
    assert "公司機密" not in json.dumps(res, ensure_ascii=False)
    hit = next(r for r in res["results"] if r["id"] == box["pit"])
    assert hit["label"] == "未驗證，用前先查" and hit["editable"] is True
    st, bad = http_json(f"{box['base']}/api/memory/{PID}/search?q=")
    assert st == 400 and "關鍵詞" in bad["error"]


def test_forget_and_supersede_local_only_with_token_and_domain_guard(box):
    base = box["base"]
    for hdrs, tok in (({}, None), ({}, "wrong"), ({"Host": "box.example.ts.net"}, TOKEN),
                      ({"X-Forwarded-For": "100.64.0.9"}, TOKEN), ({"Sec-Fetch-Site": "cross-site"}, TOKEN),
                      ({"Origin": "http://evil.example"}, TOKEN)):
        st, body = http_json(f"{base}/api/memory/{PID}/forget", method="POST", payload={"doc_id": box["pit"]},
                             headers=hdrs, token=tok)
        assert st == 403, (hdrs, tok, body)
    assert mem_notes.find_note(box["state"], PID, box["pit"]) is not None
    st, _ = http_json(f"{base}/api/memory/{PID}", headers={"Host": "evil.example"})
    assert st == 403
    st, view = http_json(f"{base}/api/memory/{PID}", headers={"Host": "box.example.ts.net"})
    assert st == 200 and view["counts"]["pitfall"] == 1  # Tailscale 可以看

    for act in ("forget", "supersede"):  # 決策：網頁唯讀
        st, body = http_json(f"{base}/api/memory/{PID}/{act}", method="POST", payload={"doc_id": box["dec"]})
        assert st == 403 and "決策" in body["error"]
    assert any(str(d["meta"]["id"]) == box["dec"] for d in mem.list_decisions(box["state"], PID))
    for act in ("forget", "supersede"):  # 別的領域寫下的：當作找不到，檔案不動
        st, body = http_json(f"{base}/api/memory/{PID}/{act}", method="POST", payload={"doc_id": box["foreign"]})
        assert st == 404, body
    assert mem_notes.find_note(box["state"], PID, box["foreign"]) is not None

    st, res = http_json(f"{base}/api/memory/{PID}/supersede", method="POST", payload={"doc_id": box["summ"]})
    assert st == 200 and res["status"] == "superseded"
    st, view = http_json(f"{base}/api/memory/{PID}")
    assert view["lists"]["summary"][0]["status"] == "superseded"
    st, res = http_json(f"{base}/api/memory/{PID}/forget", method="POST", payload={"doc_id": box["pit"]})
    assert st == 200 and res["deleted_file"] is True
    assert mem_notes.find_note(box["state"], PID, box["pit"]) is None
    st, view = http_json(f"{base}/api/memory/{PID}")
    assert view["counts"]["pitfall"] == 0
    st, again = http_json(f"{base}/api/memory/{PID}/forget", method="POST", payload={"doc_id": box["pit"]})
    assert st == 200 and again.get("already") is True


def test_isolated_env_reads_and_writes_nothing(box):
    iso = server.CockpitApp(state_dir=box["state"], home_dir=box["home"], default_repo_root=None, t3_runner=lambda _p: [],
                            cache_ttl=0, allowed_hosts=set(), token=TOKEN, mem_env={**box["env"], "OMNIKIT_BLIND": "1"})
    httpd, base = _serve(iso)
    try:
        st, res = http_json(f"{base}/api/memory")
        assert st == 200 and res["isolated"] is True and res["projects"] == []
        st, _ = http_json(f"{base}/api/memory/{PID}")
        assert st == 403
        st, _ = http_json(f"{base}/api/memory/{PID}/forget", method="POST", payload={"doc_id": box["pit"]})
        assert st == 403
        assert mem_notes.find_note(box["state"], PID, box["pit"]) is not None
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_last_start_injection_recorded_by_stop_and_domain_gated(box, tmp_path: Path):
    state, env = box["state"], box["env"]
    block = f"⟦omnikit-mem hv1 {PID}⟧\n有效決策（personal）：\n- D-1：示範\n⟦/omnikit-mem⟧"
    tpath = tmp_path / "t.jsonl"
    tpath.write_text("\n".join([
        json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [block]}}),
        json.dumps({"type": "user", "message": {"content": "hi"}}),
    ]) + "\n", encoding="utf-8")
    assert mem_notes.extract_start_injection(tpath) == block
    assert mem_notes.extract_start_injection(tmp_path / "missing.jsonl") == ""
    mem_notes.note_session_stop(state, PID, "claude", "sess-beta-0002", 5, domain="personal", env=env,
                                start_injection=mem_notes.extract_start_injection(tpath))
    mem_notes.note_session_stop(state, PID, "claude", "sess-beta-0002", 1, domain="personal", env=env)  # 後續 Stop 沿用
    st, view = http_json(f"{box['base']}/api/memory/{PID}")
    ls = view["last_start"]
    assert st == 200 and ls["recorded"] is True and ls["text"] == block and ls["session"] == "sess-beta-0002"
    assert "⟦omnikit-mem" in ls["next_preview"]
    marker = mem_notes.read_last_session(state, PID)
    marker["start_domain"] = "work"
    (mem.mem_dir(state, PID) / "last-session.json").write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
    st, view = http_json(f"{box['base']}/api/memory/{PID}")
    assert view["last_start"]["recorded"] is False and view["last_start"]["text"] == "" and view["last_start"]["session"] == ""


def test_memory_view_rejects_bad_project_id(box):
    st, _ = http_json(f"{box['base']}/api/memory/" + urllib.parse.quote("..\\evil"))
    assert st in (400, 404)
    with pytest.raises(FileNotFoundError):
        memory_view.project_view(box["state"], "NoSuchProj", env=box["env"], home=box["home"])


def test_static_ui_converged_to_three_pages():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert sorted(set(re.findall(r'data-tab="([a-z]+)"', html))) == ["health", "memory", "settings"]
    for label in ("環境設定", "健康診斷", "記憶瀏覽", "上一場開場實際注入", "忘掉", "標成已取代"):
        assert label in html + js, label
    # 「未驗證，用前先查」的字樣由後端給（memory_view.UNVERIFIED），前端照 r.label 原樣畫成警示徽章
    assert memory_view.UNVERIFIED == "未驗證，用前先查"
    assert '${r.label ? `<span class="badge badge-warn">${esc(r.label)}</span>` : ""}' in js
    for gone in ("/api/overview", "/api/snapshot", "/api/threads/defer", "/api/previews", "dlg-preview",
                 "thread-command-deck", "setInterval("):
        assert gone not in html + js, gone
    assert "X-OmniKit-Token" in js and "data-write-only" in js
    assert 'CACHE_NAME = "omnikit-cockpit-v10"' in sw


def test_serve_uses_persisted_runtime_poller_with_explicit_overrides(monkeypatch: pytest.MonkeyPatch):
    import argparse

    spec = importlib.util.spec_from_file_location("cockpit_cli_mem_page", str(ROOT / "scripts" / "cockpit.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_utf8_stdio", lambda: None)
    real_parse = argparse.ArgumentParser.parse_args
    seen: dict[str, argparse.Namespace] = {}

    class _Parsed(Exception):
        pass

    for argv, want in ((["serve"], None), (["serve", "--with-runtime-poller"], True), (["serve", "--no-runtime-poller"], False)):
        def fake_parse(self, args=None, namespace=None, _argv=argv):
            seen["ns"] = real_parse(self, _argv, namespace)
            raise _Parsed  # 解析完就停，不真的開伺服器

        monkeypatch.setattr(argparse.ArgumentParser, "parse_args", fake_parse)
        with pytest.raises(_Parsed):
            mod.main()
        assert seen["ns"].cmd == "serve" and seen["ns"].with_runtime_poller is want, argv
    src = (ROOT / "scripts" / "cockpit.py").read_text(encoding="utf-8")
    assert "if with_poller:\n        app.start_runtime_poller()" in src


# ---------- R1 審查（B-1～B-6、非阻擋 #4）回歸測試 ----------

FAKE_KEY = "sk-" + "ant-" + "api03-" + "A" * 24


def _hook_line(block: str) -> str:
    return json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [block]}},
                      ensure_ascii=False)


def _block(pid: str = PID, domain: str = "personal", extra: str = "") -> str:
    return f"⟦omnikit-mem hv1 {pid}⟧\n有效決策（{domain}）：\n- 示範決策{extra}\n⟦/omnikit-mem⟧"


def _tree_state(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_b1_start_injection_only_from_hook_entries_and_matching_project_header(tmp_path: Path):
    good, other = _block(), _block("OtherProj")
    forged = {
        "user": {"type": "user", "message": {"role": "user", "content": good}},
        "tool_result": {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": good}]}},
        "assistant": {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": good}]}},
        "is_meta": {"type": "user", "isMeta": True, "message": {"content": good}},
        "compact": {"type": "user", "isCompactSummary": True, "message": {"content": good}},
        "other_attachment": {"type": "attachment", "isMeta": True, "attachment": {"type": "file", "content": good}},
    }
    for name, entry in forged.items():
        p = tmp_path / f"{name}.jsonl"
        p.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
        assert mem_notes.extract_start_injection(p, PID) == "", name
    p = tmp_path / "other.jsonl"
    p.write_text(_hook_line(other) + "\n", encoding="utf-8")
    assert mem_notes.extract_start_injection(p, PID) == ""  # 別的專案標頭
    p.write_text(_hook_line(other) + "\n" + _hook_line(good) + "\n", encoding="utf-8")
    assert mem_notes.extract_start_injection(p, PID) == good
    codex = {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                  "content": [{"type": "input_text", "text": good}]}}
    p.write_text(json.dumps(codex, ensure_ascii=False) + "\n", encoding="utf-8")
    assert mem_notes.extract_start_injection(p, PID) == good


def test_b1_start_injection_secrets_redacted_on_disk_and_api(box, tmp_path: Path):
    import mem_hook

    state, env = box["state"], {**box["env"], "OMNIKIT_STATE_DIR": str(box["state"])}
    proj = tmp_path / "work" / PID
    secret_block = _block(extra=f" {FAKE_KEY} <private>SECRET_NOTE</private>")
    tp = tmp_path / "s.jsonl"
    tp.write_text(_hook_line(secret_block) + "\n" + json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n",
                  encoding="utf-8")
    mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(proj), "session_id": "sess-sec-0001",
                                     "transcript_path": str(tp)}), env=env, state_dir=state, home=box["home"])
    disk = (mem.mem_dir(state, PID) / "last-session.json").read_text(encoding="utf-8")
    assert FAKE_KEY not in disk and "SECRET_NOTE" not in disk and "sk-" + "ant-" not in disk
    assert f"⟦omnikit-mem hv1 {PID}⟧" in disk and "示範決策" in disk  # 去敏只動內容，區塊本身留著
    st, view = http_json(f"{box['base']}/api/memory/{PID}", headers={"Host": "box.example.ts.net"})
    ls = view["last_start"]
    assert st == 200 and ls["recorded"] is True and "示範決策" in ls["text"]
    assert FAKE_KEY not in ls["text"] and "SECRET_NOTE" not in ls["text"]
    # 舊記號或被手改過、檔裡留著明文：讀出來顯示前也要再去敏一次
    marker = json.loads(disk)
    marker["start_injection"] = secret_block
    (mem.mem_dir(state, PID) / "last-session.json").write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
    st, view = http_json(f"{box['base']}/api/memory/{PID}", headers={"Host": "box.example.ts.net"})
    assert st == 200 and view["last_start"]["recorded"] is True
    assert FAKE_KEY not in view["last_start"]["text"] and "SECRET_NOTE" not in view["last_start"]["text"]
    # 使用者訊息裡貼的區塊：記號裡沒有開場注入
    forged = tmp_path / "forged.jsonl"
    forged.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": secret_block}}, ensure_ascii=False)
                      + "\n", encoding="utf-8")
    mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(proj), "session_id": "sess-forged-0001",
                                     "transcript_path": str(forged)}), env=env, state_dir=state, home=box["home"])
    assert "start_injection" not in mem_notes.read_last_session(state, PID)


def test_b1_long_injection_truncated_after_redaction_keeps_end_marker():
    long_block = _block(extra=" " + "很長的決策內容" * 400 + f" {FAKE_KEY}")
    out = mem_notes.redact_start_block(long_block)
    assert len(out.encode("utf-8")) <= mem_notes.START_INJECTION_MAX_BYTES
    assert out.startswith(f"⟦omnikit-mem hv1 {PID}⟧") and out.endswith("⟦/omnikit-mem⟧") and "…" in out
    assert "sk-" + "ant-" not in out
    assert mem_notes.redact_start_block("沒有區塊標頭的一般文字") == ""


def test_b2_domain_switch_mid_session_never_launders_start_domain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import mem_hook

    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: [str(tmp_path / "no-such-temp")])
    st, hm, pj = tmp_path / "st", tmp_path / "hm", tmp_path / "wk" / PID
    for p in (st / "cockpit", hm, pj / ".git"):
        p.mkdir(parents=True)
    cfg = st / "cockpit" / "config.json"

    def set_domain(dom: str) -> None:
        cfg.write_text(json.dumps({"projects": [{"id": PID, "name": PID, "path": str(pj), "domain": dom}]}), encoding="utf-8")

    set_domain("work")
    env = {"OMNIKIT_STATE_DIR": str(st), "OMNIKIT_DOMAIN_RULES": "", "PATH": ""}
    mem.decide(st, PID, title="CORP_WORK_ONLY_DECISION", why="合約限制", revisit_when="結案", domain="work",
               decided_by="user", env=env)
    out = mem_hook.handle_start(json.dumps({"hook_event_name": "SessionStart", "cwd": str(pj), "session_id": "s-dom"}),
                                env=env, state_dir=st, home=hm)
    inj = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    tp = tmp_path / "s-dom.jsonl"
    tp.write_text(_hook_line(inj) + "\n" + json.dumps({"type": "user", "message": {"content": "1"}}) + "\n", encoding="utf-8")
    stop = json.dumps({"hook_event_name": "Stop", "cwd": str(pj), "session_id": "s-dom", "transcript_path": str(tp)})
    mem_hook.handle_stop(stop, env=env, state_dir=st, home=hm)
    first = memory_view.project_view(st, PID, env=env, home=hm)
    assert first["domain"] == "work" and first["last_start"]["recorded"] is True
    assert "CORP_WORK_ONLY_DECISION" in first["last_start"]["text"]

    set_domain("personal")  # 同一場對話中途改領域，之後的 Stop／壓縮不能把開場內容洗成 personal
    for compacted in (False, True):
        payload = json.dumps({"hook_event_name": "PreCompact" if compacted else "Stop", "cwd": str(pj),
                              "session_id": "s-dom", "transcript_path": str(tp)})
        mem_hook.handle_stop(payload, env=env, state_dir=st, home=hm)
        marker = mem_notes.read_last_session(st, PID)
        assert marker["start_domain"] == "work" and "CORP_WORK_ONLY_DECISION" in marker["start_injection"]
        v = memory_view.project_view(st, PID, env=env, home=hm)
        assert v["domain"] == "personal" and v["last_start"]["recorded"] is False
        assert v["last_start"]["text"] == "" and v["last_start"]["session"] == ""
        assert "CORP_WORK_ONLY_DECISION" not in json.dumps(v, ensure_ascii=False)

    # 區塊自己寫的領域跟這一場定錨的領域不同：不收
    mem_notes.note_session_stop(st, PID, "claude", "s-new", 1, domain="personal", env=env)
    mem_notes.note_session_stop(st, PID, "claude", "s-new", 1, domain="personal", env=env,
                                start_injection=_block(domain="work"))
    marker = mem_notes.read_last_session(st, PID)
    assert marker["start_domain"] == "personal" and "start_injection" not in marker


def test_b3_any_real_decision_id_is_read_only_on_web(box):
    state, base = box["state"], box["base"]
    ddir = mem.status_proj_dir(state, PID) / "decisions" / "2026"
    ddir.mkdir(parents=True, exist_ok=True)
    odd_ids = ("d-20261209-01-lower", "D-20261209-1-single", "ADR-001-core")
    for did in odd_ids:
        meta = {"id": did, "title": did, "status": "active", "decided_by": "user", "domain": "personal",
                "valid_from": "2026-12-09", "recorded_at": "2026-12-09", "why": "定案", "revisit_when": "改版"}
        (ddir / f"{did}.md").write_text(mem.format_decision_file(meta, "正文"), encoding="utf-8")
    assert mem.lint_decisions(state, PID) == []
    before = _tree_state(state)
    for did in (*odd_ids, box["dec"].lower(), box["dec"]):
        for act in ("forget", "supersede"):
            st, body = http_json(f"{base}/api/memory/{PID}/{act}", method="POST", payload={"doc_id": did})
            assert st == 403 and "決策" in body["error"], (did, act, st, body)
    assert _tree_state(state) == before  # 墓碑、取代紀錄、決策檔都沒動
    st, view = http_json(f"{base}/api/memory/{PID}")
    assert {d["id"] for d in view["lists"]["decision"]} >= set(odd_ids)
    assert all(d["editable"] is False for d in view["lists"]["decision"])


def test_b4_corrupt_registry_and_unregistered_dirs_are_refused(box):
    state, base = box["state"], box["base"]
    reg = state / "mem" / "projects.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text("{corrupt", encoding="utf-8")
    for url in (f"{base}/api/memory/{PID}", f"{base}/api/memory/{PID}/search?q=" + urllib.parse.quote("暫存")):
        st, body = http_json(url)
        assert st == 403 and "名冊" in body["error"], (url, body)
    st, body = http_json(f"{base}/api/memory/{PID}/forget", method="POST", payload={"doc_id": box["pit"]})
    assert st == 403 and mem_notes.find_note(state, PID, box["pit"]) is not None
    st, lst = http_json(f"{base}/api/memory")
    assert st == 200 and lst["registry_corrupt"] is True and lst["projects"] == []
    reg.unlink()
    (state / "cockpit" / "config.json").write_text("{also broken", encoding="utf-8")
    st, body = http_json(f"{base}/api/memory/{PID}")
    assert st == 403
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": PID, "name": PID, "path": str(box["home"].parent / "work" / PID)}]}),
        encoding="utf-8")
    # 名冊外：狀態目錄裡留著筆記，但沒登記
    mem_notes.write_note(state, "GhostProj", "pitfall", "沒登記的專案筆記", domain="personal", env=box["env"])
    st, body = http_json(f"{base}/api/memory/GhostProj")
    assert st == 404, body
    st, _ = http_json(f"{base}/api/memory/GhostProj/search?q=" + urllib.parse.quote("筆記"))
    assert st == 404


def test_b4_remote_search_writes_nothing_and_uses_project_root_as_cwd(box, monkeypatch: pytest.MonkeyPatch):
    state = box["state"]
    mdir = mem.mem_dir(state, PID)
    for f in list(mdir.glob("*")):
        if f.is_file():
            f.unlink()
    seen: list[object] = []
    real = memory_view.mem_search.search

    def spy(*a, **kw):
        seen.append(kw.get("cwd"))
        return real(*a, **kw)

    monkeypatch.setattr(memory_view.mem_search, "search", spy)
    before = _tree_state(state)
    st, res = http_json(f"{box['base']}/api/memory/{PID}/search?q=" + urllib.parse.quote("暫存目錄"),
                        headers={"Host": "box.example.ts.net", "X-Forwarded-For": "100.64.0.9"})
    assert st == 200 and res["index_ready"] is False
    assert _tree_state(state) == before and not (mdir / "index.sqlite").exists()
    assert seen and Path(str(seen[0])) == box["home"].parent / "work" / PID
    # 本機寫入動作（忘掉）才會補建索引；之後的搜尋就有結果
    st, _ = http_json(f"{box['base']}/api/memory/{PID}/forget", method="POST", payload={"doc_id": box["summ"]})
    assert st == 200 and (mdir / "index.sqlite").exists()
    st, res = http_json(f"{box['base']}/api/memory/{PID}/search?q=" + urllib.parse.quote("暫存目錄"))
    assert st == 200 and res["index_ready"] is True and box["pit"] in [r["id"] for r in res["results"]]


def test_deep_injection_preserves_source_project_and_json_boundaries(tmp_path, monkeypatch):
    import homes

    path = Path(homes.isolated_environ(tmp_path)["HOME"]) / "deep.jsonl"
    text = json.dumps(_block())
    content = '[{"nested":' * 750 + text + '}]' * 750
    record = '{"type":"response_item","payload":{"content":' + content + ',"role":"developer"}}'

    # 新版 Python 能直接解開這個深度，仍要驗到 3.11 的退路。
    def recursion_limit(line):
        raise RecursionError

    monkeypatch.setattr(mem_notes.json, "loads", recursion_limit)
    for invalid in (
        record.replace('"developer"', '"user"'),
        record.replace(PID, "OtherProject"),
        record.replace(',"role"', ' "role"'),
        record.replace(text, text + ","),
        record.replace(text, "null,]"),
        record.replace(text, "0," * mem_notes.START_INJECTION_MAX_NODES + text),
        record[:-1],
        record + "{}",
        record[:-1] + ',"type":"user"}',
    ):
        path.write_text(invalid, encoding="utf-8")
        assert mem_notes.extract_start_injection(path, PID) == ""
    path.write_text(record[:-1] + "\n" + record, encoding="utf-8")
    assert mem_notes.extract_start_injection(path, PID) == _block()


def test_b5_deep_json_never_breaks_stop_marker_or_note_claim(box, tmp_path: Path):
    import mem_hook

    state, env = box["state"], {**box["env"], "OMNIKIT_STATE_DIR": str(box["state"])}
    n = mem_notes.write_note(state, PID, "pitfall", "待認領對話代號的踩坑筆記", domain="personal", env=env)
    tp = tmp_path / "deep.jsonl"
    tp.write_text("[" * 1500 + '"omnikit-mem"' + "]" * 1500 + "\n"
                  + "[" * 100000 + '"omnikit-mem"' + "]" * 100000 + "\n"  # json.loads 本身就丟 RecursionError
                  + json.dumps({"type": "attachment", "attachment": {"type": "hook_additional_context",
                                                                     "content": [{"x": [[[["omnikit-mem"]]]]}]}}) + "\n",
                  encoding="utf-8")
    assert mem_notes.extract_start_injection(tp, PID) == ""
    # Hook 注入那一筆本身就極深（json.loads 解得開、遞迴走訪會爆）：走訪不遞迴，深處的區塊照樣找得到
    deep_hook = tmp_path / "deep_hook.jsonl"
    deep_hook.write_text('{"type": "attachment", "attachment": {"type": "hook_additional_context", "content": '
                         + "[" * 1500 + json.dumps(_block(), ensure_ascii=False) + "]" * 1500 + "}}\n", encoding="utf-8")
    assert mem_notes.extract_start_injection(deep_hook, PID) == _block()
    wide = {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [list(range(50000)), _block()]}}
    wide_tp = tmp_path / "wide.jsonl"
    wide_tp.write_text(json.dumps(wide, ensure_ascii=False) + "\n", encoding="utf-8")
    assert mem_notes.extract_start_injection(wide_tp, PID) == ""  # 節點數有上限：超過就放棄，不卡住
    mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(tmp_path / "work" / PID),
                                     "session_id": "s-deep", "transcript_path": str(tp)}), env=env, state_dir=state,
                         home=box["home"])
    marker = mem_notes.read_last_session(state, PID)
    assert marker.get("key") == "s-deep"
    assert mem_notes.find_note(state, PID, n["id"])["meta"].get("session") == "s-deep"

    # 就算擷取本身炸掉（任何例外），Stop 也照樣寫記號、認領筆記
    n2 = mem_notes.write_note(state, PID, "pitfall", "第二筆待認領的踩坑筆記", domain="personal", env=env)

    def boom(*_a, **_kw):
        raise RuntimeError("擷取炸掉")

    real_extract = mem_notes.extract_start_injection
    mem_notes.extract_start_injection = boom
    try:
        mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(tmp_path / "work" / PID),
                                         "session_id": "s-boom", "transcript_path": str(tp)}), env=env, state_dir=state,
                             home=box["home"])
    finally:
        mem_notes.extract_start_injection = real_extract
    assert mem_notes.read_last_session(state, PID).get("key") == "s-boom"
    assert mem_notes.find_note(state, PID, n2["id"])["meta"].get("session") == "s-boom"


def test_b6_search_clear_resets_state_and_arm_restores_label():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    m = re.search(r't\.id === "mem-search-clear"\) \{([^}]*)\}', js)
    assert m and "state.memSearch = null" in m.group(1) and "renderMemory()" in m.group(1)
    assert "b.textContent = b.dataset.label" in js and "btn.dataset.label = btn.textContent" in js


def test_nonblocking4_post_fields_must_be_strings(box):
    base = box["base"]
    for payload in ({"doc_id": box["pit"], "by": ["x"]}, {"doc_id": 12345}, {"doc_id": [box["pit"]]},
                    {"doc_id": box["pit"], "by": {"id": "x"}}):
        for act in ("forget", "supersede"):
            st, body = http_json(f"{base}/api/memory/{PID}/{act}", method="POST", payload=payload)
            assert st == 400 and "字串" in body["error"], (payload, act, body)
    assert mem_notes.find_note(box["state"], PID, box["pit"]) is not None


def test_mobile_touch_targets_and_input_font_baseline():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.btn-sm\s*\{[^}]*min-height:\s*44px", css)
    assert re.search(r"\.seg-btn\s*\{[^}]*min-height:\s*44px", css)
    m = re.search(r"(?m)^select, textarea, input \{([^}]*)\}", css)
    assert m and "font-size: 16px" in m.group(1)  # 不在任何 @media 裡：所有寬度（含 721–767px）都是 16px
    m = re.search(r"(?m)^select,\s*input\[type=\"search\"\][^{]*\{([^}]*)\}", css)
    assert m and "font-size: 16px" in m.group(1)
