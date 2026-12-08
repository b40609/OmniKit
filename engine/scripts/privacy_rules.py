# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""公開 repo 的「個人與私有字串」檢查：把公開規則與私有清單接成一份 gitleaks 設定（2026-11-27，KIT-A-02、KIT-X-03）。

公開規則在 .github/gitleaks-tree.toml（tailnet 主機名、個人 profile、評測 patch，外加 gitleaks 預設的金鑰規則）。
私有清單是雇主、私有專案代號、帳號名這類不能寫進公開 repo 的字串，一行一條 RE2 正規式（# 開頭是註解），
依序從這幾個地方找第一個有的：
  1. --denylist <檔案>
  2. 環境變數 OMNIKIT_PRIVATE_DENYLIST（CI 從 repo secret 帶進來；fork 與外部 PR 沒有，只跑公開規則）
  3. ~/.omnikit/private-denylist.txt（維護者本機；pre-commit 用）
產生的設定與任何輸出都不印私有字串本身：規則 id 只有編號，gitleaks 一律加 --redact。

用法：
  uv run engine/scripts/privacy_rules.py config --out <檔案>   寫出合併後的 gitleaks 設定（stderr 印條數與來源）
  uv run engine/scripts/privacy_rules.py scan                 掃這份 repo 的 index（就是下一次 commit 的內容）
  uv run engine/scripts/privacy_rules.py --selftest

另外提供 redactor()：本機統計（例如 autoscan.py）輸出前，把字串裡的金鑰樣式、信箱、路徑裡的使用者名稱、
公開規則的 regex 與私有清單命中的片段換成固定標記。只遮蔽、不回報命中內容。
"""
import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / ".github" / "gitleaks-tree.toml"
ENV = "OMNIKIT_PRIVATE_DENYLIST"
LOCAL = Path.home() / ".omnikit" / "private-denylist.txt"
REDACTED = "<已遮蔽>"

# gitleaks 預設規則（useDefault）編在 gitleaks 執行檔裡，本機輸出去敏拿不到，這裡放常見金鑰樣式的精簡版。
# 寧可多遮：遮錯只是統計少一個名字，漏遮是外洩。
SECRET_PATTERNS = (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{16,}",
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bglpat-[A-Za-z0-9_\-]{16,}",
    r"\bxox[abposr]-[A-Za-z0-9\-]{10,}",
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\bAIza[0-9A-Za-z_\-]{30,}",
    r"\bya29\.[0-9A-Za-z_\-]{20,}",
    r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}",
    r"\bnpm_[A-Za-z0-9]{30,}",
    r"\bhf_[A-Za-z0-9]{30,}",
    r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|bearer)\b\s*[:=]\s*[\"']?[^\s\"']{6,}",
)
EMAIL_RE = r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}"
# 路徑裡的使用者名稱：C:\Users\<名>、/Users/<名>、/home/<名>（只換名字那一段）
USER_PATH_RE = r"(?i)((?:[A-Za-z]:)?[\\/]+(?:Users|home)[\\/]+)([^\\/\s\"'<>|:*?]+)"


def _read_text(path):
    return Path(path).read_text(encoding="utf-8-sig")


def public_regexes(base=BASE, reader=None):
    """公開規則檔裡有 regex 的規則（只取 regex，path 規則不適用於字串）。讀不到就回空清單。
    reader：選用的讀檔函式（路徑 -> 文字，失敗丟 OSError），預設直接讀。"""
    try:
        doc = tomllib.loads(reader(base) if reader else Path(base).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [r["regex"] for r in doc.get("rules", []) if isinstance(r, dict) and isinstance(r.get("regex"), str)]


def redactor(environ=None, local=LOCAL, base=BASE, denylist=None, extra_literals=(), reader=None):
    """回傳 (redact, info)。redact(str) -> str：命中的片段換成 REDACTED；info 只有條數，不含內容。

    來源：SECRET_PATTERNS、信箱、路徑使用者名稱、公開規則的 regex、私有清單（source() 同一套優先順序）、
    extra_literals（例如目前登入的使用者名稱，長度 >= 3 才遮，免得把一般單字遮光）。
    私有清單是 RE2 語法，Python 編不過的那條略過並計數（不印內容）。
    reader：選用的讀檔函式，公開規則檔與私有清單檔都經過它（autoscan.py 傳自己的憑證檔守門讀檔）。
    """
    pats, bad = [], 0
    for p in (*SECRET_PATTERNS, EMAIL_RE, *public_regexes(base, reader)):
        try:
            pats.append(re.compile(p))
        except re.error:
            bad += 1
    try:
        text, _ = source(denylist, environ, local, reader)
        private = parse(text)
    except (OSError, ValueError):
        private = []
    for p in private:
        try:
            pats.append(re.compile(p))
        except re.error:
            bad += 1
    lits = sorted({s for s in extra_literals if isinstance(s, str) and len(s.strip()) >= 3}, key=len, reverse=True)
    lit_re = re.compile("|".join(re.escape(s) for s in lits), re.IGNORECASE) if lits else None
    user_path = re.compile(USER_PATH_RE)

    def redact(value):
        if not isinstance(value, str) or not value:
            return value
        s = user_path.sub(lambda m: m.group(1) + REDACTED, value)
        for rx in pats:
            s = rx.sub(REDACTED, s)
        if lit_re is not None:
            s = lit_re.sub(REDACTED, s)
        return s

    return redact, {"patterns": len(pats), "private": len(private), "skipped": bad, "literals": len(lits)}


def current_user_literals(environ=None):
    """目前登入的使用者名稱與家目錄的資料夾名（去重）；拿不到就略過。"""
    environ = os.environ if environ is None else environ
    out = set()
    try:
        out.add(getpass.getuser())
    except (OSError, KeyError, ImportError):
        pass
    for k in ("USERNAME", "USER"):
        if environ.get(k):
            out.add(environ[k])
    out.add(Path.home().name)
    return out


def parse(text):
    """一行一條正規式；空行與 # 開頭的註解跳過。含 ''' 的寫不進 TOML 字面字串，直接報錯。"""
    out = []
    for n, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "'''" in line:
            raise ValueError(f"私有清單第 {n} 行含有 '''，寫不進 gitleaks 設定")
        out.append(line)
    return out


def source(denylist=None, environ=None, local=LOCAL, reader=None):
    """回傳（清單內容, 來源說明）。來源說明不含清單內容。reader 同 public_regexes。"""
    environ = os.environ if environ is None else environ
    read = reader or _read_text
    if denylist:
        return read(denylist), f"檔案 {denylist}"
    if environ.get(ENV, "").strip():
        return environ[ENV], f"環境變數 {ENV}"
    if Path(local).is_file():
        return read(local), f"本機 {local}"
    return "", "沒有（只跑公開規則）"


def render(patterns, base=BASE):
    lines = ["# 由 engine/scripts/privacy_rules.py 產生，含私有字串：不要 commit、不要印出來", "",
             "[extend]", f"path = '''{Path(base).as_posix()}'''", ""]
    for i, pat in enumerate(patterns, 1):
        lines += ["[[rules]]", f'id = "omnikit-private-{i}"',
                  f'description = "私有字串清單第 {i} 條（內容不在公開 repo）"',
                  f"regex = '''{pat}'''", ""]
    return "\n".join(lines)


def write_config(out, denylist=None, environ=None, local=LOCAL, base=BASE):
    text, where = source(denylist, environ, local)
    patterns = parse(text)
    Path(out).write_text(render(patterns, base), encoding="utf-8")
    return len(patterns), where


def find_gitleaks(explicit=None):
    if explicit and Path(explicit).is_file():
        return str(explicit)
    env_gl = os.environ.get("GITLEAKS", "").strip()
    if env_gl and Path(env_gl).is_file():
        return env_gl
    found = shutil.which("gitleaks")
    if found:
        return found
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "gitleaks" / "gitleaks.exe"
    return str(local) if local.is_file() else None


def decode_if_utf16(raw: bytes) -> str | None:
    """偵測帶 BOM 或無 BOM 之 UTF-16 文字並解碼為 str；非 UTF-16 或二進位檔回 None。"""
    if not raw or len(raw) < 2:
        return None
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if len(raw) >= 4 and len(raw) % 2 == 0 and len(raw) <= 5 * 1024 * 1024:
        sample = raw[:4096]
        evens, odds = sample[0::2], sample[1::2]
        even_nul = evens.count(0) / len(evens)
        odd_nul = odds.count(0) / len(odds)
        enc = "utf-16-le" if (odd_nul >= 0.3 and even_nul <= 0.05) else (
            "utf-16-be" if (even_nul >= 0.3 and odd_nul <= 0.05) else None
        )
        if enc:
            try:
                text = raw.decode(enc)
            except UnicodeDecodeError:
                return None
            printable = sum(1 for ch in text[:1024] if ch.isprintable() or ch in "\r\n\t")
            if text and printable / min(len(text), 1024) >= 0.85:
                return text
    return None


def _run_gitleaks_dir(target_dir: Path, *, denylist=None, environ=None, local=LOCAL, gitleaks_bin=None, run=subprocess.run) -> int:
    gl = find_gitleaks(gitleaks_bin)
    if not gl:
        print("找不到 gitleaks：先跑 engine/scripts/install.ps1", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as cfg_tmp:
        cfg = Path(cfg_tmp) / "privacy.toml"
        write_config(cfg, denylist=denylist, environ=environ, local=local)
        res = run([gl, "dir", "--config", str(cfg), "--redact", "--no-banner", "--log-level", "warn",
                   "--verbose", str(target_dir)])
        return res.returncode


def check_utf16(repo=ROOT, *, staged=True, denylist=None, environ=None, local=LOCAL, gitleaks_bin=None, run=subprocess.run) -> int:
    """掃描 staged 或追蹤樹中的 UTF-16 文字檔：解碼成 UTF-8 後以同一份合併規則交給 gitleaks 檢查。"""
    repo = Path(repo)
    items: list[tuple[str, bytes]] = []
    if staged:
        r = run(["git", "-c", "core.longpaths=true", "-C", str(repo), "diff", "--cached", "--name-only", "--diff-filter=d", "-z"],
                capture_output=True, check=False)
        if r.returncode != 0:
            return r.returncode
        paths = [p for p in r.stdout.decode("utf-8", errors="replace").split("\0") if p]
        for rel in paths:
            blob = run(["git", "-c", "core.longpaths=true", "-C", str(repo), "show", f":{rel}"], capture_output=True, check=False)
            if blob.returncode != 0:
                st = run(["git", "-c", "core.longpaths=true", "-C", str(repo), "ls-files", "--stage", "--", rel],
                         capture_output=True, check=False)
                if st.returncode == 0 and st.stdout.startswith(b"160000 "):
                    continue
                err = (blob.stderr or b"").decode("utf-8", errors="replace").strip()
                print(f"讀取 staged 檔案失敗（{rel}）：{err or blob.returncode}", file=sys.stderr)
                return blob.returncode
            if blob.stdout:
                items.append((rel, blob.stdout))
    else:
        r = run(["git", "-c", "core.longpaths=true", "-C", str(repo), "ls-files", "-z"], capture_output=True, check=False)
        if r.returncode != 0:
            return r.returncode
        paths = [p for p in r.stdout.decode("utf-8", errors="replace").split("\0") if p]
        for rel in paths:
            fp = repo / rel
            if fp.is_file():
                try:
                    items.append((rel, fp.read_bytes()))
                except OSError:
                    continue
    decoded: list[tuple[str, str]] = []
    for rel, raw in items:
        text = decode_if_utf16(raw)
        if text is not None:
            decoded.append((rel, text))
    if not decoded:
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        stage_dir = Path(tmp) / "utf16"
        for rel, text in decoded:
            dest = stage_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8", newline="\n")
        return _run_gitleaks_dir(stage_dir, denylist=denylist, environ=environ, local=local,
                                 gitleaks_bin=gitleaks_bin, run=run)


def _is_git_scissors_line(line: str) -> bool:
    """識別 git commit -v 的剪刀線（# ------------------------ >8 ------------------------）。"""
    s = line.lstrip()
    if not s.startswith("#"):
        return False
    body = s[1:].strip()
    return ">8" in body and all(ch in "- >8" for ch in body) and body.count("-") >= 8


def check_msg(msg_path, *, denylist=None, environ=None, local=LOCAL, gitleaks_bin=None, run=subprocess.run) -> int:
    """掃描 commit message 檔案（支援 UTF-8 / UTF-16），阻擋夾帶金鑰或私有字串。"""
    p = Path(msg_path)
    if not p.is_file():
        return 0
    raw = p.read_bytes()
    text = decode_if_utf16(raw)
    if text is None:
        text = raw.decode("utf-8-sig", errors="replace")
    kept_lines: list[str] = []
    for ln in text.splitlines():
        if _is_git_scissors_line(ln):
            break
        if not ln.lstrip().startswith("#"):
            kept_lines.append(ln)
    kept = "\n".join(kept_lines).strip()
    if not kept:
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        stage_dir = Path(tmp) / "msg"
        stage_dir.mkdir(parents=True, exist_ok=True)
        (stage_dir / "COMMIT_EDITMSG").write_text(kept + "\n", encoding="utf-8", newline="\n")
        return _run_gitleaks_dir(stage_dir, denylist=denylist, environ=environ, local=local,
                                 gitleaks_bin=gitleaks_bin, run=run)


def scan(repo=ROOT, run=subprocess.run):
    """把 index 匯出到暫存資料夾再用 gitleaks dir 掃：只看會被 commit 的檔案，本機沒追蹤的個人檔不會誤報。"""
    gl = find_gitleaks()
    if not gl:
        print("找不到 gitleaks：先跑 engine/scripts/install.ps1", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        tree, cfg = Path(tmp) / "tree", Path(tmp) / "privacy.toml"
        run(["git", "-c", "core.longpaths=true", "-C", str(repo), "checkout-index", "-a", f"--prefix={tree.as_posix()}/"], check=True)
        n, where = write_config(cfg)
        print(f"私有字串 {n} 條（來源：{where}）", file=sys.stderr)
        return run([gl, "dir", "--config", str(cfg), "--redact", "--no-banner", "--log-level", "warn",
                    "--verbose", str(tree)]).returncode


def selftest():
    failures = []

    def check(label, ok):
        print(f"{'通過' if ok else '失敗'}：{label}")
        if not ok:
            failures.append(label)

    check("空行與註解跳過，其餘照順序", parse("# 註解\n\n(?i)\\bfoo\\b\n  bar  \n") == ["(?i)\\bfoo\\b", "bar"])
    try:
        parse("a'''b")
        caught = False
    except ValueError as e:
        caught = "'''" in str(e) and "a'''b" not in str(e)
    check("含 ''' 的行報錯，錯誤訊息不印內容", caught)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        local = tmp / "local.txt"
        local.write_text("本機的\n", encoding="utf-8")
        check("來源順序：--denylist、環境變數、本機檔", source(None, {ENV: "環境的"}, local)[0] == "環境的"
              and source(None, {}, local)[0] == "本機的\n" and source(None, {}, tmp / "none")[1].startswith("沒有"))
        given = tmp / "given.txt"
        given.write_text("﻿給的\n", encoding="utf-8")
        check("--denylist 優先，去掉 BOM", source(given, {ENV: "環境的"}, local)[0] == "給的\n")
        out = tmp / "cfg.toml"
        n, where = write_config(out, None, {ENV: "(?i)\\bsecret-proj\\b\n"}, local)
        doc = tomllib.loads(out.read_text(encoding="utf-8"))
        rule = doc["rules"][0]
        check("產生的設定是合法 TOML：接在公開規則後面，私有規則只有編號",
              n == 1 and doc["extend"]["path"] == BASE.as_posix() and rule["id"] == "omnikit-private-1"
              and rule["regex"] == "(?i)\\bsecret-proj\\b" and "secret-proj" not in rule["description"]
              and "secret-proj" not in where)
        n0, _ = write_config(out, None, {}, tmp / "none")
        check("沒有私有清單時只接公開規則", n0 == 0 and "rules" not in tomllib.loads(out.read_text(encoding="utf-8")))
    base = tomllib.loads(BASE.read_text(encoding="utf-8"))
    ids = {r["id"] for r in base.get("rules", [])}
    check("公開規則有 tailnet 主機名、個人 profile、評測 patch，並沿用 gitleaks 預設規則",
          {"omnikit-tailnet-hostname", "omnikit-personal-profile", "omnikit-eval-patch"} <= ids
          and base["extend"]["useDefault"] is True)
    with tempfile.TemporaryDirectory() as tmp:
        red, info = redactor(environ={ENV: "(?i)secret-proj\n(?P<bad\n"}, local=Path(tmp) / "none",
                             extra_literals=("canaryuser", "ab"))
        fake_key = "sk-ant-api03-" + "Q" * 24
        s = red(f"key {fake_key} mail a.b@example.com C:\\Users\\canaryuser\\x box.example.ts.net Secret-Proj ab")
        check("redactor 遮金鑰、信箱、路徑使用者名稱、tailnet 主機名、私有清單；短字面不遮；編不過的私有規則只計數",
              fake_key not in s and "a.b@example.com" not in s and "canaryuser" not in s
              and "box.example.ts.net" not in s and "Secret-Proj" not in s and s.endswith(" ab")
              and info["skipped"] == 1 and info["private"] == 2 and info["literals"] == 1)
        check("redactor 不改沒有命中的字串與非字串", red("gpt-6.2-sol .tsx") == "gpt-6.2-sol .tsx" and red(3) == 3)
    print("全部通過" if not failures else f"{len(failures)} 項失敗")
    return 1 if failures else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="公開 repo 的個人與私有字串檢查（gitleaks 設定）")
    parser.add_argument("--selftest", action="store_true")
    sub = parser.add_subparsers(dest="cmd")
    c = sub.add_parser("config", help="寫出合併後的 gitleaks 設定")
    c.add_argument("--out", required=True)
    c.add_argument("--denylist")
    sub.add_parser("scan", help="掃這份 repo 的 index")
    u16 = sub.add_parser("check-utf16", help="掃描 staged 或追蹤樹中的 UTF-16 檔案（防 PowerShell 預設編碼繞過 gitleaks）")
    u16_grp = u16.add_mutually_exclusive_group()
    u16_grp.add_argument("--staged", action="store_true", help="只掃已 staged 檔案（預設）")
    u16_grp.add_argument("--tree", action="store_true", help="掃整份追蹤樹（CI 用）")
    u16.add_argument("--denylist")
    u16.add_argument("--gitleaks")
    cm = sub.add_parser("check-msg", help="掃描 commit message 檔案是否夾帶金鑰或私有字串")
    cm.add_argument("msg_file")
    cm.add_argument("--denylist")
    cm.add_argument("--gitleaks")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cmd == "config":
        n, where = write_config(args.out, args.denylist)
        print(f"私有字串 {n} 條（來源：{where}）", file=sys.stderr)
        return 0
    if args.cmd == "scan":
        return scan()
    if args.cmd == "check-utf16":
        return check_utf16(staged=not args.tree, denylist=args.denylist, gitleaks_bin=args.gitleaks)
    if args.cmd == "check-msg":
        return check_msg(args.msg_file, denylist=args.denylist, gitleaks_bin=args.gitleaks)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
