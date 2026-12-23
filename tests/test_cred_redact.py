"""標籤式帳密遮罩回歸：短密碼、換行分隔、「帳密」寫法不得經交接錨點或記憶摘要帶出。憑證全為合成值。"""
import json
import re
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.cockpit import devmap, memory_view

sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import anti_rot
import cred_redact
import homes
import inbox
import mem
import mem_gate
import mem_notes
import mem_optional
import mem_search
import mem_semantic
import omnikit_mem

FAKE = "Zq7" + "Dmy"
SHORT = FAKE[:2]
WORD = "secret" + "alpha"  # 純字母的假值
OTHER = "Kx4" + "Pwb"

LEAKY = [
    # 短密碼
    ("password: {s}", [SHORT]), ("password={s}x", [SHORT]), ("密碼：zqx", ["zqx"]), ("密碼：8317", ["8317"]),
    ('password="{s}"', [SHORT]), ("pwd: {s}", [SHORT]), ("PIN 碼：8317", ["8317"]),
    # 換行分隔
    ("password:\n{f}", [FAKE]), ("密碼：\r\n{f}", [FAKE]), ("密碼：\n\n  - {f}", [FAKE]), ("password\n: {f}", [FAKE]),
    ("密碼\n{f}", [FAKE]), ("密碼：\n```text\n{f}\n```", [FAKE]), ("帳密：\ndemo\n{f}", ["demo", FAKE]),
    ("帳密：demo\n{f}", ["demo", FAKE]), ("帳密如下\ndemo\n{f}", ["demo", FAKE]),
    # 「帳密」類寫法
    ("帳密：demo / {f}", ["demo", FAKE]), ("帳密：demo/{f}", ["demo", FAKE]), ("帳密 demo {f}", ["demo", FAKE]),
    ("帳密是 demo / {f}", ["demo", FAKE]), ("帳密：測試帳號 / {f}", [FAKE]), ("帳號密碼：demo {f}", [FAKE]),
    ("帳號/密碼：demo / {f}", [FAKE]), ("credentials: demo {f}", [FAKE]),
    # 沒有冒號、裝飾與表格
    ("密碼是 {f}", [FAKE]), ("密碼為{f}", [FAKE]), ("密碼 {f}", [FAKE]), ("password is {f}", [FAKE]), ("口令：{f}", [FAKE]),
    ("私鑰：{f}", [FAKE]), ("password: {s} Dmy", [SHORT, "Dmy"]), ("密碼 -> {f}", [FAKE]), ("**password:** {f}", [FAKE]),
    ("密碼（測試機）：{f}", [FAKE]), ("密碼：\u3000{f}", [FAKE]), ("| 密碼 | {f} |", [FAKE]), ("{f} 是密碼", [FAKE]),
    ("| 帳號 | 密碼 |\n|---|---|\n| demo | {f} |", [FAKE]),
    # .env 標籤行：值在下一行，標籤行被濾掉後不得剩下裸密碼
    ("PASSWORD=\n{f}", [FAKE]), ("DB_PASSWORD=\n{f}", [FAKE]), ("export SECRET=\n{f}", [FAKE]), ("DB_PASSWORD_PROD={f}", [FAKE]),
    # 引號成對
    ('帳密："acct_u" / "{f}"', ["acct_u", FAKE]), ("帳密：`acct_u` / `{f}`", ["acct_u", FAKE]),
    ("帳密：'acct_u' '{f}'", ["acct_u", FAKE]), ("帳密：「acct_u」「{f}」", ["acct_u", FAKE]),
    ('credentials: "acct_u" "{f}"', ["acct_u", FAKE]), ('帳號/密碼："acct_u" {f}', ["acct_u", FAKE]), ('帳密："" {f}', [FAKE]),
    ('"credentials": ["acct_u", "{f}"]', ["acct_u", FAKE]), ('credentials: [\n  "acct_u",\n  "{f}"\n]', ["acct_u", FAKE]),
    # 帳號一行、密碼下一行
    ("帳密：acct_u \n{f}", ["acct_u", FAKE]), ("帳密：`acct_u`\n{f}", ["acct_u", FAKE]), ('帳密："acct_u"\n"{f}"', ["acct_u", FAKE]),
    ("帳密：acct_u，\n{f}", ["acct_u", FAKE]), ("帳密：測試帳號\n{f}", [FAKE]), ("帳密：corp/acct_u\n{f}", ["acct_u", FAKE]),
    ("帳密：\n測試機 acct_u / {f}", [FAKE]), ("密碼：\n1. 測試機：{f}\n2. 正式機：{f}x", [FAKE]),
    # YAML 多行值與行尾註解
    ("password: |\n  {f}", [FAKE]), ("password: |-\n  {f}", [FAKE]), ("password: >\n  {f}", [FAKE]), ("password: # prod\n  {f}", [FAKE]),
    # 表格
    ("| 帳號 | 登入密碼 |\n|---|---|\n| demo | {f} |", [FAKE]), ("| User | DB Password |\n|---|---|\n| demo | {f} |", [FAKE]),
    ("| 帳號 | 密碼（測試） |\n|---|---|\n| demo | {f} |", [FAKE]), ("| 帳號 | 密碼 |\n|---|---|\n| demo | 「{f}」 |", [FAKE]),
    ("| 帳號 | 密碼 |\n|---|---|\n| demo | 測試 {f} |", [FAKE]), ("| 密碼 | -{f} |", [FAKE]), ("| 密碼 | :{f} |", [FAKE]),
    ("| 密碼 | 「{f}」 |", [FAKE]), ("帳號 | 密碼\ndemo | {f}", [FAKE]),
    # 全形括號、Unicode 空白、零寬字元
    ("密碼：【{f}】", [FAKE]), ("密碼：《{f}》", [FAKE]), ("密碼：〔{f}〕", [FAKE]), ("密碼：（{f}）", [FAKE]),
    ("密碼：\n\u3000{f}", [FAKE]), ("密碼：\n\xa0{f}", [FAKE]), ("密碼：\u2003{f}", [FAKE]), ("密碼：\u202f{f}", [FAKE]),
    ("密\u200b碼：{f}", [FAKE]), ("密碼\u200b：{f}", [FAKE]),
    # 複合鍵、弱標籤與變體寫法
    ("dbPwd: {f}", [FAKE]), ("userPw: {f}", [FAKE]), ("mySecret: {f}", [FAKE]), ("secret_key:\n{f}", [FAKE]), ("token:\n{f}", [FAKE]),
    ("pwd 是 {f}", [FAKE]), ("pw 是 {f}", [FAKE]), ("secret is {f}", [FAKE]), ("密碼是：{f}", [FAKE]), ("password is: {f}", [FAKE]),
    ("密碼 - {f}", [FAKE]), ("password for demo: {f}", [FAKE]), ('password: str = "{f}"', [FAKE]), ("ID/PW: acct_u / {f}", ["acct_u", FAKE]),
    # 標籤與值之間夾幾個字、XML
    ("密碼我設成 {f}", [FAKE]), ("密碼先用 {f}", [FAKE]), ("密碼應該是 {f}", [FAKE]), ("帳密我放這：acct_u / {f}", ["acct_u", FAKE]),
    ("密碼（舊）{f}，換新", [FAKE]), ("登入資訊：acct_u / {f}", ["acct_u", FAKE]), ("<password>{f}</password>", [FAKE]),
    # URI
    ("postgres://acct_u:{f}@db.local:5432/app", [FAKE]), ("redis://:{f}@127.0.0.1:6379", [FAKE]),
    # R2：.env 鍵名集合與刪行規則一致；值是純字母
    ("OPENAI_API_KEY_PROD=\n{f}", [FAKE]), ("JWT_PRIVATE_KEY_V2=\n{f}", [FAKE]), ("APPSECRET=\n{f}", [FAKE]), ("MYTOKEN=\n{f}", [FAKE]),
    (f"API_KEY=\n{WORD}", [WORD]), (f"SECRET_KEY=\n{WORD}", [WORD]),
    # R2：跳脫過的 JSON、三引號、雙反引號、空引號後面的值
    ('{{"raw": "{{\\"password\\": \\"{f}\\"}}"}}', [FAKE]), ('{{"raw": "{{\\"密碼\\": \\"{f}\\"}}"}}', [FAKE]),
    ('備註：password = """{f}"""，其他照舊', [FAKE]), ("password = '''{f}'''", [FAKE]), (f'password = """{{f}}\nsecond_{OTHER}"""', [FAKE, OTHER]),
    ("password: ``{f}``", [FAKE]), ("password: ``a`{f}``", [FAKE]), ('password: "" {f}', [FAKE]),
    # R2：說明子句後面的標籤、表頭冒號、多值陣列、YAML 區塊夾中文與 # 開頭的值、成對引號
    (f"密碼：測試說明 帳密：測試帳號 / {WORD}", [WORD]), ("密碼：測試說明 密碼：小明8317", ["8317"]),
    ("| 帳號 | 密碼： |\n|---|---|\n| demo | {f} |", [FAKE]), (f'"passwords": ["first_{{f}}", "second_{OTHER}"]', [FAKE, OTHER]),
    (f'"password": ["{WORD}", "{OTHER}"]', [WORD, OTHER]), ("password: |\n  測試\n  {f}", [FAKE]), (f"password: #prod\n  {WORD}", ["prod", WORD]),
    ('帳密："acct_u"："{f}"', ["acct_u", FAKE]), ('帳密："acct_u" → "{f}"', ["acct_u", FAKE]),
]

# R2 之後自己找的變體：只跑兩個遮罩入口，不逐一走完整條交接流程
VARIANTS = {
    "env": [
        f"AWS_SECRET_ACCESS_KEY=\n{WORD}", f"DBPASSWORD=\n{WORD}", f"DBPASS=\n{WORD}", f"CLIENT_SECRET=\n# 註解\n{FAKE}", f"API_KEY=\n\n\n\n\n\n{FAKE}",
        f"API_KEY=\\\n{WORD}", f"> API_KEY=\n> {FAKE}", f"export APPSECRET=\n\n{WORD}", f"- API_KEY=\n{FAKE}", f"API_KEY=\nAPI_SECRET=\n{FAKE}",
        f"JWT_SECRET={WORD}", f"PGPASSWORD={WORD} psql", f"$env:API_KEY = \"{WORD}\"", f"setx API_KEY {FAKE}99", f"token:\n{FAKE}",
    ],
    "escaped": [
        json.dumps(json.dumps({"password": FAKE})), json.dumps(json.dumps(json.dumps({"password": FAKE}))), json.dumps({"密碼": FAKE}),
        json.dumps({"text": f"帳密：\nacct_u\n{FAKE}"}), json.dumps({"raw": json.dumps({"passwords": [FAKE, WORD]})}), f"password: \\n{FAKE}",
        f"&quot;password&quot;: &quot;{WORD}&quot;", f'"{{""password"":""{FAKE}""}}"', f'\\"api_key\\": \\"{WORD}\\"', f"\\u0022password\\u0022: \\u0022{FAKE}\\u0022",
    ],
    "quotes": [
        f"password={'""' + '"'}\n{FAKE}\n{'""' + '"'}", f"密碼：```{FAKE}```", f"密碼 ``{FAKE}``", f'password = "Zq7" + "{OTHER}"', f"password: '{FAKE}''{OTHER}'",
        f'password: "Zq7\nab\n{OTHER}"', f"password = r'{FAKE}'", f"密碼：「」{FAKE}", f'password = ("Zq7"\n  "{OTHER}")',
    ],
    "nested": [
        f'passwords: [\n  "{FAKE}", # 舊\n  "{WORD}"\n]', f"passwords: [{FAKE}, {OTHER}]", f'"passwords": {{"prod": "{FAKE}", "dev": "{WORD}"}}',
        f"passwords:\n  - {FAKE}\n  - {WORD}", f"passwords:\n  prod: {FAKE}\n  dev: {WORD}", f'credentials = [("acct_u", "{WORD}"), ("b", "{OTHER}")]',
        f'"password": {{"type": "string", "value": "{WORD}"}}', f'"password": [["{FAKE}"], ["{WORD}"]]', f'"passwords": ["{FAKE}", "{WORD}"',
        f'{{"name": "password", "value": "{WORD}"}}', f"- name: DB_PASSWORD\n  value: {FAKE}", f'"tokens": {{"a": {{"b": "{WORD}"}}}}',
    ],
    "clause": [
        f"密碼：說明，密碼：說明，密碼：{FAKE}", f"帳密：說明 帳密：acct_u / {FAKE} 帳密：b / {OTHER}", f"密碼：見下 token={FAKE}", f"密碼：先不改 帳密：acct_u / {WORD}",
        f"帳密：測試帳號 | {WORD}", f"帳密：acct_u ⇒ {FAKE}", f'帳密："acct_u" -> "{WORD}"', f"帳密：<acct_u> <{FAKE}>", f"帳密：demo user\n{FAKE}",
    ],
    "table": [
        f"| 帳號 | 密碼: | 備註 |\n|---|---|---|\n| demo | {FAKE} | x |", f"| 帳號 | **密碼：** |\n|---|---|\n| demo | {FAKE} |", f"| 密碼： | {FAKE} |",
        f"| 帳號 | 密碼 | 備註 |\n| demo | {FAKE} | x |", f"user,password\nacct,{WORD}", f'"user","password"\n"acct","{FAKE}"', f"帳號\t密碼\nacct\t{FAKE}",
        f"<td>密碼</td><td>{WORD}</td>", f"<key>password</key>\n<string>{WORD}</string>", f"<Password>\n  {FAKE}\n</Password>",
    ],
    "yaml": [
        f"password: >-\n  說明\n\n  {FAKE}\nhost: x", f"password: !vault |\n  {FAKE}\n  {OTHER}", f"password:\n  # 註解\n  {FAKE}", f"db:\n  password: |\n    測試\n    {FAKE}",
    ],
    "command": [
        f"cmd --password {WORD}", f"cmd --api-key {WORD}", f"CREATE USER a WITH PASSWORD '{WORD}';", f"IDENTIFIED BY '{WORD}'", f'SetPassword("{FAKE}")',
        f"password for acct is {FAKE}", f"password_prod: {WORD}",
    ],
}


@pytest.mark.parametrize(("raw", "fakes"), LEAKY)
@pytest.mark.parametrize("template", ["{}\n改選乙案。", "改選乙案 {}", "禁止外流 {}", "文" * 400 + "。改選乙案 {}"])
def test_handoff_anchor_never_carries_labeled_credential(tmp_path, raw, fakes, template):
    home, state = tmp_path / "home", tmp_path / "state"
    opts = {"env": homes.isolated_environ(home), "state_dir": state, "home": home}
    doc = anti_rot.empty_anchors("cred")
    text = template.format(raw.format(f=FAKE, s=SHORT))
    anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": text}, 0, [])
    path = anti_rot.save_anchors(doc, **opts)
    saved = anti_rot.load_anchors("cred", **opts)
    outputs = [path.read_text(encoding="utf-8"), anti_rot.render_six_checks(saved, trigger="handoff")]
    saved["hook_state"]["checkpoint_truncated"] = True
    outputs.append(anti_rot.render_six_checks(saved, trigger="compact"))
    for out in outputs:
        assert not [x for x in fakes if x in out]
    if template == "{}\n改選乙案。" or template.startswith("改選乙案"):
        assert "改選乙案" in saved["user_prompts"][0]["preview"]  # 只遮帳密，旁邊的決定要留著


@pytest.mark.parametrize(("raw", "fakes"), LEAKY)
def test_compact_summary_never_carries_labeled_credential(tmp_path, raw, fakes):
    env = homes.isolated_environ(tmp_path / "home")
    state = tmp_path / "state"
    text = "整理完成。\n" + raw.format(f=FAKE, s=SHORT) + "\n下一步跑測試。"
    got = mem_notes.write_note(state, "Demo", "summary", text, title="壓縮摘要（自動）", source="compact", env=env)
    assert got["ok"], got
    notes = list((state / "status").rglob("S-*.md"))
    assert notes
    body = "".join(p.read_text(encoding="utf-8") for p in notes)
    assert "整理完成" in body and "下一步跑測試" in body
    assert "整理完成。" in body and "下一步跑測試。" in body  # 前後整句都要完整留著
    assert not [x for x in fakes if x in body]


@pytest.mark.parametrize(("raw", "fakes"), LEAKY)
def test_redaction_is_idempotent(tmp_path, raw, fakes):
    text = raw.format(f=FAKE, s=SHORT)
    once = anti_rot.redact_sensitive(text)
    assert anti_rot.redact_sensitive(once) == once
    summary = mem.redact(text, state_dir=tmp_path, env={})
    assert mem.redact(summary, state_dir=tmp_path, env={}) == summary


@pytest.mark.parametrize("text", [
    "密碼欄位改成必填", "密碼改用 bcrypt，改選乙案", "密碼長度改成 12 碼", "密碼 8-20 字", "帳密外洩修正 PR #127",
    "帳密：不要寫進檔案，改選乙案", "帳密：\n1. 不要寫進檔案\n2. 改選乙案", "password reset 流程", "password is required",
    "pass: 2713, skipped: 3", "token 預算 1200", "登入 / 密碼 頁面改版", "密碼：無", "以下提到帳密\n改選乙案",
    "pass: 12/12, fail: 0", "pass: 100%", "pass: 3 passed", "密碼改用 PBKDF2", "金鑰用 X25519", "憑證 X.509 更新", "密碼 TLS1.3 傳輸",
    "def login(password: str, secret: bool = False)", "見 docs/密碼/v1.md", "帳密 PR #131", "pwd: /home/demo/project",
    "密碼先改成必填", "密碼應該用 argon2id", "登入資訊：見內部文件", "<password>請輸入</password>",
    "密碼：不要寫進檔案", "金鑰：由環境變數讀取", "密鑰：交給維運保管", "憑證：放在金鑰圈",
    "| 密碼 | username |\n|---|---|\n| 必填 | 說明 |",
    "| 欄位 | 密碼： |\n|---|---|\n| 必填 | 說明 |", "密碼：[必填]", "password: {}", "passwords: []", "密碼：測試說明 密碼：不要寫進檔案",
    "password: { type: String, required: true, minLength: 8 }", "密碼,token\n必填,說明", "const {\n  user,\n  password,\n  email,\n}",
    'def check_password():\n    """檢查欄位"""\n    return True', "with sync() as pw:\n    page = start()", "secrets: inherit", "max_tokens: 4096",
    "- API keys, tokens, or passwords\n- emails, account names, or hosts", "cmd --max-thinking-tokens 4096", "user,password\n說明文字,必填",
    "| `input_tokens` | 289,111 | 少 41.5% |", "tokens = split(text)", "cmd --password <password>", "docker login --password-stdin", "cmd --first-pass yes|no",
    '{"text": "密碼：不要寫進檔案\\n改選乙案"}', "API_KEY=\n改選乙案", "密碼\n====\n說明",
])
def test_prose_about_passwords_is_kept(tmp_path, text):
    assert anti_rot.redact_sensitive(text) == text
    assert mem.redact(text, state_dir=tmp_path, env={}) == text


@pytest.mark.parametrize("group", VARIANTS)
def test_variants_are_masked_everywhere(tmp_path, group):
    """R2 的四類問題換個寫法：兩個遮罩入口與提示詞清洗都不得外露，重跑結果不變，前後文留著。"""
    for raw in VARIANTS[group]:
        for text in (f"{raw}\n改選乙案。", f"前言 {raw}", f"說明如下：\n{raw}\n\n改選乙案。"):
            once, summary = anti_rot.redact_sensitive(text), mem.redact(text, state_dir=tmp_path, env={})
            for out in (once, summary, anti_rot.clean_user_prompt(text)):
                assert not [x for x in (FAKE, WORD, OTHER, "acct_u") if x in out], (text, out)
                assert "改選乙案" in out or "改選乙案" not in text, (text, out)
            assert anti_rot.redact_sensitive(once) == once, text
            assert mem.redact(summary, state_dir=tmp_path, env={}) == summary, text


def test_masked_value_keeps_its_shell():
    """值已由 cred_redact 遮掉時，後面的 key=value 規則不再改寫，免得多出括號。"""
    for raw, want in (
        (f'"passwords": ["{FAKE}", "{OTHER}"]', '"passwords": ["[REDACTED]", "[REDACTED]"]'), (f'password = """{FAKE}"""', 'password = """[REDACTED]"""'),
        (f'\\"password\\": \\"{FAKE}\\"', '\\"password\\": \\"[REDACTED]\\"'), (f"password: ('{FAKE}')", "password: ('[REDACTED]')"),
    ):
        assert anti_rot.redact_sensitive(raw) == want


def test_env_line_filter_and_mask_share_one_rule():
    """會被刪掉的 .env 標籤行，下一行的值一定已經遮過：兩邊用同一份規則，這裡再把各種鍵名實跑一次。"""
    keys = ("SECRET", "MY_SECRET_9", "xsecretx", "GH_TOKEN_CI", "TOKENS", "API_KEY_OLD_2", "PRIVATE_KEY_PEM_A", "PASSWORDS_X", "passwd1", "APP_PASSWORD_HASH_OLD_V2_B")
    for key in keys:
        assert cred_redact.ENV_DROP_RE.search(key)
        for value in (FAKE, WORD):
            for prefix in ("", "export ", "set ", "  "):
                for gap in ("\n", "\n\n\n\n\n\n\n"):
                    assert value not in anti_rot.clean_user_prompt(f"{prefix}{key}={gap}{value}\n改選乙案。"), (prefix, key, gap)


def test_text_after_credential_is_kept():
    assert anti_rot.redact_sensitive(f"密碼：{FAKE}，改選乙案") == "密碼：[REDACTED]，改選乙案"
    assert anti_rot.redact_sensitive(f"帳密：demo {FAKE} 改選乙案") == "帳密：[REDACTED_SPAN] 改選乙案"
    assert anti_rot.clean_user_prompt(f"PASSWORD=\n{FAKE}\n改選乙案。") == "[REDACTED]\n改選乙案。"
    assert anti_rot.redact_sensitive(f"密碼：請用 {FAKE} 登入，改選乙案") == "密碼：請用 [REDACTED] 登入，改選乙案"


@pytest.mark.parametrize("form", ['token="{}"', '{{"api_key":"{}"}}', "token={}"])
def test_ban_survives_reload_when_cut_hits_mask(tmp_path, form):
    """120 字截斷落在遮罩記號內時，禁令不得在重載後消失（PR #127 審查 F2）。"""
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    for pad in range(80, 118):
        doc = anti_rot.empty_anchors("cut")
        anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": "嚴禁" + "刪" * pad + " " + form.format("example" * 3)}, 0, [])
        assert doc["safety_decisions"], pad
        anti_rot.save_anchors(doc, **opts)
        assert anti_rot.load_anchors("cut", **opts)["safety_decisions"] == doc["safety_decisions"], pad
        assert "example" not in json.dumps(doc["safety_decisions"]), pad


def test_mask_is_never_cut_in_half_when_rendered():
    for pad in range(60, 110):
        doc = anti_rot.empty_anchors("cut")
        anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": "嚴禁" + "刪" * pad + f" 密碼：{FAKE}"}, 0, [])
        for trigger in ("handoff", "compact"):
            out = anti_rot.render_six_checks(doc, trigger=trigger)
            assert not re.search(r"\[RED(?!ACTED(?:_[A-Z]+)?\])", out), pad


def test_long_single_line_stays_linear():
    import time

    for text in ("密碼" * 150_000, "密碼：ab " * 50_000, "帳密：\n" * 50_000):
        start = time.perf_counter()
        cred_redact.redact(text)
        assert time.perf_counter() - start < 10


@pytest.mark.parametrize("make", [
    lambda n: "密碼\naccount" + " " * 6 * n + "X", lambda n: "密碼\n---" + " " * 6 * n + "X", lambda n: "密碼：中" * n,
    lambda n: "| 密碼 |\n|---|\n" * n, lambda n: "密碼「" * n, lambda n: "password/" * n, lambda n: "x credentials\nabc\n" * n,
    lambda n: "SECRET" * n, lambda n: "密碼" + "a" * 6 * n, lambda n: "密碼a" * n + "*" * n, lambda n: " " * 6 * n + "x",
    lambda n: "\\" * 6 * n, lambda n: '\\"密碼\\":' * n, lambda n: "\\n密碼：" * n, lambda n: "密碼：[" * n, lambda n: '密碼：["a",' * n, lambda n: "密碼：{a:" * n,
    lambda n: '密碼："""' * n, lambda n: "password: ``" * n, lambda n: "API_KEY=\n\n" * n, lambda n: "user,password\n" * n, lambda n: "password," * n,
    lambda n: "| 密碼： " * n, lambda n: "password:\n  a: b\n" * n, lambda n: "密碼：測試說明 " * n, lambda n: "def password(" * n, lambda n: "# 密碼：\n" * n, lambda n: "\n" * 6 * n + "x",
], ids=["label-spaces", "rule-spaces", "clause", "tables", "open-quote", "slash", "header-lines", "env-name", "url-scheme",
        "stars", "spaces", "backslashes", "escaped-label", "escaped-newline", "open-list", "open-list-quoted", "open-map",
        "triple-quote", "double-tick", "env-blank", "csv-rows", "csv-cells", "pipe-label", "nested-map", "clause-labels", "def-line", "comments", "newlines"])
def test_redaction_time_stays_linear(tmp_path, make):
    """R1 審查的平方級輸入（15 KB 曾要 3 到 12 秒）放大到約 100 KB：平方級會是數分鐘，線性遠低於門檻。"""
    text = make(17_000)
    for call in (cred_redact.redact, anti_rot.clean_user_prompt, lambda t: mem.redact(t, state_dir=tmp_path, env={})):
        start = time.perf_counter()
        call(text)
        assert time.perf_counter() - start < 10


# --- 舊資料：遮罩規則變嚴以前寫下的檔案，讀出來時也要遮 ---

OLD_CRED = f"帳密：acct_u / {FAKE}"
OLD_TITLE = "鯨魚儀表板" * 7 + f" {OLD_CRED}"  # 代號只取標題前 32 字，帳密放在後面才只測標題欄位


def test_old_anchor_file_is_cleaned_on_load(tmp_path):
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    doc = anti_rot.empty_anchors("old")
    doc["entity_bindings"] = [
        {"entity": f"密碼 {FAKE}", "path": "docs/plan.md", "op": "write"}, {"entity": "計畫", "path": "docs/ok.md", "op": "write"},
        {"entity": "x", "path": f"docs/password={FAKE}.md", "op": "write"},
    ]
    for key in anti_rot._RESUME_MARKERS:
        doc["hook_state"]["resume_" + key] = {"turn": 3, key: f"改選乙案，待辦：密碼 {FAKE}"}
    path = anti_rot.save_anchors(doc, **opts)
    assert FAKE in path.read_text(encoding="utf-8")
    got = anti_rot.load_anchors("old", **opts)
    assert FAKE not in json.dumps(got, ensure_ascii=False)
    assert [(b["entity"], b["path"]) for b in got["entity_bindings"]] == [("plan.md", "docs/plan.md"), ("計畫", "docs/ok.md")]
    for trigger in ("handoff", "compact"):
        assert FAKE not in anti_rot.render_six_checks(got, trigger=trigger)


def test_safe_resume_survives_load(tmp_path):
    home = tmp_path / "home"
    opts = {"env": homes.isolated_environ(home), "state_dir": tmp_path / "state", "home": home}
    doc = anti_rot.empty_anchors("keep")
    anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": "改選乙案。\n待辦：補測試。"}, 0, [])
    kept = {k: doc["hook_state"][k] for k in ("resume_choice", "resume_pending")}
    anti_rot.save_anchors(doc, **opts)
    loaded = anti_rot.load_anchors("keep", **opts)["hook_state"]
    assert {k: loaded[k] for k in kept} == kept


@pytest.fixture()
def old_memory(tmp_path, monkeypatch):
    """用「還沒有標籤式遮罩」的規則寫出整套記憶（真相檔、索引、對話原文庫、考慮過的帳本），再換回現在的規則。"""
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: [str(tmp_path / "no-such-temp")])
    state, home, proj = tmp_path / "state", tmp_path / "home", tmp_path / "work" / "Demo"
    for p in (state / "mem", home, proj / ".git"):
        p.mkdir(parents=True)
    (state / "mem" / "projects.json").write_text(json.dumps({"projects": [{"id": "Demo", "path": str(proj)}]}), encoding="utf-8")
    env = homes.isolated_environ(home)
    talk = tmp_path / "sess-old.jsonl"
    talk.write_text("".join(json.dumps({
        "type": role, "timestamp": "2026-12-01T08:00:00Z",
        "message": {"role": role, "content": [{"type": "text", "text": text}]},
    }, ensure_ascii=False) + "\n" for role, text in [
        ("user", f"幫我查鯨魚儀表板登入失敗。{OLD_CRED}"), ("assistant", f"鯨魚儀表板的原因是逾時。{OLD_CRED}\n下一步補測試。"),
    ]), encoding="utf-8")
    with monkeypatch.context() as old:
        old.setattr(cred_redact, "redact", lambda s, *_a, **_k: s)
        old.setattr(cred_redact, "RULES_VERSION", 0)
        ids = {
            "pitfall": mem_notes.write_note(state, "Demo", "pitfall", f"鯨魚儀表板踩坑。{OLD_CRED}", title=OLD_TITLE, env=env)["id"],
            "summary": mem_notes.write_note(state, "Demo", "summary", f"鯨魚儀表板摘要。{OLD_CRED}", title=OLD_TITLE, env=env)["id"],
            "decision": mem.decide(state, "Demo", title=OLD_TITLE, slug="whale", why=f"逾時 {OLD_CRED}", revisit_when=f"改版 {OLD_CRED}",
                                   decided_by="user", source="使用者原話", env=env)["id"],
        }
        mem.index_session_incremental(state, "Demo", talk, provider="claude", session_id="sess-old", env=env)
        inbox.record_considered(state, "Demo", [{"text": f"鯨魚快取 {OLD_CRED}", "reason": f"太貴 {OLD_CRED}", "revisit_when": f"改版 {OLD_CRED}"}],
                                provider="claude", session_id="sess-old", env=env)
    leaked = [p for p in state.rglob("*") if p.is_file() and FAKE.encode() in p.read_bytes()]
    assert {p.name for p in leaked} >= {"index.sqlite", "episodic.sqlite"} and any(p.suffix == ".md" for p in leaked)
    return {"state": state, "home": home, "env": env, "ids": ids}


def _clean(out, *keep):
    text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
    assert FAKE not in text and "acct_u" not in text
    for word in keep:
        assert word in text
    return text


def test_old_memory_is_masked_on_every_read_path(old_memory):
    state, env, home, ids = (old_memory[k] for k in ("state", "env", "home", "ids"))
    # 先測不會重建索引的讀取點，舊索引還在
    _clean(memory_view.search(state, "Demo", "鯨魚儀表板", env=env, home=home), "鯨魚")
    _clean(memory_view.project_view(state, "Demo", env=env, home=home), "鯨魚")
    _clean(mem_search.search(state, "Demo", "鯨魚儀表板", env=env), "鯨魚")
    rows = mem_search.search(state, "Demo", "逾時", kinds={"episodic"}, env=env)["results"]
    assert rows
    _clean(rows, "ep:claude:sess-old", "逾時")
    for doc_id in [*ids.values(), *(r["id"] for r in rows)]:
        _clean(mem_search.get(state, "Demo", doc_id, env=env), "鯨魚")
        _clean(mem_search.context(state, "Demo", doc_id, query="鯨魚", env=env), "鯨魚")
    _clean(mem.recall(state, "Demo", "鯨魚儀表板", env=env), "鯨魚")
    _clean(mem_notes.backfill_excerpt(state, "Demo", "sess-old", env=env), "鯨魚", "下一步補測試")
    _clean(omnikit_mem._list_rows(state, "Demo", "", 20, env=env), "鯨魚")
    _clean(inbox.collect_project_considered(state, "Demo"), "鯨魚", "太貴")
    _clean(mem_notes.render_start(state, "Demo", "", env=env), "鯨魚")


def test_semantic_backends_never_receive_old_plaintext(old_memory):
    """R2：索引與對話原文庫是舊規則寫的，交給自訂後端或向量模型前要先遮（查詢字串也是）。"""
    state, env, home = (old_memory[k] for k in ("state", "env", "home"))
    index = mem.mem_dir(state, "Demo") / "index.sqlite"
    seen, embedded = [], []

    def scorer(query, docs):
        seen.append((query, [dict(d) for d in docs]))
        return {mem_semantic.doc_score_key(d): 0.9 for d in docs}

    def embed(texts, _timeout):
        embedded.extend(texts)
        return [[1.0, 0.5] for _ in texts]

    assert FAKE.encode() in index.read_bytes()
    query = f"鯨魚儀表板 {OLD_CRED}"
    _clean(mem_search.search(state, "Demo", query, env=env, home=home, semantic_backend=scorer)["results"], "鯨魚")
    assert any(d["kind"] == "episodic" for d in seen[0][1]) and any(d["kind"] != "episodic" for d in seen[0][1])
    _clean([[q, docs] for q, docs in seen], "鯨魚")

    backend = mem_semantic.EmbeddingSemanticBackend(name="ollama", model="toy", embed_fn=embed)
    _clean(mem_search.search(state, "Demo", query, env=env, home=home, semantic_backend=backend)["results"], "鯨魚")
    mem_optional.configure_project(state, "Demo", semantic_enabled=True, semantic_provider="custom", env=env, home=home)
    built = mem_semantic.build_semantic_index(state, "Demo", backend=backend, env=env, home=home)
    assert built["ok"] and built["indexed"] >= 4, built
    _clean(embedded, "鯨魚")
    # 預建與查詢用同一份遮過的文字：摘要對得上，查詢時只需要算查詢字串
    embedded.clear()
    mem_search.search(state, "Demo", "鯨魚儀表板", env=env, home=home, semantic_backend=backend)
    assert embedded == ["鯨魚儀表板"]


def test_note_only_project_rebuilds_stale_index(tmp_path):
    """只有踩坑筆記的專案：規則變嚴後 recall 一樣要重建索引（R2 P2-3）。"""
    env = homes.isolated_environ(tmp_path / "home")
    with pytest.MonkeyPatch.context() as old:
        old.setattr(cred_redact, "redact", lambda s, *_a, **_k: s)
        old.setattr(cred_redact, "RULES_VERSION", 0)
        mem_notes.write_note(tmp_path, "Demo", "pitfall", f"鯨魚儀表板踩坑。{OLD_CRED}", title="鯨魚儀表板踩坑", env=env)
    db = mem.mem_dir(tmp_path, "Demo") / "index.sqlite"
    assert FAKE.encode() in db.read_bytes()
    _clean(mem.recall(tmp_path, "Demo", "鯨魚儀表板", env=env), "鯨魚")
    assert FAKE.encode() not in db.read_bytes()


def test_tags_and_reasons_are_masked_before_writing(tmp_path):
    env = homes.isolated_environ(tmp_path / "home")
    note = mem_notes.write_note(tmp_path, "Demo", "pitfall", "鯨魚儀表板踩坑", tags=[f"密碼：{FAKE}", "鯨魚"], env=env)["id"]
    kept = mem_notes.write_note(tmp_path, "Demo", "summary", "鯨魚儀表板摘要", env=env)["id"]
    did = mem.decide(tmp_path, "Demo", title="改用金鑰圈", why="避免外洩", revisit_when="換工具時", decided_by="user", tags=[OLD_CRED, "鯨魚"], env=env)["id"]
    assert mem.retract(tmp_path, "Demo", did, reason=f"寫錯 {OLD_CRED}", env=env)["ok"]
    assert mem_notes.forget(tmp_path, "Demo", note, reason=f"含 {OLD_CRED}", env=env)["ok"]
    mem.forget_doc(tmp_path, "Demo", kept, reason=f"含 {OLD_CRED}")
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files and not [p.name for p in files if FAKE.encode() in p.read_bytes()]
    assert any("撤回理由" in p.read_text(encoding="utf-8") for p in files if p.suffix == ".md")


def test_render_masks_bindings_given_directly():
    """R2 P2-3：沒經過 load_anchors 的 doc 直接輸出，實體標題也要遮。"""
    doc = anti_rot.empty_anchors("direct")
    doc["entity_bindings"] = [{"entity": f"密碼：{FAKE}", "path": "docs/plan.md", "op": "write"}, {"entity": "計畫", "path": "docs/ok.md", "op": "read"}]
    out = anti_rot.render_six_checks(doc, trigger="handoff")
    assert FAKE not in out and "docs/plan.md" in out and "計畫" in out


def test_index_is_rebuilt_when_redaction_rules_change(old_memory):
    """規則版本進了摘要：舊 index.sqlite 視為過期，重建後不再含舊規則漏掉的內容。"""
    state, env = old_memory["state"], old_memory["env"]
    db = mem.mem_dir(state, "Demo") / "index.sqlite"
    assert FAKE.encode() in db.read_bytes()
    assert mem._index_integrity_state(db, mem.compute_source_digest(state, "Demo", "personal")) == (False, True)
    mem.recall(state, "Demo", "鯨魚", env=env)
    assert FAKE.encode() not in db.read_bytes()


def test_decision_id_and_source_do_not_carry_credentials(tmp_path):
    env = homes.isolated_environ(tmp_path / "home")
    got = mem.decide(tmp_path, "Demo", title=f"密碼 {FAKE} 改放金鑰圈", why="避免外洩", revisit_when="換工具時", decided_by="user",
                     source=f"使用者原話：{OLD_CRED}", env=env)
    assert got["ok"], got
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files and FAKE.lower() not in " ".join(str(p) for p in files).lower()
    assert not [p.name for p in files if FAKE.lower().encode() in p.read_bytes().lower()]


@pytest.mark.parametrize("body", ["password: |\n  {f}", "密碼：\n1. 測試機：{f}\n2. 正式機：{f}x", "PASSWORD=\n{f}"])
def test_cockpit_masks_before_joining_lines(tmp_path, body):
    text = "踩坑紀錄。\n" + body.format(f=FAKE)
    row = memory_view._row("pitfall", {"id": "P-1"}, text, state_dir=tmp_path, env={})
    assert FAKE not in row["body"] and "踩坑紀錄" in row["body"]
    clip = devmap._redact_clip(text, state_dir=tmp_path, env={})
    assert FAKE not in clip and "踩坑紀錄" in clip
