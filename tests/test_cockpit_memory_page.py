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
    for label in ("環境設定", "健康診斷", "記憶瀏覽", "上一場開場實際注入", "忘掉", "標成已取代", "未驗證"):
        assert label in html + js or label == "未驗證", label
    for gone in ("/api/overview", "/api/runtime", "/api/snapshot", "/api/threads/defer", "/api/previews", "dlg-preview",
                 "thread-command-deck", "setInterval("):
        assert gone not in html + js, gone
    assert "X-OmniKit-Token" in js and "data-write-only" in js
    assert 'CACHE_NAME = "omnikit-cockpit-v8"' in sw


def test_serve_defaults_to_no_runtime_poller():
    spec = importlib.util.spec_from_file_location("cockpit_cli_mem_page", str(ROOT / "scripts" / "cockpit.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = mod.build_parser().parse_args(["serve"]) if hasattr(mod, "build_parser") else None
    if args is not None:
        assert args.with_runtime_poller is False
    src = (ROOT / "scripts" / "cockpit.py").read_text(encoding="utf-8")
    assert "if with_poller:\n        app.start_runtime_poller()" in src
