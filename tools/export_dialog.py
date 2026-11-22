#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 WorkBuddy 的会话记录（.jsonl）导出成可读、可回看的 Markdown。

设计取舍（这是本脚本存在的全部理由）：
    原始 jsonl 里 ~91% 是工具调用参数、工具返回值、思维链、文件快照。
    那些是「助手干活时看的东西」，不是「人和助手说了什么」。
    回看价值集中在 message 里，所以：
      * 用户与助手的文字  → 一字不改，全留
      * 工具调用          → 压成一行摘要（读了哪个文件 / 跑了什么命令 / 成没成）
      * 工具返回值        → 丢弃（原始内容在 evidence 目录里，需要时另有出处）
      * 思维链 reasoning  → 默认丢弃，--with-reasoning 才带（属于过程，不属于对话）

用法示例：
    python tools/export_dialog.py                      # 导出本项目全部会话
    python tools/export_dialog.py --since 2026-11-19    # 只导 11-19 之后
    python tools/export_dialog.py --with-reasoning      # 连思考过程一起导
    python tools/export_dialog.py --gzip                # 额外产出 .md.gz

输出：docs/dialog/dialog-YYYY-MM.md（按月一个文件，跨会话按时间合并）
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))

# 用户消息里混着系统注入块。真正的用户输入在 <user_query> 里。
RE_SYS_BLOCK = re.compile(r"<system-reminder[^>]*>.*?</system-reminder>", re.S)
RE_USER_QUERY = re.compile(r"<user_query>(.*?)</user_query>", re.S)
# 队友消息也以 user 身份进来，要标出来，否则回看时以为是自己说的
RE_TEAMMATE = re.compile(r'<teammate-message[^>]*teammate_id="([^"]+)"[^>]*>(.*?)</teammate-message>', re.S)

# 每个工具摘要时最关心的字段（按优先级取第一个存在的）
TOOL_HINT_KEYS = (
    "file_path", "path", "command", "pattern", "query", "url",
    "description", "prompt", "skill", "recipient", "content",
)


def _ts(ms) -> datetime:
    return datetime.fromtimestamp(int(ms) / 1000.0, TZ)


def _text_of(content) -> str:
    """message.content 可能是 list（分块）或 str。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for blk in content:
        if isinstance(blk, dict) and blk.get("text"):
            parts.append(blk["text"])
    return "\n".join(parts)


def _clean_user(raw: str) -> str:
    """从用户消息里剥出真正的输入。"""
    hits = RE_USER_QUERY.findall(raw)
    if hits:
        return "\n\n".join(h.strip() for h in hits)
    return RE_SYS_BLOCK.sub("", raw).strip()


def _tool_line(name: str, args: str, status: str = "", out_text: str = "") -> str:
    """把一次工具调用压成一行。"""
    detail = ""
    try:
        d = json.loads(args) if isinstance(args, str) else (args or {})
        for k in TOOL_HINT_KEYS:
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                detail = v.strip().replace("\n", " ")
                break
    except Exception:
        detail = str(args)[:80]

    # 路径只留相对项目根的样子，太长就截断
    if len(detail) > 110:
        detail = detail[:107] + "…"

    mark = "✓" if status == "completed" else ("✗" if status else "")
    line = "`[%s]` %s" % (name, detail)
    if mark:
        line += " " + mark
    # 结果很短时才附一句（长的都是噪音）
    short = out_text.strip().replace("\n", " ")
    if short and len(short) <= 100:
        line += " → " + short
    return line


def parse_session(path: str, since: datetime | None, with_reasoning: bool):
    """解析一个 jsonl，返回 [(datetime, kind, payload)]。kind ∈ user/assistant/tool/think。"""
    events = []
    pending_calls = {}   # callId -> (name, args, ts)
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            t = o.get("type")
            ts_raw = o.get("timestamp")
            if not ts_raw:
                continue
            try:
                ts = _ts(ts_raw)
            except Exception:
                continue
            if since and ts < since:
                continue

            if t == "message":
                raw = _text_of(o.get("content"))
                role = o.get("role")
                if role == "user":
                    tm = RE_TEAMMATE.search(raw)
                    if tm:
                        who, body = tm.group(1), tm.group(2).strip()
                        events.append((ts, "teammate", (who, body)))
                        continue
                    txt = _clean_user(raw)
                    if txt:
                        events.append((ts, "user", txt))
                elif role == "assistant":
                    txt = raw.strip()
                    if txt:
                        events.append((ts, "assistant", txt))

            elif t == "reasoning" and with_reasoning:
                blocks = o.get("rawContent") or []
                txt = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict)).strip()
                if txt:
                    events.append((ts, "think", txt))

            elif t == "function_call":
                pending_calls[o.get("callId")] = (o.get("name", "?"), o.get("arguments", ""))
                events.append((ts, "tool_pending", o.get("callId")))

            elif t == "function_call_result":
                cid = o.get("callId")
                name, args = pending_calls.get(cid, (o.get("name", "?"), ""))
                out = o.get("output") or {}
                out_text = out.get("text", "") if isinstance(out, dict) else str(out)
                events.append((ts, "tool", _tool_line(name, args, o.get("status", ""), out_text)))
    return events


def render(events_by_month: dict, out_dir: str, gzip_it: bool, src_bytes: int):
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for month, evs in sorted(events_by_month.items()):
        evs.sort(key=lambda x: x[0])
        buf = []
        buf.append("# 对话留存 · %s\n" % month)
        buf.append("> 自动导出。用户与助手文字全文保留；工具调用压成一行；工具返回值已丢弃。\n")
        cur_day = None
        for ts, kind, payload in evs:
            day = ts.strftime("%Y-%m-%d")
            if day != cur_day:
                cur_day = day
                buf.append("\n---\n\n## %s\n" % day)
            hhmm = ts.strftime("%H:%M")
            if kind == "user":
                buf.append("\n### 🧑 我 · %s\n\n%s\n" % (hhmm, payload))
            elif kind == "assistant":
                buf.append("\n### 🤖 助手 · %s\n\n%s\n" % (hhmm, payload))
            elif kind == "teammate":
                who, body = payload
                buf.append("\n#### ↳ 队友 %s · %s\n\n%s\n" % (who, hhmm, body))
            elif kind == "think":
                buf.append("\n<details><summary>💭 思考 · %s</summary>\n\n%s\n\n</details>\n" % (hhmm, payload))
            elif kind == "tool":
                buf.append("- %s\n" % payload)
            # tool_pending 不渲染，只服务于结果配对

        text = "".join(buf)
        out_path = os.path.join(out_dir, "dialog-%s.md" % month)
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        written.append((out_path, len(text.encode("utf-8"))))

        if gzip_it:
            gz_path = out_path + ".gz"
            with gzip.open(gz_path, "wt", encoding="utf-8") as f:
                f.write(text)
            written.append((gz_path, os.path.getsize(gz_path)))

    total_out = sum(sz for _, sz in written if not _.endswith(".gz"))
    print("原始 jsonl：%.2f MB" % (src_bytes / 1048576.0))
    print("导出 markdown：%.2f MB（压缩率 %.1f%%）"
          % (total_out / 1048576.0, 100.0 * total_out / max(src_bytes, 1)))
    for p, sz in written:
        print("  %-46s %8.1f KB" % (os.path.basename(p), sz / 1024.0))


def main(argv=None):
    ap = argparse.ArgumentParser(description="导出会话记录为可读 Markdown")
    ap.add_argument("--src-dir", default=None,
                    help="jsonl 所在目录；默认自动定位本项目会话目录")
    ap.add_argument("--out-dir", default=None, help="输出目录；默认 <项目>/docs/dialog")
    ap.add_argument("--since", default="", help="只导出该日期之后，如 2026-11-19")
    ap.add_argument("--with-reasoning", action="store_true", help="连思考过程一起导出")
    ap.add_argument("--gzip", action="store_true", help="额外产出 .md.gz")
    args = ap.parse_args(argv)

    project = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    src = args.src_dir or os.path.join(
        os.path.expanduser("~"), ".workbuddy", "projects",
        "d-" + os.path.basename(project).replace("_", "-"))
    if not os.path.isdir(src):
        # 退路：在用户目录下找名字含项目名的会话目录
        base = os.path.join(os.path.expanduser("~"), ".workbuddy", "projects")
        cands = [d for d in glob.glob(os.path.join(base, "*"))
                 if os.path.isdir(d) and os.path.basename(project)[:6] in d]
        if not cands:
            print("找不到会话目录，请用 --src-dir 指定：%s" % src, file=sys.stderr)
            return 2
        src = max(cands, key=os.path.getmtime)

    out_dir = args.out_dir or os.path.join(project, "docs", "dialog")
    since = None
    if args.since:
        since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=TZ)

    files = sorted(glob.glob(os.path.join(src, "*.jsonl")), key=os.path.getmtime)
    if not files:
        print("目录里没有 .jsonl：%s" % src, file=sys.stderr)
        return 2

    by_month = defaultdict(list)
    src_bytes = 0
    for p in files:
        src_bytes += os.path.getsize(p)
        for ts, kind, payload in parse_session(p, since, args.with_reasoning):
            if kind == "tool_pending":
                continue
            by_month[ts.strftime("%Y-%m")].append((ts, kind, payload))

    print("源：%s（%d 个会话）" % (src, len(files)))
    render(by_month, out_dir, args.gzip, src_bytes)
    print("\n输出目录：%s" % out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
