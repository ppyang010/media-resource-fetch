#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从正在运行的 Chrome 里读 cookie（含 HttpOnly），写进 skill 配置。

为什么需要它：微博的 `SUB` 是 HttpOnly，`document.cookie` 读不到；Chrome 127+
之后本地 Cookie 数据库又用 App-Bound 加密，普通权限解不开；文件还被独占锁。
唯一干净的路是问浏览器进程要——Chrome 提供的调试接口返回的是明文。

前提（只需做一次）：
  1. 用日常那个 Chrome 打开  chrome://inspect/#remote-debugging
  2. 勾上「Allow remote debugging for this browser instance」
  3. Chrome 会在 user data dir 写一个 DevToolsActivePort 文件

用法：
  python chrome_cookie.py                        # 列出能看到哪些站点的 cookie
  python chrome_cookie.py --domain weibo         # 预览（值打码）
  python chrome_cookie.py --domain weibo --write # 写入 media-fetch.json
  python chrome_cookie.py --profile "C:\\Users\\me\\.workbuddy\\chrome-cdp"

关于 Chrome 144+ 的一个坑：
  新版调试服务**只开 WebSocket，不提供 /json HTTP 端点**。
  请求 http://127.0.0.1:9222/json/version 会返回 404，容易误判成"没开"。
  正确做法是读 DevToolsActivePort 的两行：端口 + /devtools/browser/<uuid>。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
from pathlib import Path

import mplib

# 域名关键词 → (配置字段, 建议保留的 cookie 键)
TARGETS = {
    "weibo": ("weibo_cookie", ["SUB", "SUBP"]),
    "quark": ("quark_cookie", None),          # None = 全量，夸克端键多且易变
}


# ---------------- 定位 Chrome 的调试信息 ----------------

def default_user_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Google" / "Chrome" / "User Data"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    return Path.home() / ".config" / "google-chrome"


def find_active_port(profile_arg: str | None = None) -> tuple[int, str, Path]:
    """返回 (端口, ws 路径, user data dir)。"""
    if profile_arg:
        base = Path(profile_arg).expanduser()
        # 允许直接给 .../User Data 或 .../User Data/Default
        if base.name.lower() == "default":
            base = base.parent
    else:
        base = default_user_data_dir()

    candidates = [base, base / "Default"]
    for d in candidates:
        f = d / "DevToolsActivePort"
        if f.is_file():
            lines = [x.strip() for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
            if len(lines) >= 2:
                try:
                    return int(lines[0]), lines[1], d
                except ValueError:
                    continue
    raise SystemExit(
        "没找到 DevToolsActivePort，说明 Chrome 还没开远程调试。\n\n"
        "在 Chrome 里做两步：\n"
        "  1. 地址栏输入  chrome://inspect/#remote-debugging\n"
        "  2. 勾上「Allow remote debugging for this browser instance」\n"
        "     页面出现 Server running at: 127.0.0.1:9222 就好了\n\n"
        f"（找过的位置：{', '.join(str(c) for c in candidates)}）"
    )


# ---------------- 最小 WebSocket 客户端（标准库实现） ----------------

def ws_connect(host: str, port: int, path: str, timeout: int = 15) -> tuple:
    s = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\n"
           "Upgrade: websocket\r\nConnection: Upgrade\r\n"
           "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
           % (path, host, port, key))
    s.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            raise SystemExit("WebSocket 握手失败：连接被关闭（调试端口可能已失效）")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    status = head.split(b"\r\n")[0]
    if b"101" not in status:
        raise SystemExit("WebSocket 握手被拒：%s\n"
                         "多半是没勾选允许远程调试，或该端口被别的实例占用。"
                         % status.decode("utf-8", "ignore"))
    return s, rest


class WS:
    def __init__(self, sock: socket.socket, rest: bytes) -> None:
        self.s = sock
        self.buf = rest

    def _need(self, k: int) -> None:
        while len(self.buf) < k:
            d = self.s.recv(65536)
            if not d:
                raise SystemExit("WebSocket 连接中断")
            self.buf += d

    def _frame(self) -> tuple:
        """读一帧，返回 (opcode, payload, fin)。"""
        self._need(2)
        b1, b2 = self.buf[0], self.buf[1]
        fin = bool(b1 & 0x80)
        op = b1 & 0x0F
        ln = b2 & 0x7F
        idx = 2
        if ln == 126:
            self._need(4)
            ln = struct.unpack("!H", self.buf[2:4])[0]
            idx = 4
        elif ln == 127:
            self._need(10)
            ln = struct.unpack("!Q", self.buf[2:10])[0]
            idx = 10
        masked = b2 & 0x80
        mask = b""
        if masked:
            self._need(idx + 4)
            mask = self.buf[idx:idx + 4]
            idx += 4
        self._need(idx + ln)
        data = self.buf[idx:idx + ln]
        self.buf = self.buf[idx + ln:]
        if masked:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        return op, data, fin

    def message(self) -> bytes:
        """读一条完整消息（自动拼接分片）。"""
        op, data, fin = self._frame()
        while not fin:
            _, more, fin = self._frame()
            data += more
        return data

    def send(self, payload: str) -> None:
        data = payload.encode("utf-8")
        n = len(data)
        if n < 126:
            hdr = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        mask = os.urandom(4)
        self.s.sendall(hdr + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def call(self, mid: int, method: str, params: dict | None = None) -> dict:
        self.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            raw = self.message()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") != mid:
                continue          # 事件通知，跳过
            if "error" in msg:
                raise SystemExit("调试接口报错：%s" % json.dumps(msg["error"], ensure_ascii=False))
            return msg.get("result", {})


def fetch_cookies(profile_arg: str | None = None) -> tuple:
    port, path, base = find_active_port(profile_arg)
    sock, rest = ws_connect("127.0.0.1", port, path)
    ws = WS(sock, rest)
    res = ws.call(1, "Storage.getCookies", {})
    return res.get("cookies") or [], port, base


# ---------------- 组装与写入 ----------------

def match(cookies: list, keyword: str) -> list:
    return [c for c in cookies if keyword in (c.get("domain") or "")]


def build(cookies: list, keyword: str) -> tuple:
    """按目标站挑 cookie，返回 (cookie 字符串, 用了哪些键)。"""
    field, keys = TARGETS[keyword]
    hit = match(cookies, keyword)
    if not hit:
        raise SystemExit(f"Chrome 里没有含「{keyword}」的 cookie，是不是没登录？")

    if keys:
        # 同名键可能出现在不同域（.weibo.com / passport.weibo.com），优先主域
        picked = {}
        for name in keys:
            for c in hit:
                if c.get("name") == name:
                    picked[name] = c.get("value") or ""
                    if (c.get("domain") or "").startswith("."):
                        break
        missing = [k for k in keys if not picked.get(k)]
        if missing:
            raise SystemExit("缺少关键 cookie：%s（请确认已登录 %s）" % (", ".join(missing), keyword))
        return "; ".join("%s=%s" % (k, picked[k]) for k in keys), list(keys)

    # 全量模式：同域内去重，按域排序稳定输出
    seen, parts = set(), []
    for c in sorted(hit, key=lambda x: (x.get("domain") or "", x.get("name") or "")):
        sig = (c.get("domain"), c.get("name"))
        if sig in seen:
            continue
        seen.add(sig)
        parts.append("%s=%s" % (c.get("name"), (c.get("value") or "")))
    return "; ".join(parts), ["*"]


def mask(v: str) -> str:
    return v[:8] + "…(%d 字符)" % len(v) if v else "(空)"


def cmd_list(cookies: list) -> int:
    from collections import Counter
    cnt = Counter()
    for c in cookies:
        d = (c.get("domain") or "").lstrip(".")
        cnt[d] += 1
    print("共 %d 条 cookie，按域名统计（前 25）：\n" % len(cookies))
    for d, n in cnt.most_common(25):
        print("  %-34s %d" % (d, n))
    print("\n想拿哪个站：--domain <关键词> [--write]")
    return 0


def main(argv: list[str]) -> int:
    mplib.setup_stdout()

    def arg(name: str, default=None):
        if name in argv:
            i = argv.index(name)
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                return argv[i + 1]
        return default

    profile = arg("--profile")
    domain = arg("--domain")
    write = "--write" in argv

    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0

    cookies, port, base = fetch_cookies(profile)
    print("已连接 Chrome 调试端口 %d（profile: %s）" % (port, base))
    print("读到 %d 条 cookie\n" % len(cookies))

    if not domain:
        return cmd_list(cookies)

    key = domain.lower()
    if key not in TARGETS:
        print("注意：%s 不在内置映射里，只做预览、不会写配置。\n" % domain)
        hit = match(cookies, key)
        for c in hit[:40]:
            print("  %-22s %-18s %s" % (c.get("domain"), c.get("name"), mask(c.get("value") or "")))
        print("\n共 %d 条" % len(hit))
        return 0

    value, keys = build(cookies, key)
    field, _ = TARGETS[key]
    print("取到 %s 的 cookie：%s" % (domain, ", ".join(keys)))
    if keys != ["*"]:
        for part in value.split("; "):
            k, _, v = part.partition("=")
            print("  %-6s %s" % (k, mask(v)))
    print("总长 %d 字符" % len(value))

    if not write:
        print("\n未写入。加 --write 才会落到 %s" % mplib.config_path())
        return 0

    cfg = mplib.load_config()
    old = cfg.get(field) or ""
    cfg[field] = value
    p = mplib.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n已写入 %s 的 %s（原值 %d 字符 → 新值 %d 字符）" % (p, field, len(old), len(value)))

    if key == "weibo":
        print("\n验证中…")
        import subprocess
        r = subprocess.run([mplib.choose_python(), str(mplib.SCRIPTS / "weibo.py"), "check"],
                           capture_output=True, text=True, encoding="utf-8", errors="ignore")
        out = (r.stdout or "").strip() or (r.stderr or "").strip()
        print(out)
        if r.returncode != 0:
            print("验证未通过，cookie 可能不是登录态（游客 cookie 也会下发 SUB）。")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
