"""工具健檢專用的串流名稱擷取器。只保留鍵名，不建立設定物件或值字串。"""
import re


class _Input:
    """使用 buffered binary file 的單一位元組前瞻，限制實際讀取量。"""

    def __init__(self, stream):
        self.stream = stream
        self.left = 2_000_000
        self.advance()
        if self.ch == b"\xef":
            self.expect(b"\xef\xbb\xbf")

    def advance(self):
        self.ch = self.stream.read(1)
        self.left -= len(self.ch)
        if self.left < 0:
            raise ValueError

    def expect(self, literal):
        for byte in literal:
            if self.ch != bytes([byte]):
                raise ValueError
            self.advance()

    def space(self, chars=b" \t\r\n"):
        while self.ch and self.ch in chars:
            self.advance()

    def quoted(self, *, keep=False, toml=False):
        quote = self.ch
        self.advance()
        multiline = False
        if toml and self.ch == quote:
            self.advance()
            if self.ch != quote:
                return b""
            self.advance()
            multiline = True
        key = bytearray()
        while self.ch:
            if self.ch == quote:
                self.advance()
                if not multiline:
                    return bytes(key)
                if self.ch == quote:
                    self.advance()
                    if self.ch == quote:
                        self.advance()
                        for _ in range(2):
                            if self.ch == quote:
                                self.advance()
                        return b""
                continue
            if not multiline and self.ch in b"\r\n":
                raise ValueError
            if not toml and self.ch < b" ":
                raise ValueError
            if self.ch == b"\\" and quote == b'"':
                self.advance()
                if not self.ch:
                    raise ValueError
                if not toml and self.ch == b"u":
                    digits = bytearray()
                    for _ in range(4):
                        self.advance()
                        if not self.ch or self.ch not in b"0123456789abcdefABCDEF":
                            raise ValueError
                        if keep:
                            digits.extend(self.ch)
                    if keep:
                        key.extend(chr(int(digits, 16)).encode())
                    self.advance()
                    continue
                if not toml and self.ch not in b'"\\/bfnrt':
                    raise ValueError
                if keep:
                    key.extend(b"\\")
            if keep:
                key.extend(self.ch)
                if len(key) > 1024:
                    raise ValueError
            self.advance()
        raise ValueError


def json_names(stream):
    """只在根物件尋找 mcpServers，只在其直屬子層擷取伺服器鍵。"""
    src = _Input(stream)
    names = []
    seen = False

    def walk(depth, servers=False):
        nonlocal seen
        if depth > 64:
            raise ValueError
        src.space()
        if src.ch not in (b"{", b"["):
            if src.ch == b'"':
                src.quoted()
            elif src.ch in (b"t", b"f", b"n"):
                src.expect({b"t": b"true", b"f": b"false", b"n": b"null"}[src.ch])
            elif src.ch and src.ch in b"-0123456789":
                while src.ch and src.ch in b"0123456789eE+-.":
                    src.advance()
            else:
                raise ValueError
            return
        obj = src.ch == b"{"
        end = b"}" if obj else b"]"
        src.advance()
        src.space()
        if src.ch != end:
            while True:
                target = False
                if obj:
                    if src.ch != b'"':
                        raise ValueError
                    key = src.quoted(keep=depth == 0 or servers)
                    src.space()
                    src.expect(b":")
                    src.space()
                    target = depth == 0 and key == b"mcpServers"
                    if (servers or target) and src.ch != b"{":
                        raise ValueError
                    if target:
                        if seen:
                            raise ValueError
                        seen = True
                    if servers:
                        names.append(key.decode("utf-8"))
                walk(depth + 1, target)
                src.space()
                if src.ch != b",":
                    break
                src.advance()
                src.space()
        src.expect(end)

    src.space()
    if src.ch != b"{":
        raise ValueError
    walk(0)
    src.space()
    if src.ch:
        raise ValueError
    return names


# 只支援 Codex 標準表頭。字串、註解與跨行陣列內的表頭都不能成為觀察。
_SERVER = re.compile(rb"""(?:mcp_servers|"mcp_servers"|'mcp_servers')\s*\.\s*
                        (?:([A-Za-z0-9_-]+)|"([^"\\]+)"|'([^']+)')\s*""", re.VERBOSE)


def toml_names(stream):
    src = _Input(stream)
    names = []
    depth = 0
    start = True
    while src.ch:
        src.space(b" \t\r")
        if not src.ch:
            break
        if src.ch == b"\n":
            start = True
            src.advance()
            continue
        if src.ch == b"#":
            while src.ch and src.ch != b"\n":
                src.advance()
            continue
        if start and not depth and src.ch == b"[":
            src.advance()
            header = bytearray()
            while src.ch and src.ch not in b"]\r\n":
                if src.ch in (b'"', b"'"):
                    q = src.ch
                    header.extend(q + src.quoted(keep=True) + q)
                else:
                    header.extend(src.ch)
                    src.advance()
                if len(header) > 1024:
                    raise ValueError
            src.expect(b"]")
            if header.startswith(b"["):
                src.expect(b"]")
            src.space(b" \t\r")
            if src.ch and src.ch not in b"#\n":
                raise ValueError
            match = _SERVER.fullmatch(header.strip())
            if match:
                names.append(next(g for g in match.groups() if g).decode("utf-8"))
        elif src.ch in (b'"', b"'"):
            src.quoted(toml=True)
        else:
            if src.ch in b"[{":
                depth += 1
            elif src.ch in b"]}":
                depth -= 1
                if depth < 0:
                    raise ValueError
            src.advance()
        start = False
    if depth:
        raise ValueError
    return names


def selftest():
    from io import BytesIO

    assert toml_names(BytesIO(b'# [mcp_servers.hidden]\n[mcp_servers."one"]\ncommand="demo"')) == ["one"]
    assert json_names(BytesIO(b'{"other":{"mcpServers":{"hidden":{}}},"mcpServers":{"one":{}}}')) == ["one"]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--selftest", action="store_true", required=True)
    parser.parse_args()
    selftest()
    print("mcp_keys selftest OK")
