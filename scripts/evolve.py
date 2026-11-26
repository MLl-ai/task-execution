#!/usr/bin/env python3
"""task-execution 的进化记账：信号 -> 候选 -> 闭环，外加包体体检。

只做确定性的事：校验、加锁追加、聚合、排序、完整性检查。
「一段经历算不算信号」「一个候选改不改」是判断，留给 agent 与用户，
口径见 references/evolution.md。

用法：
  python scripts/evolve.py log     --kind <kind> --rule <rule> --note "<一句话>"
                                    [--subject <slug>] [--evidence "<原文>"]
                                    [--severity high] [--host <name>]
  python scripts/evolve.py report  [--top N] [--all] [--no-write]
  python scripts/evolve.py show    <cid>
  python scripts/evolve.py resolve <cid> --note "<改了什么>" [--version x.y.z]
  python scripts/evolve.py reject  <cid> --note "<哪道门拒了什么>"
  python scripts/evolve.py check   [--strict]

退出码：0 通过 / 1 检出问题或写入失败 / 2 用法错误。

只依赖 Python 3.10+ 标准库。台账默认在 evolution/signals.jsonl；
技能包只读时，用环境变量 TASK_EXECUTION_LEDGER 指到可写路径。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import OrderedDict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVO_DIR = os.path.join(ROOT, "evolution")
LEDGER = os.environ.get("TASK_EXECUTION_LEDGER") or os.path.join(EVO_DIR, "signals.jsonl")
LOCK_WAIT = 10  # 等锁上限（秒）
NOTE_MIN, NOTE_MAX, EVID_MAX = 8, 500, 300
BODY_SOFT, BODY_HARD, DESC_SOFT, DESC_HARD = 250, 500, 200, 1024

# kind: (权重, 成候选所需的不同证据条数, 是否必须给 --subject)
SIGNALS = {
    "stop": (3, 2, False),
    "ask": (2, 2, False),
    "unverified": (3, 2, False),
    "overreach": (3, 2, False),
    "obstacle": (2, 1, True),
    "stale": (3, 1, True),
    "correction": (2, 2, False),
    "win": (1, 3, False),
}
RULES = tuple("R%d" % i for i in range(1, 10)) + ("playbook", "report", "adapt", "other")
OPS = ("signal", "resolve", "reject")
HOST_ENV_KEYS = (
    "TASK_EXECUTION_HOST",
    "CLIENT_INFO_PRODUCT_NAME",
    "WORKBUDDY_PRODUCT_NAME",
    "WORKBUDDY_APP_NAME",
    "CODEBUDDY_HOST",
    "CLIENT_INFO_IDE_TYPE",
    "TERM_PROGRAM",
)
# 顺序有意义：WorkBuddy 内核同时设 WORKBUDDY_* 与 CODEBUDDY_*，必须先认前者
HOST_NEEDLES = (
    ("workbuddy", "workbuddy"),
    ("codebuddy", "codebuddy"),
    ("trae", "trae"),
    ("qoder", "qoder"),
    ("deepseek", "dsh"),
    ("dsh", "dsh"),
    ("zcode", "zcode"),
    ("claude", "claude-code"),
    ("codex", "codex"),
    ("cursor", "cursor"),
    ("windsurf", "windsurf"),
    ("cline", "cline"),
)
HOST_FALLBACKS = (
    ("WORKBUDDY_APP_PATH", "workbuddy"),
    ("ZCODE_ENV", "zcode"),
    ("DSH_HOME", "dsh"),
)
NAME_RE = re.compile("^[a-z0-9]+(-[a-z0-9]+)*$")
SUBJECT_RE = re.compile("^[a-z0-9][a-z0-9-]{0,39}$")
CID_RE = re.compile("^c-[0-9a-f]{6}$")
PLACEHOLDER_RE = re.compile("(?<![A-Za-z])(?:TODO|TBD|待补|xxx)(?![A-Za-z])")
REF_RE = re.compile("(?<![A-Za-z0-9_./-])((?:references|scripts)/[A-Za-z0-9_.-]+)")
ABS_RE = re.compile("(?<![A-Za-z])[A-Za-z]:[" + chr(92) * 2 + "/](?!/)")
VERSION_RE = re.compile("^#{2,3}[ ]*\\[?v?([0-9]+[.][0-9]+[.][0-9]+)\\]?(?![0-9])", re.M)
LF = chr(10)


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _squash(text):
    return " ".join((text or "").split())


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------- 宿主 ----------

def _host_slug(raw):
    text = (raw or "").strip().lower()
    if not text:
        return ""
    for needle, name in HOST_NEEDLES:
        if needle in text:
            return name
    slug = re.sub("[^a-z0-9]+", "-", text).strip("-")[:16]
    return slug


def detect_host():
    """尽力识别当前宿主。只用来标注证据来源，不参与任何阈值判定。"""
    for key in HOST_ENV_KEYS:
        name = _host_slug(os.environ.get(key, ""))
        if name:
            return name
    for key, name in HOST_FALLBACKS:
        if os.environ.get(key):
            return name
    return "unknown"


# ---------- 台账 ----------

def _open_lock():
    """打开锁文件。Windows 上多进程首次创建时偶发 PermissionError（sharing violation），
    与下面 _lock 共用同一重试窗口：瞬时冲突不是「台账不可写」。"""
    path = LEDGER + ".lock"
    deadline = time.time() + LOCK_WAIT
    while True:
        try:
            return os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except PermissionError:
            if os.name != "nt" or time.time() >= deadline:
                raise
            time.sleep(0.002)


def _lock(fd):
    if os.name != "nt":
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    import msvcrt
    deadline = time.time() + LOCK_WAIT
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # 从当前位置（0）锁 1 个字节
            return
        except OSError:
            if time.time() > deadline:
                raise
            time.sleep(0.002)


def _unlock(fd):
    if os.name != "nt":
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    import msvcrt
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def append(rec):
    """串行追加。多个宿主共用一份台账时，Windows 的追加写不是原子操作，不过锁会丢行。"""
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    lock_fd = _open_lock()
    try:
        _lock(lock_fd)
        try:
            with open(LEDGER, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + LF)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            _unlock(lock_fd)
    finally:
        os.close(lock_fd)


def _write_fail(exc):
    print("台账不可写：%s（%s）。技能包只读时，把环境变量 TASK_EXECUTION_LEDGER 指到可写路径，"
          "或把这条信号写进收工汇报的「需要你知道」。" % (LEDGER, exc.strerror or exc), file=sys.stderr)
    return 1


def load():
    """按文件顺序读台账。坏行单独收集，不让一行坏数据废掉整本账。"""
    recs, bad = [], []
    if not os.path.exists(LEDGER):
        return recs, bad
    with open(LEDGER, encoding="utf-8") as fh:
        for no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                rec = None
            if isinstance(rec, dict) and rec.get("op") in OPS and isinstance(rec.get("cid"), str):
                recs.append(rec)
            else:
                bad.append(no)
    return recs, bad


def cid_of(kind, rule, subject):
    raw = "%s|%s|%s" % (kind, rule, subject)
    return "c-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]


def aggregate(recs):
    """按文件顺序重放台账。resolve 只遮蔽它之前的证据：闭环之后同一句话再出现，算复发。"""
    cands = OrderedDict()
    for rec in recs:
        cid = rec["cid"]
        c = cands.get(cid)
        if c is None:
            c = cands[cid] = {"cid": cid, "kind": rec.get("kind", "?"), "rule": rec.get("rule", "?"),
                              "subject": rec.get("subject", "?"), "ev": [], "cut": 0, "seen": set(),
                              "resolves": [], "rejects": []}
        if rec["op"] == "resolve":
            c["cut"] = len(c["ev"])
            c["seen"] = set()  # 新的一段：闭环前的老话再出现，是新证据
            c["resolves"].append(rec)
        elif rec["op"] == "reject":
            c["rejects"].append(rec)
        else:
            folded = "".join(ch for ch in rec.get("note", "").lower() if ch.isalnum())
            key = (rec.get("host", ""), folded)
            if key in c["seen"]:
                continue  # 同一宿主同一句话记十次，只算一条证据
            c["seen"].add(key)
            c["ev"].append(rec)
    for c in cands.values():
        c["live"] = c["ev"][c["cut"]:]
    return cands


def _need(c):
    return SIGNALS.get(c["kind"], (0, 1, False))[1]


def _score(c):
    hot = any(e.get("severity") == 2 for e in c["live"])
    return SIGNALS.get(c["kind"], (0, 1, False))[0] * len(c["live"]) * (2 if hot else 1)


def _status(c):
    if not c["live"]:
        return "已闭环"
    if c["cut"]:
        return "复发"  # 闭环之后又出现新证据：上一次的改法没解决问题
    return "候选" if len(c["live"]) >= _need(c) else "观察中"


def _last(c):
    tail = c["live"] or c["resolves"]
    return tail[-1].get("ts", "") if tail else ""


def _hosts(c):
    counts = {}
    for e in c["live"]:
        host = e.get("host") or "unknown"
        counts[host] = counts.get(host, 0) + 1
    pairs = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return " · ".join("%s×%d" % kv for kv in pairs)


def _groups(cands):
    open_, watching, closed = [], [], []
    for c in cands.values():
        status = _status(c)
        (watching if status == "观察中" else closed if status == "已闭环" else open_).append(c)
    for group in (open_, watching, closed):
        group.sort(key=_last, reverse=True)
    open_.sort(key=_score, reverse=True)  # 稳定排序：同分保持时间倒序
    open_.sort(key=lambda c: _status(c) != "复发")  # 改过的问题又犯，比新候选更急
    return open_, watching, closed


def _headline(c):
    return "%s  %s  %s  %s/%s  证据 %d/%d  分 %d  %s  最近 %s" % (
        _status(c), c["cid"], c["kind"], c["rule"], c["subject"], len(c["live"]), _need(c),
        _score(c), _hosts(c) or "-", _last(c)[:16])


def _evidence_lines(c):
    out = []
    for i, e in enumerate(c["ev"]):
        line = "- [%s %s%s] %s" % (e.get("ts", "")[:16], e.get("host") or "unknown",
                                   " 高严重度" if e.get("severity") == 2 else "", e.get("note", ""))
        if i < c["cut"]:
            line += "（闭环前，已遮蔽）"
        if e.get("evidence"):
            line += " ｜ 原文：" + e["evidence"]
        out.append(line)
    return out


def _render(cands, total, distinct):
    open_, watching, closed = _groups(cands)
    out = ["# 进化候选（生成物，不要手改）", "",
           "> 由 scripts/evolve.py report 生成于 %s。信号 %d 条，去重后 %d 条。" % (now(), total, distinct),
           "> 怎么读、怎么采纳：references/evolution.md。", ""]
    for title, group in (("候选与复发", open_), ("观察中（未过阈值）", watching), ("已闭环", closed)):
        out += ["## %s · %d" % (title, len(group)), ""]
        if not group:
            out += ["无", ""]
        for c in group:
            out += ["### " + _headline(c), ""] + _evidence_lines(c)
            for r in c["resolves"]:
                tail = "（版本 %s）" % r["version"] if r.get("version") else ""
                out.append("- 闭环 [%s %s] %s%s" % (r.get("ts", "")[:16], r.get("host") or "unknown",
                                                    r.get("note", ""), tail))
            for r in c["rejects"]:
                out.append("- 无效改法 [%s %s] %s" % (r.get("ts", "")[:16], r.get("host") or "unknown",
                                                     r.get("note", "")))
            out.append("")
    return LF.join(out) + LF


# ---------- 命令 ----------

def _usage(message):
    print("用法错误：" + message, file=sys.stderr)
    return 2


def _check_cid_note(cid, note):
    if not CID_RE.fullmatch(cid or ""):
        return _usage("--cid 形如 c-3f9a1c；准确 id 以 report 的输出为准")
    if len(_squash(note)) < NOTE_MIN:
        return _usage("--note 至少 %d 个字符，写清依据" % NOTE_MIN)
    return 0


def cmd_log(args):
    if args.kind == "reject":
        return _usage("记无效改法用 reject 子命令：evolve.py reject <cid> --note ...")
    _, need, needs_subject = SIGNALS[args.kind]
    rule = (args.rule or "").strip()
    if re.fullmatch("[rR][0-9]", rule):
        rule = rule.upper()
    elif rule:
        rule = rule.lower()
    if rule not in RULES:
        return _usage("--rule 要是 %s 之一" % " / ".join(RULES))
    subject = (args.subject or "").strip()
    if needs_subject and not subject:
        return _usage("--kind %s 必须给 --subject：现象的短标识，如 locked-file" % args.kind)
    subject = subject or "general"
    if not SUBJECT_RE.fullmatch(subject):
        return _usage("--subject 只能用小写字母、数字、连字符，不超过 40 个字符：%r" % subject)
    note = _squash(args.note)
    if not NOTE_MIN <= len(note) <= NOTE_MAX:
        return _usage("--note 要在 %d~%d 个字符之间" % (NOTE_MIN, NOTE_MAX))
    if args.kind == "obstacle" and "→" not in note and "->" not in note:
        return _usage("--kind obstacle 的 --note 要写成「<现象> → <什么办法过了>」：后半段才是候选的原料")
    cid = cid_of(args.kind, rule, subject)
    rec = {"op": "signal", "ts": now(), "host": (args.host or "").strip() or detect_host(),
           "kind": args.kind, "rule": rule, "subject": subject, "cid": cid, "note": note,
           "evidence": _squash(args.evidence)[:EVID_MAX], "severity": 2 if args.severity == "high" else 1}
    try:
        append(rec)
    except OSError as exc:
        return _write_fail(exc)
    recs, _ = load()
    c = aggregate(recs).get(cid)
    live = len(c["live"]) if c else 0
    if c and c["cut"]:
        state = "复发：闭环之后又出现，用户要复盘时提出"
    elif live >= need:
        state = "已成候选，用户要复盘时提出"
    else:
        state = "观察中 %d/%d" % (live, need)
    print("已记 %s %s/%s → %s（%s）" % (args.kind, rule, subject, cid, state))
    return 0


def cmd_report(args):
    recs, bad = load()
    cands = aggregate(recs)
    open_, watching, closed = _groups(cands)
    total = sum(1 for r in recs if r["op"] == "signal")
    distinct = sum(len(c["ev"]) for c in cands.values())
    again = sum(1 for c in open_ if _status(c) == "复发")
    print("信号 %d 条 · 去重后 %d 条 · 候选 %d（复发 %d）· 观察中 %d · 已闭环 %d%s" % (
        total, distinct, len(open_) - again, again, len(watching), len(closed),
        " · 坏行 %d" % len(bad) if bad else ""))
    shown = open_ + watching + closed if args.all else open_[:args.top]
    for c in shown:
        print(_headline(c))
    if shown:
        print("逐条证据：evolve.py show <cid>；采纳流程见 references/evolution.md")
    if recs and not args.no_write:  # 生成物跟着台账走：台账被指到别处时不写进包里
        try:
            with open(os.path.join(os.path.dirname(LEDGER), "backlog.md"), "w", encoding="utf-8", newline=LF) as fh:
                fh.write(_render(cands, total, distinct))
        except OSError as exc:
            print("backlog.md 未写入：%s（不影响上面的输出）" % (exc.strerror or exc), file=sys.stderr)
    return 1 if bad else 0


def cmd_show(args):
    cid = (args.cid or "").strip()
    recs, _ = load()
    c = aggregate(recs).get(cid)
    if c is None:
        return _usage("台账里没有候选 %s；准确 id 以 report 的输出为准" % cid)
    print(_headline(c))
    for line in _evidence_lines(c):
        print(line)
    for r in c["resolves"]:
        tail = "（版本 %s）" % r["version"] if r.get("version") else ""
        print("闭环 [%s %s] %s%s" % (r.get("ts", "")[:16], r.get("host") or "unknown", r.get("note", ""), tail))
    for r in c["rejects"]:
        print("无效改法 [%s %s] %s" % (r.get("ts", "")[:16], r.get("host") or "unknown", r.get("note", "")))
    return 0


def _book(op, args):
    err = _check_cid_note(args.cid, args.note)
    if err:
        return err
    recs, _ = load()
    if not any(r["op"] == "signal" and r["cid"] == args.cid for r in recs):
        return _usage("台账里没有候选 %s；准确 id 以 report 的输出为准" % args.cid)
    rec = {"op": op, "ts": now(), "host": detect_host(), "cid": args.cid, "note": _squash(args.note)}
    if op == "resolve":
        rec["version"] = (args.version or "").strip()
    try:
        append(rec)
    except OSError as exc:
        return _write_fail(exc)
    print("已记 %s %s" % ("闭环" if op == "resolve" else "无效改法", args.cid))
    return 0


def cmd_resolve(args):
    return _book("resolve", args)


def cmd_reject(args):
    return _book("reject", args)


def _frontmatter(text):
    """只取 name / version / description 三个键；其余字段属于宿主或路由器，这里不解释。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, 0
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
    if not end:
        return {}, 0
    fm = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if sep and key.strip() in ("name", "version", "description"):
            fm[key.strip()] = value.strip().strip(chr(34)).strip("'")
    return fm, end + 1


def _md_files():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "evolution")]
        for name in sorted(files):
            if name.endswith(".md"):
                yield os.path.join(base, name)


def cmd_check(args):
    fails, warns = [], []

    def fail(message):
        fails.append(message)

    def warn(message):
        warns.append(message)

    try:
        text = _read(os.path.join(ROOT, "SKILL.md"))
    except OSError as exc:
        print("FAIL  读不到 SKILL.md：%s" % (exc.strerror or exc))
        return 1
    fm, start = _frontmatter(text)
    if not fm:
        fail("SKILL.md 没有 YAML frontmatter")
    name, version, desc = fm.get("name", ""), fm.get("version", ""), fm.get("description", "")
    if not NAME_RE.fullmatch(name) or len(name) > 64:
        fail("name「%s」不合规：小写字母数字与连字符，不超过 64 字符" % name)
    if name != os.path.basename(ROOT):
        fail("name「%s」与目录名「%s」不一致" % (name, os.path.basename(ROOT)))
    if len(desc) > DESC_HARD:
        fail("description %d 字，超过硬上限 %d" % (len(desc), DESC_HARD))
    elif len(desc) > DESC_SOFT:
        warn("description %d 字，超过目标值 %d（宿主清单会截断长描述）" % (len(desc), DESC_SOFT))
    lines = text.splitlines()[start:]
    filled = [line for line in lines if line.strip()]
    if len(filled) > BODY_HARD:
        fail("正文 %d 个非空行，超过硬上限 %d：按使用场景拆进 references/" % (len(filled), BODY_HARD))
    elif len(filled) > BODY_SOFT:
        warn("正文 %d 个非空行，超过目标值 %d：每次激活都要付这段上下文" % (len(filled), BODY_SOFT))
    for no, line in enumerate(lines, start + 1):
        if PLACEHOLDER_RE.search(line):
            warn("SKILL.md:%d 有占位符" % no)
    refs = set()
    for path in _md_files():
        try:
            body = _read(path)
        except OSError as exc:
            fail("读不到 %s：%s" % (os.path.relpath(path, ROOT), exc.strerror or exc))
            continue
        refs.update(REF_RE.findall(body))
        if ABS_RE.search(body):
            warn("%s 写死了本机绝对路径，换机器即失效" % os.path.relpath(path, ROOT).replace(chr(92), "/"))
    for token in sorted(refs):
        if not os.path.exists(os.path.join(ROOT, token)):
            fail("文档引用的文件不存在：%s" % token)
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
        if "SKILL.md" in files and base != ROOT:
            warn("%s 是嵌套的 SKILL.md：递归扫描的宿主会把它列成另一个技能" % os.path.relpath(base, ROOT))
    try:
        top = VERSION_RE.findall(_read(os.path.join(ROOT, "CHANGELOG.md")))[0]
    except (OSError, IndexError):
        top = ""
    if not top:
        fail("CHANGELOG.md 缺失或没有版本标题（形如「## 0.1.0」）")
    elif top != version:
        fail("版本号对不上：SKILL.md 是 %s，CHANGELOG 最新是 %s" % (version, top))
    recs, bad = load()
    if bad:
        fail("台账 %s 有 %d 个坏行（行号 %s 等）" % (
            os.path.relpath(LEDGER, ROOT).replace(chr(92), "/") if LEDGER.startswith(ROOT) else LEDGER,
            len(bad), "、".join(str(no) for no in bad[:5])))
    known = {r["cid"] for r in recs if r["op"] == "signal"}
    dangling = sorted({r["cid"] for r in recs if r["op"] != "signal" and r["cid"] not in known})
    if dangling:
        fail("闭环 / 无效记录指向不存在的候选：%s" % "、".join(dangling))
    for message in fails:
        print("FAIL  " + message)
    for message in warns:
        print("WARN  " + message)
    print("体检：%d FAIL · %d WARN" % (len(fails), len(warns)))
    return 1 if fails or (args.strict and warns) else 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # 宿主管道不是 UTF-8 时不要因为一个字符崩掉
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(
        prog="evolve.py", description="task-execution 的进化记账与包体体检",
        epilog="退出码：0 通过 / 1 检出问题或写入失败 / 2 用法错误")
    sub = ap.add_subparsers(dest="cmd", metavar="<command>")
    p = sub.add_parser("log", help="记一条信号（加锁追加，输出一行）")
    p.add_argument("--kind", required=True, choices=sorted(SIGNALS))
    p.add_argument("--rule", help="R1~R9 之一，或 playbook / report / adapt / other")
    p.add_argument("--note", required=True, help="一句话：发生了什么；obstacle 写成「现象 → 办法」")
    p.add_argument("--subject", help="现象的短标识：小写字母、数字、连字符")
    p.add_argument("--evidence", help="原文片段：报错、用户原话")
    p.add_argument("--severity", choices=("normal", "high"), default="normal", help="high：用户放弃或因此返工")
    p.add_argument("--host", help="默认从环境自动识别")
    p.set_defaults(fn=cmd_log)
    p = sub.add_parser("report", help="聚合成候选：打印概要，写 evolution/backlog.md")
    p.add_argument("--top", type=int, default=5, help="最多打印几条候选，默认 5")
    p.add_argument("--all", action="store_true", help="连观察中、已闭环一起打印")
    p.add_argument("--no-write", action="store_true", help="只打印，不写 backlog.md")
    p.set_defaults(fn=cmd_report)
    p = sub.add_parser("show", help="一个候选的全部证据与闭环记录")
    p.add_argument("cid")
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser("resolve", help="闭环一个候选（追加记录；之后再出现新证据会标成复发）")
    p.add_argument("--cid", required=True)
    p.add_argument("--note", required=True, help="改了什么，或为什么不改")
    p.add_argument("--version", help="改动落在哪个版本")
    p.set_defaults(fn=cmd_resolve)
    p = sub.add_parser("reject", help="记一条被门禁拒绝的改法，避免下次再试")
    p.add_argument("--cid", required=True)
    p.add_argument("--note", required=True, help="哪道门、拒了什么")
    p.set_defaults(fn=cmd_reject)
    p = sub.add_parser("check", help="包体体检：frontmatter、篇幅、断链、版本、台账")
    p.add_argument("--strict", action="store_true", help="WARN 也算不通过（采纳前用）")
    p.set_defaults(fn=cmd_check)
    args = ap.parse_args(argv)
    fn = getattr(args, "fn", None)
    if fn is None:
        ap.print_help()
        return 2
    return fn(args)


if __name__ == "__main__":
    sys.exit(main())
