"""verify 主路由補上 gemini-carbon high 備援（順位 claude-opus → gemini-carbon → codex-sol）的回歸測試。
實例名與帳號資料全部為假代號，不讀寫真實家目錄。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import dispatch

POL = dispatch.policy(ROOT / "data")
GPT_CLASSES = ["codex-sol", "codex-astra", "codex-terra", "codex-luna"]
GEM_CLASSES = ["gemini-carbon", "gemini-pro", "gemini-fast"]


def test_verify_route_order_claude_then_gemini_carbon_then_codex_sol():
    """三家都有時，verify 順位為 claude-opus xhigh → gemini-carbon high → codex-sol xhigh（gpt-shadow 仍在最後）。"""
    mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"]},
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
        }
    }
    table = dispatch.resolved(POL, mine, "antigravity")
    routes = [o for o in table["verify"]["options"] if o["kind"] == "route"]
    assert [(o["class"], o["thinking"]) for o in routes] == [
        ("claude-opus", "xhigh"),
        ("gemini-carbon", "high"),
        ("codex-sol", "xhigh"),
    ]
    b = dispatch.brief_pick(POL, mine, table, None, "verify", None)
    assert (b["primary"]["class"], b["primary"]["thinking"]) == ("claude-opus", "xhigh")
    assert (b["backup"]["class"], b["backup"]["thinking"]) == ("gemini-carbon", "high")


def test_verify_without_claude_uses_gemini_carbon_primary_and_codex_backup():
    """無 Claude、有 Gemini 與 Codex 時，verify 主路由優先吃 gemini-carbon high，codex-sol xhigh 留作備援。"""
    mine = {
        "instances": {
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
        }
    }
    table = dispatch.resolved(POL, mine, "antigravity")
    b = dispatch.brief_pick(POL, mine, table, None, "verify", None)
    assert (b["primary"]["class"], b["primary"]["thinking"], b["primary"]["instance"]) == (
        "gemini-carbon",
        "high",
        "ag_main",
    )
    assert (b["backup"]["class"], b["backup"]["thinking"], b["backup"]["instance"]) == (
        "codex-sol",
        "xhigh",
        "cx_a",
    )


def test_verify_falls_back_cleanly_when_either_gemini_or_codex_is_depleted():
    """無 Claude 時，Codex 見底仍可走 gemini-carbon high；Gemini 不可用時則自動退回 codex-sol xhigh。"""
    mine = {
        "instances": {
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
        }
    }
    t_codex_gone = dispatch.resolved(POL, mine, "antigravity", depleted={"cx_a": "5 小時額度已見底（測試）"})
    b1 = dispatch.brief_pick(POL, mine, t_codex_gone, None, "verify", None)
    assert (b1["primary"]["class"], b1["primary"]["thinking"], b1["primary"]["instance"]) == (
        "gemini-carbon",
        "high",
        "ag_main",
    )
    assert b1["backup"] is None

    t_gem_gone = dispatch.resolved(
        POL,
        mine,
        "antigravity",
        judge=lambda iid, model: (False, "Gemini 冷卻（測試）") if model == "gemini-4-carbon" else (True, "ok"),
    )
    b2 = dispatch.brief_pick(POL, mine, t_gem_gone, None, "verify", None)
    assert (b2["primary"]["class"], b2["primary"]["thinking"], b2["primary"]["instance"]) == (
        "codex-sol",
        "xhigh",
        "cx_a",
    )
    assert b2["backup"] is None


def test_verify_cross_family_review_guard_still_enforced():
    """verify 跨家審查仍嚴守不同家：單家 Gemini 不自審；雙家時 Gemini 作者由 codex-sol 審、GPT 作者由 gemini-carbon 審。"""
    gem_only = {"instances": {"ag_main": {"driver": "antigravity", "classes": GEM_CLASSES}}}
    t_only = dispatch.resolved(POL, gem_only, "antigravity")
    b_only = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", None)
    assert (b_only["primary"]["class"], b_only["primary"]["thinking"]) == ("gemini-carbon", "high")
    b_self = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", "gemini-carbon")
    assert b_self["review"]["source"] == "none" and not b_self["review"].get("class")

    gem_gpt = {
        "instances": {
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
        }
    }
    t_both = dispatch.resolved(POL, gem_gpt, "antigravity")
    r_gem = dispatch.brief_pick(POL, gem_gpt, t_both, None, "verify", "gemini-carbon")["review"]
    assert (r_gem["source"], r_gem["class"], r_gem["thinking"]) == ("cross_vendor", "codex-sol", "high")
    r_gpt = dispatch.brief_pick(POL, gem_gpt, t_both, None, "verify", "codex-sol")["review"]
    assert (r_gpt["source"], r_gpt["class"], r_gpt["thinking"]) == ("cross_vendor", "gemini-carbon", "high")


def test_verify_plain_brief_emits_no_self_review_log_command_when_only_gemini_is_available():
    """單家 Gemini 下指定 --author-class gemini-carbon 時，純文字 brief_text 不得退回主路由印出同模型自審 log 指令。"""
    gem_only = {"instances": {"ag_main": {"driver": "antigravity", "classes": GEM_CLASSES}}}
    t_only = dispatch.resolved(POL, gem_only, "antigravity")
    b_self = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", "gemini-carbon")
    b_self["work_id"] = "probe-self"
    rendered = dispatch.brief_text(b_self)
    assert "審查（作者 gemini-carbon）：" in rendered
    assert not any(line.startswith(("log：", "改用備援時 log：")) for line in rendered.splitlines()), rendered

    # 對照：未帶 --author-class 的一般 verify 主路由與有跨家審查者時，仍正常輸出 log 指令
    b_primary = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", None)
    assert any(line.startswith("log：") and "--class gemini-carbon" in line for line in dispatch.brief_text(b_primary).splitlines())

    gem_gpt = {
        "instances": {
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
        }
    }
    t_both = dispatch.resolved(POL, gem_gpt, "antigravity")
    b_cross = dispatch.brief_pick(POL, gem_gpt, t_both, None, "verify", "gemini-carbon")
    assert any(line.startswith("log：") and "--class codex-sol" in line for line in dispatch.brief_text(b_cross).splitlines())
