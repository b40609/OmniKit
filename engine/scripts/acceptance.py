"""手動核對決策及實測。只執行操作者明確指定且已核對指紋的 Python 觀察程式。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from homes import isolated_environ

STATES = {"已定案", "已實作", "已驗證", "待驗證", "延後實作"}
MANUAL = {"human", "spec"}
KINDS = {"visual", "journey", "api", "state", *MANUAL}
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
SHA = re.compile("[a-f0-9]{40}")
SENSITIVE = re.compile(r"secret|passwd|password|credential|private.?key|api.?key|token|id_rsa|id_ed25519", re.IGNORECASE)
EXTENSIONS = {".md", ".txt", ".html", ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".py",
              ".json", ".svg", ".png", ".webp", ".jpg", ".jpeg", ".pdf", ".yaml", ".yml", ".sh"}
ERRORS = (ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError)


def require(ok, why):
    if not ok:
        raise ValueError(why)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "JSON 欄位重複")
        result[key] = value
    return result


def parse(data):
    doc = json.loads(data, object_pairs_hook=unique)
    require(isinstance(doc, dict), "需要 JSON 物件")
    return doc


def read(path):
    require(path.suffix.lower() == ".json" and not SENSITIVE.search(path.name)
            and not path.is_symlink(), "需要非敏感 JSON 檔")
    return parse(path.read_text(encoding="utf-8-sig"))


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    return sha(encode(value))


def entry(root, name):
    require(isinstance(name, str) and name and not re.search(r'[:\\\x00-\x1f*?"<>|]', name)
            and not SENSITIVE.search(name) and Path(name).suffix.lower() in EXTENSIONS,
            "需要非敏感專案相對路徑")
    path = root
    for part in name.split("/"):
        require(part and not part.startswith(".") and not part.endswith((" ", "."))
                and not re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", part),
                "專案相對路徑無效")
        path /= part
        require(not path.is_symlink() and not getattr(path, "is_junction", lambda: False)(),
                "拒絕連結或接合點")
    require(path.resolve(strict=True).is_relative_to(root) and path.is_file()
            and path.stat().st_nlink == 1, "拒絕越界或非一般檔案")
    return path


def snapshot(root, names):
    require(isinstance(names, list) and names, "需列明驗收版本包含的檔案")
    require(len({n.casefold() for n in names}) == len(names), "檔案重複")
    return {n: entry(root, n).read_bytes() for n in names}


def fingerprints(data):
    return {name: sha(content) for name, content in data.items()}


def prepare(manifest, project=None):
    root = manifest.resolve().parent
    doc = read(manifest)
    sources = snapshot(root, doc["sources"])
    inputs = snapshot(project.resolve() if project else root, doc["inputs"])
    rows = doc["decisions"]
    require(isinstance(rows, list) and rows, "缺少決策")
    active, retired, known, cases, used = {}, {}, set(), set(), set()
    for row in rows:
        key = row["id"]
        require(IDENT.fullmatch(key) and key not in known, "決策編號無效或重複")
        known.add(key)
        require(row["status"] in STATES and row["intent"].strip() and row["decision"].strip(),
                f"{key} 缺少有效狀態、目的或定案")
        refs = row["references"]
        require(isinstance(refs, list) and refs and len(set(refs)) == len(refs)
                and set(refs) <= sources.keys(), f"{key} 原件缺漏或重複")
        used.update(refs)
        name, sep, number = row["source"].rpartition(":")
        require(sep and name in refs and re.fullmatch("[1-9][0-9]*", number), f"{key} 缺原件行號")
        lines = sources[name].decode("utf-8-sig").splitlines()
        require(int(number) <= len(lines) and lines[int(number)-1].strip(), f"{key} 出處行不存在或空白")
        if row["status"] == "延後實作":
            require(row.get("reason", "").strip(), f"{key} 缺少延後理由")
        require(isinstance(row.get("replaces", []), list), "取代欄須為清單")
        for old in row.get("replaces", []):
            require(old in active, f"{key} 只能取代較早且有效的決策 {old}")
            retired[old] = key
            del active[old]
        require(isinstance(row["cases"], dict) and row["cases"], f"{key} 缺少驗收條件")
        for case, spec in row["cases"].items():
            require(IDENT.fullmatch(case) and case not in cases, f"{key} 案例編號無效或重複")
            cases.add(case)
            require(spec["kind"] in KINDS and isinstance(spec["expect"], dict) and spec["expect"],
                    f"{case} 缺實測類型或預期值")
            if "correction" in spec:
                require(re.fullmatch("PC-[0-9a-f]{12}", spec["correction"]) and spec["kind"] not in MANUAL,
                        "回歸題須可獨立重跑")
        active[key] = row
    require(used == sources.keys(), "有未對應決策的原件")
    # Progress is mutable. Deferral and every other change require a new handoff.
    normalized = [{k: v for k, v in row.items() if k != "status" or v == "延後實作"} for row in rows]
    baseline = digest([fingerprints(sources), {**doc, "decisions": normalized}])
    return active, retired, baseline, digest([baseline, fingerprints(inputs)])


def grade(plan, report, only=None):
    active, retired, _, version = plan
    require(report["version"] == version, "實測與目前版本不符，請重跑")
    observations = report["observations"]
    require(isinstance(observations, dict), "缺實際觀察")
    selected = only if only is not None else list(active)
    require(selected and len(set(selected)) == len(selected), "空白或重複範圍")
    errors = []
    for key in selected:
        require(key in active, f"{key} 已被 {retired.get(key, '未知')} 取代或不存在")
        row = active[key]
        if row["status"] in {"延後實作", "已定案"}:
            errors.append(f"{key} {row['status']}，不可宣告通過")
        for case, spec in row["cases"].items():
            result = observations.get(case)
            if not isinstance(result, dict) or result.get("kind") != spec["kind"]:
                errors.append(f"{key}/{case} 缺 {spec['kind']} 證據")
                continue
            if encode(result.get("observed")) != encode(spec["expect"]):
                errors.append(f"{key}/{case} 實測不符")
            if spec["kind"] == "human" and not (result.get("unassisted") is True
                    and result.get("firstUse") is True and result.get("participant", "").strip()
                    and result.get("notes", "").strip()):
                errors.append(f"{key}/{case} 缺無提示真人首用紀錄")
            if spec["kind"] == "spec" and not (result.get("source") == row["source"]
                    and result.get("reviewer", "").strip() and result.get("notes", "").strip()):
                errors.append(f"{key}/{case} 缺知情規格複核")
            if spec.get("correction"):
                before = result.get("before")
                if not isinstance(before, dict) or before.keys() != spec["expect"].keys() or any(
                        type(before[k]) is not type(v) for k, v in spec["expect"].items()) or (
                        encode(before) == encode(spec["expect"])):
                    errors.append(f"{key}/{case} 缺修正前的失敗觀察")
    return errors


def review_sources(manifest, baseline, review):
    hashes = fingerprints(snapshot(manifest.resolve().parent, read(manifest)["sources"]))
    require(review.get("baseline") == baseline and review["read"].keys() == hashes.keys(),
            "缺本版逐檔讀取紀錄")
    for name, value in hashes.items():
        item = review["read"][name]
        require(item["sha256"] == value and item["notes"].strip(), f"未核對原件 {name}")


def git(root, *args):
    return subprocess.run(
        ["git", "-c", "core.longpaths=true", "-c", "core.quotepath=false", "-C", str(root), *args],
        capture_output=True, check=True, timeout=30,
    ).stdout


def revisions(root, inputs, commit, before):
    require(SHA.fullmatch(commit or "") and SHA.fullmatch(before or "") and commit != before,
            "回歸需不同的修正前後完整 commit")
    require(git(root, "rev-parse", "HEAD").decode().strip() == commit, "需在修補版本重跑")
    prefix = git(root, "rev-parse", "--show-prefix").decode().rstrip("\r\n")
    git(root, "merge-base", "--is-ancestor", before, commit)
    previous = {}
    for name, content in inputs.items():
        require(git(root, "cat-file", "blob", f"{commit}:{prefix}{name}") == content,
                f"{name} 與修補版本位元組不符")
        previous[name] = git(root, "cat-file", "blob", f"{before}:{prefix}{name}")
    require(previous != inputs, "修正前後受測檔一致")
    return previous


def execute_probe(probe, expected_hash, inputs, cases):
    # No interpreter, arguments or file locations come from the manifest or report.
    require(probe and probe.suffix == ".py" and not probe.is_symlink()
            and sha(probe.read_bytes()) == expected_hash, "請明確指定已核對指紋的觀察程式")
    with TemporaryDirectory() as folder:
        root = Path(folder)
        target = root / "subject"
        target.mkdir()
        for name, content in inputs.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        env = isolated_environ(root, {k: os.environ[k] for k in
                                ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC") if k in os.environ})
        env.update(TEMP=folder, TMP=folder, TMPDIR=folder)
        result = subprocess.run([sys.executable, "-I", "-B", str(probe.resolve())],
                                input=encode(sorted(cases)), cwd=target, env=env,
                                capture_output=True, timeout=180, check=True)
        return parse(result.stdout)


def run_probe(probe, expected_hash, inputs, cases):
    values = execute_probe(probe, expected_hash, inputs, cases)
    require(values.keys() == cases.keys(), "觀察程式漏測或超出範圍")
    for case, spec in cases.items():
        require(values[case].keys() == {"kind", "observed"} and values[case]["kind"] == spec["kind"]
                and values[case]["observed"].keys() == spec["expect"].keys(), f"{case} 觀察格式不符")
    return values


def release_gaps(active, doc):
    """正式驗收的項目依完整決策列舉，不能從回報的成功項目反推。"""
    checks = doc.get("liveChecks", {})
    require(isinstance(checks, dict) and checks.keys() <= active.keys(), "正式檢查含未知或取代項")
    gaps = []
    for key, row in active.items():
        if row["status"] in {"已定案", "延後實作"}:
            gaps.append(f"{key} {row['status']}")
        names = checks.get(key)
        if not (isinstance(names, list) and names and all(IDENT.fullmatch(n) for n in names)
                and len(names) == len(set(names)) and not {"source", "outcome"}.intersection(names)):
            gaps.append(f"{key} 缺正式驗收條件或條件重複")
    return gaps


def live_check(manifest, project, plan, probe, commit):
    active = plan[0]
    doc = read(manifest)
    require(not release_gaps(active, doc), "正式驗收條件不完整")
    pin = doc.get("liveProbeSha256")
    require(pin and pin != doc.get("probeSha256"), "正式觀察程式須與隔離測試分開")
    root = project.resolve() if project else manifest.resolve().parent

    def check_checkout():
        require(SHA.fullmatch(commit or "") and git(root, "rev-parse", "HEAD").decode().strip() == commit,
                "正式驗收需目前 HEAD 完整 commit")
        prefix = git(root, "rev-parse", "--show-prefix").decode().rstrip("\r\n")
        for name, content in snapshot(root, doc["inputs"]).items():
            require(git(root, "cat-file", "blob", f"{commit}:{prefix}{name}") == content,
                    f"{name} 與提交不符")
        require(prepare(manifest, project) == plan, "正式驗收期間決策或輸入變動")

    check_checkout()
    # Only decision IDs go to the separate, operator-reviewed observer. No local fixtures.
    result = execute_probe(probe, pin, {}, active)
    check_checkout()
    require(result.keys() == {"commit", "observations"} and result["commit"] == commit,
            "實際部署版本不符或缺正式觀察")
    values = result["observations"]
    require(values.keys() == active.keys(), "正式觀察漏項或超出範圍")
    errors = []
    for key, names in doc["liveChecks"].items():
        item = values[key]
        require(item.keys() == {"source", "outcome", *names}, f"{key} 正式觀察欄位不符")
        for field, value in item.items():
            if value is not True:
                errors.append(f"{key}/{field} 正式觀察未通過")
    return errors


def observe(manifest, project, plan, selected, probe, commit=None, before=None):
    doc = read(manifest)
    root = project.resolve() if project else manifest.resolve().parent
    inputs = snapshot(root, doc["inputs"])
    require(digest([plan[2], fingerprints(inputs)]) == plan[3], "實測前輸入已變更")
    cases = {c: s for key in selected for c, s in plan[0][key]["cases"].items()
             if s["kind"] not in MANUAL}
    regression = {c: s for c, s in cases.items() if s.get("correction")}
    report = {"version": plan[3], "observations": {}}
    if cases:
        report["observations"] = run_probe(probe, doc["probeSha256"], inputs, cases)
    if regression:
        previous = revisions(root, inputs, commit, before)
        failures = run_probe(probe, doc["probeSha256"], previous, regression)
        report.update(commit=commit, beforeCommit=before, beforeVersion=digest([plan[2], fingerprints(previous)]))
        for case, result in failures.items():
            report["observations"][case]["before"] = result["observed"]
    require(prepare(manifest, project) == plan, "實測期間決策或輸入變動")
    return report


def verify(manifest, project, plan, selected, probe, report):
    require(selected and len(set(selected)) == len(selected) and set(selected) <= plan[0].keys(),
            "空白、重複、已取代或未知範圍")
    review_sources(manifest, plan[2], report["review"])
    errors = grade(plan, report, selected)
    specs = {c: s for key in selected for c, s in plan[0][key]["cases"].items()}
    require(report["observations"].keys() <= specs.keys(), "實測紀錄超出指定範圍")
    if errors:
        return errors
    manual = {c: item for c, item in report["observations"].items() if specs[c]["kind"] in MANUAL}
    require(not ({i.get("reviewer") for i in manual.values() if i["kind"] == "spec"}
                 & {i.get("participant") for i in manual.values() if i["kind"] == "human"}),
            "首用與知情複核須獨立")
    actual = observe(manifest, project, plan, selected, probe, report.get("commit"), report.get("beforeCommit"))
    actual["observations"].update(manual)
    require(encode(actual) == encode({k: v for k, v in report.items() if k != "review"}),
            "獨立重跑與回報不符")
    return []


def premise_hint(rows):
    """只比較同一次除錯最後兩次修法，重送同一筆不算。"""
    if not isinstance(rows, list) or len(rows) < 2:
        return ""
    a, b = rows[-2:]
    for row in (a, b):
        if not isinstance(row, dict) or row.get("result") != "fail":
            return ""
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("check", "premise", "fix")):
            return ""
    if a["fix"].strip() != b["fix"].strip() and all(
        a[k].strip() == b[k].strip() for k in ("check", "premise")
    ):
        return "兩次修法都依賴同一前提。再改前，先找一個能推翻它的觀察並實測。"
    return ""


def advise(path):
    try:
        require(path.suffix.lower() == ".json" and not SENSITIVE.search(path.name)
                and not path.is_symlink(), "需要非敏感 JSON 檔")
        hint = premise_hint(json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique))
    except (RecursionError, *ERRORS):
        hint = "無法讀取除錯紀錄，略過分析"
    if hint:
        print(hint, file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=["diagnose", "resume", "observe", "verify", "release"])
    ap.add_argument("--live-probe", type=Path, help="另行審閱並核對指紋的正式唯讀觀察程式")
    ap.add_argument("--manifest", type=Path, default=Path("ACCEPTANCE.json"))
    ap.add_argument("--project", type=Path, help="受測目錄，預設清單所在目錄")
    ap.add_argument("--baseline", help="原交接的 SHA-256。首次盤點才可省略")
    ap.add_argument("--report", type=Path)
    ap.add_argument("--review", type=Path)
    ap.add_argument("--probe", type=Path)
    ap.add_argument("--commit")
    ap.add_argument("--before")
    ap.add_argument("--only", nargs="+", help="只驗指定決策，輸出明示範圍")
    ap.add_argument("--attempts", type=Path, help="本次除錯的修法紀錄 JSON 陣列")
    args = ap.parse_args(argv)
    if args.action == "diagnose":
        if args.attempts is None:
            ap.error("diagnose 需要 --attempts")
        advise(args.attempts)
        return 0
    try:
        plan = prepare(args.manifest, args.project)
        active, retired, baseline, version = plan
        require(args.action == "release" or not args.live_probe, "正式觀察只用於 release")
        if args.baseline is not None or args.action != "resume":
            require(args.baseline == baseline, "決策或原件與交接指紋不符，請核對改選與漏項")
        if args.action == "resume":
            require(not args.only and not args.report and not args.probe and not args.before and not args.commit, "接手必須盤點全部決策")
            sources = fingerprints(snapshot(args.manifest.resolve().parent, read(args.manifest)["sources"]))
            require(args.baseline is None or args.review, "續接需重新核對所有原件並提供 --review")
            if args.review:
                review_sources(args.manifest, baseline, read(args.review))
            print(json.dumps({"active": active, "retired": retired, "baseline": baseline,
                              "version": version, "compared": args.baseline is not None,
                              "sources": sources, "reviewed": bool(args.review)}, ensure_ascii=False))
            return 0
        selected = args.only or list(active)
        if args.action == "observe":
            require(args.review and not args.report and len(selected) == len(set(selected)),
                    "請附讀取紀錄並指定唯一範圍")
            review = read(args.review)
            review_sources(args.manifest, baseline, review)
            report = observe(args.manifest, args.project, plan, selected, args.probe, args.commit, args.before)
            print(json.dumps({**report, "review": review}))
            return 0
        release = args.action == "release"
        if release:
            require(not args.only, "正式全案驗收不接受 --only")
            gaps = release_gaps(active, read(args.manifest))
            if gaps:
                print("正式驗收未通過，生效決策", len(active), "版本", version)
                print(*gaps, sep="\n")
                return 1
        require(args.report and not (args.review or args.before) and (release or not args.commit),
                "請附完整實測 JSON")
        errors = verify(args.manifest, args.project, plan, selected, args.probe, read(args.report))
        print("本次核對", " ".join(selected), "版本", version)
        omitted = [key for key in active if key not in selected]
        print(f"決策範圍 {len(selected)}/{len(active)}，已取代 {len(retired)}，未核對 {len(omitted)}", *omitted)
        if not release:
            print("僅核對所列案例，未驗正式可用性")
        elif not errors:
            errors = live_check(args.manifest, args.project, plan, args.live_probe, args.commit)
            if not errors:
                print("正式全案驗收通過", args.commit)
        if errors and args.attempts:
            advise(args.attempts)
        for problem in errors:
            print(problem)
        return int(bool(errors))
    except ERRORS as exc:
        print(f"驗收資料錯誤 {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        row = {"status": "待驗證", "cases": {"submit": {"kind": "state", "expect": {"count": 1}}}}
        plan = ({"D1": row}, {}, "", "build")
        report = {"version": "build", "observations": {}}
        assert grade(plan, report)
        report["observations"]["submit"] = {"kind": "state", "observed": {"count": 1}}
        assert not grade(plan, report)
        from contextlib import redirect_stderr
        from io import StringIO

        with TemporaryDirectory() as folder:
            attempts = Path(folder) / "attempts.json"
            failed = {"check": "ready", "premise": "started", "result": "fail"}
            attempts.write_text(json.dumps([dict(failed, fix=f) for f in ("retry", "wait")]), encoding="utf8")
            with redirect_stderr(StringIO()) as messages:
                assert main(["diagnose", "--attempts", str(attempts)]) == 0
                assert "推翻" in messages.getvalue()
            attempts.write_text("[", encoding="utf8")
            with redirect_stderr(StringIO()) as messages:
                assert main(["diagnose", "--attempts", str(attempts)]) == 0
                assert "略過分析" in messages.getvalue()
        print("acceptance selftest OK")
    else:
        sys.exit(main())
