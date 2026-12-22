# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""標籤式帳密遮罩（純標準庫）：交接錨點（anti_rot.py）與記憶摘要（mem.py）共用的第一道。

金鑰樣式（sk-、ghp_…）與一般 key=value 由各呼叫端既有規則處理；這裡只看「密碼、帳密、password、credentials…」
這類標籤後面的值，補既有規則漏掉的寫法：很短的值、值在下一行、值含空白（帳號 密碼、帳號 / 密碼）、沒有冒號（密碼是 X）。

原則：
- 有冒號、等號、箭頭或表格直線時，標籤後以英數或符號開頭的值一律遮，不看長度。中文開頭的值當成說明文字，只遮其中帶數字或符號的代碼。
- 沒有分隔符時，值要像代碼（帶數字或特殊符號）才遮，避免「password reset」「密碼改用 bcrypt」被吃掉。
- 遮過的文字再跑一次結果不變（錨點每次載入都會重跑）。
- 只認得有標籤的值；沒有標籤的裸密碼不在範圍內。

用法：uv run engine/scripts/cred_redact.py --selftest
"""
from __future__ import annotations

import re
import sys
from bisect import bisect_left

MARK = "[REDACTED]"
SPAN_MARK = "[REDACTED_SPAN]"  # 值有好幾段，邊界是推定的

_CJK = r"\u3400-\u9fff\uf900-\ufaff"
_CJK_RE = re.compile(f"[{_CJK}]")
_MARK_RE = re.compile(r"\[REDACTED(?:_[A-Z]+)?\]|«redacted»|<已遮蔽>")

# 標籤。pair＝一次給帳號與密碼，值會有兩段以上；weak＝也常當一般單字或指令，只在有分隔符時採信。
_LABEL_RE = re.compile(
    r"(?P<pair>帳[ \u3000]?密(?!碼)|账密"
    r"|(?:帳號|账号|帳戶|使用者名稱|使用者|用戶名|account|user(?:[ _-]?name)?|login)\s*(?:[/／&＆+、,和與及跟]|and)?\s*(?:密碼|密码|password|passwd|pass|pwd)(?![A-Za-z_])"
    r"|(?<![A-Za-z])(?:credentials?|creds)(?![A-Za-z_]))"
    r"|(?P<zh>密[ \u3000]?碼|密码|口令|通行碼|驗證碼|验证码)"
    r"|(?P<key>金鑰|密鑰|密钥|私鑰|私钥|憑證|凭证)"
    r"|(?P<en>(?:password|passwd|passphrase|passcode)s?\d*(?![A-Za-z_])|(?<![A-Za-z])(?-i:PIN)(?:\s*碼|\s*code)?(?![A-Za-z_]))"
    r"|(?P<weak>(?<![A-Za-z])(?:pwd|pw|pass|secret)\d*(?![A-Za-z_]))",
    re.IGNORECASE,
)
_H = r"[ \t\u3000\xa0\u200b\ufeff\x0b\x0c\u2028]"  # 同一行內的空白，含全形與零寬
HSPACE = frozenset(" \t\u3000\xa0\u200b\ufeff\x0b\x0c\u2028")
_FILL = rf"(?:{_H}*(?:如下|在此|在這裡|在這|給你|這組|是這組))?"
# 每個標籤一定含其中一段；大多數句子沒有，先便宜地略過
_HINT_RE = re.compile(r"密|口令|通行碼|驗證碼|验证码|鑰|钥|憑證|凭证|pass|pw|cred|secret|PIN", re.IGNORECASE)
_CLOSERS = r"[\"'`*_\]】」』》]{0,4}"
_NOTE = r"(?:[ \t]*[（(][^（）()\n]{0,24}[）)])?"
# 標籤與分隔符之間、分隔符與值之間都容許換行
_SEP_RE = re.compile(rf"{_CLOSERS}{_FILL}{_NOTE}{_CLOSERS}{_H}*(?:\r?\n{_H}*)?(?:->|=>|[:=：＝→⇒︰﹕])[*_]{{0,3}}")
_CELL_RE = re.compile(rf"{_CLOSERS}[ \t]*[|｜][ \t]*(?=[^\s|｜{_CJK}:-])")
_IS_RE = re.compile(rf"{_CLOSERS}{_H}*(?:一樣|還|也|仍|目前|現在|暫時|都|就)?(?:是|為|为){_H}*")
_VERB_RE = re.compile(rf"{_CLOSERS}{_FILL}{_H}*(?:設為|設成|設定為|改為|改成|改用|用|叫|is\b|was\b|[，、,;；/／])?{_H}*", re.IGNORECASE)
_BULLET_RE = re.compile(r"[ \t]*(?:>[ \t]+)*(?:(?:[-*+•]|\d{1,2}[.)、])[ \t]+)?")
_TABLE_RULE_RE = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*(?:\r?\n|\Z)", re.MULTILINE)
_FENCE_RE = re.compile(r"[ \t]*(?:`{3,}|~{3,})[\w-]*[ \t]*$")
_REVERSE_RE = re.compile(
    rf"(?<![^\s，。；、：:「『\"'`({_CJK}])(?P<v>[!-~]{{3,128}}?)(?P<q>[」』\"'`]?\s*(?:就是|是|當作|當|作為|做為|為)\s*[{_CJK}]{{0,4}}?(?:密碼|密码|口令|帳密))(?=$|[\s，。；、,;!?！？）)])"
)

# 下一組「鍵: 值」：分隔符後有空白，或鍵是常見的連線欄位。不能只看冒號，密碼本身可能含冒號。
_KNOWN_KEY_RE = re.compile(
    r"[\"'`]?(?:user(?:name)?|account|login|host|server|url|port|email|name|id|db|database|token)[\"'`]?\s*[:=：＝]", re.IGNORECASE
)
_NEXT_KEY_RE = re.compile(
    rf"(?:{_KNOWN_KEY_RE.pattern}"
    r"|[\"'`]?[A-Za-z_][\w.-]{0,63}[\"'`]?(?:\s*[:=：＝](?=\s)|\s+[:=：＝]))",
    re.IGNORECASE,
)
_QUOTES = {'"': '"', "'": "'", "`": "`", "「": "」", "『": "』", "“": "”", "‘": "’"}
_BREAKS = "。；，、,;"
_TAIL = "\"'`」』”’】）)}]>*|｜,;，。；、"
_LITERALS = frozenset({"true", "false", "none", "null", "yes", "no", "ok", "n/a", "undefined"})
_ALGO_RE = re.compile(r"(?i)(?:v\d[\d.]*|sha-?\d+|md5|aes-?\d*\S*|argon2\w*|oauth-?2\S*|rsa-?\d*|ed25519|base64|utf-?8|1password|\d{1,3}(?:[-~]\d{1,3})?)")
_CODE_LIKE_RE = re.compile(r"[0-9!@#$%^&*+=~?]")


class _Doc(str):
    """帶行尾位置表的字串：同一行有大量標籤時，不必每次重新找行尾（否則超長單行會變平方級）。"""

    ends: list[int]

    @classmethod
    def of(cls, text: str) -> _Doc:
        doc = cls(text)
        doc.ends = [m.start() for m in re.finditer(r"\r\n|\r|\n", text)]
        return doc


def _ascii_start(ch: str) -> bool:
    """值的開頭：英數與半形符號（含已遮罩記號的 «）；中文與全形標點不算。"""
    return "!" <= ch <= "~" or ch == "«"


def _code_like(tok: str) -> bool:
    return bool(_CODE_LIKE_RE.search(tok)) and not _ALGO_RE.fullmatch(tok) and not _MARK_RE.fullmatch(tok)


def _starts_pair(s: str, i: int, eol: int, known: re.Pattern[str] = _NEXT_KEY_RE) -> bool:
    """這裡是不是下一組「鍵: 值」。光是以 pw、pass 開頭不算，密碼本身可能長那樣。"""
    m = _LABEL_RE.match(s, i, eol)
    return bool(known.match(s, i, eol) or (m and (_SEP_RE.match(s, m.end(), eol) or _CJK_RE.match(m[0]))))


def _token_end(s: str, i: int, eol: int) -> int:
    """一段不含空白的值的結尾。只在「句讀後接中文、行尾或下一組鍵值」處切開，其餘符號都可能是密碼的一部分。"""
    m = _MARK_RE.match(s, i, eol)
    if m:
        return m.end()
    j = i
    while j < eol and not s[j].isspace():
        if s[j] in _BREAKS and j > i:
            k = j + 1
            if k >= eol or s[k].isspace() or _CJK_RE.match(s[k]) or _starts_pair(s, k, eol, _KNOWN_KEY_RE):
                break
        j += 1
    while j > i + 1 and s[j - 1] in _TAIL:
        j -= 1
    return j


def _quoted(s: str, i: int, eol: int) -> tuple[int, int, int] | None:
    """`s[i]` 是引號且同一行有收尾：回傳（內文起點、內文終點、整段終點）。"""
    close = _QUOTES.get(s[i])
    if not close:
        return None
    j = i + 1
    while j < eol:
        if s[j] == "\\" and j + 1 < eol:
            j += 2
            continue
        if s[j] == close:
            return i + 1, j, j + 1
        j += 1
    return None


def _run_end(s: _Doc, i: int, eol: int, *, pair: bool) -> int:
    """從第一段值往後吃：帳號與密碼、含空白的密碼句會有好幾段。遇中文、下一組鍵值或（非 pair 的）句讀停。"""
    end = _token_end(s, i, eol)
    while end < eol:
        j, punct = end, False
        while j < eol and (s[j] in HSPACE or s[j] in _BREAKS):
            punct = punct or s[j] in _BREAKS
            j += 1
        if j == end or j >= eol or not _ascii_start(s[j]) or (s[j] == "|" and (j + 1 >= eol or s[j + 1] in HSPACE)):
            break
        if _starts_pair(s, j, eol):
            break
        nxt = _token_end(s, j, eol)
        if punct and not pair and not _code_like(s[j:nxt]):
            break
        end = nxt
    return end


def _eol(s: _Doc, i: int) -> int:
    k = bisect_left(s.ends, i)
    return s.ends[k] if k < len(s.ends) else len(s)


def _line_start(s: _Doc, i: int) -> int:
    k = bisect_left(s.ends, i)
    return _next_line(s, s.ends[k - 1]) if k else 0


def _next_line(s: str, eol: int) -> int:
    if s.startswith("\r\n", eol):
        return eol + 2
    return min(eol + 1, len(s))


def _is_literal(val: str) -> bool:
    return val.strip().lower() in _LITERALS


def _clause_codes(s: str, i: int, eol: int) -> list[tuple[int, int]]:
    """中文開頭的值：到句讀為止，只取帶數字或符號的代碼（例：測試帳號 / Ab1）。"""
    end = i
    while end < eol and s[end] not in "。；，":
        end += 1
    spans = []
    for m in re.finditer(rf"[^\s{_CJK}，。；、：「」『』（）]+", s[i:end]):
        a, b = i + m.start(), _token_end(s, i + m.start(), i + m.end())
        if _ascii_start(s[a]) and _code_like(s[a:b]):
            spans.append((a, b))
    return spans


def _value_spans(s: _Doc, i: int, eol: int, *, pair: bool) -> list[tuple[int, int]]:
    """有分隔符：回傳同一行內要遮的範圍。"""
    q = _quoted(s, i, eol)
    if q:
        return [] if _is_literal(s[q[0]:q[1]]) or not s[q[0]:q[1]].strip() else [(q[0], q[1])]
    if s[i] in _QUOTES:  # 引號沒收尾：遮到行尾
        return [(i, eol)]
    if not _ascii_start(s[i]):
        return _clause_codes(s, i, eol)
    first = s[i:_token_end(s, i, eol)]
    if _is_literal(first):
        return []
    return [(i, _run_end(s, i, eol, pair=pair))]


def _line_values(s: _Doc, pos: int, *, pair: bool, strict: bool) -> tuple[list[tuple[int, int]], int]:
    """值在標籤的後續行。pair 連續吃到出現中文或鍵值行為止，其餘只看第一個非空行。
    strict＝標籤後沒有分隔符，整行要是單一代碼才算（pair 最多三段）。"""
    spans: list[tuple[int, int]] = []
    blanks, n = 0, len(s)
    while pos < n:
        eol = _eol(s, pos)
        i = _BULLET_RE.match(s, pos, eol).end()
        if i >= eol or _FENCE_RE.match(s, pos, eol):
            blanks += 1
            if blanks > 4 or (spans and not pair):
                break
            pos = _next_line(s, eol)
            continue
        if _starts_pair(s, i, eol):
            break
        got: list[tuple[int, int]] = []
        if _ascii_start(s[i]) or s[i] in _QUOTES:
            got = _value_spans(s, i, eol, pair=pair)
            if strict and got:
                rest = s[got[-1][1]:eol].lstrip(_TAIL + " \t")
                alone = not rest or s[got[-1][1]] in _BREAKS
                if not alone or len(s[got[0][0]:got[-1][1]].split()) > (3 if pair else 1):
                    got = []
        if not got:
            break
        spans += got
        pos = _next_line(s, eol)
        if not pair or _CJK_RE.search(s, i, eol):
            break
        blanks = 0
    return spans, pos


def _find_spans(s: _Doc) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    n, pos = len(s), 0
    while m := _LABEL_RE.search(s, pos):
        pos = m.end()
        kind = m.lastgroup
        pair = kind == "pair"
        got: list[tuple[int, int]] = []
        sep = _SEP_RE.match(s, m.end()) or _CELL_RE.match(s, m.end())
        if sep:
            i = sep.end()
            while i < n and s[i] in HSPACE:
                i += 1
            eol = _eol(s, i)
            if i < eol and not _FENCE_RE.match(s, i, eol):
                got = _value_spans(s, i, eol, pair=pair)
                if m[0].lower() == "pass" and got and s[got[0][0]:got[0][1]].isdigit():
                    got = []  # 「pass: 12」是測試計數
                # 帳密只給了一段（帳號），另一段在下一行
                if pair and got and got[-1][1] >= eol and len(s[i:eol].split()) == 1 and not re.search(r"[/:,|]", s[i:eol]):
                    got += _line_values(s, _next_line(s, eol), pair=True, strict=True)[0]
            else:
                got = _line_values(s, _next_line(s, eol), pair=pair, strict=False)[0]
        elif kind != "weak":
            got = _without_sep(s, m, pair=pair)
        if got:
            spans += got
            pos = max(pos, got[-1][1])
    for m in _REVERSE_RE.finditer(s):
        if _code_like(m["v"]):
            spans.append(m.span("v"))
    return spans + _table_spans(s)


def _table_spans(s: _Doc) -> list[tuple[int, int]]:
    """Markdown 表格：表頭有密碼類欄名時，遮掉以下各列的同一欄。"""
    spans: list[tuple[int, int]] = []
    for rule in _TABLE_RULE_RE.finditer(s):
        head = s[_line_start(s, max(rule.start() - 1, 0)) : rule.start()].strip()
        cells = head.strip("|").split("|")
        extra = len(cells) - len(rule[0].strip().strip("|").split("|"))  # 表頭同一行前面還有別的字時會多出幾欄
        cols = [k - extra for k, c in enumerate(cells) if (m := _LABEL_RE.fullmatch(c.strip(" \t*`"))) and m[0].lower() != "pass"]
        pos = rule.end()
        while cols and pos < len(s):
            eol = _eol(s, pos)
            line = s[pos:eol]
            if "|" not in line:
                break
            a = pos + (line.index("|") + 1 if line.lstrip().startswith("|") else 0)
            for k, cell in enumerate(s[a:eol].split("|")):
                val = cell.strip(" \t`*")
                if k in cols and val.strip("-") and _ascii_start(val[0]) and not _is_literal(val):
                    b = a + cell.index(val)
                    spans.append((b, b + len(val)))
                a += len(cell) + 1
            pos = _next_line(s, eol)
    return spans


def _without_sep(s: _Doc, m: re.Match[str], *, pair: bool) -> list[tuple[int, int]]:
    """沒有冒號：「密碼是 X」「密碼 X」「帳密 A B」，或標籤獨占行尾、值在下一行。"""
    eol = _eol(s, m.end())
    is_ = _IS_RE.match(s, m.end(), eol)
    i = (is_ or _VERB_RE.match(s, m.end(), eol)).end()
    if i >= eol:
        head = s[_line_start(s, m.start()) : m.start()].strip(" \t#*-_>`\"'")
        got = _line_values(s, _next_line(s, eol), pair=pair, strict=True)[0]
        # 標籤前面還有字時，下一行要像代碼才算
        return got if not head or any(_code_like(s[a:b]) for a, b in got) else []
    q = _quoted(s, i, eol)
    a, b = (q[0], q[1]) if q else (i, 0)
    if not q:
        if not _ascii_start(s[i]) or (i == m.end() and m.lastgroup == "en"):
            return []
        b = _run_end(s, i, eol, pair=True) if pair else _token_end(s, i, eol)
    val = s[a:b]
    if _is_literal(val) or not val.strip():
        return []
    toks = val.split()
    if any(_code_like(t) for t in toks) or (pair and len(toks) >= 2 and i > m.end()):
        return [(a, b)]
    # 「密碼是 abc」：純字母也算，但金鑰、憑證常接技術名詞，不算
    if is_ and m.lastgroup in ("zh", "pair") and not _ALGO_RE.fullmatch(val):
        return [(a, b)]
    return []


def redact(text: str, mark: str = MARK, span_mark: str = "") -> str:
    """遮罩標籤式帳密。已是遮罩記號的值保持原樣；`span_mark` 有給時，含空白的多段值改用它，讓呼叫端認得邊界是推定的。"""
    if not text:
        return ""
    if not _HINT_RE.search(text):
        return text
    out: list[str] = []
    pos = 0
    for a, b in sorted(_find_spans(_Doc.of(text))):
        if a < pos or b <= a or _MARK_RE.fullmatch(text, a, b):
            continue
        out += (text[pos:a], span_mark if span_mark and len(text[a:b].split()) > 1 else mark)
        pos = b
    if not out:
        return text
    return "".join(out) + text[pos:]


def selftest() -> int:
    fake = "Zq7" + "Dmy"
    fails = []
    leaky = (
        f"密碼：{fake[:2]}", f"password:\n{fake}", f"密碼：\r\n\r\n- {fake}", f"帳密：demo / {fake}", f"帳密：\ndemo\n{fake}",
        f"帳密 demo {fake}", f"密碼是 {fake}", f"| 密碼 | {fake} |", f"**password:** {fake}", f"{fake} 是密碼",
        f"| 帳號 | 密碼 |\n|---|---|\n| demo | {fake} |",
    )
    for raw in leaky:
        got = redact(raw)
        if fake[:2] in got or redact(got) != got:
            fails.append(raw.replace(fake, "<fake>").replace(fake[:2], "<fake>"))
    for keep in ("密碼欄位改成必填", "password reset 流程", "帳密外洩修正 PR #127", "密碼改用 bcrypt", "pass: 12, fail: 3"):
        if redact(keep) != keep:
            fails.append(keep)
    for f in fails:
        print(f"FAIL {f!r}")
    print(f"cred_redact selftest：{'失敗 ' + str(len(fails)) if fails else '通過'}")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        raise SystemExit(selftest())
    print(__doc__)
