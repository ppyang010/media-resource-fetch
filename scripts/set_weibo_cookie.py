#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一步写入微博 cookie 并当场验证，免得每次手改 media-fetch.json。

背景：weibo.py 的失败长得太像「搜不到资源」——`check` 只会在 0 条结果时说
「接口通了但没结果，cookie 可能已失效」，容易误判成关键词不对。
这个脚本把「写配置」和「验真身」两步并成一条命令，并用一个必然有结果的
宽泛词（转发）做对照探针，把"cookie 死了"和"这个词真没人发"分开。

用法：
  python set_weibo_cookie.py                      # 交互粘贴整串 cookie
  python set_weibo_cookie.py "SUB=xxx; SUBP=yyy"  # 直接给
  python set_weibo_cookie.py --from-clipboard     # 读系统剪贴板（Windows/macOS/Linux）
  python set_weibo_cookie.py --test               # 只验证现有配置，不写文件
  python set_weibo_cookie.py "..." --dry-run      # 验证但不落盘

粘贴的形态都认：
  SUB=xxx; SUBP=yyy
  SUB=xxx; SUBP=yyy; _T_WM=...; SSOLoginState=...   （整串 Cookie 头，多余的键会被丢掉）
  Cookie: SUB=xxx; SUBP=yyy; ...                    （带前缀也认）

写进 ~/.workbuddy/media-fetch.json 的 weibo_cookie，其它键（quark_cookie 等）原样保留；
旧文件先备份成 media-fetch.json.bak。注意环境变量 WEIBO_COOKIE 优先级更高，
若已设置，脚本会提示并只验证环境变量里的那份。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mplib  # noqa: E402

# 对照组用词：任意时间点都有大量帖子，0 命中即可判定 cookie 失效
CONTROL_WORD = "转发"

PAT_SUB = re.compile(r"(?:^|[;\s])SUB=([^;\s]+)")
PAT_SUBP = re.compile(r"(?:^|[;\s])SUBP=([^;\s]+)")


def mask(cookie: str) -> str:
    sub = PAT_SUB.search(cookie)
    head = (sub.group(1)[:12] + "…") if sub else "…"
    return f"SUB={head}（整串 {len(cookie)} 字符，含 SUBP={'是' if PAT_SUBP.search(cookie) else '否'}）"


def read_clipboard() -> str:
    cmds = []
    if sys.platform == "win32":
        cmds.append(["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"])
    elif sys.platform == "darwin":
        cmds.append(["pbpaste"])
    else:
        cmds += [["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"]]
    for cmd in cmds:
        try:
            out = subprocess.run(cmd, capture_output=True, timeout=15)
            if out.returncode == 0:
                text = out.stdout.decode("utf-8", errors="ignore").strip()
                if text:
                    return text
        except Exception:
            continue
    raise SystemExit("读不到剪贴板，改用直接传参：set_weibo_cookie.py \"SUB=...; SUBP=...\"")


def normalize(raw: str) -> str:
    """从任意形态的粘贴里抽出 SUB/SUBP，拼成最小可用 cookie。"""
    raw = (raw or "").strip().strip('"').strip("'")
    if not raw:
        raise SystemExit("没读到内容，已取消（重跑一次，粘贴后再回车）")
    raw = re.sub(r"^(?:cookie|Cookie)\s*:\s*", "", raw)
    sub = PAT_SUB.search(raw)
    if not sub:
        raise SystemExit(
            "没在输入里找到 SUB=…。\n"
            "取法：浏览器登录 weibo.com → F12 → Application → Cookies → https://weibo.com\n"
            "     复制 Domain 为 .weibo.com 的 SUB 和 SUBP（SUB 是 HttpOnly，"
            "控制台 document.cookie 拿不到）"
        )
    parts = [f"SUB={sub.group(1)}"]
    subp = PAT_SUBP.search(raw)
    if subp:
        parts.append(f"SUBP={subp.group(1)}")
    else:
        print("⚠ 没找到 SUBP，先按只有 SUB 试；若验证失败，把 SUBP 一起复制过来")
    return "; ".join(parts)


def write_config(cookie: str) -> Path:
    path = mplib.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg: dict = {}
    if path.is_file():
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            try:
                cfg = json.loads(raw)
            except Exception as e:
                raise SystemExit(f"现有配置 {path} 不是合法 JSON（{e}），先手工修好再说，不敢覆盖")
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    if not isinstance(cfg, dict):
        raise SystemExit(f"现有配置 {path} 不是 JSON 对象，先手工修好再说")
    cfg["weibo_cookie"] = cookie
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def probe(cookie: str, keyword: str) -> list:
    import weibo  # 延迟导入：只有验证时才需要

    weibo.COOKIE = cookie
    try:
        d = weibo.api("statuses/search", {"q": keyword, "page": 1})
    except SystemExit as e:
        raise SystemExit(f"验证请求失败：{e}")
    return d.get("statuses") or []


def verify(cookie: str, keyword: str) -> bool:
    sts = probe(cookie, keyword)
    if sts:
        print(f"✅ cookie 可用：「{keyword}」返回 {len(sts)} 条")
        first = sts[0]
        print(f"   最新一条 @{(first.get('user') or {}).get('screen_name', '')}")
        return True
    ctrl = probe(cookie, CONTROL_WORD)
    if ctrl:
        print(f"⚠ cookie 有效，但「{keyword}」真的 0 条（对照组「{CONTROL_WORD}」有 {len(ctrl)} 条）")
        print("   → 这是关键词/时效问题，不是 cookie 问题，换个词或等搬运号发帖")
        return True
    print("❌ 连对照组「转发」都 0 条 → cookie 已失效，重新复制 SUB/SUBP")
    return False


def main(argv: list[str]) -> int:
    mplib.setup_stdout()
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0
    args = [a for a in argv[1:] if not a.startswith("--")]
    flags = {a for a in argv[1:] if a.startswith("--")}
    test_only = "--test" in flags
    dry = "--dry-run" in flags
    keyword = "现在就出发"

    env_ck = (os.environ.get("WEIBO_COOKIE") or "").strip()
    if env_ck and not test_only:
        print("⚠ 环境变量 WEIBO_COOKIE 已设置，优先级高于配置文件；写文件不会生效，除非清掉它。")
        print(f"   当前环境变量：{mask(env_ck)}")

    if test_only:
        cfg_ck = str(mplib.load_config().get("weibo_cookie") or "").strip()
        target = env_ck or cfg_ck
        if not target:
            print(f"没有可用 cookie（{mplib.config_path()} 里也没有 weibo_cookie）")
            return 1
        print(f"验证{'环境变量' if env_ck else '配置文件'}里的 cookie：{mask(target)}")
        return 0 if verify(target, keyword) else 1

    if args:
        raw = args[0]
    elif "--from-clipboard" in flags:
        raw = read_clipboard()
        print("已从剪贴板读取")
    else:
        print("把整串 cookie 粘进来（SUB=…; SUBP=…），回车结束：")
        try:
            raw = input("> ")
        except (EOFError, KeyboardInterrupt):
            raise SystemExit("没读到输入，已取消")

    cookie = normalize(raw)
    print(f"解析结果：{mask(cookie)}")
    ok = verify(cookie, keyword)
    if not ok:
        print("未写入配置（验证没通过，不想把废 cookie 留在文件里）")
        return 1
    if dry:
        print("--dry-run：验证通过，但按你要求没有写文件")
        return 0

    path = write_config(cookie)
    print(f"已写入 {path}（旧文件备份为 {path.name}.bak）")
    print("下一步：python weibo.py check")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
