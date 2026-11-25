"""evolve.py 的回归测试：python -m unittest tests/test_evolve.py

只依赖标准库。台账全部落在临时目录里，不碰包内的 evolution/signals.jsonl。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "evolve.py")
PY = sys.executable
STOP_NOTE = "做到一半就停了，用户说继续"
WIN_NOTE = "一轮干净做完，没停没问，验证通过"
HOST_KEYS = (
    "TASK_EXECUTION_HOST", "CLIENT_INFO_PRODUCT_NAME", "WORKBUDDY_PRODUCT_NAME",
    "WORKBUDDY_APP_NAME", "CODEBUDDY_HOST", "CLIENT_INFO_IDE_TYPE", "TERM_PROGRAM",
    "WORKBUDDY_APP_PATH", "ZCODE_ENV", "DSH_HOME",
)


def run(*args, ledger, env=None):
    """跑一次命令行，返回 (退出码, 输出)。宿主标记默认清空，免得本机环境干扰断言。"""
    child = {k: v for k, v in os.environ.items()
             if k not in HOST_KEYS and k != "TASK_EXECUTION_LEDGER"}
    child["TASK_EXECUTION_LEDGER"] = ledger
    child["PYTHONIOENCODING"] = "utf-8"
    child.update(env or {})
    proc = subprocess.run([PY, SCRIPT, *args], capture_output=True, env=child)
    return proc.returncode, (proc.stdout + proc.stderr).decode("utf-8", "replace")


def lines(ledger):
    with open(ledger, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = os.path.join(self._tmp.name, "signals.jsonl")

    def tearDown(self):
        self._tmp.cleanup()

    def log(self, *extra, kind="stop", rule="R1", note=STOP_NOTE, env=None):
        return run("log", "--kind", kind, "--rule", rule, "--note", note, *extra,
                   ledger=self.ledger, env=env)

    def report(self, *extra):
        return run("report", *extra, ledger=self.ledger)

    def test_usage_errors(self):
        cases = (
            ("log", "--kind", "stop", "--rule", "R10", "--note", STOP_NOTE),
            ("log", "--kind", "obstacle", "--rule", "R4", "--subject", "x", "--note", "文件被占用然后好了"),
            ("log", "--kind", "stale", "--rule", "playbook", "--note", "手册里的办法在这个宿主上不管用"),
            ("log", "--kind", "stop", "--rule", "R1", "--note", "太短"),
            ("log", "--kind", "stop", "--rule", "R1", "--subject", "Bad Slug", "--note", STOP_NOTE),
            ("resolve", "--cid", "c-zzzzzz", "--note", "改了流程的出口条件"),
            (),
        )
        for args in cases:
            with self.subTest(args=args):
                code, out = run(*args, ledger=self.ledger)
                self.assertEqual(code, 2, out)
        self.assertFalse(os.path.exists(self.ledger), "用法错误不该留下任何记录")

    def test_obstacle_is_candidate_at_one(self):
        code, out = self.log("--subject", "locked-file", kind="obstacle", rule="r4",
                             note="保存时文件被占用 → 等待后重试通过")
        self.assertEqual(code, 0, out)
        self.assertIn("R4/locked-file", out)
        self.assertIn("已成候选", out)
        self.assertEqual(lines(self.ledger)[0]["rule"], "R4", "小写的规则名要归一成大写")

    def test_threshold_and_dedupe(self):
        self.log()
        code, out = self.report()
        self.assertEqual(code, 0, out)
        self.assertIn("候选 0（复发 0）· 观察中 1", out)

        second = "建完文件就结束了，用户说接着把测试写了"
        self.log(note=second)  # 第二条不同的话：过阈值
        self.log(note=second)  # 同宿主同句：不重复计
        _, out = self.report()
        self.assertIn("候选 1（复发 0）· 观察中 0", out)
        self.assertIn("证据 2/2", out)
        self.assertIn("unknown×2", out)

        self.log(note=second, env={"TASK_EXECUTION_HOST": "trae"})  # 另一个宿主的同一句话：各算一条
        _, out = self.report()
        self.assertIn("证据 3/2", out)
        self.assertIn("trae×1", out)

    def test_resolve_masks_then_recurs(self):
        self.log()
        cid = lines(self.ledger)[0]["cid"]
        code, out = run("resolve", "--cid", cid, "--note", "在借口表里加了那句原话", "--version", "0.2.0",
                        ledger=self.ledger)
        self.assertEqual(code, 0, out)
        _, out = self.report()
        self.assertIn("候选 0（复发 0）· 观察中 0 · 已闭环 1", out)

        code, out = self.log()  # 闭环前的老话原样再出现：算复发，不被去重吞掉
        self.assertEqual(code, 0, out)
        self.assertIn("复发", out)
        _, out = self.report()
        self.assertIn("候选 0（复发 1）· 观察中 0 · 已闭环 0", out)
        self.assertIn("证据 1/2", out)

        code, out = run("show", cid, ledger=self.ledger)
        self.assertEqual(code, 0, out)
        self.assertIn("已遮蔽", out)
        self.assertIn("闭环前", out)
        self.assertIn("0.2.0", out)

    def test_reject_is_shown_under_candidate(self):
        self.log("--subject", "encoding", kind="stale", rule="playbook",
                 note="手册的编码条目在这个宿主上不管用")
        cid = lines(self.ledger)[0]["cid"]
        code, out = run("reject", "--cid", cid, "--note", "G3：加这条正文会超 250 行", ledger=self.ledger)
        self.assertEqual(code, 0, out)
        _, out = run("show", cid, ledger=self.ledger)
        self.assertIn("无效改法", out)
        self.assertIn("G3", out)

    def test_report_writes_backlog_beside_ledger(self):
        self.log("--subject", "locked-file", kind="obstacle", rule="R4", note="文件被占用 → 换个名字写")
        cid = lines(self.ledger)[0]["cid"]
        code, out = self.report()
        self.assertEqual(code, 0, out)
        backlog = os.path.join(os.path.dirname(self.ledger), "backlog.md")
        with open(backlog, encoding="utf-8") as fh:
            self.assertIn(cid, fh.read())
        self.assertFalse(os.path.exists(os.path.join(ROOT, "evolution", "backlog.md")),
                         "台账被指到别处时，生成物不能写进包里")

    def test_host_detection(self):
        self.log(env={"WORKBUDDY_PRODUCT_NAME": "WorkBuddy", "CODEBUDDY_HOST": "codebuddy"})
        self.log(note="问了个本可以自己定的事，用户说你看着办", kind="ask", rule="R3", env={"ZCODE_ENV": "1"})
        self.log(note="又问了一个用默认值就行的事", kind="ask", rule="R3")
        self.assertEqual([rec["host"] for rec in lines(self.ledger)], ["workbuddy", "zcode", "unknown"])

        self.log("--host", "qoder", note=WIN_NOTE, kind="win", rule="other", env={"ZCODE_ENV": "1"})
        self.log(note=WIN_NOTE + "，换个说法", kind="win", rule="other",
                 env={"ZCODE_ENV": "1", "TASK_EXECUTION_HOST": "trae"})
        self.assertEqual([rec["host"] for rec in lines(self.ledger)[3:]], ["qoder", "trae"])

    def test_high_severity_doubles_score(self):
        self.log("--severity", "high", note="做完一半停下，用户直接放弃了这个任务")
        cid = lines(self.ledger)[0]["cid"]
        _, out = run("show", cid, ledger=self.ledger)
        self.assertIn("分 6", out)
        self.assertIn("高严重度", out)

    def test_lock_file_open_retries_transient_permission_error(self):
        """Windows 上创建锁文件的瞬时 PermissionError 必须重试，不能当成台账不可写。"""
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import evolve

        real_open = os.open
        calls = []

        def flaky(path, flags, *args, **kwargs):
            calls.append(path)
            if len(calls) < 3:
                raise PermissionError(13, "sharing violation", path)
            return real_open(path, flags, *args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            ledger = os.path.join(td, "signals.jsonl")
            with mock.patch.object(evolve, "LEDGER", ledger), \
                 mock.patch.object(evolve.os, "name", "nt"), \
                 mock.patch.object(evolve.os, "open", side_effect=flaky):
                fd = evolve._open_lock()
                os.close(fd)
                self.assertEqual(len(calls), 3, "前两次抛 PermissionError，第三次应成功")
                self.assertTrue(os.path.exists(ledger + ".lock"))

    def test_concurrent_append_loses_nothing(self):
        def one(i):
            return self.log("--subject", "s%d" % i, kind="win", rule="other",
                            note="第 %d 轮干净做完，验证通过" % i)[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            codes = list(pool.map(one, range(40)))
        self.assertEqual(codes, [0] * 40)
        recs = lines(self.ledger)
        self.assertEqual(len(recs), 40, "四进程并发追加不能丢行")
        self.assertEqual(len({rec["cid"] for rec in recs}), 40)

    def test_unwritable_ledger_gives_actionable_error(self):
        blocker = os.path.join(self._tmp.name, "not-a-dir")
        with open(blocker, "w") as fh:
            fh.write("x")
        code, out = run("log", "--kind", "stop", "--rule", "R1", "--note", STOP_NOTE,
                        ledger=os.path.join(blocker, "signals.jsonl"))
        self.assertEqual(code, 1, out)
        self.assertIn("台账不可写", out)
        self.assertIn("TASK_EXECUTION_LEDGER", out)


class PackageCase(unittest.TestCase):
    def test_package_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run("check", "--strict", ledger=os.path.join(tmp, "signals.jsonl"))
        self.assertEqual(code, 0, out)
        self.assertIn("0 FAIL · 0 WARN", out)


if __name__ == "__main__":
    unittest.main()
