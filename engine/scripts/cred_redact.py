# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""標籤式帳密遮罩（純標準庫）：交接錨點（anti_rot.py）與記憶摘要（mem.py）共用的第一道。

金鑰樣式（sk-、ghp_…）與一般 key=value 由各呼叫端既有規則處理；這裡只看「密碼、帳密、password、credentials…」
這類標籤後面的值，補既有規則漏掉的寫法：很短的值、值在下一行、值含空白（帳號 密碼、帳號 / 密碼）、沒有冒號（密碼是 X）、
表格與 CSV 欄位、陣列與物件、三引號、YAML 多行值、.env 賦值、跳脫過的 JSON，以及網址裡的帳密。

原則：
- 有冒號、等號、箭頭或表格直線時，標籤後以英數或符號開頭的值一律遮，不看長度。中文開頭的值當成說明文字，只遮其中像代碼的部分。
- 沒有分隔符時，值要像代碼（帶數字或特殊符號）才遮，避免「password reset」「密碼改用 bcrypt」被吃掉。
- 文字含跳脫字元（\\"、\\n、\\u5bc6、&quot;）時，解開後再比對一次，兩次結果取聯集。
- 遮過的文字再跑一次結果不變（錨點每次載入都會重跑）。
- 線性時間：同一段文字不重複掃描，會被放棄的試探都有長度上限（這支跑在 hook 裡，輸入是任意貼文）。
- 只認得有標籤的值；沒有標籤的裸密碼不在範圍內。

用法：uv run engine/scripts/cred_redact.py --selftest
"""
from __future__ import annotations

import re
import sys
from bisect import bisect_left
from collections.abc import Iterator

RULES_VERSION = 3  # 規則變嚴時加一：記憶索引的摘要含這個數字，舊索引會重建
MARK = "[REDACTED]"
SPAN_MARK = "[REDACTED_SPAN]"  # 值有好幾段，邊界是推定的

# ---------- 正規化：只用來比對，輸出仍取原文 ----------

_SPACES = "\u3000\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\x0b\x0c\x85\x1c\x1d\x1e\x1f"
_ZERO_WIDTH = "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff\xad\u180e\u202a\u202b\u202c\u202d\u202e"
HSPACE = frozenset(" \t" + _SPACES + _ZERO_WIDTH)
_NORM = {ord(c): " " for c in _SPACES} | {ord(a): b for a, b in zip("︰﹕∶｜／＂＇＝﹦－", "：：：|/\"'==-", strict=True)}
_NORM |= {c: chr(c - 0xFEE0) for r in ((0xFF10, 0xFF1A), (0xFF21, 0xFF3B), (0xFF41, 0xFF5B)) for c in range(*r)}  # 全形英數
_ZERO_WIDTH_RE = re.compile(f"[{_ZERO_WIDTH}]")
# 序列化過的文字：引號前的反斜線（可能好幾層）、\n \t \/、\u5bc6、&quot;
_ESC_RE = re.compile(r"(?<!\\)\\++(?:u(?P<u>[0-9a-fA-F]{4})|(?P<c>[nrt/])|(?=[\"'`]))|&(?:(?P<dq>quot|#0?34|#x22)|apos|#0?39|#x27);")

_CJK = r"\u3400-\u9fff\uf900-\ufaff"
_CJK_RE = re.compile(f"[{_CJK}]")
_MARK_RE = re.compile(r"\[REDACTED(?:_[A-Z]+)?\]|«redacted»|<已遮蔽>")

# ---------- 標籤 ----------

_LB = r"(?:(?<![A-Za-z])|(?-i:(?<=[a-z0-9])(?=[A-Z])))"  # 英文標籤的左界：非字母，或 camelCase 的大寫起點（dbPwd）
_RB = r"(?![A-Za-z_])"
_PW = r"(?:password|passwd|pass|pwd|pw)"
_STAGE = r"(?:prod\w{0,8}|dev\w{0,8}|test\w{0,4}|stag\w{0,4}|uat|qa|local|old|new|backup|admin|root|db|app|v?\d{1,4})"
# pair＝一次給帳號與密碼，值會有兩段以上；weak＝也常當一般單字或指令；tok＝金鑰代號與複合鍵名，沒加引號的值要像代碼才算；
# tok2＝前面黏著別的字母（APPSECRET、mytoken），規則同 tok
_LABEL_RE = re.compile(
    r"(?P<pair>帳 ?密(?!碼)|账密|登入資訊"
    rf"|(?:帳號|账号|帳戶|账户|使用者名稱|使用者|用戶名|用户名|account|user(?:[ _-]?name)?|login)\s{{0,20}}(?:(?:[/&＆+、,，和與及跟]|and)\s{{0,20}})?(?:密碼|密码|{_PW}{_RB})"
    rf"|{_LB}(?:id|acct?)[ \t]{{0,4}}[/&+][ \t]{{0,4}}{_PW}{_RB}"
    rf"|{_LB}(?:credentials?|creds){_RB})"
    r"|(?P<zh>密 ?碼|密码|口令|通行碼|驗證碼|验证码)"
    r"|(?P<key>金鑰|密鑰|密钥|私鑰|私钥|憑證|凭证)"
    rf"|(?P<en>(?:password|passwd|passphrase|passcode)s?\d*{_RB}|{_LB}(?-i:PIN)(?:[ \t]*碼|[ \t]*code)?{_RB}|identified[ \t]{{1,8}}by{_RB}"
    rf"|(?:password|passwd|pwd)(?:[_-]{_STAGE}){{1,2}}{_RB})"
    rf"|(?P<tok>{_LB}(?:(?:api|secret|access|private|client|auth|refresh|session|bot|signing|encryption|webhook)[ _-]?(?:key|token|secret)s?|tokens?)"
    rf"(?:[_-][A-Za-z0-9]{{1,32}}){{0,3}}{_RB}|{_LB}secrets{_RB}"
    rf"|{_LB}(?:password|passwd|pwd|secret|credentials?)(?:[_-][A-Za-z0-9]{{1,32}}){{1,3}}{_RB})"
    rf"|(?P<weak>{_LB}(?:pwd|pw|pass|secret)\d*{_RB})"
    rf"|(?P<tok2>(?:(?:api|access|private)[_-]?key|secret|token|(?-i:DBPASS))s?{_RB})",
    re.IGNORECASE,
)
# 每個標籤一定含其中一段；大多數句子沒有，先便宜地略過。後半是要先正規化或解開跳脫才看得出來的字元
_ODD = f"[{_ZERO_WIDTH}\uff10-\uff5a]"
_ODD_RE = re.compile(_ODD)
_HINT_RE = re.compile(
    r"密|登入資訊|口令|通行碼|驗證碼|验证码|鑰|钥|憑證|凭证|pass|pw|cred|secret|token|key|identified|PIN|://|\\u[0-9a-f]{4}|" + _ODD, re.IGNORECASE
)

# .env 賦值行。anti_rot 會刪掉名稱含 ENV_DROP 的賦值行；這裡必須認得同一批（只能更多），否則標籤刪掉後，下一行的值會變成裸密碼留下來
ENV_LINE_RE = re.compile(r"\s*(?:(?:export|setx?|env|arg)\s+|\$env:)?(?P<k>[A-Za-z0-9_]+)\s*=", re.IGNORECASE)
_ENV_DROP = r"SECRET|TOKEN|API_KEY|PRIVATE_KEY|PASSWORD|PASSWD"
ENV_DROP_RE = re.compile(_ENV_DROP, re.IGNORECASE)
_ENV_SECRET_RE = re.compile(rf"{_ENV_DROP}|APIKEY|ACCESS_?KEY|PRIVATEKEY|PASSPHRASE|CREDENTIAL|PWD$|(?<!BY)(?<!COM)PASS$", re.IGNORECASE)
_ENV_NOT_VALUE_RE = re.compile(r"_(?:FILE|PATH|DIR|URL|URI|TTL|LEN|LENGTH|COUNT|LIMIT|MAX|MIN|TYPE|NAME|EXPIR\w*)$", re.IGNORECASE)
_ENV_REF_RE = re.compile(r"\$\{?[A-Z_][A-Z0-9_]*\}?$|%[A-Z_]+%$")
# 下一行是另一個環境變數（DB_HOST=…），不是上一個標籤的值。沒有底線的（YB=…）分不清是不是密碼，照遮
_ENV_PAIR_RE = re.compile(r"(?:export[ \t]+)?[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+[ \t]*=(?!=)")

_CLOSERS = r"[\"'`*_\]】」』》]{0,4}"
_FILL = r"(?:[ \t]{0,20}(?:如下|在此|在這裡?|給你|是?這組|就?是|為|为|改成|改為|設為|設成|is\b|are\b|was\b))?"
_NOTE = r"(?:[ \t]{0,20}(?:[（(][^（）()\n]{1,24}[）)]|(?:for|of|to)[ \t][\w.@-]{1,40}))?"
# 「密碼我先設成 X」「帳密我放這：X」：標籤後面夾的代名詞、副詞與動作
_ADV = r"(?:我們|我|你|他|先|都|應該|可能|目前|現在|暫時|已經|已|就|還|也|仍|一律|一樣|預設|統一|直接|這裡|這|放|寫|設|改|換|填|給|在){0,5}"
_PAREN = r"(?:[ \t]{0,20}[（(][^（）()\n]{1,24}[）)])?"
# 標籤與分隔符之間、分隔符與值之間都容許換行
_SEP_RE = re.compile(rf"{_CLOSERS}(?:{_FILL}|{_ADV}){_NOTE}{_CLOSERS}[ \t]*(?:\r?\n[ \t]*)?(?:-{{1,2}}>|={{1,2}}>|:=|={{1,3}}(?!=)|[:：→⇒])(?:\*{{1,2}}(?=\s)|__(?=\s))?", re.IGNORECASE)
# {"name": "password", "value": "X"}、k8s 的 name／value 兩行
_VALUE_KEY_RE = re.compile(r"[\"'`]?[ \t]{0,20}[,;]?\s{0,64}[\"'`]?(?:value|val|值|default)[\"'`]?[ \t]{0,20}(?:=>|[:=：])", re.IGNORECASE)
_CELL_RE = re.compile(rf"{_CLOSERS}[ \t]*\|[ \t]*(?=[^\s|])")
_IS_RE = re.compile(rf"{_CLOSERS}{_NOTE}[ \t]*(?:{_ADV}(?:是|為|为)|(?:is|was)\b)[ \t]*", re.IGNORECASE)
_VERB_RE = re.compile(rf"{_CLOSERS}{_PAREN}{_FILL}[ \t]*(?:設定為|{_ADV}(?:用|叫|成|為)|[，、,;；/]|[-–—~](?=[ \t])|…{{1,2}}|\.{{3}})?[ \t]*", re.IGNORECASE)
_XML_RE = re.compile(r">\s{0,64}(?P<v>[^<>\s][^<>\n]{0,255})\s{0,64}</")  # <password>X</password>
# <td>密碼</td><td>X</td>、<key>password</key><string>X</string>
_XML_NEXT_RE = re.compile(r"</[\w:]{1,32}>\s{0,64}<(?P<t>[\w:]{1,32})[^<>\n]{0,200}>\s{0,64}(?P<v>[^<>\s][^<>\n]{0,255})</")
_XML_VALUE_TAGS = frozenset({"td", "dd", "string", "value"})
_BULLET_RE = re.compile(r"[ \t]*(?:>[ \t]+)*(?:(?:[-*+•]|\d{1,2}[.)、])[ \t]+)?")
_FENCE_RE = re.compile(r"[ \t]*(?:`{3,}|~{3,})[\w-]*[ \t]*$")
_UNDERLINE_RE = re.compile(r"(?:={3,}|-{3,}|\*{3,}|_{3,})[ \t]*$")
_REVERSE_RE = re.compile(
    rf"(?<![^\s，。；、：:「『\"'`({_CJK}])(?P<v>[!-~]{{3,128}}?)(?P<q>[」』\"'`]?\s{{0,20}}(?:就是|是|當作|當|作為|做為|為)\s{{0,20}}[{_CJK}]{{0,4}}?(?:密碼|密码|口令|帳密))(?=$|[\s，。；、,;!?！？）)])"
)
# scheme://帳號:密碼@主機；帳號可省略（redis://:密碼@…）
_URI_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://(?P<u>[^\s/@:]{0,128}:[^\s/]{1,256})@(?=\S)")
# 程式碼的定義行：括號前的名稱是函式或類別名，不是標籤
_DEF_RE = re.compile(r"[ \t]*(?:(?:export|public|private|protected|static|async|abstract)[ \t]+){0,3}(?:def|class|function|fn|func|interface|struct|enum)[ \t]")
_FLAG_RE = re.compile(r"(?:^|[\s\"'`\[(,])--[\w-]{0,40}$")  # --db-password X
_CALL_RE = re.compile(r"(?:\.\w{1,20})?\([ \t]*(?=[\"'`])")  # SetPassword("X")、password.set('X')
_URL_RE = re.compile(r"[\"'`]?[A-Za-z][A-Za-z0-9+.-]{0,31}://")
_FLAG_REF_RE = re.compile(r"[-_](?:stdin|file|path|env)$", re.IGNORECASE)

# ---------- 值 ----------

# YAML 多行值（| 或 >，可帶標籤、錨點與行尾註解）
_BLOCK_RE = re.compile(r"(?:[!&][\w!/.-]{1,64}[ \t]+){0,2}[|>][+-]?\d?[+-]?[ \t]*(?:#.*)?$")
# 同一行只有開頭的引號或括號、續行符號、註解：真正的值在下一行
_OPEN_ONLY_RE = re.compile(r"(?:[\"'`「『（(\[{<\\]{1,3})?[ \t]*(?:#[ \t].*)?$")
_CLOSE_ONLY_RE = re.compile(r"[\])}>,;.\"'`」』）】]+[ \t]*$")
_COMMENT_RE = re.compile(r"[ \t]*(?:#|//)[ \t]+\S")
# YAML 巢狀的一行（prod: X）
_MAP_LINE_RE = re.compile(r"[ \t]*(?:-[ \t]+)?[\"'`]?(?P<k>[^\s:：=\"'`,{}\[\]()|]{1,64})[\"'`]?(?:[ \t]*[:：](?=\s|$)|=(?=\S))[ \t]*")
_CALL_VALUE_RE = re.compile(r"[A-Za-z_][\w.]*\(")  # token = getToken()
# 「測試機 demo / Ab1」「正式機：Ab1」：帳密清單的一列
_ITEM_RE = re.compile(rf"(?=[^!-~])[{_CJK}（）()、/\w]{{1,16}}[ \t]*[:：=-]?[ \t]*(?P<v>[!-~][^{_CJK}]*)$")
_TYPE_RE = re.compile(
    r"(?:Optional\[)?(?:str|string|bool|boolean|int|bytes|SecretStr|any|unknown)\]?(?:[ \t]*\|[ \t]*(?:None|null|undefined|str))?(?=[ \t]*(?:[,;)=}]|$))"
)
_TYPE_DEFAULT_RE = re.compile(r"[ \t]*=[ \t]*(?=\S)")
_PATH_RE = re.compile(r"(?:~|\.{1,2}|[A-Za-z]:)?(?:[/\\][\w.@-]+){2,}[/\\]?$")
_COUNT_RE = re.compile(r"[~≈<>]?\d[\d,._]*(?:/\d[\d,]*)?[%kKmMbB]?[,;)]?$")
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
# 三引號、多個反引號，以及 CSV 裡疊成兩個的引號（""X""）
_LONG_OPEN_RE = re.compile(r"\"{3}|'{3}|`{2,16}|\"\"(?=[^\s\"',;:，；。、)\]}|])|''(?=[^\s\"',;:，；。、)\]}|])")
_LONG_MAX = 4096
_STR_PREFIX_RE = re.compile(r"[rbfuRBFU]{1,2}(?=[\"'])")
_CONCAT_RE = re.compile(r"[ \t]*(?:\+[ \t]*)?(?=[\"'`])")  # "Zq7" + "Dmy"
_BREAKS = "。；，、,;"
_BREAK_OR_SPACE_RE = re.compile(rf"[\s{_BREAKS}]")
_NO_SEP_STOP_RE = re.compile(rf"[\s{_BREAKS}{_CJK}]")
_TAIL = "\"'`」』”’】）)}]>*|,;，。；、"
_JOINER_RE = re.compile(r"[/|&+=>~–—→⇒-]{1,3}")
_JOINER_NEXT_RE = re.compile(r"(?:[/&+~–—→⇒：-]|-{1,2}>|={1,2}>|[:=](?=[\"'`「『“‘]))[ \t]*(?=[\"'`「『“‘])")  # "acct" -> "X"
_PAIR_CLOSE_RE = re.compile(r"[)\]}>」』）】*]{1,4}(?=[ \t])")
_CLAUSE_END_RE = re.compile(r"[。；]")
_CLAUSE_END_COMMA_RE = re.compile(r"[。；，]")
_CLAUSE_TOKEN_RE = re.compile(rf"[^\s{_CJK}，。；、：「」『』（）【】《》〔〕〈〉]+")
_ATTACHED_RE = re.compile(rf"[{_CJK}]{{1,16}}(?P<v>[!-~]{{2,64}})(?=$|[\s。；，、])")
_ACCT_PW_RE = re.compile(r"[\w.@-]{1,64}/[A-Za-z]{8,64}")  # 「正式 acct/abcdefgh」。後半太短的（commit/PR）分不清，不算
_PROBE = 256  # 沒有分隔符時，只看這麼長來決定像不像代碼
_LITERALS = frozenset({
    "true", "false", "none", "null", "yes", "no", "ok", "n/a", "undefined", "required", "optional", "str", "string", "bool", "boolean", "number",
    "bearer", "basic", "jwt", "oauth", "inherit",
})
# 像代碼但其實是演算法、版本、數量、日期或編號
_ALGO_RE = re.compile(
    r"(?:v\d[\d.]*|sha-?\d\S*|md5|aes-?\d*\S*|argon2\w*|oauth-?2\S*|rsa-?\d*|ed25519|x25519|base64|utf-?8|1password|pbkdf2\S*|x\.?509\S*|(?:tls|ssl)v?\d?\S*"
    r"|[hre]s(?:256|384|512)|p-?(?:256|384|521)|secp\w+|pkcs\S*|fido2?|2fa|#\d{1,6}|\d{1,3}(?:[-~]\d{1,3})?|\d{1,4}(?:ms|s|m|h|d|px|kb|mb|gb|%)"
    r"|20\d\d[-/.]\d{1,2}(?:[-/.]\d{1,2})?|\d{1,2}:\d{2})",
    re.IGNORECASE,
)
_CODE_LIKE_RE = re.compile(r"[0-9!@#$%^&*+=~?]")
# 「API key X」這種沒有分隔符的金鑰代號：要夠長且英數混合
_STRONG_RE = re.compile(r"(?=[^\s]{0,64}\d)(?=[^\s]{0,64}[A-Za-z])[\w!@#$%^&*+=~-]{8,}")

# ---------- 陣列與物件 ----------

_OPENERS, _ENDERS = "[({", "])}"
_BRACKET_STEPS = 5000
_AFTER_BRACKET = ",;，。；、)]}|<>\"'`\\：:"
_GAP_RE = re.compile(r"(?:[\s,;，、；]|//[^\n]*|#[ \t][^\n]*)+")
_KEY_SEP_RE = re.compile(r"[ \t]{0,20}(?:=>|[:：]|=(?!=))")
_BARE_RE = re.compile(r"[^\s,;，、；\[\](){}\"'`:=：\\]+")
_BARE_ITEM_RE = re.compile(r"[^\s,;，、；\[\](){}\"'`\\]+")
# 設定或型別描述欄位：值不是帳密
_PLAIN_KEY_RE = re.compile(
    r"(?:type|kind|path|file\w*|required|optional|min\w*|max\w*|select|trim|validate|message|label|placeholder|pattern|format|ref|unique|host\w*|server|url|uri|port"
    r"|region|env|db|database|db_?name|notes?|desc\w*|comment|title|created\w*|updated\w*|expires?\w*|algorithm|scheme|driver)$",
    re.IGNORECASE,
)

Span = tuple[int, int]


class _Doc(str):
    """帶行尾位置表的字串，外加避免重複掃描的備忘：同一行可能有大量標籤，輸入是任意貼文。"""

    ends: list[int]
    clause_end: dict[bool, int]  # 已掃過的說明子句（依 pair 分開，兩者取代碼的規則不同）
    header_line: tuple[int, bool]
    def_line: tuple[int, int]
    budget: int  # 括號讀取器全文合計還能走幾步
    loose: bool  # 這次取值含說明文字：中間沒遮到的標籤還要再看

    @classmethod
    def of(cls, text: str) -> _Doc:
        doc = cls(text)
        doc.ends = [m.start() for m in re.finditer(r"\r\n|\r|\n", text)]
        doc.clause_end = {False: 0, True: 0}
        doc.header_line = doc.def_line = (-1, False)
        doc.budget = 4 * len(text) + 10_000
        doc.loose = False
        return doc


def _ascii_start(ch: str) -> bool:
    """值的開頭：英數與半形符號（含已遮罩記號的 «）；中文與全形標點不算。"""
    return "!" <= ch <= "~" or ch == "«"


def _code_like(tok: str) -> bool:
    if not re.search(r"\w", tok) and (len(tok) < 4 or len(set(tok)) == 1):
        return False  # 「=」「====」是標點或標題底線
    return bool(_CODE_LIKE_RE.search(tok)) and not _ALGO_RE.fullmatch(tok.strip(_TAIL)) and not _MARK_RE.fullmatch(tok)


def _is_literal(val: str) -> bool:
    return val.strip(" \t" + _TAIL).lower() in _LITERALS


def _kind(m: re.Match[str]) -> str:
    return "tok" if m.lastgroup == "tok2" else str(m.lastgroup)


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


def _quoted(s: _Doc, i: int, eol: int) -> tuple[int, int, int] | None:
    """`s[i]` 是引號且有收尾：回傳（內文起點、內文終點、整段終點）。三引號與三個以上的反引號可以跨行，其餘只看同一行。"""
    if m := _LONG_OPEN_RE.match(s, i):
        d, a = m[0], m.end()
        b = s.find(d, a, min(len(s), a + _LONG_MAX) if len(d) > 2 else eol)
        if b >= 0:
            while s.startswith(d[0], b + len(d)):
                b += 1
            return a, b, b + len(d)
    pat = _QUOTED_RES.get(s[i])
    q = pat.match(s, i + 1, eol) if pat else None
    return (i + 1, q.end() - 1, q.end()) if q else None


def _open_tail(s: _Doc, quote: str, pos: int) -> list[Span]:
    """引號沒在同一行收尾：往後最多八行找收尾，找到才把中間各行算進值裡。"""
    spans: list[Span] = []
    for _ in range(8):
        if pos >= len(s):
            break
        eol = _eol(s, pos)
        i = _skip(s, pos, eol)
        if i < eol:
            if _CJK_RE.match(s[i]) or _starts_pair(s, i, eol):
                break
            b = s.find(quote, i, eol)
            if b >= 0:
                return [*spans, (i, b)]
            spans.append((i, eol))
        pos = _next_line(s, eol)
    return []


def _clause_codes(s: _Doc, i: int, eol: int, *, pair: bool = False, memo: bool = True) -> list[Span]:
    """中文開頭的值當說明文字：到句讀為止，只取像代碼的部分（例：測試帳號 / Ab1）。後面若還有別的標籤，由主迴圈接著看。"""
    s.loose = True
    spans: list[Span] = []
    m = (_CLAUSE_END_RE if pair else _CLAUSE_END_COMMA_RE).search(s, i, eol) if not memo or i >= s.clause_end[pair] else None
    end = m.start() if m else eol
    if (t := _ATTACHED_RE.match(s, i, min(eol, i + 81))) and (t.end() >= end or _code_like(t["v"].lstrip("/("))):
        spans.append((i, t.end()))  # 「小明123」：整個值黏成一段，不是說明文字
    if memo:
        if i < s.clause_end[pair]:
            return spans  # 前一個標籤已經掃過這一段
        s.clause_end[pair] = end
    joined = False
    for t in _CLAUSE_TOKEN_RE.finditer(s, i, end):
        a = t.start()
        if pair and _JOINER_RE.fullmatch(t[0]):
            joined = t[0][0] in "/|→⇒>"
            continue
        b = _token_end(s, a, t.end())
        if _ascii_start(s[a]) and (_code_like(s[a:b]) or (joined and not _is_literal(s[a:b])) or (pair and _ACCT_PW_RE.fullmatch(s, a, b))):
            spans.append((a, b))
        joined = False
    return spans


def _bracket_values(s: _Doc, i: int, *, pair: bool, code: bool) -> tuple[list[Span], int] | None:
    """`s[i]` 是 [、{ 或 (：逐項取值，含巢狀、跨行與鍵值對，回傳（要遮的範圍、收尾後的位置）。沒收尾或收尾對不上時，
    只取開頭連續的引號值；一個都沒有就回 None，由逐行規則處理。code＝沒加引號的值要像代碼才算。描述欄位（type、minLength…）的值不遮，除非裡面又有標籤。"""
    spans: list[Span] = []
    stack: list[tuple[str, bool]] = []  # （開頭括號、這一層繼承的「不是帳密」）
    plain: bool | None = None  # 目前的鍵是不是描述欄位；None＝沒有鍵，看外層
    sure = (0, i)  # 開頭連續的引號值：（幾段、到哪裡）
    only_quoted = True
    j = i
    for _ in range(min(_BRACKET_STEPS, s.budget)):
        if j >= len(s):
            break
        s.budget -= 1
        ch = s[j]
        inherited = plain if plain is not None else bool(stack and stack[-1][1])
        if ch in _OPENERS and not _MARK_RE.match(s, j):
            stack.append((ch, inherited))
            plain, j = None, j + 1
            continue
        if ch in _ENDERS:
            if _OPENERS.index(stack.pop()[0]) != _ENDERS.index(ch):
                break
            plain, j = None, j + 1
            if not stack:
                if j < len(s) and not s[j].isspace() and s[j] not in _AFTER_BRACKET:
                    break
                return spans, j
            continue
        if gap := _GAP_RE.match(s, j):
            if re.search(r"[,;，、；\n]", gap[0]) and not (plain is not None and gap[0].isspace()):
                plain = None
            j = gap.end()
            continue
        if ch in _QUOTES or _LONG_OPEN_RE.match(s, j):
            if not (q := _quoted(s, j, _eol(s, j))):
                break
            a, b, end = q
            bare = False
        else:
            m = _MARK_RE.match(s, j) or _BARE_RE.match(s, j)
            if not m:
                if ch == "\\":
                    break  # 跳脫過的內容：解開後的那次比對會處理
                j += 1
                continue
            a, b = j, m.end()
            if stack[-1][0] == "[" and (sep := _KEY_SEP_RE.match(s, b)) and sep[0] in ":=" and sep.end() < len(s) and not s[sep.end()].isspace():
                b = _BARE_ITEM_RE.match(s, j).end()  # 清單裡的 ab:cd 是一個值，不是鍵值對
            end, bare = b, True
        val = s[a:b]
        if sep := _KEY_SEP_RE.match(s, end):
            plain = bool(_PLAIN_KEY_RE.match(val.strip())) and not _LABEL_RE.search(val)
            j = sep.end()
            continue
        j = end
        if bare and not re.search(r"\w", val):
            continue
        only_quoted = only_quoted and not bare
        if inherited:
            s.loose = True  # 描述文字裡若另有標籤，由主迴圈接著看
        elif _is_literal(val) or not val.strip() or (bare and s.startswith("(", end)):
            pass
        elif bare and not _ascii_start(val[0]):
            spans += _clause_codes(s, a, b, pair=pair, memo=False)
        elif not (bare and code and (not _code_like(val) or _COUNT_RE.match(val))):
            spans.append((a, b))
        if only_quoted:
            sure = (len(spans), end)
        plain = None
    return (spans[: sure[0]], sure[1]) if sure[0] else None


def _value_spans(s: _Doc, i: int, eol: int, *, pair: bool) -> list[Span]:
    """有分隔符：回傳同一行內要遮的範圍（三引號可能跨行）。帳號與密碼、含空白的密碼句會有好幾段，逐段往後讀。"""
    while i < eol and s[i] in _OPENERS and not _MARK_RE.match(s, i, eol) and (pair or s[i + 1 : i + 2] in ('"', "'", "`")):
        i = _skip(s, i + 1, eol)
    if i >= eol:
        return []
    if not _ascii_start(s[i]) and s[i] not in _QUOTES:
        return _clause_codes(s, i, eol, pair=pair)
    if (p := _STR_PREFIX_RE.match(s, i, eol)) and _quoted(s, p.end(), eol):
        i = p.end()
    spans: list[Span] = []
    j, punct, merge, first = i, False, False, True
    while j < eol:
        if pair and not first and (c := _JOINER_NEXT_RE.match(s, j, eol)):
            j = c.end()
        if not first and _starts_pair(s, j, eol):
            break
        q = _quoted(s, j, eol)
        if q:
            a, b, end = q
            if s[j] in _BRACKETS and _CJK_RE.match(s[a]):
                spans += _clause_codes(s, a, b)
            elif s[a:b].strip() and not _is_literal(s[a:b]):
                spans.append((a, b))
            if end > eol:
                break
            if not pair:
                if (c := _CONCAT_RE.match(s, end, eol)) and spans:
                    j, first = c.end(), False
                    continue
                k = _skip(s, end, eol)  # 「password: "" X」：空引號後面才是值
                if s[a:b].strip() or k >= eol or s[k] in "#/|,;)]}" or not _ascii_start(s[k]) or not _code_like(s[k : _token_end(s, k, eol)]):
                    break
                j, first = k, False
                continue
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
        elif pair and s[j] in "：→⇒":
            end = j + 1
            merge = False
        elif pair and s[j] in "和與及跟" and j + 1 < eol and (s[j + 1] == " " or _ascii_start(s[j + 1])):
            end = j + 1
        else:
            break
        if pair and (c := _PAIR_CLOSE_RE.match(s, end, eol)):
            end = c.end()
            merge = False
        k, punct = end, False
        while k < eol and (s[k] in " \t" or s[k] in _BREAKS):
            punct = punct or s[k] in _BREAKS
            k += 1
        if k == end and not (q or s[k : k + 1] in _QUOTES or end == j + 1):
            break
        j, first = k, False
    return spans


def _line_values(s: _Doc, pos: int, *, pair: bool, strict: bool, code: bool = False, sep: str = "") -> list[Span]:
    """值在標籤的後續行。pair 連續吃到出現中文或鍵值行為止；其餘取第一個非空行，之後只再接整行都是代碼的行。
    strict＝標籤後沒有分隔符，整行要是單一代碼才算（pair 最多三段）；code＝值還要像代碼，pair 是整串裡有一行像就算（帳號常是純字母）；
    sep＝標籤後的分隔符：有的話可跳過註解行；是等號時，下一行可能是另一個環境變數。"""
    spans: list[Span] = []
    skipped = taken = coded = comments = 0
    bullets = False  # 從第一個值起就是條列：後面的項目不要求像代碼
    need_code = code and pair
    while pos < len(s):
        eol = _eol(s, pos)
        i = _BULLET_RE.match(s, pos, eol).end()
        if i >= eol or _FENCE_RE.match(s, pos, eol):
            skipped += 1
            if skipped > 4 and strict and "=" not in sep:  # 沒有分隔符時，隔太遠就不是值
                break
            pos = _next_line(s, eol)
            continue
        if not taken and comments < 8 and (sep or not strict) and _COMMENT_RE.match(s, pos, eol):
            comments += 1
            spans += _clause_codes(s, i, eol, pair=pair, memo=False)
            pos = _next_line(s, eol)
            continue
        if _UNDERLINE_RE.match(s, i, eol):  # 標題底線：下面是內文，像代碼才算
            code = True
            pos = _next_line(s, eol)
            continue
        if _CLOSE_ONLY_RE.match(s, i, eol) or _starts_pair(s, i, eol) or ("=" in sep and _ENV_PAIR_RE.match(s, i, eol)):
            break
        if not taken and s[i] in _OPENERS and not _MARK_RE.match(s, i) and (br := _bracket_values(s, i, pair=pair, code=strict)):
            return [*spans, *br[0]]
        got: list[Span] = []
        item = False
        listed = s.startswith(("- ", "* ", "+ ", "• "), _skip(s, pos, eol))
        if _ascii_start(s[i]) or s[i] in _QUOTES:
            got = _value_spans(s, i, eol, pair=pair)
            if got and got[-1][1] > eol:
                return [*spans, *got]
            if strict and got:
                rest = s[got[-1][1] : eol]
                toks = " ".join(s[a:b] for a, b in got).split()
                if (rest.strip(_TAIL + " \t") and rest[0] not in _BREAKS) or len(toks) > (3 if pair else 1):
                    got = []
                elif code:
                    if any(_code_like(t) or _MARK_RE.fullmatch(t) for t in toks):
                        coded = len(spans) + len(got)
                    elif not pair and not (bullets and listed):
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
        bullets = listed and (bullets or taken == 1)
        pos = _next_line(s, eol)
        if (not item and _CJK_RE.search(s, i, eol)) or (strict and taken >= 4):
            break
        if not pair and not item:
            strict = code = True
        skipped = 0
    return spans[:coded] if need_code else spans


def _indent(s: _Doc, i: int) -> int:
    start = _line_start(s, i)
    return _skip(s, start, len(s)) - start


def _map_values(s: _Doc, label: int, pos: int, *, code: bool) -> list[Span] | None:
    """標籤底下縮排更深的「名稱: 值」各行（passwords: 底下的 prod、dev）。不是這種結構回 None；描述欄位與另有標籤的行不管。"""
    base = _indent(s, label)
    spans: list[Span] = []
    first, comments = True, 0
    while pos < len(s):
        eol = _eol(s, pos)
        i = _skip(s, pos, eol)
        if i < eol and i - pos <= base and comments < 8 and _COMMENT_RE.match(s, pos, eol):
            comments += 1
        elif i < eol and not (i - pos > base and _COMMENT_RE.match(s, pos, eol)):
            m = _MAP_LINE_RE.match(s, pos, eol) if i - pos > base else None
            if not m:
                break
            first = False
            j = m.end()
            if j < eol and not _PLAIN_KEY_RE.match(m["k"]) and not _KNOWN_KEY_RE.match(s, i, eol) and not _LABEL_RE.search(m["k"]):
                got = [] if _URL_RE.match(s, j, eol) else _value_spans(s, j, eol, pair=False)
                words = [w for a, b in got for w in s[a:b].split()]
                coded = any(_code_like(w) and not _COUNT_RE.match(w) for w in words)
                if (coded and len(words) == 1) if code else (coded or len(words) < 5):
                    spans += got
        pos = _next_line(s, eol)
    s.loose = True
    return None if first else spans


def _block_values(s: _Doc, label: int, pos: int) -> list[Span]:
    """YAML 多行值：第一個非空行，加上其後縮排比標籤深的行。中文行只取代碼，不中止整個區塊。"""
    base = _indent(s, label)
    spans: list[Span] = []
    seen = False
    while pos < len(s):
        eol = _eol(s, pos)
        i = _skip(s, pos, eol)
        if i < eol:
            if i - pos <= base and (seen or not _ascii_start(s[i]) or _starts_pair(s, i, eol)):
                break
            seen = True
            spans += [(i, i + len(s[i:eol].rstrip()))] if _ascii_start(s[i]) else _clause_codes(s, i, eol, memo=False)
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


def _in_def(s: _Doc, i: int) -> bool:
    """標籤是函式或類別的名稱（def check_password():）。參數列裡的不算，那裡可能有預設值。同一行只查一次。"""
    start = _line_start(s, i)
    if s.def_line[0] != start:
        eol = _eol(s, i)
        paren = s.find("(", start, eol) if _DEF_RE.match(s, start, eol) else -2
        s.def_line = (start, eol if paren == -1 else paren)
    return i < s.def_line[1]


def _cell_span(s: _Doc, a: int, b: int, *, code: bool = False) -> list[Span]:
    """表格一格：中文開頭只取代碼，其餘整格遮。code＝要是單一代碼才算（token 欄常是用量）。"""
    raw = s[a:b]
    val = raw.strip(" \t`*\"'")
    if not val.strip("-:") or _is_literal(val) or (code and (not _code_like(val) or _COUNT_RE.match(val) or len(val.split()) > 1)):
        return []
    a += raw.index(val)
    if _CJK_RE.match(_MARK_RE.sub("", val).lstrip(_NOISE)):  # 開頭的代碼已遮過，後面仍是說明文字
        return _clause_codes(s, a, a + len(val), pair=True, memo=False)
    return [(a, a + len(val))]


def _is_label_cell(cell: str) -> bool:
    """欄名是不是密碼類。可帶前綴、括號註記與冒號，例：登入密碼（測試）、密碼：。"""
    c = re.sub(r"[ \t]*[（(][^（）()]{0,24}[）)]$", "", cell.strip(" \t*`\"'")[:200].rstrip(" \t:："))
    last = None
    for last in _LABEL_RE.finditer(c):
        pass
    return bool(last) and last.end() == len(c) and last[0].lower() not in ("pass", "token", "tokens")


def _header_cols(line: str) -> list[int]:
    """表頭裡密碼類欄位的位置，從右邊數（表頭同一行前面可能還有別的字）。"""
    cells = line.strip(" \t").strip("|").split("|")
    return [len(cells) - k for k, c in enumerate(cells) if _is_label_cell(c)]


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
        nxt = _next_line(s, eol) if eol < len(s) else len(s)
        if _is_table_rule(line):
            cols = _header_cols(prev) or cols if "|" in line or "|" in prev else []
            in_table = True
        elif "|" not in line:
            cols, in_table = [], False
        elif not in_table and not cols:
            # 沒有分隔線的簡易表格：第一列就是表頭。下一列直線數相同時每一欄都看，否則只看最後一欄
            cols = _header_cols(line) if "|" not in prev and not _CODE_LIKE_RE.search(line) else []
            if cols and line.count("|") != s[nxt : _eol(s, nxt)].count("|"):
                cols = [c for c in cols if c == 1]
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
        pos = nxt
    return spans


_CSV_FIELD_RES = {d: re.compile(rf"\"(?:[^\"]|\"\")*\"(?=$|{d})|[^{d}]*") for d in (",", "\t", ";")}


def _csv_fields(s: str, pos: int, eol: int, delim: str) -> list[Span]:
    out: list[Span] = []
    while True:
        end = _CSV_FIELD_RES[delim].match(s, pos, eol).end()
        out.append((pos, end))
        if end >= eol:
            return out
        pos = end + 1


def _csv_spans(s: _Doc) -> list[Span]:
    """CSV／TSV：第一列的欄名有密碼類時，遮掉以下欄數相同各列的同一欄。逐行走一次。"""
    spans: list[Span] = []
    cols: list[int] = []
    delim, width, pos = "", 0, 0
    while pos < len(s):
        eol = _eol(s, pos)
        row = _csv_fields(s, pos, eol, delim) if cols else []
        if cols and len(row) == width:
            for k in cols:
                spans += _cell_span(s, *row[k])
        else:
            cols = []
            head = s[pos : min(eol, pos + 400)]
            delim = "\t" if "\t" in head else "," if "," in head else ";"
            if eol - pos <= 400 and delim in head and not _CODE_LIKE_RE.search(head) and not re.search(r"[:：。|{}\[\]()<>=]", head):
                row = _csv_fields(s, pos, eol, delim)
                width = len(row)
                # 有空欄（行尾逗號）的是程式碼，條列或欄名太長的是句子，都不是表頭
                if all(1 <= len(s[a:b].split()) <= 3 and b - a <= 40 for a, b in row) and not re.match(r"[ \t]*(?:[-*+•>#]|(?:and|or)[ \t])", head):
                    cols = [k for k, (a, b) in enumerate(row) if _is_label_cell(s[a:b])]
        pos = _next_line(s, eol) if eol < len(s) else len(s)
    return spans


def _env_spans(s: _Doc) -> list[Span]:
    """.env 賦值行。空值時值在下一行（不管中間幾個空行）；全大寫的變數名，等號後第一段就是值。"""
    spans: list[Span] = []
    pos = 0
    while pos < len(s):
        eol = _eol(s, pos)
        nxt = _next_line(s, eol) if eol < len(s) else len(s)
        i = _BULLET_RE.match(s, pos, eol).end()
        i += s[i : i + 1] in ('"', "'", "`")
        if (m := ENV_LINE_RE.match(s, i, eol)) and _ENV_SECRET_RE.search(m["k"]):
            i = _skip(s, m.end(), eol)
            while i < eol and s[i] == "=":
                i = _skip(s, i + 1, eol)
            if _OPEN_ONLY_RE.match(s, i, eol):
                got = _line_values(s, nxt, pair=False, strict=False, sep="=")
                # 五個字以上又不像代碼的英文句子是接著寫的話，不是值
                spans += [(a, b) for a, b in got if len(s[a:b].split()) < 5 or any(_code_like(t) for t in s[a:b].split())]
            elif m["k"].isupper() and not _ENV_NOT_VALUE_RE.search(m["k"]) and _ascii_start(s[i]) and s[i] not in _QUOTES:
                b = _token_end(s, i, eol)
                if not _is_literal(s[i:b]) and not _COUNT_RE.match(s[i:b]) and not _ENV_REF_RE.match(s[i:b]):
                    spans.append((i, b))
        pos = nxt
    return spans


def _exempt(s: _Doc, m: re.Match[str], i: int, eol: int, *, tight: bool) -> bool:
    """有分隔符但不是帳密：測試計數（pass: 12/12）、用量（token: 1,200）、工作目錄（pwd: /home/x）。"""
    label = m[0].lower()
    end = m2.start() if (m2 := re.compile(r"\s").search(s, i, min(eol, i + _PROBE))) else min(eol, i + _PROBE)
    tok = s[i:end]
    if label == "pwd":
        return bool(_PATH_RE.match(tok))
    if label == "pass":
        before = s[max(_line_start(s, m.start()), m.start() - 64) : m.start()]
        return bool(_COUNT_RE.match(tok)) and not _USER_HINT_RE.search(before)
    if _kind(m) == "tok":
        if q := _quoted(s, i, eol):
            return _is_literal(s[q[0] : q[1]]) or bool(_CJK_RE.match(s, q[0]))
        if _CALL_VALUE_RE.match(tok):
            return True
        # 純字母：等號兩側沒有空白（token=abcdef），或八個字母以上且後面沒有別的字，才算；「token: bearer」「token = getToken()」不算
        if re.fullmatch(r"[A-Za-z]{6,}", tok) and not _is_literal(tok) and (tight or (len(tok) >= 8 and not s[end:eol].strip())):
            return False
        return (bool(_COUNT_RE.match(tok)) or not _code_like(tok))
    return False


def _with_sep(s: _Doc, m: re.Match[str], sep: re.Match[str], *, pair: bool) -> list[Span]:
    i = _skip(s, sep.end(), len(s))
    eol = _eol(s, i)
    kind = _kind(m)
    if s.startswith("|", i) and s.rfind("|", _line_start(s, m.start()), m.start()) >= 0:  # 表格裡的「密碼：」
        j = _skip(s, i + 1, eol)
        if _is_header(s, m.start()) or (j >= eol and s.startswith("|", _skip(s, _next_line(s, eol), len(s)))):
            return []
        if j < eol:
            bar = s.find("|", j, eol)
            return _cell_span(s, j, bar if bar >= 0 else eol)
    if t := _TYPE_RE.match(s, i, eol):  # 型別註記：password: str = "預設值"
        d = _TYPE_DEFAULT_RE.match(s, t.end(), eol)
        if not d:
            return []
        i = d.end()
    if kind == "tok" and (d := re.compile(r"[-*•][ \t]+").match(s, i, eol)):
        i = d.end()
    if _BLOCK_RE.match(s, i, eol):
        return _block_values(s, m.start(), _next_line(s, eol))
    if i < eol and s[i] in _OPENERS and not _MARK_RE.match(s, i):
        br = _bracket_values(s, i, pair=pair, code=kind == "tok" or m[0].lower() == "pass")
        if br:
            spans, end = br
            eol = _eol(s, end)
            k = _skip(s, end, eol)
            # 「密碼: (正式) X」：括號只是註記，值在後面
            if end < k < eol and _ascii_start(s[k]) and s[k] not in "#/|" and not _starts_pair(s, k, eol):
                more = _value_spans(s, k, eol, pair=pair)
                if pair or s[i] == "(" or any(_code_like(s[a:b]) for a, b in more):
                    spans += more
            return spans
    if _OPEN_ONLY_RE.match(s, i, eol) or _FENCE_RE.match(s, i, eol):
        if (nested := _map_values(s, m.start(), _next_line(s, eol), code=kind in ("tok", "weak"))) is not None:
            return nested
        return _line_values(s, _next_line(s, eol), pair=pair, strict=kind == "tok", sep=sep[0])
    if _exempt(s, m, i, eol, tight=sep[0] == "="):
        return []
    got = _value_spans(s, i, eol, pair=pair)
    if got and got[-1][1] > eol:
        return got
    nxt = _next_line(s, eol)
    if got and got[-1][1] >= eol and s[got[-1][0]] in "\"'`" and (tail := _open_tail(s, s[got[-1][0]], nxt)):
        return [*got, *tail]  # 引號跨行
    if s[i] == "#" and not pair:  # 可能是 YAML 註解，也可能是密碼本身：兩邊都看。縮排更深的下一行就是值
        deeper = eol < len(s) and _indent(s, nxt) > _indent(s, m.start())
        return [*got, *_line_values(s, nxt, pair=False, strict=True, code=not deeper)]
    if pair and eol < len(s):
        # 帳密只給了一段（帳號），另一段在下一行。中文帳號、帶斜線或已遮罩的那段分不清是不是已含密碼，下一行要像代碼才算
        val = s[got[0][0] : got[-1][1]] if got else s[i:eol]
        if len(got) <= 1 and len(val.split()) <= 1 and (not s[got[-1][1] : eol].strip(_TAIL + " \t") if got else not _is_literal(val)):
            sure = bool(got) and not re.search(r"[/:,|]", val) and not _MARK_RE.fullmatch(val) and not _CJK_RE.match(val)
            if val != SPAN_MARK:  # 這個記號表示當時已遮了好幾段
                got = [*got, *_line_values(s, nxt, pair=True, strict=True, code=not sure)]
        elif got and got[-1][1] >= eol and len(val.split()) <= 3 and re.fullmatch(r"[\w. @-]+", val) and not any(_code_like(t) for t in val.split()):
            got = [*got, *_line_values(s, nxt, pair=True, strict=True, code=True)]  # 帳號有空白：「demo user」
    return got


def _without_sep(s: _Doc, m: re.Match[str], *, pair: bool) -> list[Span]:
    """沒有冒號：「密碼是 X」「密碼 X」「帳密 A B」「--password X」，或標籤獨占行尾、值在下一行。"""
    kind = _kind(m)
    eol = _eol(s, m.end())
    if kind != "tok" and (call := _CALL_RE.match(s, m.end(), eol)):
        q = _quoted(s, call.end(), eol)
        return [(q[0], q[1])] if q and _code_like(s[q[0] : q[1]]) else []
    is_ = _IS_RE.match(s, m.end(), eol)
    flag = s[m.end() : m.end() + 1] in (" ", "\t") and not _FLAG_REF_RE.search(m[0]) and _FLAG_RE.search(s[max(0, m.start() - 42) : m.start()])
    if kind in ("weak", "tok") and not is_ and not flag:
        i = _skip(s, m.end(), eol)
        ok = m.lastgroup == "tok" and i > m.end() and (t := _STRONG_RE.match(s, i, min(eol, i + _PROBE))) and _code_like(t[0])
        return [(i, _token_end(s, i, eol, stop=_NO_SEP_STOP_RE))] if ok else []
    verb = is_ or _VERB_RE.match(s, m.end(), eol)
    i = verb.end()
    if i >= eol:
        head = s[_line_start(s, m.start()) : m.start()].strip(" \t#*-_>`\"'")
        # 標籤前面還有字、或後面是逗號（程式碼的參數列），又沒說「如下」「是」時，下一行要像代碼才算
        said = verb[0].strip(_TAIL + " \t")
        code = kind in ("weak", "tok") or (not said and (bool(head) or bool(verb[0].strip(" \t*`\"'_」』】)）"))))
        return _line_values(s, _next_line(s, eol), pair=pair, strict=True, code=code)
    if "/" in verb[0] and m.start() and s[m.start() - 1] in "/\\":
        return []  # docs/密碼/v1.md 是路徑
    if s.startswith(('\\"', "\\'", "\\`"), i):
        return []  # 跳脫過的引號：解開後的那次比對會處理
    if pair and (_ascii_start(s[i]) or s[i] in _QUOTES):
        probe = _value_spans(s, i, min(eol, i + _PROBE), pair=True)
        toks = [t for a, b in probe for t in s[a:b].split() if not _ALGO_RE.fullmatch(t)]
        if any(_code_like(t) for t in toks) or (len(toks) >= 2 and i > m.end()) or (is_ and toks):
            return _value_spans(s, i, eol, pair=True)
        return []
    if s[i] in "[{" and not _MARK_RE.match(s, i):
        br = _bracket_values(s, i, pair=pair, code=True)
        return br[0] if br and any(_code_like(s[a:b]) for a, b in br[0]) else []
    if s[i] in _QUOTES:
        q = _quoted(s, i, eol)
        a, b = (q[0], q[1]) if q else (i + 1, 0)
        if not q and not (a < eol and _ascii_start(s[a])):
            return []
        flag = flag or (kind == "en" and s[i] == "'" and m[0].isupper())  # SQL：PASSWORD 'X'、IDENTIFIED BY 'X'
    else:
        a, b = i, 0
        if not _ascii_start(s[i]) or (i == m.end() and kind == "en"):
            return []
    if not b:
        b = _token_end(s, a, min(eol, a + _PROBE), stop=_NO_SEP_STOP_RE)
    val = s[a:b]
    if _is_literal(val) or not val.strip() or (kind == "tok" and _COUNT_RE.match(val)):  # --max-tokens 4096
        return []
    if any(_code_like(t) for t in val.split()):
        return [(a, max(b, _token_end(s, a, eol, stop=_NO_SEP_STOP_RE)) if b - a >= _PROBE - len(_TAIL) else b)]
    if flag and val[0] not in "-<" and "|" not in val and m[0].lower() != "pass" and not _CJK_RE.match(val):
        return [(a, b)]
    # 「密碼是 abc」：純字母也算，但英文句子與金鑰、憑證常接一般詞，不算
    return [(a, b)] if is_ and kind == "zh" and not _ALGO_RE.fullmatch(val) else []


def _label_values(s: _Doc, m: re.Match[str]) -> list[Span]:
    pair = m.lastgroup == "pair"
    if _in_def(s, m.start()):
        return []
    if xml := _XML_RE.match(s, m.end()):
        return [] if _CJK_RE.match(xml["v"]) or _is_literal(xml["v"]) else [xml.span("v")]
    if (xml := _XML_NEXT_RE.match(s, m.end())) and not _CJK_RE.match(xml["v"]):
        ok = _code_like(xml["v"]) or (xml["t"].lower() in _XML_VALUE_TAGS and not _is_literal(xml["v"]))
        return [xml.span("v")] if ok else []
    if sep := _SEP_RE.match(s, m.end()) or _VALUE_KEY_RE.match(s, m.end()):
        return _with_sep(s, m, sep, pair=pair)
    if m[0].lower() != "pass" and (cell := _CELL_RE.match(s, m.end(), _eol(s, m.end()))):
        eol = _eol(s, cell.end())
        bar = s.find("|", cell.end(), eol)
        return [] if _is_header(s, m.start()) else _cell_span(s, cell.end(), bar if bar >= 0 else eol, code=_kind(m) == "tok")
    return _without_sep(s, m, pair=pair)


def _find_spans(s: _Doc) -> list[Span]:
    spans: list[Span] = []
    pos = 0
    while m := _LABEL_RE.search(s, pos):
        pos = m.end()
        s.loose = False
        if got := _label_values(s, m):
            spans += got
            if not s.loose:
                pos = max(pos, got[-1][1])
    spans += [m.span("v") for m in _REVERSE_RE.finditer(s) if _code_like(m["v"])]
    spans += [m.span("u") for m in _URI_RE.finditer(s) if _MARK_RE.sub("", m["u"]).strip(":")]
    if "|" in s:
        spans += _table_spans(s)
    if "=" in s:
        spans += _env_spans(s)
    if s.ends:
        spans += _csv_spans(s)
    return spans


def _decode(text: str) -> tuple[str, list[int], list[int]]:
    """解開跳脫。回傳文字，以及每個字在原文的起訖位置。"""
    parts: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    pos = 0
    for m in _ESC_RE.finditer(text):
        a, b = m.span()
        parts.append(text[pos:a])
        starts += range(pos, a)
        ends += range(pos + 1, a + 1)
        ch = chr(int(m["u"], 16)) if m["u"] else {"n": "\n", "r": "\r", "t": "\t", "/": "/"}[m["c"]] if m["c"] else "" if text[a] == "\\" else '"' if m["dq"] else "'"
        if ch:
            parts.append(ch)
            starts.append(a)
            ends.append(b)
        pos = b
    parts.append(text[pos:])
    starts += range(pos, len(text))
    ends += range(pos + 1, len(text) + 1)
    return "".join(parts), starts, ends


def _views(text: str) -> Iterator[tuple[_Doc, list[int] | None, list[int] | None]]:
    """要比對的版本：正規化後的原文，以及（有跳脫字元時）解開跳脫的版本。附位置對照表；None 表示位置相同。"""
    raw: list[tuple[str, list[int] | None, list[int] | None]] = [(text, None, None)]
    if _ESC_RE.search(text):
        raw.append(_decode(text))
    for body, starts, ends in raw:
        norm = body.translate(_NORM)
        if _ZERO_WIDTH_RE.search(norm):  # 零寬字元會把標籤切開：比對時拿掉
            keep = [i for i, c in enumerate(norm) if c not in _ZERO_WIDTH]
            norm = "".join(norm[i] for i in keep)
            starts, ends = [starts[i] if starts else i for i in keep], [ends[i] if ends else i + 1 for i in keep]
        yield _Doc.of(norm), starts, ends


_NOISE = _TAIL + " \t\r\n\\/+=:：→⇒「『“‘（【《〔〈([{<-"


def redact(text: str, mark: str = MARK, span_mark: str = "") -> str:
    """遮罩標籤式帳密。已是遮罩記號的值保持原樣；`span_mark` 有給時，含空白的多段值改用它，讓呼叫端認得邊界是推定的。"""
    if not text:
        return ""
    if not _HINT_RE.search(text):
        return text
    found: list[Span] = []
    for doc, starts, ends in _views(text):
        found += [(starts[a], ends[b - 1]) if starts and ends else (a, b) for a, b in _find_spans(doc) if a < b]
    merged: list[Span] = []
    for a, b in sorted(found):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    out: list[str] = []
    pos = 0
    for a, b in merged:
        val = text[a:b]
        if _MARK_RE.search(val) and not _MARK_RE.sub("", val).strip(_NOISE):
            continue
        out += (text[pos:a], span_mark if span_mark and len(val.translate(_NORM).split()) > 1 else mark)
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
        f'{{"raw": "{{\\"password\\": \\"{fake}\\"}}"}}', f'password = """{fake}"""', f'"passwords": ["a{fake}", "b{fake}"]',
        f"APPSECRET=\n{fake}", f"| 帳號 | 密碼： |\n|---|---|\n| demo | {fake} |",
    )
    for raw in leaky:
        got = redact(raw)
        if fake[:2] in got or redact(got) != got:
            fails.append(raw.replace(fake, "<fake>").replace(fake[:2], "<fake>"))
    for keep in ("密碼欄位改成必填", "password reset 流程", "帳密外洩修正 PR #127", "密碼改用 bcrypt", "pass: 12/12, fail: 3", "docs/密碼/v1.md"):
        if redact(keep) != keep:
            fails.append(keep)
    start = time.perf_counter()
    for unit in ("密碼：中", "| 密碼 |\n|---|\n", "密碼a", "x credentials\nabc\n", "密碼：{a:", '\\"密碼\\":'):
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
