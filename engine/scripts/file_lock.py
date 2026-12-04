# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""跨平台排他檔案鎖與原子替換寫入原語（單一實作來源）。

設計要點：
1. 雙層可重入排他鎖（reentrant_file_lock）：
   - 行程內以正規化路徑對應 threading.RLock，保證同執行緒可重入且同行程多執行緒零輪詢排隊。
   - 跨行程以 os.open(O_CREAT | O_RDWR) 開啟（零 O_TRUNC、零鎖外寫入，根除 Windows 鎖定區間寫入 PermissionError），
     並透過 msvcrt.locking（Windows）或 fcntl.flock（POSIX）鎖定；持有行程異常終止時由作業系統核心自動關閉 handle 釋放鎖，
     永不 unlink 鎖檔本體（根除過期鎖 stat+unlink TOCTOU 雙入臨界區競態）。
2. 原子寫入（atomic_write_bytes / atomic_write_text）：
   - 同目錄建立含 pid 與隨機碼之唯一暫存檔，寫入並 flush 後經 fsretry.retry(os.replace) 原子替換，異常或結束皆確保零 .tmp 殘留。

用法：
  uv run engine/scripts/file_lock.py --selftest
"""
from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fsretry import retry

_REGISTRY_ATTR = "_omnikit_file_lock_registry"
_REGISTRY: tuple[threading.Lock, dict[str, _LockSlot]]


@dataclass
class _LockSlot:
    rlock: threading.RLock = field(default_factory=threading.RLock)
    depth: int = 0


_REGISTRY = sys.__dict__.setdefault(_REGISTRY_ATTR, (threading.Lock(), {}))


def _norm_lock_key(lock_file: Path | str) -> str:
    p = Path(lock_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        resolved = p.resolve() if p.is_symlink() else (p.parent.resolve() / p.name)
    except OSError:
        resolved = p.absolute()
    return os.path.normcase(str(resolved))


def _get_slot(key: str) -> _LockSlot:
    guard, table = _REGISTRY
    with guard:
        slot = table.get(key)
        if slot is None:
            slot = _LockSlot()
            table[key] = slot
        return slot


@contextlib.contextmanager
def reentrant_file_lock(lock_file: Path | str, *, timeout: float = 15.0) -> Iterator[None]:
    """跨行程、跨執行緒排他檔案鎖（同執行緒可重入）。"""
    target = Path(lock_file)
    wait_budget = max(0.0, float(timeout))
    deadline = time.monotonic() + wait_budget
    slot = _get_slot(_norm_lock_key(target))

    rem = deadline - time.monotonic()
    acquired = slot.rlock.acquire(blocking=True, timeout=rem) if rem > 0 else slot.rlock.acquire(blocking=False)
    if not acquired:
        raise TimeoutError(f"等 {target.name} 超過 {timeout:g} 秒：別的執行緒一直佔著鎖檔")

    if slot.depth > 0:
        slot.depth += 1
        try:
            yield
        finally:
            slot.depth -= 1
            slot.rlock.release()
        return

    fd: int | None = None
    locked_os = False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o666)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等 {target.name} 超過 {timeout:g} 秒：無法開啟鎖檔") from None
                time.sleep(min(0.02, max(0.001, deadline - time.monotonic())))

        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked_os = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等 {target.name} 超過 {timeout:g} 秒：別的行程一直佔著鎖檔") from None
                time.sleep(min(0.02, max(0.001, deadline - time.monotonic())))

        slot.depth = 1
        yield
    finally:
        slot.depth = 0
        if fd is not None:
            if locked_os:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        slot.rlock.release()


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    """於同資料夾建立唯一暫存檔寫入後，以 fsretry.retry(os.replace) 原子替換目標檔案。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
        retry(os.replace, tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_text(path: Path | str, text: str, *, encoding: str = "utf-8") -> None:
    """以指定編碼將文字透過唯一暫存檔原子寫入目標檔案。"""
    atomic_write_bytes(path, text.encode(encoding))


def _child_hold_lock(lock_path: str, ready_path: str, hold_sec: float) -> int:
    with reentrant_file_lock(lock_path, timeout=5.0):
        Path(ready_path).write_text("locked", encoding="utf-8")
        time.sleep(hold_sec)
    return 0


def selftest() -> int:
    fails: list[str] = []

    def check(label: str, cond: bool, detail: str = "") -> None:
        print(f"{'通過' if cond else '失敗'}：{label}" + (f"（{detail}）" if detail else ""))
        if not cond:
            fails.append(label)

    with tempfile.TemporaryDirectory(prefix="ok-flock-") as td:
        root = Path(td)
        lk = root / "locks" / "demo.lock"

        # 1. 同執行緒可重入
        reentered = False
        with reentrant_file_lock(lk, timeout=2.0), reentrant_file_lock(lk, timeout=0.1):
            reentered = True
        check("同執行緒巢狀重入不死鎖且釋放乾淨", reentered)

        # 2. 8 執行緒併發搶鎖＋讀改寫原子替換：零例外、零遺失、零 .tmp 殘留
        counter_f = root / "state" / "counter.txt"
        atomic_write_text(counter_f, "0")
        errs: list[str] = []

        def worker() -> None:
            for _ in range(15):
                try:
                    with reentrant_file_lock(lk, timeout=5.0):
                        val = int(counter_f.read_text(encoding="utf-8"))
                        atomic_write_text(counter_f, str(val + 1))
                except Exception as exc:  # noqa: BLE001
                    errs.append(repr(exc))

        ths = [threading.Thread(target=worker) for _ in range(8)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        leftovers = [p.name for p in counter_f.parent.iterdir() if p.suffix == ".tmp"]
        final_val = int(counter_f.read_text(encoding="utf-8"))
        check(
            "8 執行緒 × 15 次併發鎖定讀改寫零例外、計數精確 120、零 .tmp 殘留",
            not errs and final_val == 120 and not leftovers,
            f"val={final_val} errs={errs[:1]} leftovers={leftovers}",
        )

        # 3. 跨子行程真實 OS 鎖互斥與 timeout 觸發
        ready_f = root / "child.ready"
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--hold-lock", str(lk), str(ready_f), "0.8"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 4.0
            while not ready_f.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            timed_out = False
            try:
                with reentrant_file_lock(lk, timeout=0.12):
                    pass
            except TimeoutError:
                timed_out = True
            proc.wait(timeout=5)
            acquired_after = False
            with reentrant_file_lock(lk, timeout=2.0):
                acquired_after = True
            check("跨子行程持有鎖時正確拋 TimeoutError，子行程結束後立即可重新取鎖", timed_out and acquired_after)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

    print(f"\n{'file_lock.py selftest：全部通過' if not fails else f'file_lock.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 跨平台檔案鎖與原子寫入原語")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--hold-lock", nargs=3, metavar=("LOCK", "READY", "SEC"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.hold_lock:
        return _child_hold_lock(args.hold_lock[0], args.hold_lock[1], float(args.hold_lock[2]))
    if args.selftest:
        return selftest()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
