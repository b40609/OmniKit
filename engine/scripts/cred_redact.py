# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""標籤式帳密遮罩（純標準庫）：交接錨點（anti_rot.py）與記憶摘要（mem.py）共用的第一道。

金鑰樣式（sk-、ghp_…）與一般 key=value 由各呼叫端既有規則處理；這裡只看「密碼、帳密、password、credentials…」
這類標籤後面的值，補既有規則漏掉的寫法：很短的值、值在下一行、值含空白（帳號 密碼、帳號 / 密碼）、沒有冒號（密碼是 X）、
表格欄位、YAML 多行值，以及網址裡的帳密。

原則：
- 有冒號、等號、箭頭或表格直線時，標籤後以英數或符號開頭的值一律遮，不看長度。中文開頭的值當成說明文字，只遮其中像代碼的部分。
- 沒有分隔符時，值要像代碼（帶數字或特殊符號）才遮，避免「password reset」「密碼改用 bcrypt」被吃掉。
- 遮過的文字再跑一次結果不變（錨點每次載入都會重跑）。
- 線性時間：同一段文字不重複掃描，會被放棄的試探都有長度上限（這支跑在 hook 裡，輸入是任意貼文）。
- 只認得有標籤的值；沒有標籤的裸密碼不在範圍內。

用法：uv run engine/scripts/cred_redact.py --selftest
"""
from __future__ import annotations

import re
import sys
from bisect import bisect_left

RULES_VERSION = 2  # 規則變嚴時加一：記憶索引的摘要含這個數字，舊索引會重建
MARK = "[REDACTED]"
SPAN_MARK = "[REDACTED_SPAN]"  # 值有好幾段，邊界是推定的

# ---------- 正規化：只用來比對，輸出仍取原文 ----------

_SPACES = "\u3000\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\x0b\x0c\x85\x1c\x1d\x1e\x1f"
_ZERO_WIDTH = "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff\xad\u180e\u202a\u202b\u202c\u202d\u202e"
HSPACE = frozenset(" \t" + _SPACES + _ZERO_WIDTH)
_NORM = {ord(c): " " for c in _SPACES} | {ord(a): b for a, b in zip("︰﹕∶｜／＂＇＝﹦－", "：：：|/\"'==-", strict=True)}
_NORM |= {c: chr(c - 0xFEE0) for r in ((0xFF10, 0xFF1A), (0xFF21, 0xFF3B), (0xFF41, 0xFF5B)) for c in range(*r)}  # 全形英數
_ZERO_WIDTH_RE = re.compile(f"[{_ZERO_WIDTH}]")

_CJK = r"\u3400-\u9fff\uf900-\ufaff"
_CJK_RE = re.compile(f"[{_CJK}]")
_MARK_RE = re.compile(r"\[REDACTED(?:_[A-Z]+)?\]|«redacted»|<已遮蔽>")

# ---------- 標籤 ----------

_LB = r"(?:(?<![A-Za-z])|(?-i:(?<=[a-z0-9])(?=[A-Z])))"  # 英文標籤的左界：非字母，或 camelCase 的大寫起點（dbPwd）
_RB = r"(?![A-Za-z_])"
_PW = r"(?:password|passwd|pass|pwd|pw)"
# pair＝一次給帳號與密碼，值會有兩段以上；weak＝也常當一般單字或指令；tok＝金鑰代號與複合鍵名，值要像代碼才算
_LABEL_RE = re.compile(
    r"(?P<pair>帳 ?密(?!碼)|账密|登入資訊"
    rf"|(?:帳號|账号|帳戶|账户|使用者名稱|使用者|用戶名|用户名|account|user(?:[ _-]?name)?|login)\s{{0,20}}(?:(?:[/&＆+、,，和與及跟]|and)\s{{0,20}})?(?:密碼|密码|{_PW}{_RB})"
    rf"|{_LB}(?:id|acct?)[ \t]{{0,4}}[/&+][ \t]{{0,4}}{_PW}{_RB}"
    rf"|{_LB}(?:credentials?|creds){_RB})"
    r"|(?P<zh>密 ?碼|密码|口令|通行碼|驗證碼|验证码)"
    r"|(?P<key>金鑰|密鑰|密钥|私鑰|私钥|憑證|凭证)"
    rf"|(?P<en>(?:password|passwd|passphrase|passcode)s?\d*{_RB}|{_LB}(?-i:PIN)(?:[ \t]*碼|[ \t]*code)?{_RB})"
    rf"|(?P<tok>{_LB}(?:(?:api|secret|access|private|client|auth|refresh|session|bot)[ _-]?(?:key|token|secret)|token){_RB}"
    rf"|{_LB}(?:password|passwd|pwd|secret|token|credentials?)(?:[_-][A-Za-z0-9]{{1,32}}){{1,3}}{_RB})"
    rf"|(?P<weak>{_LB}(?:pwd|pw|pass|secret)\d*{_RB})",
    re.IGNORECASE,
)
# 每個標籤一定含其中一段；大多數句子沒有，先便宜地略過。後半是要先正規化才看得出來的字元
_ODD = f"[{_ZERO_WIDTH}\uff10-\uff5a]"
_ODD_RE = re.compile(_ODD)
_HINT_RE = re.compile(r"密|登入資訊|口令|通行碼|驗證碼|验证码|鑰|钥|憑證|凭证|pass|pw|cred|secret|token|key|PIN|://|" + _ODD, re.IGNORECASE)

_CLOSERS = r"[\"'`*_\]】」』》]{0,4}"
_FILL = r"(?:[ \t]{0,20}(?:如下|在此|在這裡?|給你|是?這組|就?是|為|为|改成|改為|設為|設成|is\b|are\b|was\b))?"
_NOTE = r"(?:[ \t]{0,20}(?:[（(][^（）()\n]{0,24}[）)]|(?:for|of|to)[ \t][\w.@-]{1,40}))?"
# 「密碼我先設成 X」「帳密我放這：X」：標籤後面夾的代名詞、副詞與動作
_ADV = r"(?:我們|我|你|他|先|都|應該|可能|目前|現在|暫時|已經|已|就|還|也|仍|一律|一樣|預設|統一|直接|這裡|這|放|寫|設|改|換|填|給|在){0,5}"
_PAREN = r"(?:[ \t]{0,20}[（(][^（）()\n]{0,24}[）)])?"
# 標籤與分隔符之間、分隔符與值之間都容許換行
_SEP_RE = re.compile(rf"{_CLOSERS}(?:{_FILL}|{_ADV}){_NOTE}{_CLOSERS}[ \t]*(?:\r?\n[ \t]*)?(?:-{{1,2}}>|=>|:=|={{1,3}}|[:：→⇒])(?:\*{{1,2}}(?=\s)|__(?=\s))?", re.IGNORECASE)
_CELL_RE = re.compile(rf"{_CLOSERS}[ \t]*\|[ \t]*(?=[^\s|])")
_IS_RE = re.compile(rf"{_CLOSERS}{_PAREN}[ \t]*(?:{_ADV}(?:是|為|为)|(?:is|was)\b)[ \t]*", re.IGNORECASE)
_VERB_RE = re.compile(rf"{_CLOSERS}{_PAREN}{_FILL}[ \t]*(?:設定為|{_ADV}(?:用|叫|成|為)|[，、,;；/]|[-–—~](?=[ \t]))?[ \t]*", re.IGNORECASE)
_XML_RE = re.compile(r">[ \t]*(?P<v>[^<>\s][^<>\n]{0,255})</")  # <password>X</password>
_BULLET_RE = re.compile(r"[ \t]*(?:>[ \t]+)*(?:(?:[-*+•]|\d{1,2}[.)、])[ \t]+)?")
_FENCE_RE = re.compile(r"[ \t]*(?:`{3,}|~{3,})[\w-]*[ \t]*$")
_REVERSE_RE = re.compile(
    rf"(?<![^\s，。；、：:「『\"'`({_CJK}])(?P<v>[!-~]{{3,128}}?)(?P<q>[」』\"'`]?\s{{0,20}}(?:就是|是|當作|當|作為|做為|為)\s{{0,20}}[{_CJK}]{{0,4}}?(?:密碼|密码|口令|帳密))(?=$|[\s，。；、,;!?！？）)])"
)
# scheme://帳號:密碼@主機；帳號可省略（redis://:密碼@…）
_URI_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://(?P<u>[^\s/@:]{0,128}:[^\s/]{1,256})@(?=\S)")

# ---------- 值 ----------

# YAML 多行值（| 或 >，可帶標籤、錨點與行尾註解）
_BLOCK_RE = re.compile(r"(?:[!&][\w!/.-]{1,64}[ \t]+){0,2}[|>][+-]?\d?[+-]?[ \t]*(?:#.*)?$")
# 同一行只有開頭的引號或括號、續行符號、註解：真正的值在下一行
_OPEN_ONLY_RE = re.compile(r"(?:[\"'`「『（(\[{<\\]{1,3})?[ \t]*(?:#[ \t].*)?$")
_CLOSE_ONLY_RE = re.compile(r"[\])}>,;.\"'`」』）】]+[ \t]*$")
# 未收尾的引號接到下一行
_CONT_RE = re.compile(rf"[ \t]*(?P<v>[^\s\"'`{_CJK}]{{1,128}})[\"'`]")
# 「測試機 demo / Ab1」「正式機：Ab1」：帳密清單的一列
_ITEM_RE = re.compile(rf"(?=[^!-~])[{_CJK}（）()、/\w]{{1,16}}[ \t]*[:：=-]?[ \t]*(?P<v>[!-~][^{_CJK}]*)$")
_TYPE_RE = re.compile(
    r"(?:Optional\[)?(?:str|string|bool|boolean|int|bytes|SecretStr|any|unknown)\]?(?:[ \t]*\|[ \t]*(?:None|null|undefined|str))?(?=[ \t]*(?:[,;)=}]|$))"
)
_TYPE_DEFAULT_RE = re.compile(r"[ \t]*=[ \t]*(?=\S)")
_PATH_RE = re.compile(r"(?:~|\.{1,2}|[A-Za-z]:)?(?:[/\\][\w.@-]+){2,}[/\\]?$")
_COUNT_RE = re.compile(r"\d[\d,.]*(?:/\d[\d,]*)?[%k]?[,;)]?$")
_USER_HINT_RE = re.compile(r"帳號|账号|使用者|account|user|login|\bid\b", re.IGNORECASE)

# 下一組「鍵: 值」：分隔符後有空白，或鍵是常見的連線欄位。不能只看冒號，密碼本身可能含冒號。
_KNOWN_KEY_RE = re.compile(
    r"[\"'`]?(?:user(?:name)?|account|login|host|server|url|port|email|name|id|db|database|token)[\"'`]?\s{0,20}[:=：]", re.IGNORECASE
)
_NEXT_KEY_RE = re.compile(
    rf"(?:{_KNOWN_KEY_RE.pattern}"
    r"|[\"'`]?[A-Za-z_][\w.-]{0,63}[\"'`]?(?:[ \t]{0,20}[:=：](?=\s)|[ \t]{1,20}[:=：]))",
    re.IGNORECASE,
)
_BRACKETS = {"（": "）", "【": "】", "《": "》", "〔": "〕", "〈": "〉"}
_QUOTES = {'"': '"', "'": "'", "`": "`", "「": "」", "『": "』", "“": "”", "‘": "’"} | _BRACKETS
_QUOTED_RES = {o: re.compile(rf"(?:[^\\{re.escape(c)}]|\\.){{0,512}}{re.escape(c)}") for o, c in _QUOTES.items()}
_BREAKS = "。；，、,;"
_BREAK_OR_SPACE_RE = re.compile(rf"[\s{_BREAKS}]")
_NO_SEP_STOP_RE = re.compile(rf"[\s{_BREAKS}{_CJK}]")
_TAIL = "\"'`」』”’】）)}]>*|,;，。；、"
_JOINER_RE = re.compile(r"[/|&+=>~–—-]{1,3}")
_CLAUSE_END_RE = re.compile(r"[。；]")
_CLAUSE_END_COMMA_RE = re.compile(r"[。；，]")
_CLAUSE_TOKEN_RE = re.compile(rf"[^\s{_CJK}，。；、：「」『』（）【】《》〔〕〈〉]+")
_ATTACHED_RE = re.compile(rf"[{_CJK}]{{1,16}}[!-~]{{2,64}}$")
_PROBE = 256  # 沒有分隔符時，只看這麼長來決定像不像代碼
_LITERALS = frozenset({"true", "false", "none", "null", "yes", "no", "ok", "n/a", "undefined", "required", "optional", "str", "string", "bool", "boolean"})
# 像代碼但其實是演算法、版本、數量、日期或編號
_ALGO_RE = re.compile(
    r"(?:v\d[\d.]*|sha-?\d\S*|md5|aes-?\d*\S*|argon2\w*|oauth-?2\S*|rsa-?\d*|ed25519|x25519|base64|utf-?8|1password|pbkdf2\S*|x\.?509\S*|(?:tls|ssl)v?\d?\S*"
    r"|[hre]s(?:256|384|512)|p-?(?:256|384|521)|secp\w+|pkcs\S*|fido2?|2fa|#\d{1,6}|\d{1,3}(?:[-~]\d{1,3})?|\d{1,4}(?:ms|s|m|h|d|px|kb|mb|gb|%)"
    r"|20\d\d[-/.]\d{1,2}(?:[-/.]\d{1,2})?|\d{1,2}:\d{2})",
    re.IGNORECASE,
)
_CODE_LIKE_RE = re.compile(r"[0-9!@#$%^&*+=~?]")

Span = tuple[int, int]


class _Doc(str):
    """帶行尾位置表的字串。同一行有大量標籤時不必每次重找行尾，`clause_end` 記住已掃過的說明子句，避免重複掃描。"""

    ends: list[int]
    clause_end: int
    header_line: tuple[int, bool]

    @classmethod
    def of(cls, text: str) -> _Doc:
        doc = cls(text)
        doc.ends = [m.start() for m in re.finditer(r"\r\n|\r|\n", text)]
        doc.clause_end = 0
        doc.header_line = (-1, False)
        return doc


def _ascii_start(ch: str) -> bool:
    """值的開頭：英數與半形符號（含已遮罩記號的 «）；中文與全形標點不算。"""
    return "!" <= ch <= "~" or ch == "«"


def _code_like(tok: str) -> bool:
    return bool(_CODE_LIKE_RE.search(tok)) and not _ALGO_RE.fullmatch(tok.strip(_TAIL)) and not _MARK_RE.fullmatch(tok)


def _is_literal(val: str) -> bool:
    return val.strip(" \t" + _TAIL).lower() in _LITERALS


def _eol(s: _Doc, i: int) -> int:
    k = bisect_left(s.ends, i)
    return s.ends[k] if k < len(s.ends) else len(s)


def _line_start(s: _Doc, i: int) -> int:
    k = bisect_left(s.ends, i)
    return _next_line(s, s.ends[k - 1]) if k else 0


def _next_line(s: str, eol: int) -> int:
    return eol + 2 if s.startswith("\r\n", eol) else min(eol + 1, len(s))


def _skip(s: str, i: int, eol: int) -> int:
    while i < eol and s[i] in " \t":
        i += 1
    return i


def _starts_pair(s: str, i: int, eol: int, known: re.Pattern[str] = _NEXT_KEY_RE) -> bool:
    """這裡是不是下一組「鍵: 值」。光是以 pw、pass 開頭不算，密碼本身可能長那樣。"""
    m = _LABEL_RE.match(s, i, eol)
    return bool(known.match(s, i, eol) or (m and (_SEP_RE.match(s, m.end(), eol) or _CJK_RE.match(m[0]))))


def _token_end(s: str, i: int, eol: int, *, stop: re.Pattern[str] = _BREAK_OR_SPACE_RE) -> int:
    """一段不含空白的值的結尾。只在「句讀後接中文、行尾或下一組鍵值」處切開，其餘符號都可能是密碼的一部分。"""
    if m := _MARK_RE.match(s, i, eol):
        return m.end()
    j = i + 1
    while m := stop.search(s, j, eol):
        j = m.start()
        k = j + 1
        if s[j] not in _BREAKS or k >= eol or s[k].isspace() or _CJK_RE.match(s[k]) or _starts_pair(s, k, eol, _KNOWN_KEY_RE):
            break
        j = k
    else:
        j = eol
    while j > i + 1 and s[j - 1] in _TAIL:
        j -= 1
    return j


def _quoted(s: str, i: int, eol: int) -> tuple[int, int, int] | None:
    """`s[i]` 是引號且同一行 512 字內有收尾：回傳（內文起點、內文終點、整段終點）。"""
    pat = _QUOTED_RES.get(s[i])
    m = pat.match(s, i + 1, eol) if pat else None
    return (i + 1, m.end() - 1, m.end()) if m else None


def _clause_codes(s: _Doc, i: int, eol: int, *, pair: bool = False) -> list[Span]:
    """中文開頭的值當說明文字：到句讀為止，只取像代碼的部分（例：測試帳號 / Ab1）。"""
    if i < s.clause_end:
        return []  # 前一個標籤已經掃過這一段
    m = (_CLAUSE_END_RE if pair else _CLAUSE_END_COMMA_RE).search(s, i, eol)
    end = m.start() if m else eol
    s.clause_end = end
    if _ATTACHED_RE.fullmatch(s, i, end):  # 「小明123」：整個值黏成一段，不是說明文字
        return [(i, end)]
    spans: list[Span] = []
    after_slash = False
    for t in _CLAUSE_TOKEN_RE.finditer(s, i, end):
        a = t.start()
        if pair and _JOINER_RE.fullmatch(t[0]):
            after_slash = t[0] == "/"
            continue
        b = _token_end(s, a, t.end())
        if _ascii_start(s[a]) and (_code_like(s[a:b]) or (after_slash and not _is_literal(s[a:b]))):
            spans.append((a, b))
        after_slash = False
    return spans


def _value_spans(s: _Doc, i: int, eol: int, *, pair: bool) -> list[Span]:
    """有分隔符：回傳同一行內要遮的範圍。帳號與密碼、含空白的密碼句會有好幾段，逐段往後讀。"""
    while i < eol and s[i] in "[({" and not _MARK_RE.match(s, i, eol) and (pair or s[i + 1 : i + 2] in ('"', "'", "`")):
        i = _skip(s, i + 1, eol)
    if i >= eol:
        return []
    if not _ascii_start(s[i]) and s[i] not in _QUOTES:
        return _clause_codes(s, i, eol, pair=pair)
    spans: list[Span] = []
    j, punct, merge, first = i, False, False, True
    while j < eol:
        if not first and _starts_pair(s, j, eol):
            break
        q = _quoted(s, j, eol)
        if q:
            a, b, end = q
            if s[j] in _BRACKETS and _CJK_RE.match(s[a]):
                spans += _clause_codes(s, a, b)
            elif s[a:b].strip() and not _is_literal(s[a:b]):
                spans.append((a, b))
            if not pair:
                break
            merge = False
        elif s[j] in _QUOTES:  # 沒收尾：後面是中文就當說明文字，否則遮到行尾
            spans += _clause_codes(s, j + 1, eol) if _CJK_RE.match(s, j + 1) else [(j, eol)]
            break
        elif _ascii_start(s[j]):
            end = _token_end(s, j, eol)
            tok = s[j:end]
            if first and _is_literal(tok):
                break
            if not first and _CLOSE_ONLY_RE.match(tok):
                break
            if not first and _JOINER_RE.fullmatch(tok):
                if tok == "|" and not pair:
                    break
            elif punct and not pair and not _code_like(tok):
                break
            elif merge:
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((j, end))
                merge = True
        elif pair and s[j] in "和與及跟" and j + 1 < eol and (s[j + 1] == " " or _ascii_start(s[j + 1])):
            end = j + 1
        else:
            break
        k, punct = end, False
        while k < eol and (s[k] in " \t" or s[k] in _BREAKS):
            punct = punct or s[k] in _BREAKS
            k += 1
        if k == end and not (q or s[k : k + 1] in _QUOTES or end == j + 1):
            break
        j, first = k, False
    return spans


def _line_values(s: _Doc, pos: int, *, pair: bool, strict: bool, code: bool = False) -> list[Span]:
    """值在標籤的後續行。pair 連續吃到出現中文或鍵值行為止；其餘取第一個非空行，之後只再接整行都是代碼的行。
    strict＝標籤後沒有分隔符，整行要是單一代碼才算（pair 最多三段）；code＝值還要像代碼，pair 是整串裡有一行像就算（帳號常是純字母）。"""
    spans: list[Span] = []
    blanks = taken = coded = 0
    need_code = code and pair
    while pos < len(s):
        eol = _eol(s, pos)
        i = _BULLET_RE.match(s, pos, eol).end()
        if i >= eol or _FENCE_RE.match(s, pos, eol):
            blanks += 1
            if blanks > 4:
                break
            pos = _next_line(s, eol)
            continue
        if _CLOSE_ONLY_RE.match(s, i, eol) or _starts_pair(s, i, eol):
            break
        got: list[Span] = []
        item = False
        if _ascii_start(s[i]) or s[i] in _QUOTES:
            got = _value_spans(s, i, eol, pair=pair)
            if strict and got:
                rest = s[got[-1][1] : eol]
                toks = " ".join(s[a:b] for a, b in got).split()
                if (rest.strip(_TAIL + " \t") and rest[0] not in _BREAKS) or len(toks) > (3 if pair else 1):
                    got = []
                elif code:
                    if any(_code_like(t) or _MARK_RE.fullmatch(t) for t in toks):
                        coded = len(spans) + len(got)
                    elif not pair:
                        got = []
        elif m := _ITEM_RE.match(s, i, eol):
            toks = m["v"].split()
            item = len(toks) <= (4 if pair else 2) and any(_code_like(t) for t in toks)
            got = _value_spans(s, m.start("v"), eol, pair=pair) if item else []
            coded = len(spans) + len(got) if got else coded
        if not got:
            break
        spans += got
        taken += 1
        pos = _next_line(s, eol)
        if (not item and _CJK_RE.search(s, i, eol)) or (strict and taken >= 4):
            break
        if not pair and not item:
            strict = code = True
        blanks = 0
    return spans[:coded] if need_code else spans


def _block_values(s: _Doc, label: int, pos: int) -> list[Span]:
    """YAML 多行值：第一個非空行，加上其後縮排比標籤深的行。"""
    start = _line_start(s, label)
    base = _skip(s, start, len(s)) - start
    spans: list[Span] = []
    while pos < len(s):
        eol = _eol(s, pos)
        i = _skip(s, pos, eol)
        if i < eol:
            deeper = i - pos > base
            if not _ascii_start(s[i]) or (not deeper and (spans or _starts_pair(s, i, eol))):
                break
            spans.append((i, i + len(s[i:eol].rstrip())))
        pos = _next_line(s, eol)
    return spans


def _is_table_rule(line: str) -> bool:
    return "-" in line and ("|" in line or "--" in line) and not line.strip(" \t|:-") and bool(line.strip())


def _is_header(s: _Doc, i: int) -> bool:
    """這一行是不是表頭（下一行是表格分隔線）。同一行只查一次。"""
    eol = _eol(s, i)
    if s.header_line[0] != eol:
        nxt = _next_line(s, eol)
        s.header_line = (eol, eol < len(s) and _is_table_rule(s[nxt : _eol(s, nxt)]))
    return s.header_line[1]


def _cell_span(s: _Doc, a: int, b: int) -> list[Span]:
    """表格一格：中文開頭只取代碼，其餘整格遮。"""
    raw = s[a:b]
    val = raw.strip(" \t`*")
    if not val.strip("-:") or _is_literal(val):
        return []
    a += raw.index(val)
    if _CJK_RE.match(val):
        s.clause_end = min(s.clause_end, a)
        return _clause_codes(s, a, a + len(val), pair=True)
    return [(a, a + len(val))]


def _header_cols(line: str) -> list[int]:
    """表頭裡密碼類欄位的位置，從右邊數（表頭同一行前面可能還有別的字）。欄名可帶前綴與括號註記，例：登入密碼（測試）。"""
    cells = line.strip(" \t").strip("|").split("|")
    cols = []
    for k, c in enumerate(cells):
        c = re.sub(r"[ \t]*[（(][^（）()]{0,24}[）)]$", "", c.strip(" \t*`")[:200])
        last = None
        for last in _LABEL_RE.finditer(c):
            pass
        if last and last.end() == len(c) and last[0].lower() not in ("pass", "token"):
            cols.append(len(cells) - k)
    return cols


def _table_spans(s: _Doc) -> list[Span]:
    """Markdown 表格：表頭有密碼類欄名時，遮掉以下各列的同一欄。逐行走一次。"""
    spans: list[Span] = []
    cols: list[int] = []
    prev = ""
    in_table = False
    pos = 0
    while pos < len(s):
        eol = _eol(s, pos)
        line = s[pos:eol]
        if _is_table_rule(line):
            cols = _header_cols(prev) or cols if "|" in line or "|" in prev else []
            in_table = True
        elif "|" not in line:
            cols, in_table = [], False
        elif not in_table and not cols:
            # 沒有分隔線的簡易表格：第一列最後一欄就是密碼
            cols = [1] if "|" not in prev and 1 in _header_cols(line) and not _CODE_LIKE_RE.search(line) else []
        elif cols:
            body = line.rstrip(" \t")
            end = pos + len(body) - body.endswith("|")
            cells = s[pos:end].split("|")
            a = pos
            for k, cell in enumerate(cells):
                if len(cells) - k in cols:
                    spans += _cell_span(s, a, a + len(cell))
                a += len(cell) + 1
        prev = line
        pos = _next_line(s, eol) if eol < len(s) else len(s)
    return spans


def _exempt(s: _Doc, m: re.Match[str], i: int, eol: int) -> bool:
    """有分隔符但不是帳密：測試計數（pass: 12/12）、用量（token: 1,200）、工作目錄（pwd: /home/x）。"""
    label = m[0].lower()
    end = m2.start() if (m2 := re.compile(r"\s").search(s, i, min(eol, i + _PROBE))) else min(eol, i + _PROBE)
    tok = s[i:end]
    if label == "pwd":
        return bool(_PATH_RE.match(tok))
    if label == "pass":
        before = s[max(_line_start(s, m.start()), m.start() - 64) : m.start()]
        return bool(_COUNT_RE.match(tok)) and not _USER_HINT_RE.search(before)
    if m.lastgroup == "tok":
        return bool(_COUNT_RE.match(tok)) or not _code_like(tok)
    return False


def _with_sep(s: _Doc, m: re.Match[str], sep: re.Match[str], *, pair: bool) -> list[Span]:
    i = _skip(s, sep.end(), len(s))
    eol = _eol(s, i)
    if t := _TYPE_RE.match(s, i, eol):  # 型別註記：password: str = "預設值"
        d = _TYPE_DEFAULT_RE.match(s, t.end(), eol)
        if not d:
            return []
        i = d.end()
    if _BLOCK_RE.match(s, i, eol):
        return _block_values(s, m.start(), _next_line(s, eol))
    tok = m.lastgroup == "tok"
    if _OPEN_ONLY_RE.match(s, i, eol) or _FENCE_RE.match(s, i, eol):
        return _line_values(s, _next_line(s, eol), pair=pair, strict=tok, code=tok)
    if _exempt(s, m, i, eol):
        return []
    got = _value_spans(s, i, eol, pair=pair)
    nxt = _next_line(s, eol)
    if got and got[-1][1] >= eol and s[got[-1][0]] in "\"'`" and (c := _CONT_RE.match(s, nxt, _eol(s, nxt))):
        return [*got, c.span("v")]  # 引號跨行
    if s[i] == "#" and not pair:  # 可能是 YAML 註解，也可能是密碼本身：兩邊都看
        return [*got, *_line_values(s, nxt, pair=False, strict=True, code=True)]
    if pair and eol < len(s):
        # 帳密只給了一段（帳號），另一段在下一行。中文帳號、帶斜線或已遮罩的那段分不清是不是已含密碼，下一行要像代碼才算
        val = s[got[0][0] : got[-1][1]] if got else s[i:eol]
        if len(got) <= 1 and len(val.split()) <= 1 and (not s[got[-1][1] : eol].strip(_TAIL + " \t") if got else not _is_literal(val)):
            sure = bool(got) and not re.search(r"[/:,|]", val) and not _MARK_RE.fullmatch(val) and not _CJK_RE.match(val)
            got = [*got, *_line_values(s, nxt, pair=True, strict=True, code=not sure)]
    return got


def _without_sep(s: _Doc, m: re.Match[str], *, pair: bool) -> list[Span]:
    """沒有冒號：「密碼是 X」「密碼 X」「帳密 A B」，或標籤獨占行尾、值在下一行。"""
    kind = m.lastgroup
    eol = _eol(s, m.end())
    is_ = _IS_RE.match(s, m.end(), eol)
    if kind in ("weak", "tok") and not is_:
        return []
    verb = is_ or _VERB_RE.match(s, m.end(), eol)
    i = verb.end()
    if i >= eol:
        head = s[_line_start(s, m.start()) : m.start()].strip(" \t#*-_>`\"'")
        # 標籤前面還有字、又沒說「如下」「是」時，下一行要像代碼才算
        code = kind in ("weak", "tok") or (bool(head) and not verb[0].strip(_TAIL + " \t"))
        return _line_values(s, _next_line(s, eol), pair=pair, strict=True, code=code)
    if "/" in verb[0] and m.start() and s[m.start() - 1] in "/\\":
        return []  # docs/密碼/v1.md 是路徑
    if pair and (_ascii_start(s[i]) or s[i] in _QUOTES):
        probe = _value_spans(s, i, min(eol, i + _PROBE), pair=True)
        toks = [t for a, b in probe for t in s[a:b].split() if not _ALGO_RE.fullmatch(t)]
        if any(_code_like(t) for t in toks) or (len(toks) >= 2 and i > m.end()) or (is_ and toks):
            return _value_spans(s, i, eol, pair=True)
        return []
    if s[i] in _QUOTES:
        q = _quoted(s, i, eol)
        a, b = (q[0], q[1]) if q else (i + 1, 0)
        if not q and not (a < eol and _ascii_start(s[a])):
            return []
    else:
        a, b = i, 0
        if not _ascii_start(s[i]) or (i == m.end() and kind == "en"):
            return []
    if not b:
        b = _token_end(s, a, min(eol, a + _PROBE), stop=_NO_SEP_STOP_RE)
    val = s[a:b]
    if _is_literal(val) or not val.strip():
        return []
    if any(_code_like(t) for t in val.split()):
        return [(a, max(b, _token_end(s, a, eol, stop=_NO_SEP_STOP_RE)) if b - a >= _PROBE - len(_TAIL) else b)]
    # 「密碼是 abc」：純字母也算，但英文句子與金鑰、憑證常接一般詞，不算
    return [(a, b)] if is_ and kind == "zh" and not _ALGO_RE.fullmatch(val) else []


def _find_spans(s: _Doc) -> list[Span]:
    spans: list[Span] = []
    pos = 0
    while m := _LABEL_RE.search(s, pos):
        pos = m.end()
        pair = m.lastgroup == "pair"
        if xml := _XML_RE.match(s, m.end()):
            got = [] if _CJK_RE.match(xml["v"]) or _is_literal(xml["v"]) else [xml.span("v")]
        elif sep := _SEP_RE.match(s, m.end()):
            got = _with_sep(s, m, sep, pair=pair)
        elif m[0].lower() not in ("pass", "token") and (cell := _CELL_RE.match(s, m.end(), _eol(s, m.end()))):
            eol = _eol(s, cell.end())
            bar = s.find("|", cell.end(), eol)
            got = [] if _is_header(s, m.start()) else _cell_span(s, cell.end(), bar if bar >= 0 else eol)
        else:
            got = _without_sep(s, m, pair=pair)
        if got:
            spans += got
            pos = max(pos, got[-1][1])
    spans += [m.span("v") for m in _REVERSE_RE.finditer(s) if _code_like(m["v"])]
    spans += [m.span("u") for m in _URI_RE.finditer(s) if _MARK_RE.sub("", m["u"]).strip(":")]
    return spans + (_table_spans(s) if "|" in s else [])


def redact(text: str, mark: str = MARK, span_mark: str = "") -> str:
    """遮罩標籤式帳密。已是遮罩記號的值保持原樣；`span_mark` 有給時，含空白的多段值改用它，讓呼叫端認得邊界是推定的。"""
    if not text:
        return ""
    if not _HINT_RE.search(text):
        return text
    odd = _ODD_RE.search(text)
    norm = text.translate(_NORM)
    index: list[int] | None = None
    if odd and _ZERO_WIDTH_RE.search(norm):  # 零寬字元會把標籤切開：比對時拿掉，再換算回原文位置
        index = [i for i, c in enumerate(norm) if c not in _ZERO_WIDTH]
        norm = "".join(norm[i] for i in index)
    merged: list[Span] = []
    for a, b in sorted(_find_spans(_Doc.of(norm))):
        if b <= a:
            continue
        if merged and a < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    out: list[str] = []
    pos = 0
    for a, b in merged:
        if _MARK_RE.fullmatch(norm, a, b):
            continue
        many = span_mark and len(norm[a:b].split()) > 1
        if index:
            a, b = index[a], index[b - 1] + 1
        out += (text[pos:a], span_mark if many else mark)
        pos = b
    return "".join(out) + text[pos:] if out else text


def selftest() -> int:
    import time

    fake = "Zq7" + "Dmy"
    fails = []
    leaky = (
        f"密碼：{fake[:2]}", f"password:\n{fake}", f"密碼：\r\n\r\n- {fake}", f"帳密：demo / {fake}", f"帳密：\ndemo\n{fake}",
        f"帳密 demo {fake}", f"密碼是 {fake}", f"| 密碼 | {fake} |", f"**password:** {fake}", f"{fake} 是密碼",
        f"| 帳號 | 密碼 |\n|---|---|\n| demo | {fake} |", f'帳密："demo" / "{fake}"', f"帳密：demo \n{fake}",
        f"password: |\n  {fake}", f"密\u200b碼：{fake}", f"redis://:{fake}@localhost:6379",
    )
    for raw in leaky:
        got = redact(raw)
        if fake[:2] in got or redact(got) != got:
            fails.append(raw.replace(fake, "<fake>").replace(fake[:2], "<fake>"))
    for keep in ("密碼欄位改成必填", "password reset 流程", "帳密外洩修正 PR #127", "密碼改用 bcrypt", "pass: 12/12, fail: 3", "docs/密碼/v1.md"):
        if redact(keep) != keep:
            fails.append(keep)
    start = time.perf_counter()
    for unit in ("密碼：中", "| 密碼 |\n|---|\n", "密碼a", "x credentials\nabc\n"):
        redact(unit * (60_000 // len(unit)))
    redact("密碼\naccount" + " " * 60_000 + "X")
    if time.perf_counter() - start > 20:
        fails.append("長輸入耗時不是線性")
    for f in fails:
        print(f"FAIL {f!r}")
    print(f"cred_redact selftest：{'失敗 ' + str(len(fails)) if fails else '通過'}")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        raise SystemExit(selftest())
    print(__doc__)
