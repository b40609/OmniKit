# /// script
# requires-python = ">=3.11"
# dependencies = []
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""副作用量測：指令前後各做一次檔案快照（SHA-256），允許清單外有變動就列出來並 exit 非 0（D10 改動 3）。

為什麼：唯讀審查只看 git status，看不到被 .gitignore 的資料夾（例如 private/data）與家目錄底下的設定資料夾
（例如 ~/.demo-bot）。測試在那裡覆寫資料檔或留下鎖檔，審查照樣寫「沒改任何檔」。
要宣稱「沒改檔」「唯讀完成」，回執裡要有一列是這支的輸出；唯讀任務要跑測試，就包在 run 裡。

用法：
  uv run engine/scripts/fs_guard.py snapshot <根目錄…> --out before.json [--ignore <glob>…] [--no-default-ignore]
  uv run engine/scripts/fs_guard.py diff before.json [after.json] [--allow <路徑或 glob>…] [--full-hash] [--json]
  uv run engine/scripts/fs_guard.py run --watch <根目錄…> [--allow <路徑或 glob>…] [--ignore <glob>…] [--full-hash] \\
      [--no-default-ignore] [--report <檔>] -- <指令…>
  uv run engine/scripts/fs_guard.py --selftest

  diff 只給 before.json 時，照快照裡記的根目錄現在再掃一次來比；給兩個檔就比兩份快照。

比對規則：
- 只比內容雜湊，不比修改時間：只碰時間戳不算變動。
- 預篩：之後那次快照，大小與修改時間都跟之前一樣就沿用之前的雜湊、不重讀，大目錄才跑得快；
  --full-hash 一律重讀（大小與修改時間都被刻意還原的改寫，只有 --full-hash 抓得到）。
- 內建忽略：__pycache__、.pytest_cache、.ruff_cache 資料夾不記錄。*.log 檔照記：新增或只在後面附加
  （之前的內容一個位元組都沒變）不算失敗，另外列出；刪除、清空、改寫照算允許清單外的變動。
  --no-default-ignore 把這兩項都關掉（快取資料夾照記、log 附加也算變動）；設定記在快照裡，diff 照快照的設定。
  其他用 --ignore（不記錄）或 --allow（照列出來，但不算失敗）。
- --allow 不含萬用字元（* ? [）的是字面路徑：相對路徑只比對「相對於根目錄」的那一個與它底下的檔，
  絕對路徑比對絕對路徑；不比對子資料夾裡的同名檔（--allow report.md 不會放行 private/data/report.md）。
  交付檔寫絕對路徑或相對於根目錄的路徑；--allow out 放行根目錄的整個 out 資料夾。
- 含萬用字元的用 fnmatch：「相對於根目錄的路徑」、它的上層資料夾、絕對路徑、檔名任一個對上就算；`*` 可以跨資料夾。
  路徑裡字面的 [ ]（例如 [id] 資料夾）先照字面比，比不上才當萬用字元。例：--allow "out/*"、--allow "*.tmp"。
- --ignore 同上，另外不含萬用字元的名稱也比對任一層的檔名與資料夾名（--ignore node_modules）。
- Windows 不分大小寫：--allow 與兩份快照的路徑（C:\\ 與 c:\\）都照不分大小寫對齊。
- 根目錄不存在也可以監看（當成空的），之後出現的檔都算新增。
- 符號連結與 junction 不跟進，只記它指向哪裡。
- 讀不到內容的檔（被鎖住、沒權限）記下原因，只比大小與修改時間，並在輸出標明。
  連大小與修改時間都讀不到（資料夾不能列出、檔案資訊讀不到），就列為「無法確認」，算在允許清單外：不能背書沒改檔。
- .git 資料夾不在內建忽略，亦嚴禁以 --allow ".git/*" 整個放行：.git/HEAD、index、config、hooks、
  refs/heads|tags|remotes|stash、logs、packed-refs 與工作檔皆受嚴格保護。預設僅區分合法 Git 倉庫內的
  T3 背景檢查點（.git/refs/t3/*、.git/t3-checkpoint-indexes/*，以及同倉庫無其他未授權 .git 變動時伴隨
  純新增之標準鬆散物件），於報告中透明另列且不算失敗（--no-default-ignore 關閉）。若只需檢查特定子目錄，
  直接以 --watch 限定該範圍。
- 抓不到：指令結束之後才由背景行程寫的檔。

結束碼：0 沒有允許清單外的變動；3 有（含讀不到而無法確認的）；run 時被包住的指令失敗就傳出它的結束碼（變動清單照印）；
        127 找不到要包住的指令；2 用法錯誤或讀不到快照。成功字樣只在全部比完之後、最後一行印。
"""
import argparse
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fsretry import retry  # 防毒短暫鎖住剛寫好的檔時等一下再試（FR-34）

SPEC = 1
BUILTIN_IGNORE_DIRS = ("__pycache__", ".pytest_cache", ".ruff_cache")
APPEND_ONLY_FILES = ("*.log",)  # 預設：新增或只在後面附加不算失敗；刪除、清空、改寫照算
_GIT_LOOSE_OBJ_RE = re.compile(r"^objects/[0-9a-f]{2}/[0-9a-f]{38}$")
_GIT_TMP_OBJ_RE = re.compile(r"^objects/[0-9a-f]{2}/tmp_obj_[A-Za-z0-9_.-]+$")
_GIT_HEAD_RE = re.compile(r"^(?:ref:\s+refs/\S+|[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?)$")
_GIT_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\r?\n?$")
_GIT_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_T3_REF_RE = re.compile(r"^refs/t3/(?:[A-Za-z0-9._-]+/)*checkpoints/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_T3_IDX_FILE_RE = re.compile(r"^t3-checkpoint-indexes/[0-9a-fA-F]{8,}(?:-[0-9a-fA-F]{4,})+(?:/index\.[0-9a-fA-F]{40,64})?$")
_T3_IDX_META_RE = re.compile(r"^t3-checkpoint-indexes/[0-9a-fA-F]{8,}(?:-[0-9a-fA-F]{4,})+/meta\.json$")
_GIT_OBJ_HDR_RE = re.compile(rb"^(blob|tree|commit|tag) (\d+)\x00")
_MAX_GIT_OBJ_CHECK_BYTES = 64 * 1024 * 1024
_MAX_GIT_INDEX_CHECK_BYTES = 64 * 1024 * 1024
WILDCARDS = "*?["
EXIT_CHANGED = 3
EXIT_USAGE = 2
EXIT_NOT_FOUND = 127
KIND_LABEL = {"added": "新增", "modified": "修改", "deleted": "刪除", "unverified": "無法確認"}
CHUNK = 1 << 20


class SnapshotError(Exception):
    """快照檔讀不到或格式不對。"""


# ---- 比對 glob ----

def _rel_candidates(rel):
    """相對路徑本身與每一層上層資料夾：out/sub/a.json → out/sub/a.json、out、out/sub。"""
    parts = rel.split("/")
    yield rel
    for i in range(1, len(parts)):
        yield "/".join(parts[:i])


def _rel_key(p):
    """相對路徑的比對鍵：去掉 ./ 與多餘的分隔字元（Windows 的 \\ 也算分隔），再照系統規則統一大小寫。"""
    if os.name == "nt":
        p = p.replace("\\", "/")
    return os.path.normcase(posixpath.normpath(p))


def _under(path, prefix):
    """path 是 prefix 本身或在它底下（兩邊都已經是比對鍵）。"""
    return path == prefix or path.startswith(prefix.rstrip(os.sep) + os.sep)


def _is_abs(g):
    return os.path.isabs(g) or (os.name == "nt" and g[:1] in ("/", "\\"))


def matches(globs, rel, abspath, anywhere=False):
    """--allow／--ignore 的比對（規則見檔頭）。anywhere=True（--ignore）時，不含萬用字元的名稱也比對任一層的名稱。"""
    if not globs:
        return False
    rel_k, abs_k = _rel_key(rel), os.path.normcase(abspath)
    name = rel.rsplit("/", 1)[-1]
    for g in map(str, globs):
        if not g:
            continue
        # 字面路徑：路徑本身或它底下；[id] 這類字面的方括號也在這裡對上
        if _is_abs(g):
            if _under(abs_k, os.path.normcase(os.path.abspath(g))):
                return True
        else:
            gk = _rel_key(g)
            if gk != "." and not gk.startswith(".." + os.sep) and _under(rel_k, gk):
                return True
        wild = any(ch in g for ch in WILDCARDS)
        g_rel = g.replace("\\", "/") if (os.name == "nt" and not _is_abs(g)) else g
        while not _is_abs(g) and g_rel.startswith("./"):
            g_rel = g_rel[2:]
        if (wild or anywhere) and (fnmatch.fnmatch(name, g) or (g_rel and fnmatch.fnmatch(name, g_rel))):
            return True
        if wild and (
            fnmatch.fnmatch(abspath, g)
            or any(fnmatch.fnmatch(c, g) or (g_rel and fnmatch.fnmatch(c, g_rel)) for c in _rel_candidates(rel))
        ):
            return True
    return False


def _append_only(rel):
    name = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(name, g) for g in APPEND_ONLY_FILES)


def _split_git_dir(path_abs):
    """若 path_abs 位於 .git 目錄之下，回傳 (git_dir_abs, git_dir_key, inner_rel)；否則回傳 None。"""
    parts = Path(path_abs).parts
    git_idx = None
    for idx, part in enumerate(parts):
        if (part.lower() == ".git") if os.name == "nt" else (part == ".git"):
            git_idx = idx
    if git_idx is None or git_idx + 1 >= len(parts):
        return None
    git_dir_abs = str(Path(*parts[: git_idx + 1]))
    inner = "/".join(parts[git_idx + 1 :])
    return git_dir_abs, os.path.normcase(git_dir_abs), inner


def _git_meta_kind(inner_chk):
    """回傳 .git 內部路徑對應的核驗類別，非背景檢查點相關路徑回 None。"""
    if inner_chk in ("head", "HEAD"):
        return "git_head"
    if _T3_REF_RE.match(inner_chk):
        return "t3_ref"
    if _T3_IDX_FILE_RE.match(inner_chk):
        return "t3_idx"
    if _T3_IDX_META_RE.match(inner_chk):
        return "t3_idx_meta"
    if _GIT_LOOSE_OBJ_RE.match(inner_chk):
        return "git_obj"
    if _GIT_TMP_OBJ_RE.match(inner_chk):
        return "git_tmp_obj"
    return None


def _parse_git_head_bytes(raw, sha256):
    if len(raw) > 256:
        return {"kind": "git_head", "valid": False, "sha256": sha256}
    try:
        head_txt = raw.decode("ascii", errors="strict").strip()
    except UnicodeDecodeError:
        return {"kind": "git_head", "valid": False, "sha256": sha256}
    return {"kind": "git_head", "valid": bool(_GIT_HEAD_RE.match(head_txt)), "sha256": sha256}


def _parse_t3_ref_bytes(raw, sha256):
    if not (40 <= len(raw) <= 66):
        return {"kind": "t3_ref", "valid": False, "sha256": sha256}
    try:
        txt = raw.decode("ascii", errors="strict")
    except UnicodeDecodeError:
        return {"kind": "t3_ref", "valid": False, "sha256": sha256}
    if not _GIT_OID_RE.match(txt):
        return {"kind": "t3_ref", "valid": False, "sha256": sha256}
    return {"kind": "t3_ref", "valid": True, "oid": txt.strip().lower(), "sha256": sha256}


def _parse_git_index_bytes(raw, sha256):
    """解析標準 Git binary index（DIRC v2/v3/v4）並驗證尾端 SHA-1 校驗和，抽出全部 entry blob OID。"""
    invalid = {"kind": "t3_idx", "valid": False, "sha256": sha256}
    if not (32 <= len(raw) <= _MAX_GIT_INDEX_CHECK_BYTES) or raw[:4] != b"DIRC":
        return invalid
    if hashlib.sha1(raw[:-20]).digest() != raw[-20:]:
        return invalid
    version, nentries = struct.unpack(">II", raw[4:12])
    if version not in (2, 3, 4):
        return invalid
    limit = len(raw) - 20
    pos = 12
    oids = set()
    for _ in range(nentries):
        if pos + 62 > limit:
            return invalid
        mode = struct.unpack(">I", raw[pos + 24 : pos + 28])[0]
        oid_hex = raw[pos + 40 : pos + 60].hex()
        flags = struct.unpack(">H", raw[pos + 60 : pos + 62])[0]
        name_start = pos + 64 if (version >= 3 and (flags & 0x4000)) else pos + 62
        if name_start > limit:
            return invalid
        if version == 4:
            # v4 entry prefix-compression varint
            p = name_start
            while p < limit and (raw[p] & 0x80):
                p += 1
            if p >= limit:
                return invalid
            nul = raw.find(b"\x00", p + 1, limit)
            if nul < 0:
                return invalid
            pos = nul + 1
        else:
            nul = raw.find(b"\x00", name_start, limit)
            if nul < 0:
                return invalid
            pos = pos + (((nul - pos) // 8) + 1) * 8
            if pos > limit:
                return invalid
        if (mode & 0o170000) != 0o160000:
            oids.add(oid_hex)
    return {"kind": "t3_idx", "valid": True, "oids": sorted(oids), "sha256": sha256}


def _parse_t3_idx_meta_bytes(raw, sha256):
    """解析 T3 checkpoint index 的 meta.json，驗證 JSON 結構與合法 tree OID。"""
    invalid = {"kind": "t3_idx_meta", "valid": False, "sha256": sha256}
    if not (2 <= len(raw) <= 65536):
        return invalid
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return invalid
    if not isinstance(doc, dict):
        return invalid
    tree_oid = doc.get("tree")
    if not isinstance(tree_oid, str) or not _GIT_HEX_RE.match(tree_oid):
        return invalid
    for k in ("scope", "cwd", "fingerprint"):
        if k in doc and not isinstance(doc[k], str):
            return invalid
    return {"kind": "t3_idx_meta", "valid": True, "oids": [tree_oid.lower()], "sha256": sha256}


def _parse_git_object_bytes(raw_compressed, sha256, kind, expected_oid=None):
    """驗證 zlib 壓縮之標準 Git 物件（blob/tree/commit/tag）、SHA-1 與內部可達子引用。"""
    invalid = {"kind": kind, "valid": False, "sha256": sha256}
    if not (0 < len(raw_compressed) <= _MAX_GIT_OBJ_CHECK_BYTES):
        return invalid
    try:
        raw = zlib.decompress(raw_compressed)
    except zlib.error:
        return invalid
    m = _GIT_OBJ_HDR_RE.match(raw)
    if not m:
        return invalid
    obj_type = m.group(1).decode("ascii")
    body = raw[m.end() :]
    if int(m.group(2)) != len(body):
        return invalid
    actual_oid = hashlib.sha1(raw).hexdigest().lower()
    if expected_oid is not None and actual_oid != expected_oid.lower():
        return invalid
    refs = set()
    if obj_type == "commit":
        hdr = body.split(b"\n\n", 1)[0]
        has_tree = False
        for line in hdr.splitlines():
            if line.startswith(b"tree "):
                val = line[5:].decode("ascii", errors="ignore").strip()
                if not _GIT_HEX_RE.match(val):
                    return invalid
                has_tree = True
                refs.add(val.lower())
            elif line.startswith(b"parent "):
                val = line[7:].decode("ascii", errors="ignore").strip()
                if not _GIT_HEX_RE.match(val):
                    return invalid
                refs.add(val.lower())
        if not has_tree:
            return invalid
    elif obj_type == "tag":
        hdr = body.split(b"\n\n", 1)[0]
        has_obj = False
        for line in hdr.splitlines():
            if line.startswith(b"object "):
                val = line[7:].decode("ascii", errors="ignore").strip()
                if not _GIT_HEX_RE.match(val):
                    return invalid
                has_obj = True
                refs.add(val.lower())
        if not has_obj:
            return invalid
    elif obj_type == "tree":
        pos = 0
        blen = len(body)
        while pos < blen:
            sp = body.find(b" ", pos)
            nul = body.find(b"\x00", sp + 1) if sp > pos else -1
            if sp <= pos or nul <= sp + 1 or nul + 21 > blen:
                return invalid
            mode_b = body[pos:sp]
            name_b = body[sp + 1 : nul]
            if not mode_b or any(b < 48 or b > 55 for b in mode_b) or b"/" in name_b:
                return invalid
            if int(mode_b.decode("ascii"), 8) != 0o160000:
                refs.add(body[nul + 1 : nul + 21].hex())
            pos = nul + 21
    return {
        "kind": kind,
        "valid": True,
        "oid": actual_oid,
        "obj_type": obj_type,
        "refs": sorted(refs),
        "sha256": sha256,
    }


def _inspect_git_file(path_abs, inner_chk, expected_sha256):
    """在磁碟檔案 SHA-256 與快照完全一致的前提下解析 .git 核驗資訊；不一致或讀不到回 None。"""
    kind = _git_meta_kind(inner_chk)
    if kind is None or not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        return None
    max_bytes = {
        "git_head": 256,
        "t3_ref": 128,
        "t3_idx_meta": 65536,
        "t3_idx": _MAX_GIT_INDEX_CHECK_BYTES,
        "git_obj": _MAX_GIT_OBJ_CHECK_BYTES,
        "git_tmp_obj": _MAX_GIT_OBJ_CHECK_BYTES,
    }[kind]
    try:
        st = os.stat(path_abs, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        with open(path_abs, "rb") as f:
            raw = f.read(max_bytes + 1)
    except OSError:
        return None
    if len(raw) > max_bytes or hashlib.sha256(raw).hexdigest() != expected_sha256:
        return None
    if kind == "git_head":
        return _parse_git_head_bytes(raw, expected_sha256)
    if kind == "t3_ref":
        return _parse_t3_ref_bytes(raw, expected_sha256)
    if kind == "t3_idx":
        return _parse_git_index_bytes(raw, expected_sha256)
    if kind == "t3_idx_meta":
        return _parse_t3_idx_meta_bytes(raw, expected_sha256)
    if kind == "git_obj":
        parts = inner_chk.split("/")
        return _parse_git_object_bytes(raw, expected_sha256, kind, expected_oid=parts[1] + parts[2])
    return _parse_git_object_bytes(raw, expected_sha256, kind, expected_oid=None)


def _resolve_git_meta(path_abs, inner_chk, rec, expected_kind, allow_disk_fallback=True):
    """優先採信快照內與 sha256 綁定之 git_meta；僅在磁碟現檔 SHA-256 吻合快照時才允許即時補驗，無從核驗一律回 None。"""
    if not isinstance(rec, dict) or rec.get("error") or "link" in rec:
        return None
    sha = rec.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64:
        return None
    gm = rec.get("git_meta")
    if isinstance(gm, dict) and gm.get("kind") == expected_kind and gm.get("sha256") == sha:
        return gm
    if allow_disk_fallback and os.path.isfile(path_abs) and not os.path.islink(path_abs):
        return _inspect_git_file(path_abs, inner_chk, sha)
    return None


def _is_valid_git_dir(git_dir_abs, before_by_key, after_by_key, cache):
    """僅認具備有效 HEAD 內容（綁定快照 SHA-256 或磁碟實測）與基本 Git 倉庫結構（objects/refs 或 config）之合法 Git 目錄。"""
    gkey = os.path.normcase(git_dir_abs)
    if gkey in cache:
        return cache[gkey]
    head_abs = os.path.join(git_dir_abs, "HEAD")
    head_key = os.path.normcase(head_abs)
    head_rec = after_by_key.get(head_key)
    if head_rec is None:
        head_rec = before_by_key.get(head_key)
    head_ok = False
    if head_rec is not None:
        gm = _resolve_git_meta(head_abs, "head", head_rec, "git_head", allow_disk_fallback=True)
        head_ok = bool(gm and gm.get("valid") is True)
    elif os.path.isfile(head_abs) and not os.path.islink(head_abs):
        try:
            with open(head_abs, "rb") as f:
                raw_head = f.read(256)
            head_ok = bool(_GIT_HEAD_RE.match(raw_head.decode("ascii", errors="strict").strip()))
        except (OSError, UnicodeDecodeError):
            head_ok = False
    has_struct = (
        (os.path.isdir(os.path.join(git_dir_abs, "objects")) and os.path.isdir(os.path.join(git_dir_abs, "refs")))
        or os.path.isfile(os.path.join(git_dir_abs, "config"))
    )
    if not has_struct:
        prefix = gkey.rstrip(os.sep) + os.sep
        cfg_key = os.path.normcase(os.path.join(git_dir_abs, "config"))
        obj_prefix = os.path.normcase(os.path.join(git_dir_abs, "objects")) + os.sep
        heads_prefix = os.path.normcase(os.path.join(git_dir_abs, "refs", "heads")) + os.sep
        for snap_map in (after_by_key, before_by_key):
            if any(
                k == cfg_key or k.startswith((obj_prefix, heads_prefix))
                for k, rec in snap_map.items()
                if k.startswith(prefix) and isinstance(rec, dict) and not rec.get("error")
            ):
                has_struct = True
                break
    valid = bool(head_ok and has_struct)
    cache[gkey] = valid
    return valid


def _classify_git_checkpoint(item, path_abs, path_key, before_by_key, after_by_key, valid_cache):
    """判別單筆變動與 T3 背景檢查點的關係，回傳 (role, gkey, git_meta)：
    - ('t3_marker', gkey, gm)：合法 .git 下新增／更新且內容驗過之 checkpoint ref / DIRC index / meta.json（提供可達 OID 種子）
    - ('t3_marker_del', gkey, gm)：合法 .git 下清理前快照已驗有效之 checkpoint ref / index / meta.json（不佐證新增物件）
    - ('t3_obj_cand', gkey, gm)：純新增且內容驗過之標準鬆散物件或完整暫存物件（須能由同倉庫 t3_marker 可達且無 git_protected 才放行）
    - ('git_protected', gkey, None)：合法 .git 內受保護之重要 Git 狀態／無效標記或假索引／既有物件改刪／離線無從核驗項目
    - ('other', None, None)：非合法 .git 內之工作檔或無法確認項目
    """
    if item["kind"] == "unverified":
        return "other", None, None
    split = _split_git_dir(path_abs)
    if split is None:
        return "other", None, None
    git_dir_abs, gkey, inner = split
    if not _is_valid_git_dir(git_dir_abs, before_by_key, after_by_key, valid_cache):
        return "other", None, None
    inner_chk = inner.lower() if os.name == "nt" else inner
    kind = _git_meta_kind(inner_chk)
    if kind in ("t3_ref", "t3_idx", "t3_idx_meta"):
        if item["kind"] == "deleted":
            gm = _resolve_git_meta(path_abs, inner_chk, before_by_key.get(path_key), kind, allow_disk_fallback=False)
            if gm and gm.get("valid") is True:
                return "t3_marker_del", gkey, gm
            return "git_protected", gkey, None
        if item["kind"] in ("added", "modified"):
            gm = _resolve_git_meta(path_abs, inner_chk, after_by_key.get(path_key), kind, allow_disk_fallback=True)
            if gm and gm.get("valid") is True:
                return "t3_marker", gkey, gm
            return "git_protected", gkey, None
        return "git_protected", gkey, None
    if item["kind"] == "added" and kind in ("git_obj", "git_tmp_obj"):
        gm = _resolve_git_meta(path_abs, inner_chk, after_by_key.get(path_key), kind, allow_disk_fallback=True)
        if gm and gm.get("valid") is True:
            return "t3_obj_cand", gkey, gm
        return "git_protected", gkey, None
    return "git_protected", gkey, None


# ---- 快照 ----

def _is_link(entry):
    """符號連結或 Windows junction（Python 3.11 的 DirEntry 沒有 is_junction）。"""
    if entry.is_symlink():
        return True
    try:
        tag = getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0)
    except OSError:
        return False
    return tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def _sha256(path, prefix_len=None):
    """整個檔的 SHA-256。給 prefix_len 時同一次讀檔另外算前 prefix_len 個位元組的雜湊，回傳 (整檔, 前段或 None)。"""
    h = hashlib.sha256()
    prefix, seen = None, 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            if prefix_len is not None and prefix is None and seen + len(chunk) >= prefix_len:
                cut = prefix_len - seen
                h.update(chunk[:cut])
                prefix = h.copy().hexdigest()
                h.update(chunk[cut:])
            else:
                h.update(chunk)
            seen += len(chunk)
    return h.hexdigest() if prefix_len is None else (h.hexdigest(), prefix)


def _iter_entries(root, ignores, defaults=True):
    """走過一個根目錄，產生 (相對路徑, 絕對路徑, DirEntry 或 None)。內建忽略與 --ignore 的資料夾整個跳過。"""
    if os.path.isfile(root) or (os.path.islink(root) and not os.path.isdir(root)):
        yield os.path.basename(root), root, None
        return
    if not os.path.isdir(root):
        return
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            rel = os.path.relpath(d, root).replace(os.sep, "/")
            yield rel, d, e
            continue
        for e in entries:
            rel = os.path.relpath(e.path, root).replace(os.sep, "/")
            if not _is_link(e) and e.is_dir(follow_symlinks=False):
                if (defaults and e.name in BUILTIN_IGNORE_DIRS) or matches(ignores, rel, e.path, anywhere=True):
                    continue
                stack.append(e.path)
                continue
            if matches(ignores, rel, e.path, anywhere=True):
                continue
            yield rel, e.path, e


def _attach_git_meta(rec, path, prev=None):
    """對 .git 內檢查點相關檔案附加與 sha256 綁定之核驗資訊，供刪除核對與離線快照比對使用。"""
    sha = rec.get("sha256")
    if not sha or rec.get("error") or "link" in rec:
        return
    split = _split_git_dir(path)
    if split is None:
        return
    _, _, inner = split
    inner_chk = inner.lower() if os.name == "nt" else inner
    kind = _git_meta_kind(inner_chk)
    if kind is None:
        return
    if prev and isinstance(prev.get("git_meta"), dict):
        pgm = prev["git_meta"]
        if pgm.get("kind") == kind and pgm.get("sha256") == sha:
            rec["git_meta"] = pgm
            return
    gm = _inspect_git_file(path, inner_chk, sha)
    if gm is not None:
        rec["git_meta"] = gm


def _record(path, entry, prev, full_hash, counter, append_check=False, git_check=False):
    """一個檔的紀錄：大小、修改時間、SHA-256；連結記指向哪裡；讀不到記原因。
    append_check（*.log）：檔變大時另外記之前那段的雜湊（prefix_sha256），比對時看是不是只在後面附加。"""
    try:
        st = entry.stat(follow_symlinks=False) if entry is not None else os.stat(path, follow_symlinks=False)
    except OSError as e:
        return {"error": f"讀不到檔案資訊：{e}"}
    rec = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    is_link = stat.S_ISLNK(st.st_mode) or (
        getattr(st, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1))
    if is_link:
        try:
            rec["link"] = os.readlink(path)
        except OSError as e:
            rec["error"] = f"讀不到連結：{e}"
        return rec
    if (not full_hash and prev and prev.get("sha256") and prev.get("size") == rec["size"]
            and prev.get("mtime_ns") == rec["mtime_ns"]):
        rec["sha256"] = prev["sha256"]
        counter["reused"] += 1
        if git_check:
            _attach_git_meta(rec, path, prev=prev)
        return rec
    prefix_len = None
    if (append_check and prev and prev.get("sha256") and isinstance(prev.get("size"), int)
            and rec["size"] > prev["size"]):
        prefix_len = prev["size"]
    try:
        if prefix_len is None:
            rec["sha256"] = retry(_sha256, path)
        else:
            rec["sha256"], prefix = retry(_sha256, path, prefix_len)
            if prefix is not None:
                rec["prefix_size"], rec["prefix_sha256"] = prefix_len, prefix
        counter["hashed"] += 1
    except OSError as e:
        rec["error"] = f"讀不到內容：{e}"
    if git_check:
        _attach_git_meta(rec, path, prev=None)
    return rec


def take_snapshot(roots, ignores=(), prev=None, full_hash=False, exclude=(), defaults=True):
    """掃過每個根目錄。prev 是之前的快照（拿來預篩與判斷 log 附加），exclude 是不記的絕對路徑（例如快照檔自己）。
    defaults=False（--no-default-ignore）：快取資料夾也記，log 附加也算變動。"""
    excluded = {os.path.normcase(os.path.abspath(p)) for p in exclude}
    prev_files = {os.path.normcase(k): v for k, v in (prev or {}).get("files", {}).items()}
    counter = {"hashed": 0, "reused": 0}
    files, seen = {}, set()
    root_info = []
    for idx, raw in enumerate(roots):
        root = os.path.abspath(str(raw))
        root_info.append({"path": root, "exists": os.path.exists(root)})
        for rel, path, entry in _iter_entries(root, list(ignores), defaults):
            key = os.path.normcase(path)
            if key in excluded or key in seen:
                continue
            seen.add(key)
            if isinstance(entry, OSError):
                files[path] = {"root": idx, "rel": rel, "error": f"讀不到資料夾：{entry}"}
                continue
            rec = _record(path, entry, prev_files.get(key), full_hash, counter,
                          append_check=defaults and _append_only(rel), git_check=defaults)
            files[path] = {"root": idx, "rel": rel, **rec}
    return {
        "spec": SPEC,
        "tool": "fs_guard",
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "roots": root_info,
        "ignore": list(ignores),
        "default_ignore": bool(defaults),
        "files": files,
        "stats": counter,
    }


def load_snapshot(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise SnapshotError(f"讀不到快照 {path}：{e}") from e
    if not isinstance(data, dict) or data.get("tool") != "fs_guard" or data.get("spec") != SPEC:
        raise SnapshotError(f"讀不到快照 {path}：不是 fs_guard 第 {SPEC} 版的快照")
    if not isinstance(data.get("roots"), list) or not isinstance(data.get("files"), dict):
        raise SnapshotError(f"讀不到快照 {path}：少了 roots 或 files")
    return data


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    retry(tmp.write_text, json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    retry(os.replace, tmp, path)


# ---- 比對 ----

def _same(b, a):
    """(一樣嗎, 備註)。兩邊都有雜湊就比雜湊；連結比指向；有一邊讀不到就退回比大小與修改時間；
    連大小與修改時間都沒有（資料夾不能列出、檔案資訊讀不到）回傳 None：無法確認，不能當成一樣。"""
    if "link" in b or "link" in a:
        return b.get("link") == a.get("link"), ""
    if b.get("sha256") and a.get("sha256"):
        return b["sha256"] == a["sha256"], ""
    if any(x.get(k) is None for x in (b, a) for k in ("size", "mtime_ns")):
        return None, "讀不到檔案資訊，無法確認有沒有變動"
    note = "讀不到內容，只比大小與修改時間"
    return (b.get("size") == a.get("size") and b.get("mtime_ns") == a.get("mtime_ns")), note


def _appended(b, a):
    """log 只在後面附加：變大了，而且之前那段的雜湊跟之前整個檔一樣。"""
    return bool(b.get("sha256") and isinstance(b.get("size"), int) and isinstance(a.get("size"), int)
                and a["size"] > b["size"] and a.get("prefix_size") == b["size"]
                and a.get("prefix_sha256") == b["sha256"])


def compare(before, after, allow=(), defaults=None):
    """defaults：*.log 新增或只附加算內建允許；沒給就照之前那份快照的設定（--no-default-ignore 記在快照裡）。"""
    if defaults is None:
        defaults = before.get("default_ignore", True) is not False
    bf, af = before["files"], after["files"]
    # Windows 路徑不分大小寫：C:\ 與 c:\ 的快照要對得上
    bk = {os.path.normcase(p): p for p in bf}
    ak = {os.path.normcase(p): p for p in af}
    watch_roots = []
    seen_roots = set()
    for snap in (before, after):
        for rinfo in (snap.get("roots") or []):
            rp = rinfo.get("path") if isinstance(rinfo, dict) else None
            if isinstance(rp, str) and rp:
                r_abs = os.path.abspath(rp)
                rk = os.path.normcase(r_abs)
                if rk not in seen_roots:
                    seen_roots.add(rk)
                    watch_roots.append((rk, r_abs))
    allowed, unallowed, unreadable, default_allowed, checkpoint_allowed = [], [], [], [], []
    raw_unallowed = []
    for key in sorted(set(bk) | set(ak)):
        bp, ap = bk.get(key), ak.get(key)
        b, a = (bf[bp] if bp else None), (af[ap] if ap else None)
        path = ap or bp
        note = ""
        if b is None:
            if a.get("error") or ("link" not in a and any(a.get(k) is None for k in ("size", "mtime_ns"))):
                kind = "unverified"
                note = a.get("error") or "讀不到檔案資訊，無法確認有沒有變動"
            else:
                kind = "added"
        elif a is None:
            if b.get("error") or ("link" not in b and any(b.get(k) is None for k in ("size", "mtime_ns"))):
                kind = "unverified"
                note = b.get("error") or "讀不到檔案資訊，無法確認有沒有變動"
            else:
                kind = "deleted"
        else:
            same, note = _same(b, a)
            if same:
                if note:
                    unreadable.append(path)
                continue
            kind = "unverified" if same is None else "modified"
        rel = (a or b).get("rel", os.path.basename(path))
        path_abs = os.path.abspath(path)
        path_k = os.path.normcase(path_abs)
        rels_to_check = [rel]
        for rk, r_abs in watch_roots:
            if path_k != rk and _under(path_k, rk):
                crel = os.path.relpath(path_abs, r_abs).replace(os.sep, "/")
                if crel not in rels_to_check:
                    rels_to_check.append(crel)
        item = {"kind": kind, "path": path, "rel": rel}
        if note:
            item["note"] = note
        if any(matches(allow, cr, path) for cr in rels_to_check):
            allowed.append(item)
        elif (
            defaults
            and _split_git_dir(path_abs) is None
            and _append_only(rel)
            and (kind == "added" or (kind == "modified" and _appended(b, a)))
        ):
            default_allowed.append(item)
        else:
            raw_unallowed.append((item, path_abs, path_k))

    if defaults and raw_unallowed:
        before_by_key = {os.path.normcase(os.path.abspath(p)): rec for p, rec in bf.items()}
        after_by_key = {os.path.normcase(os.path.abspath(p)): rec for p, rec in af.items()}
        valid_git_cache = {}
        classified = [
            (item, *_classify_git_checkpoint(item, path_abs, path_k, before_by_key, after_by_key, valid_git_cache))
            for item, path_abs, path_k in raw_unallowed
        ]
        protected_git_dirs = {gkey for _, role, gkey, _ in classified if role == "git_protected"}
        added_objs_by_git = {}
        for _, role, gkey, gm in classified:
            if role == "t3_obj_cand" and gm:
                added_objs_by_git.setdefault(gkey, {})[gm["oid"]] = (
                    gm.get("obj_type"),
                    gm.get("refs") or (),
                )
        seed_oids_by_git = {}
        rejected_marker_idxs = set()
        for idx, (_, role, gkey, gm) in enumerate(classified):
            if role != "t3_marker" or not gm:
                continue
            added_objs = added_objs_by_git.get(gkey, {})
            seeds = seed_oids_by_git.setdefault(gkey, set())
            if gm["kind"] == "t3_ref":
                seeds.add(gm["oid"])
            elif gm["kind"] == "t3_idx":
                for oid in gm.get("oids") or ():
                    info = added_objs.get(oid)
                    if info is None or info[0] == "blob":
                        seeds.add(oid)
            elif gm["kind"] == "t3_idx_meta":
                meta_oids = gm.get("oids") or ()
                if any((oid in added_objs and added_objs[oid][0] != "tree") for oid in meta_oids):
                    rejected_marker_idxs.add(idx)
                else:
                    seeds.update(meta_oids)
        reachable_by_git = {}
        for gkey, seeds in seed_oids_by_git.items():
            if gkey in protected_git_dirs or not seeds:
                continue
            reachable = set(seeds)
            queue = list(seeds)
            added_objs = added_objs_by_git.get(gkey, {})
            while queue:
                cur = queue.pop()
                info = added_objs.get(cur)
                for child in (info[1] if info else ()):
                    if child not in reachable:
                        reachable.add(child)
                        queue.append(child)
            reachable_by_git[gkey] = reachable
        for idx, (item, role, gkey, gm) in enumerate(classified):
            if (role == "t3_marker" and idx not in rejected_marker_idxs) or role == "t3_marker_del" or (
                role == "t3_obj_cand"
                and gm is not None
                and gkey not in protected_git_dirs
                and gm["oid"] in reachable_by_git.get(gkey, ())
            ):
                checkpoint_allowed.append(item)
            else:
                unallowed.append(item)
    else:
        unallowed.extend(item for item, _, _ in raw_unallowed)

    return {
        "allowed": allowed,
        "unallowed": unallowed,
        "unreadable": unreadable,
        "default_allowed": default_allowed,
        "checkpoint_allowed": checkpoint_allowed,
    }


def _change_lines(items):
    out = []
    for c in items:
        extra = f"（{c['note']}）" if c.get("note") else ""
        out.append(f"  {KIND_LABEL[c['kind']]}  {c['path']}{extra}")
    return out


def format_report(before, after, result, command_rc=None, command=None):
    lines = []
    roots = after.get("roots") or before.get("roots") or []
    lines.append(f"fs_guard：監看 {len(roots)} 個根目錄，之前 {len(before['files'])} 個檔、之後 {len(after['files'])} 個檔"
                 f"（重算雜湊 {after.get('stats', {}).get('hashed', 0)} 個，大小與修改時間沒變而沿用 "
                 f"{after.get('stats', {}).get('reused', 0)} 個）")
    before_exists = {r["path"]: r.get("exists") for r in before.get("roots", [])}
    for r in roots:
        tag = "" if before_exists.get(r["path"], r.get("exists")) else "（之前不存在）"
        lines.append(f"  根目錄：{r['path']}{tag}")
    if command is not None:
        lines.append(f"被包住的指令：{' '.join(command)}")
        lines.append(f"被包住的指令結束碼 {command_rc}")
    if result["allowed"]:
        lines.append(f"允許的變動 {len(result['allowed'])} 筆（--allow，不算失敗）：")
        lines += _change_lines(result["allowed"])
    if result.get("default_allowed"):
        lines.append(f"內建允許的 log 變動 {len(result['default_allowed'])} 筆（*.log 新增或只在後面附加，不算失敗；"
                     "刪除、清空、改寫照算；--no-default-ignore 關掉）：")
        lines += [f"  {'新增' if c['kind'] == 'added' else '附加'}日誌  {c['path']}" for c in result["default_allowed"]]
    if result.get("checkpoint_allowed"):
        lines.append(f"背景檢查點變動 {len(result['checkpoint_allowed'])} 筆（僅限合法 .git 的 refs/t3、t3-checkpoint-indexes 與伴隨純新增鬆散物件；"
                     "重要 Git 狀態與工作檔均照保護，不算失敗；--no-default-ignore 關掉）：")
        lines += _change_lines(result["checkpoint_allowed"])
    if result["unreadable"]:
        lines.append(f"讀不到內容、只比大小與修改時間的檔 {len(result['unreadable'])} 個：")
        lines += [f"  {p}" for p in result["unreadable"]]
    if result["unallowed"]:
        lines.append(f"允許清單外的變動 {len(result['unallowed'])} 筆：")
        lines += _change_lines(result["unallowed"])
    # 結論只在全部比完之後、最後一行印
    n = len(result["unallowed"])
    failed_cmd = command is not None and command_rc != 0
    if n:
        unknown = sum(1 for c in result["unallowed"] if c["kind"] == "unverified")
        parts = [f"{n - unknown} 筆允許清單外的變動"] if n - unknown else []
        if unknown:
            parts.append(f"{unknown} 筆讀不到、無法確認有沒有變動（不能背書沒改檔）")
        verdict = f"fs_guard：有 {'、'.join(parts)}"
        if failed_cmd:
            verdict += f"；被包住的指令也失敗（結束碼 {command_rc}，照傳出）"
    elif failed_cmd:
        verdict = f"fs_guard：被包住的指令失敗（結束碼 {command_rc}，照傳出）；沒有允許清單外的變動"
    else:
        verdict = "fs_guard：沒有允許清單外的變動"
    lines.append(verdict)
    return "\n".join(lines)


def exit_code(result, command_rc=None):
    if command_rc not in (None, 0):
        return command_rc
    return EXIT_CHANGED if result["unallowed"] else 0


# ---- 子指令 ----

def cmd_snapshot(args):
    out = os.path.abspath(args.out)
    snap = take_snapshot(args.roots, args.ignore, exclude=[out, out + ".tmp"], defaults=not args.no_default_ignore)
    write_json(out, snap)
    print(f"fs_guard：快照寫在 {out}（{len(snap['roots'])} 個根目錄、{len(snap['files'])} 個檔）")
    return 0


def cmd_diff(args):
    try:
        before = load_snapshot(args.before)
        if args.after:
            after = load_snapshot(args.after)
        else:
            roots = [r["path"] for r in before["roots"]]
            own = [os.path.abspath(args.before), os.path.abspath(args.before) + ".tmp"]
            after = take_snapshot(roots, before.get("ignore", []), prev=before, full_hash=args.full_hash, exclude=own,
                                  defaults=before.get("default_ignore", True) is not False)
    except SnapshotError as e:
        print(f"fs_guard：{e}", file=sys.stderr)
        return EXIT_USAGE
    result = compare(before, after, args.allow)
    if args.json:
        print(json.dumps({**result, "exit": exit_code(result)}, ensure_ascii=False, indent=1))
    else:
        print(format_report(before, after, result))
    return exit_code(result)


def run_guarded(watch, command, allow=(), ignore=(), full_hash=False, report=None, runner=None, defaults=True):
    """包住一個指令：前後各快照一次。回傳 (結束碼, 報告文字, 結果)。"""
    exclude = [os.path.abspath(report), os.path.abspath(report) + ".tmp"] if report else []
    before = take_snapshot(watch, ignore, exclude=exclude, defaults=defaults)
    exe = shutil.which(command[0])
    if exe is None and not os.path.exists(command[0]):
        text = f"fs_guard：找不到要包住的指令：{command[0]}"
        return EXIT_NOT_FOUND, text, None
    sys.stdout.flush()
    try:
        if runner is not None:
            rc = runner(command)
        else:
            rc = subprocess.run([exe or command[0], *command[1:]], check=False).returncode
    except KeyboardInterrupt:
        rc = 130
    except OSError as e:
        return EXIT_NOT_FOUND, f"fs_guard：要包住的指令跑不起來：{e}", None
    # prev 一律傳：--full-hash 只關掉沿用雜湊，判斷 log 是不是只附加還是要之前的大小與雜湊
    after = take_snapshot(watch, ignore, prev=before, full_hash=full_hash, exclude=exclude, defaults=defaults)
    result = compare(before, after, allow)
    code = exit_code(result, rc)
    if report:
        write_json(report, {**result, "command": command, "command_exit": rc, "exit": code,
                            "roots": after["roots"], "stats": after["stats"]})
    return code, format_report(before, after, result, rc, command), result


def cmd_run(args, command):
    if not command:
        print("fs_guard：沒有要包住的指令。用法：fs_guard.py run --watch <根目錄…> [--allow <glob>…] -- <指令…>",
              file=sys.stderr)
        return EXIT_USAGE
    if not args.watch:
        print("fs_guard：至少要一個 --watch <根目錄>", file=sys.stderr)
        return EXIT_USAGE
    code, text, _ = run_guarded(args.watch, command, args.allow, args.ignore, args.full_hash, args.report,
                                defaults=not args.no_default_ignore)
    print(text)
    return code


# ---- 自我測試 ----

def selftest():
    failures = []

    def ok(name, cond):
        print(f"{'PASS' if cond else 'FAIL'}  {name}")
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory(prefix="fs_guard-") as td:
        base = Path(td)
        root = base / "proj"
        (root / "private" / "data").mkdir(parents=True)
        live = root / "private" / "data" / "snapshot.json"
        live.write_text("LIVE", encoding="utf-8")
        (root / "keep.txt").write_text("k", encoding="utf-8")
        gone = root / "gone.txt"
        gone.write_text("g", encoding="utf-8")
        touched = root / "touched.txt"
        touched.write_text("t", encoding="utf-8")

        before = take_snapshot([root])
        ok("快照記下每個檔的 SHA-256", len(before["files"]) == 4
           and all(len(v["sha256"]) == 64 for v in before["files"].values()))

        live.write_text("OFFLINE", encoding="utf-8")
        gone.unlink()
        (root / "out").mkdir()
        (root / "out" / "report.json").write_text("{}", encoding="utf-8")
        (root / "new.lock").write_text("pid", encoding="utf-8")
        (root / "__pycache__").mkdir()
        (root / "__pycache__" / "m.pyc").write_bytes(b"x")
        (root / "pkg" / ".pytest_cache").mkdir(parents=True)
        (root / "pkg" / ".pytest_cache" / "v").write_text("x", encoding="utf-8")
        (root / "run.log").write_text("x", encoding="utf-8")
        t = time.time() + 300
        os.utime(touched, (t, t))

        after = take_snapshot([root], prev=before)
        res = compare(before, after, allow=["out/*"])
        got = {(c["kind"], c["rel"]) for c in res["unallowed"]}
        ok("抓到修改、刪除、新增（被 .gitignore 的資料夾也一樣）",
           got == {("modified", "private/data/snapshot.json"), ("deleted", "gone.txt"), ("added", "new.lock")})
        ok("--allow 的變動另外列，不算失敗", [c["rel"] for c in res["allowed"]] == ["out/report.json"])
        ok("內建忽略 __pycache__、.pytest_cache、*.log", not any(
            "pyc" in c["rel"] or "pytest_cache" in c["rel"] or c["rel"].endswith(".log")
            for c in res["allowed"] + res["unallowed"]))
        ok("只碰修改時間不算變動", not any(c["rel"] == "touched.txt" for c in res["unallowed"]))
        ok("預篩：大小與修改時間沒變的檔沿用雜湊", after["stats"]["reused"] >= 1)

        missing = base / "home" / ".demo-bot"
        b2 = take_snapshot([missing])
        ok("根目錄不存在當成空的", b2["files"] == {} and b2["roots"][0]["exists"] is False)
        (missing / "local-locks").mkdir(parents=True)
        (missing / "local-locks" / "run.lock").write_text("1", encoding="utf-8")
        r2 = compare(b2, take_snapshot([missing]))
        ok("根目錄之後才出現，裡面的檔算新增", [(c["kind"], c["rel"]) for c in r2["unallowed"]]
           == [("added", "local-locks/run.lock")])

        same = root / "same.bin"
        same.write_bytes(b"AAAA")
        b3 = take_snapshot([root])
        st = os.stat(same)
        same.write_bytes(b"BBBB")
        os.utime(same, ns=(st.st_atime_ns, st.st_mtime_ns))
        fast = compare(b3, take_snapshot([root], prev=b3))
        full = compare(b3, take_snapshot([root], prev=b3, full_hash=True))
        ok("大小與修改時間都被還原：預篩看不到、--full-hash 抓得到",
           not fast["unallowed"] and [c["rel"] for c in full["unallowed"]] == ["same.bin"])

        def writer(cmd):
            (root / "written-by-cmd.txt").write_text("x", encoding="utf-8")
            return 0

        code, text, _ = run_guarded([root], [sys.executable, "-c", "pass"], runner=writer)
        ok("run：允許清單外有變動就 exit 3，清單在成功字樣之前",
           code == EXIT_CHANGED and "written-by-cmd.txt" in text and text.splitlines()[-1].startswith("fs_guard：有 1 筆"))
        code, text, _ = run_guarded([root], [sys.executable, "-c", "pass"], runner=lambda cmd: 5)
        ok("run：被包住的指令失敗就傳出它的結束碼", code == 5 and "結束碼 5" in text)
        code, text, _ = run_guarded([root], [sys.executable, "-c", "pass"], runner=lambda cmd: 0)
        ok("run：沒有變動時 exit 0，成功字樣在最後一行",
           code == 0 and text.splitlines()[-1] == "fs_guard：沒有允許清單外的變動")
        code, _, _ = run_guarded([root], ["omnikit-no-such-command-xyz"])
        ok("run：找不到指令 exit 127", code == EXIT_NOT_FOUND)

        snap_file = root / "before.json"
        write_json(snap_file, take_snapshot([root], exclude=[snap_file]))
        loaded = load_snapshot(snap_file)
        again = take_snapshot([root], prev=loaded, exclude=[snap_file])
        ok("快照檔放在根目錄裡，diff 不把它當成新增", not compare(loaded, again)["unallowed"])
        bad = base / "bad.json"
        bad.write_text("{oops", encoding="utf-8")
        try:
            load_snapshot(bad)
            ok("讀不到快照要報錯，不能當成沒變動", False)
        except SnapshotError:
            ok("讀不到快照要報錯，不能當成沒變動", True)

        ok("glob：上層資料夾名稱、檔名、`*` 跨資料夾都對得上",
           matches(["out"], "out/sub/a.json", "/x/out/sub/a.json")
           and matches(["*.tmp"], "a/b/c.tmp", "/x/a/b/c.tmp")
           and matches(["out/*"], "out/sub/a.json", "/x/out/sub/a.json")
           and not matches(["out/*"], "outside/a.json", "/x/outside/a.json"))
        ok("--allow 字面路徑：只比根目錄底下那一個，不比子資料夾同名檔；字面的 [id] 對得上",
           matches(["report.md"], "report.md", "/x/report.md")
           and not matches(["report.md"], "private/data/report.md", "/x/private/data/report.md")
           and matches(["brackets/[id]/out.json"], "brackets/[id]/out.json", "/x/brackets/[id]/out.json"))

        logs = base / "logs"
        logs.mkdir()
        (logs / "audit.log").write_text("a\n", encoding="utf-8")
        (logs / "app.log").write_text("a\n", encoding="utf-8")
        b4 = take_snapshot([logs])
        (logs / "audit.log").unlink()
        with open(logs / "app.log", "a", encoding="utf-8") as f:
            f.write("b\n")
        r4 = compare(b4, take_snapshot([logs], prev=b4))
        ok("*.log：附加算內建允許，刪除照算允許清單外的變動",
           [c["rel"] for c in r4["default_allowed"]] == ["app.log"]
           and [(c["kind"], c["rel"]) for c in r4["unallowed"]] == [("deleted", "audit.log")])

        locked = {"spec": SPEC, "tool": "fs_guard", "roots": [], "files": {
            "/x/locked": {"root": 0, "rel": "locked", "error": "讀不到資料夾：Permission denied"}}}
        r5 = compare(locked, json.loads(json.dumps(locked)))
        ok("前後都讀不到：列為無法確認，exit 3", exit_code(r5) == EXIT_CHANGED
           and [c["kind"] for c in r5["unallowed"]] == ["unverified"])

        # 背景檢查點 vs 受保護 Git 狀態正反例（使用真實 Git blob/tree/commit 與 DIRC index）
        def _write_git_obj(gdir, obj_type, body):
            raw = f"{obj_type} {len(body)}\x00".encode("ascii") + body
            oid = hashlib.sha1(raw).hexdigest()
            od = gdir / "objects" / oid[:2]
            od.mkdir(parents=True, exist_ok=True)
            (od / oid[2:]).write_bytes(zlib.compress(raw))
            return oid

        def _make_dirc_index(entries):
            buf = bytearray(b"DIRC" + struct.pack(">II", 2, len(entries)))
            for name, oid_hex in entries:
                nb = name.encode("utf-8")
                entry_head = struct.pack(">10I", 0, 0, 0, 0, 0, 0, 0o100644, 0, 0, 0)
                entry = entry_head + bytes.fromhex(oid_hex) + struct.pack(">H", min(len(nb), 0xFFF)) + nb + b"\x00"
                pad = (8 - (len(entry) % 8)) % 8
                buf.extend(entry + b"\x00" * pad)
            buf.extend(hashlib.sha1(buf).digest())
            return bytes(buf)

        grepo = base / "grepo"
        (grepo / ".git" / "refs" / "heads").mkdir(parents=True)
        (grepo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (grepo / ".git" / "refs" / "heads" / "main").write_text("0" * 40 + "\n", encoding="utf-8")
        (grepo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (grepo / "app.py").write_text("x = 1\n", encoding="utf-8")
        bg = take_snapshot([grepo])
        blob_oid = _write_git_obj(grepo / ".git", "blob", b"obj")
        (grepo / ".git" / "refs" / "t3" / "checkpoints").mkdir(parents=True)
        (grepo / ".git" / "refs" / "t3" / "checkpoints" / "1").write_text(blob_oid + "\n", encoding="utf-8")
        (grepo / ".git" / "t3-checkpoint-indexes").mkdir(parents=True)
        (grepo / ".git" / "t3-checkpoint-indexes" / "a1b2c3d4-e5f60718").write_bytes(
            _make_dirc_index([("app.py", blob_oid)])
        )
        ag_cp = take_snapshot([grepo], prev=bg)
        rcp = compare(bg, ag_cp)
        ok("T3 背景檢查點（refs/t3 + t3-checkpoint-indexes + 伴隨新物件）透明另列且 exit 0",
           exit_code(rcp) == 0 and len(rcp["checkpoint_allowed"]) == 3 and not rcp["unallowed"])
        (grepo / ".git" / "config").write_text("[core]\n\thooksPath = evil\n", encoding="utf-8")
        ag_bad = take_snapshot([grepo], prev=bg)
        rbad = compare(bg, ag_bad)
        ok("受保護 .git/config 遭改動時 exit 3 且伴隨物件一併曝光",
           exit_code(rbad) == EXIT_CHANGED
           and any(c["rel"] == ".git/config" for c in rbad["unallowed"])
           and any(c["rel"].startswith(".git/objects/") for c in rbad["unallowed"]))

    print(f"\nfs_guard.py selftest：{'全部通過' if not failures else f'{len(failures)} 項失敗'}")
    return 1 if failures else 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]

    ap = argparse.ArgumentParser(description="副作用量測：指令前後各做一次檔案快照（SHA-256），允許清單外有變動就 exit 非 0")
    ap.add_argument("--selftest", action="store_true", help="離線自我測試")
    sub = ap.add_subparsers(dest="cmd")

    p_snap = sub.add_parser("snapshot", help="記下根目錄底下每個檔的大小、修改時間與 SHA-256")
    p_snap.add_argument("roots", nargs="+", help="要監看的根目錄（可以還不存在）")
    p_snap.add_argument("--out", required=True, help="快照寫到哪個 JSON 檔")
    p_snap.add_argument("--ignore", action="append", default=[], help="不記錄的 glob（可重複）")
    p_snap.add_argument("--no-default-ignore", action="store_true",
                        help="不用內建忽略：快取資料夾照記，*.log 附加也算變動（設定記在快照裡）")

    allow_help = "允許變動的路徑或 glob（可重複）；不含萬用字元的是字面路徑：絕對路徑，或相對於根目錄的路徑"
    p_diff = sub.add_parser("diff", help="跟快照比：列出新增、修改、刪除")
    p_diff.add_argument("before", help="之前的快照")
    p_diff.add_argument("after", nargs="?", help="之後的快照；不給就照快照裡的根目錄現在再掃一次")
    p_diff.add_argument("--allow", action="append", default=[], help=allow_help)
    p_diff.add_argument("--full-hash", action="store_true", help="不預篩，每個檔都重算雜湊")
    p_diff.add_argument("--json", action="store_true", help="輸出 JSON")

    p_run = sub.add_parser("run", help="包住一個指令，前後各快照一次")
    p_run.add_argument("--watch", action="append", default=[], help="要監看的根目錄（可重複，可以還不存在）")
    p_run.add_argument("--allow", action="append", default=[], help=allow_help)
    p_run.add_argument("--ignore", action="append", default=[], help="不記錄的 glob（可重複）")
    p_run.add_argument("--full-hash", action="store_true", help="不預篩，每個檔都重算雜湊")
    p_run.add_argument("--no-default-ignore", action="store_true",
                       help="不用內建忽略：快取資料夾照記，*.log 附加也算變動")
    p_run.add_argument("--report", help="另外把結果寫成 JSON 檔")

    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cmd == "snapshot":
        return cmd_snapshot(args)
    if args.cmd == "diff":
        return cmd_diff(args)
    if args.cmd == "run":
        return cmd_run(args, command)
    ap.print_help()
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
