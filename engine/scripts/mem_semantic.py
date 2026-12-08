# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 選配語意搜尋與混合重排層（Q3、Q5、Q21）。

狀態：實驗中（選配功能，預設關閉、零強制外部依賴，不進 README；須通過 Q21 三關才改標穩定）。

設計契約：
1. 預設關閉、零外部套件依賴：未於該專案啟用時，mem_search.search 走純 FTS5 原路徑，零額外開銷與零分數變動。
2. 透明故障降級：後端未設定、連線失敗、逾時、維度不符、回傳異常或拋出任何例外時，自動無縫退回預設 FTS5。
3. 安全隔離不打折：
   - 盲審／評測隔離（mem_gate G1、G3、G6）命中時 0-byte 直接攔截，絕不初始化或呼叫語意後端；
   - 候選文件在送入語意計分前，已先強制剔除 forgotten 墓碑、跨領域（工作與個人永不互通）、retracted 與 proposed；
   - HTTP 語意端點強制限制為本機 loopback（127.0.0.1、localhost、::1）且禁止跨位址重導向；
   - 查詢期間全程唯讀（只以 mem._ro_connect 開啟 SQLite，對磁碟 0 寫入）；向量快取庫 semantic.sqlite 僅由顯式指令建立；
   - 混合重排後完整維持預設層之 <= 960 bytes 輸出硬上限、已取代排後，以及 agent 記憶「未驗證，用前先查」標註。
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import sqlite3
import struct
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem
import mem_optional
import status as status_mod

STATUS = mem_optional.STATUS
SEMANTIC_DB_FILE = "semantic.sqlite"
SEMANTIC_SCHEMA = 1
MIN_SEMANTIC_SCORE = 0.25
MAX_CANDIDATE_SCAN = 200
MAX_LIVE_EMBED_DOCS = 64
MAX_EMBED_CHARS = 1600


class SemanticBackend(Protocol):
    """可插拔語意搜尋／重排後端共用介面。"""

    name: str

    def score_documents(
        self,
        query: str,
        docs: list[dict[str, Any]],
        *,
        state_dir: Path | None = None,
        project_id: str = "",
        timeout_s: float = 1.5,
    ) -> dict[str, float]: ...


EmbedFn = Callable[[list[str], float], list[list[float]]]
ScoreFn = Callable[[str, list[dict[str, Any]]], Mapping[str, float]]


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """純標準庫餘弦相似度；維度不符、空向量、零範數或非有限浮點數一律回 0.0。"""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for a, b in zip(vec_a, vec_b):
        fa, fb = float(a), float(b)
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return 0.0
        dot += fa * fb
        na += fa * fa
        nb += fb * fb
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    sim = dot / (math.sqrt(na) * math.sqrt(nb))
    if not math.isfinite(sim):
        return 0.0
    return max(0.0, min(1.0, sim))


def clamp_score(val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0.0
    f = float(val)
    if not math.isfinite(f):
        return 0.0
    return max(0.0, min(1.0, f))


def _pack_vector(vec: list[float]) -> bytes:
    vals = [float(x) for x in vec]
    if not vals or not all(math.isfinite(x) for x in vals):
        raise ValueError("向量含無效數值")
    return struct.pack(f"<{len(vals)}f", *vals)


def _unpack_vector(blob: bytes) -> list[float]:
    if not blob or len(blob) % 4 != 0:
        return []
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def _content_digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:32]


def _ollama_embed_http(endpoint: str, model: str, texts: list[str], timeout_s: float) -> list[list[float]]:
    """呼叫本機 loopback Ollama /api/embed（或舊版單筆 /api/embeddings）取得向量，零第三方套件。"""
    if not mem_optional.is_loopback_url(endpoint):
        raise ValueError("語意搜尋端點僅限本機 loopback 位址")
    if not model.strip():
        raise ValueError("未指定語意模型名稱")
    if not texts:
        return []
    opener = urllib.request.build_opener(mem_optional._NoRedirectHandler())
    clipped = [(t or "")[:MAX_EMBED_CHARS] for t in texts]
    if endpoint.rstrip("/").endswith("/api/embeddings"):
        vecs: list[list[float]] = []
        for item in clipped:
            payload = json.dumps({"model": model, "prompt": item}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(endpoint, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with opener.open(req, timeout=timeout_s) as resp:
                doc = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace"))
            emb = doc.get("embedding") if isinstance(doc, dict) else None
            if not isinstance(emb, list) or not emb:
                raise ValueError("Ollama /api/embeddings 回傳格式異常")
            vecs.append([float(x) for x in emb])
        return vecs

    payload = json.dumps({"model": model, "input": clipped}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with opener.open(req, timeout=timeout_s) as resp:
        doc = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))
    embs = doc.get("embeddings") if isinstance(doc, dict) else None
    if not isinstance(embs, list) or len(embs) != len(clipped):
        raise ValueError("Ollama /api/embed 回傳向量筆數不符")
    return [[float(x) for x in row] for row in embs]


def _read_cached_vectors_readonly(
    state_dir: Path | None,
    project_id: str,
    model_key: str,
    wanted: dict[str, str],
) -> dict[str, list[float]]:
    """唯讀從 semantic.sqlite 讀取 content_digest 相符之預建向量（絕不建檔或寫檔）。"""
    if state_dir is None or not project_id or not wanted:
        return {}
    db = mem.mem_dir(state_dir, project_id) / SEMANTIC_DB_FILE
    if not db.is_file():
        return {}
    found: dict[str, list[float]] = {}
    keys = list(wanted)
    with contextlib.suppress(OSError, sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
        for i in range(0, len(keys), 300):
            chunk = keys[i : i + 300]
            marks = ",".join("?" for _ in chunk)
            for did, digest, blob in conn.execute(
                f"SELECT doc_id, content_digest, vec FROM vectors WHERE model = ? AND doc_id IN ({marks})",
                [model_key, *chunk],
            ):
                s_id = str(did)
                if wanted.get(s_id) == str(digest) and isinstance(blob, (bytes, bytearray)):
                    vec = _unpack_vector(bytes(blob))
                    if vec:
                        found[s_id] = vec
    return found


def doc_score_key(doc: Mapping[str, Any]) -> str:
    """跨專案安全鍵：有 _pid 時用 '<pid>::<doc_id>'，避免不同專案同日序號撞 ID。"""
    pid = str(doc.get("_pid") or "").strip()
    did = str(doc.get("doc_id") or "")
    return f"{pid}::{did}" if pid else did


class EmbeddingSemanticBackend:
    """基於向量餘弦相似度的語意後端（預設接本機 Ollama loopback，亦支援注入自訂 embed_fn）。"""

    def __init__(
        self,
        *,
        name: str = "ollama",
        endpoint: str = mem_optional.DEFAULT_LOCAL_SEMANTIC_ENDPOINT,
        model: str = "",
        embed_fn: EmbedFn | None = None,
    ) -> None:
        self.name = name
        self.endpoint = endpoint.strip()
        self.model = model.strip()
        self._embed_fn = embed_fn

    def embed(self, texts: list[str], timeout_s: float) -> list[list[float]]:
        if self._embed_fn is not None:
            return self._embed_fn(texts, timeout_s)
        return _ollama_embed_http(self.endpoint, self.model, texts, timeout_s)

    def score_documents(
        self,
        query: str,
        docs: list[dict[str, Any]],
        *,
        state_dir: Path | None = None,
        project_id: str = "",
        timeout_s: float = 1.5,
    ) -> dict[str, float]:
        q = (query or "").strip()
        if not q or not docs:
            return {}
        model_key = self.model or self.name
        by_pid: dict[str, dict[str, str]] = {}
        key_texts: dict[str, str] = {}
        for d in docs:
            skey = doc_score_key(d)
            did = str(d["doc_id"])
            txt = str(d.get("_text") or "")[:MAX_EMBED_CHARS]
            key_texts[skey] = txt
            pid = str(d.get("_pid") or project_id)
            by_pid.setdefault(pid, {})[did] = _content_digest(txt)

        cached_by_key: dict[str, list[float]] = {}
        for pid, wanted in by_pid.items():
            raw_cached = _read_cached_vectors_readonly(state_dir, pid, model_key, wanted)
            for did, vec in raw_cached.items():
                cached_by_key[f"{pid}::{did}" if pid else did] = vec
                cached_by_key.setdefault(did, vec)

        missing_keys = [doc_score_key(d) for d in docs if doc_score_key(d) not in cached_by_key][:MAX_LIVE_EMBED_DOCS]
        batch_inputs = [q, *(key_texts[k] for k in missing_keys)]
        vectors = self.embed(batch_inputs, timeout_s)
        if not isinstance(vectors, list) or len(vectors) != len(batch_inputs) or not vectors[0]:
            raise RuntimeError("語意向量回傳筆數或維度異常")
        q_vec = vectors[0]
        for skey, vec in zip(missing_keys, vectors[1:]):
            cached_by_key[skey] = vec

        scores: dict[str, float] = {}
        for d in docs:
            skey = doc_score_key(d)
            d_vec = cached_by_key.get(skey)
            if d_vec:
                sim = cosine_similarity(q_vec, d_vec)
                scores[skey] = sim
                scores.setdefault(str(d["doc_id"]), sim)
        return scores


class CallableSemanticBackend:
    """包裝呼叫端提供的自訂重排或計分函式：(query, docs) -> {doc_id: score}。"""

    def __init__(self, score_fn: ScoreFn, *, name: str = "custom") -> None:
        self.name = name
        self._score_fn = score_fn

    def score_documents(
        self,
        query: str,
        docs: list[dict[str, Any]],
        *,
        state_dir: Path | None = None,
        project_id: str = "",
        timeout_s: float = 1.5,
    ) -> dict[str, float]:
        _ = (state_dir, project_id, timeout_s)
        raw = self._score_fn(query, docs)
        if not isinstance(raw, Mapping):
            raise TypeError("自訂語意後端必須回傳 Mapping[doc_id, score]")
        return {str(k): clamp_score(v) for k, v in raw.items()}


# 行程內可選自訂語意後端註冊表（預設為空；供進階整合或測試注入 provider="custom"）
_CUSTOM_BACKENDS: dict[str, SemanticBackend] = {}


def register_custom_backend(project_id: str, backend: SemanticBackend | None) -> None:
    key = project_id.strip().casefold()
    if backend is None:
        _CUSTOM_BACKENDS.pop(key, None)
    else:
        _CUSTOM_BACKENDS[key] = backend


def resolve_backend(
    state_dir: Path,
    project_id: str,
    *,
    explicit_backend: SemanticBackend | ScoreFn | None = None,
    env: dict[str, str] | None = None,
) -> tuple[SemanticBackend | None, dict[str, Any]]:
    """判斷該次搜尋是否啟用語意層。預設未開啟時回傳 (None, cfg)，呼叫端走純 FTS5 零開銷路徑。"""
    if mem_optional.isolation_violation(None, state_dir=state_dir, env=env):
        return None, mem_optional.default_config()["semantic"]
    cfg = mem_optional.load_config(state_dir, project_id)["semantic"]
    if explicit_backend is not None:
        if callable(explicit_backend) and not hasattr(explicit_backend, "score_documents"):
            return CallableSemanticBackend(explicit_backend), cfg
        return explicit_backend, cfg  # type: ignore[return-value]
    if cfg.get("enabled") is not True:
        return None, cfg
    prov = str(cfg.get("provider") or "none").lower()
    if prov == "ollama":
        ep = str(cfg.get("endpoint") or "")
        mdl = str(cfg.get("model") or "").strip()
        if not mem_optional.is_loopback_url(ep) or not mdl:
            return None, cfg
        return EmbeddingSemanticBackend(name="ollama", endpoint=ep, model=mdl), cfg
    if prov == "custom":
        custom = _CUSTOM_BACKENDS.get(project_id.strip().casefold()) or _CUSTOM_BACKENDS.get("*")
        return custom, cfg
    return None, cfg


def load_eligible_docs(
    db: Path,
    *,
    forgotten: set[str],
    target_domain: str,
    kinds: set[str] | None,
    limit_rows: int = MAX_CANDIDATE_SCAN,
) -> list[dict[str, Any]]:
    """唯讀載入符合領域隔離與狀態過濾的候選文件（補齊換句話說查詢在 FTS 0 命中時的召回池）。"""
    if not db.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        with contextlib.closing(mem._ro_connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM docs ORDER BY valid_from DESC, rowid DESC").fetchall()
            finals: set[str] = set()
            if rows and db.name == "episodic.sqlite":
                best: dict[str, tuple[int, str, str]] = {}
                for did, role in conn.execute("SELECT doc_id, decided_by FROM docs WHERE kind = 'episodic'"):
                    head, _, idx = str(did).rpartition(":")
                    if idx.isdigit() and (head not in best or int(idx) > best[head][0]):
                        best[head] = (int(idx), str(did), str(role))
                finals = {did for _, did, role in best.values() if role == "assistant"}
    except sqlite3.Error:
        return []
    for r in rows:
        doc = dict(r)
        if doc["doc_id"] in forgotten or not mem._domain_matches(doc["domain"], target_domain):
            continue
        if doc["status"] in ("retracted", "proposed") or (kinds and doc["kind"] not in kinds):
            continue
        title, body = doc.get("title") or "", doc.get("body") or ""
        if title and body.lstrip("#-* ").startswith(title):
            title = ""
        doc["_text"] = "\n".join(x for x in (title, doc.get("why") or "", body) if x)
        doc["_final"] = doc["doc_id"] in finals
        out.append(doc)
        if len(out) >= limit_rows:
            break
    return out


def safe_score_documents(
    backend: SemanticBackend,
    query: str,
    docs: list[dict[str, Any]],
    *,
    state_dir: Path | None = None,
    project_id: str = "",
    timeout_s: float = 1.5,
) -> dict[str, float] | None:
    """安全執行語意計分：任何例外、逾時或型別錯誤一律吞掉並回傳 None，由呼叫端無縫退回 FTS5。"""
    try:
        raw = backend.score_documents(query, docs, state_dir=state_dir, project_id=project_id, timeout_s=timeout_s)
        if not isinstance(raw, Mapping):
            return None
        return {str(k): clamp_score(v) for k, v in raw.items()}
    except Exception:  # noqa: BLE001
        return None


def build_semantic_index(
    state_dir: Path,
    project_id: str,
    *,
    domain: str = "",
    backend: EmbeddingSemanticBackend | None = None,
    include_sessions: bool = True,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """顯式預建單一專案的可刪語意向量快取 semantic.sqlite（查詢期只讀不寫）。"""
    iso = mem_optional.isolation_violation(cwd, state_dir=state_dir, env=env, home=home)
    if iso:
        return {"ok": False, "isolated": True, "reason": iso, "indexed": 0}
    pid = status_mod.validate_project_id(project_id)
    import mem_notes
    dom = mem_notes.proj_domain_of(state_dir, pid, domain, env)
    mem_notes.ensure_index(state_dir, pid, domain=dom, env=env)
    cfg = mem_optional.load_config(state_dir, pid)["semantic"]
    emb_backend = backend
    if emb_backend is None:
        ep = str(cfg.get("endpoint") or "")
        mdl = str(cfg.get("model") or "").strip()
        if not mem_optional.is_loopback_url(ep) or not mdl:
            return {"ok": False, "error": "尚未設定有效的本機語意模型（需 loopback endpoint 與 model 名稱）", "indexed": 0}
        emb_backend = EmbeddingSemanticBackend(name="ollama", endpoint=ep, model=mdl)

    mdir = mem.mem_dir(state_dir, pid)
    forgotten = mem.load_forgotten(state_dir, pid)
    docs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for db in [mdir / "index.sqlite"] + ([mdir / "episodic.sqlite"] if include_sessions else []):
        for d in load_eligible_docs(db, forgotten=forgotten, target_domain=dom, kinds=None, limit_rows=1000):
            if d["doc_id"] not in seen:
                seen.add(d["doc_id"])
                docs.append(d)

    model_key = emb_backend.model or emb_backend.name
    timeout_s = float(cfg.get("timeout_s") or 5.0)
    texts = [str(d["_text"])[:MAX_EMBED_CHARS] for d in docs]
    try:
        vectors = emb_backend.embed(texts, max(timeout_s, 5.0)) if texts else []
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"語意模型計算失敗（{type(exc).__name__}）", "indexed": 0}
    if len(vectors) != len(docs):
        return {"ok": False, "error": "語意模型回傳向量筆數與文件數不符", "indexed": 0}

    with mem.mem_lock(state_dir, pid):
        mdir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".sem-", suffix=".sqlite", dir=str(mdir))
        os.close(fd)
        tmp_db = Path(tmp_name)
        try:
            conn = sqlite3.connect(str(tmp_db))
            conn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE vectors (doc_id TEXT NOT NULL, model TEXT NOT NULL, "
                "content_digest TEXT NOT NULL, vec BLOB NOT NULL, PRIMARY KEY (doc_id, model))"
            )
            conn.execute("INSERT INTO meta(k, v) VALUES ('schema', ?)", (str(SEMANTIC_SCHEMA),))
            count = 0
            for d, vec in zip(docs, vectors):
                blob = _pack_vector(vec)
                conn.execute(
                    "INSERT OR REPLACE INTO vectors(doc_id, model, content_digest, vec) VALUES (?,?,?,?)",
                    (str(d["doc_id"]), model_key, _content_digest(str(d["_text"])[:MAX_EMBED_CHARS]), blob),
                )
                count += 1
            conn.commit()
            conn.close()
            os.replace(tmp_db, mdir / SEMANTIC_DB_FILE)
        except Exception:
            tmp_db.unlink(missing_ok=True)
            raise
    return {"ok": True, "status": STATUS, "project_id": pid, "model": model_key, "indexed": count}


def selftest() -> int:
    assert abs(cosine_similarity([1.0, 0.0], [1.0, 0.0]) - 1.0) < 1e-6
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == 0.0
    assert cosine_similarity([1.0], [1.0, 2.0]) == 0.0
    assert cosine_similarity([float("nan")], [1.0]) == 0.0
    blob = _pack_vector([0.25, -0.5, 0.75])
    unpacked = _unpack_vector(blob)
    assert len(unpacked) == 3 and abs(unpacked[1] + 0.5) < 1e-6
    broken = CallableSemanticBackend(lambda q, ds: (_ for _ in ()).throw( TimeoutError("boom") ))
    assert safe_score_documents(broken, "查詢", [{"doc_id": "a", "_text": "內容"}]) is None
    print("mem_semantic.py selftest：全部通過")
    return 0


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            s.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser(description=f"OmniKit 記憶選配語意搜尋層（{STATUS}）")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
