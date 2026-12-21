# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""機密路徑與輸出明文金鑰偵測底層模組（零內部相依、純標準函式庫、延遲編譯正則）。

作為 is_secret_path 與 detect_leaked_secrets / detect_secret_in_output 的單一真源，
供 harness_hooks、mem、mem_optional、anti_rot 共用，避免 mem* 拉入整支 harness_hooks。
"""
from __future__ import annotations

import re


class _LazyPattern:
    """延遲編譯正則：維持熱路徑啟動速度，首次呼叫 match/search/sub/finditer 才編譯。"""

    _ATTRS = (
        "search",
        "match",
        "fullmatch",
        "findall",
        "finditer",
        "sub",
        "subn",
        "split",
        "pattern",
        "flags",
        "groups",
        "groupindex",
        "scanner",
    )

    def __init__(self, pattern: str, flags: int = 0) -> None:
        self._lazy_args = (pattern, flags)

    def __getattr__(self, name: str):
        if name.startswith("__") or name == "_lazy_args":
            raise AttributeError(name)
        compiled = re.compile(*self._lazy_args)
        for attr in self._ATTRS:
            setattr(self, attr, getattr(compiled, attr))
        return getattr(compiled, name)


def _lazy_re(pattern: str, flags: int = 0) -> _LazyPattern:
    return _LazyPattern(pattern, flags)


SAMPLE = _lazy_re(r"(?i)(?:^|[._-])(?:example|sample|template|dist|tmpl|defaults?|schema)(?:[._-]|$)")
SECRET_NAME = _lazy_re(
    r"(?i)^(?:[\w.-]*\.env(?:\.[\w-]+)*|[\w.-]+\.pem|[\w.-]+\.key|[\w.-]*\.secret(?:\.[\w-]+)*|[\w.-]*secrets?\.(?:json|ya?ml|toml)"
    r"|cookies?[\w.-]*\.txt|id_(?:rsa|ed25519|ecdsa|dsa)|[\w.-]+\.p12|[\w.-]+\.pfx|\.netrc|\.pgpass|credentials(?:\.json)?"
    r"|\.credentials\.json|auth\.json|(?:oauth[-_]?)?tokens?\.json|\.npmrc|\.pypirc|service[-_]account[\w.-]*\.json)$"
)
SENSITIVE_TEXT_NAME = _lazy_re(
    r"(?i)(?:^|[._\s-])(?:passwords?|passwd|secrets?|credentials?|api[_-]?keys?|private[_-]?keys?|access[_-]?keys?)(?:[._\s-]|$)"
    r"|(?:密碼|帳密|帳號清單|金鑰|密鑰|私鑰|憑證|機密)"
)
SENSITIVE_DOC_EXT = _lazy_re(
    r"(?i)\.(?:txt|csv|tsv|xlsx?|docx?|pdf|json|ya?ml|toml|ini|cfg|conf|log|rtf|kdbx|key|bak|env|pem|p12|pfx|xml|plist|properties)$"
)
SECRET_DIR = _lazy_re(r"(?i)(?:^|[/\\])\.t3[/\\]caches[/\\][^/\\]+\.json$")
GLOB_PROBES = (".env", ".env.local", ".env.production", "id_rsa", "server.pem", "server.key", ".npmrc", ".netrc")
CODE_EXT = _lazy_re(r"(?i)\.(?:py|pyi|js|mjs|cjs|ts|tsx|jsx|vue|svelte|go|rs|java|cs|rb|php|md|mdx|html|css|scss|sh|ps1)$")

LEAKED_SECRET_RES: tuple[tuple[str, _LazyPattern], ...] = (
    ("AWS Access Key (AKIA...)", _lazy_re(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("OpenAI/Anthropic API Key (sk-...)", _lazy_re(r"(?<![A-Za-z0-9_-])sk-(?:(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9]{20,})")),
    ("GitHub Token (ghp_/github_pat_...)", _lazy_re(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})")),
    ("Google API Key (AIza...)", _lazy_re(r"AIza[A-Za-z0-9_-]{30,}")),
    ("Google OAuth Token (ya29....)", _lazy_re(r"ya29\.[A-Za-z0-9._-]{20,}")),
    ("Private Key Block", _lazy_re(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")),
)
PLACEHOLDER_SECRET_RE = _lazy_re(r"(?i)(?:redacted|placeholder|example|dummy|sample|your[_-]|xxx+|00000000|<[^>]+>)")


def is_secret_path(path: str, *, require_path_shape: bool = False, allow_text_name: bool = True) -> bool:
    raw = str(path or "").strip().strip("\"'‘’‚‛“”„")
    if SECRET_DIR.search(raw):
        return True
    has_sep = "/" in raw or "\\" in raw
    name = re.split(r"[/\\]", raw)[-1]
    if not name or CODE_EXT.search(name):
        return False
    if any(c in name for c in "*?["):
        literal = re.sub(r"\[[^\]]*\]|[*?]", "", name)
        import fnmatch
        return len(literal) >= 2 and any(fnmatch.fnmatchcase(p.lower(), name.lower()) for p in GLOB_PROBES)
    if SAMPLE.search(name):
        return False
    if SECRET_NAME.match(name):
        return True
    if not allow_text_name:
        return False
    has_doc_ext = bool(SENSITIVE_DOC_EXT.search(name))
    if require_path_shape and not (has_sep or has_doc_ext):
        return False
    stem = name.rsplit(".", 1)[0] if ("." in name and not name.startswith(".")) else name
    return bool(SENSITIVE_TEXT_NAME.search(stem))


def detect_leaked_secrets(text: str) -> list[str]:
    """掃描文字是否含未遮罩之高置信度金鑰樣式；僅回傳命中的類別名稱，絕不回印明文金鑰。"""
    s = str(text or "")
    if not s:
        return []
    hits: list[str] = []
    for label, pat in LEAKED_SECRET_RES:
        for m in pat.finditer(s):
            if PLACEHOLDER_SECRET_RE.search(m.group(0)):
                continue
            hits.append(label)
            break
    return hits


def detect_secret_in_output(text: str) -> list[str]:
    """detect_leaked_secrets 的語意別名，供 Stop hook 與記憶輸出複驗使用。"""
    return detect_leaked_secrets(text)
