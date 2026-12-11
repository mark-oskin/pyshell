"""End-to-end tests: real pyshell processes, scripts and an interactive pty.

Script tests run ``python -m pyshell --no-rc script.psh`` in a temporary
directory (the entry point a user hits) and check stdout/stderr/files.
Job-control tests drive an interactive pyshell on a pseudo-terminal under a
tiny job-control parent, so a Ctrl-Z that wrongly reached pyshell itself is
observable (the parent reports the suspension). Every test has hard
timeouts and kills whatever it started.
"""

import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

PY = sys.executable
POSIX = os.name == "posix"


def _run_psh(script: str, cwd: str, timeout: float = 30) -> tuple[str, str, int]:
    """Run a pyshell script file in cwd; return (stdout, stderr, returncode)."""
    path = os.path.join(cwd, "t.psh")
    with open(path, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(script).lstrip("\n"))
    env = dict(os.environ, HOME=cwd)
    r = subprocess.run(
        [PY, "-m", "pyshell", "--no-rc", path],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    return r.stdout, r.stderr, r.returncode


def _write_exec(path: str, content: str, mode: int = 0o755) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(path, mode)


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(POSIX, "POSIX shell semantics")
class TestScriptEndToEnd(unittest.TestCase):
    """Command-execution fixes, checked through a real script run."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = os.path.realpath(self._tmp.name)
        # ./errout prints OUT on stdout and ERR on stderr.
        _write_exec(os.path.join(self.d, "errout"), "#!/bin/sh\necho OUT\necho ERR >&2\n")

    def tearDown(self):
        for root, dirs, _files in os.walk(self.d):
            for name in dirs:
                try:
                    os.chmod(os.path.join(root, name), 0o755)
                except OSError:
                    pass
        self._tmp.cleanup()

    def p(self, name: str) -> str:
        return os.path.join(self.d, name)

    # --- stderr redirects in pipeline stages (external and builtin) -------

    def test_external_stage_stderr_redirects_honored(self):
        """Regression: a stage with a stdout redirect, or any stage inside
        $( ), ignored its own 2>/dev/null and 2>&1 (stderr leaked to the
        terminal)."""
        out, err, _ = _run_psh(
            """
            echo x | ./errout > o1 2>&1
            echo x | ./errout > o2 2>/dev/null
            echo "[$(echo q | ./errout 2>&1)]"
            echo "[$(./errout 2>/dev/null | cat)]"
            """,
            self.d,
        )
        self.assertEqual(_read(self.p("o1")), "OUT\nERR\n")
        self.assertEqual(_read(self.p("o2")), "OUT\n")
        self.assertIn("[OUT\nERR]", out)
        self.assertIn("[OUT]", out)
        self.assertNotIn("ERR", err)

    def test_builtin_stage_stderr_redirects_honored(self):
        """Regression: builtin stages ran without their redirects, so
        `type x 2>/dev/null | cat` still printed the error."""
        out, err, _ = _run_psh(
            """
            type nosuch_cmd_q 2>/dev/null | cat
            type nosuch_cmd_q 2>&1 | cat
            type nosuch_cmd_q > o3 2>&1 | cat
            """,
            self.d,
        )
        self.assertNotIn("nosuch_cmd_q", err)
        self.assertEqual(out.count("nosuch_cmd_q: not found"), 1)
        self.assertIn("nosuch_cmd_q: not found", _read(self.p("o3")))

    def test_pipeline_redirect_paths_are_expanded(self):
        """Pipeline stage redirect targets get $VAR expansion (they were
        opened literally as '$D/f1')."""
        os.mkdir(self.p("sub"))
        _out, err, _ = _run_psh(
            """
            D = "sub"
            echo hi | cat > $D/f1
            """,
            self.d,
        )
        self.assertEqual(err, "")
        self.assertEqual(_read(self.p("sub/f1")), "hi\n")

    # --- 2>&1 ordering ---------------------------------------------------

    def test_dup_ordering_edge_cases(self):
        """bash fd semantics: `2>e 2>&1 >o` sends stderr to the original
        stdout (not e); `>a 2>&1 >b` sends stderr to a; and the classic
        `cmd 2>&1 >/dev/null | grep` pipes only stderr."""
        out, err, _ = _run_psh(
            """
            ./errout 2>e1 2>&1 >o4
            ./errout >ra 2>&1 >rb
            ./errout 2>&1 >/dev/null | sed 's/^/piped:/'
            """,
            self.d,
        )
        self.assertEqual(_read(self.p("e1")), "")
        self.assertEqual(_read(self.p("o4")), "OUT\n")
        self.assertEqual(_read(self.p("ra")), "ERR\n")
        self.assertEqual(_read(self.p("rb")), "OUT\n")
        self.assertIn("piped:ERR", out)
        self.assertNotIn("piped:OUT", out)
        self.assertEqual(out.count("ERR"), 2)  # case 1 (original stdout) + piped
        self.assertNotIn("ERR", err)

    # --- exec failures ----------------------------------------------------

    def test_script_without_shebang_runs_via_sh(self):
        """Regression: an executable without #! raised 'Exec format error'
        (rc 1); bash runs it with /bin/sh — foreground, pipeline, background."""
        _write_exec(self.p("nosheb"), "echo noshebang-ran $1\n")
        out, err, _ = _run_psh(
            """
            ./nosheb one; echo rc=$?
            ./nosheb two | cat; echo rc=$?
            ./nosheb three > bgout &
            fg
            cat bgout
            """,
            self.d,
        )
        self.assertIn("noshebang-ran one\nrc=0", out)
        self.assertIn("noshebang-ran two\nrc=0", out)
        self.assertIn("noshebang-ran three", out)
        self.assertNotIn("Exec format error", err)

    def test_binary_and_non_executable_report_126(self):
        with open(self.p("bin1"), "wb") as f:
            f.write(b"\x00\x01\x02garbage\n")
        os.chmod(self.p("bin1"), 0o755)
        _write_exec(self.p("ne"), "echo hi\n", mode=0o644)
        out, err, _ = _run_psh(
            """
            ./bin1; echo rc=$?
            ./ne | cat; echo rc=$?
            echo x | ./ne; echo rc=$?
            """,
            self.d,
        )
        self.assertIn("cannot execute binary file", err)
        # A pipeline's status is its last stage's; ./ne fails alone (126).
        self.assertEqual(re.findall(r"rc=(\d+)", out), ["126", "0", "126"])
        self.assertIn("permission denied: ./ne", err)
        self.assertNotIn("Errno", err)

    def test_directory_as_command_is_126(self):
        os.mkdir(self.p("adir"))
        out, err, _ = _run_psh("./adir; echo rc=$?\n./adir | cat; echo rc=$?\n", self.d)
        self.assertEqual(re.findall(r"rc=(\d+)", out), ["126", "0"])
        self.assertIn("pyshell: ./adir: is a directory", err)

    # --- pipelines keep running past a failed stage ----------------------

    def test_failed_nonlast_stage_does_not_abort_pipeline(self):
        """Regression: a shell-level failure (127, redirect open) in a
        non-last stage aborted the pipeline; bash runs the rest with EOF
        input and reports the last stage's status."""
        out, err, _ = _run_psh(
            """
            ./nosuch_q | wc -l; echo rc=$?
            cat < nosuch_file | wc -l; echo rc=$?
            echo a | ./nosuch_q | wc -l; echo rc=$?
            echo a | ./nosuch_q; echo rc=$?
            """,
            self.d,
        )
        counts = [line.strip() for line in out.splitlines() if not line.startswith("rc=")]
        self.assertEqual(counts, ["0", "0", "0"])
        self.assertEqual(re.findall(r"rc=(\d+)", out), ["0", "0", "0", "127"])
        self.assertIn("command not found: ./nosuch_q", err)

    # --- background pipelines: no orphans, bash-style notices ---------------

    def test_failed_background_stage_leaves_no_orphan(self):
        """Regression: `yes | cat > /bad/path &` left `yes` running,
        untracked, with a leaked pipe. The started stages now form a job
        that finishes (SIGPIPE) and is reported."""
        _write_exec(self.p("ne"), "echo hi\n", mode=0o644)
        marker = f"orphanmark{os.getpid()}x{int(time.time() * 1000)}"
        try:
            out, err, _ = _run_psh(
                f"""
                yes {marker} | cat > /nonexistent_dir_q/x &
                echo rc=$?
                yes {marker} | ./ne &
                echo rc=$?
                import time, subprocess; time.sleep(1.5)
                print("ALIVE", subprocess.run(["pgrep", "-f", "{marker}"], capture_output=True).returncode)
                true
                """,
                self.d,
            )
        finally:
            _pkill(marker)
        self.assertEqual(re.findall(r"rc=(\d+)", out), ["1", "126"])
        if shutil.which("pgrep"):
            self.assertIn("ALIVE 1", out)  # pgrep found no surviving producer
        # Both launches became jobs (announced, then reported finished).
        self.assertRegex(err, rf"Exit 1\s+yes {marker} \| cat > /nonexistent_dir_q/x")
        self.assertRegex(err, rf"Exit 126\s+yes {marker} \| \./ne")

    def test_job_notices_use_last_stage_and_typed_text(self):
        """bash: a pipeline job's status is its last stage's (`yes | head`
        is Done, not Terminated by yes's SIGPIPE), nonzero exits read
        `Exit N`, the command shows as typed (`a | b`, no resolved paths),
        and job numbers restart at 1 when the list empties."""
        out, err, _ = _run_psh(
            """
            yes | head -1 > /dev/null &
            import time; time.sleep(1.0)
            true
            sh -c 'exit 3' | sh -c 'exit 4' &
            time.sleep(1.0)
            true
            sleep 0.1 &
            time.sleep(1.0)
            true
            """,
            self.d,
        )
        self.assertRegex(err, r"\[1\]\s+Done\s+yes \| head -1 > /dev/null")
        self.assertRegex(err, r"\[1\]\s+Exit 4\s+sh -c 'exit 3' \| sh -c 'exit 4'")
        self.assertRegex(err, r"\[1\]\s+Done\s+sleep 0\.1")
        self.assertNotIn("[2]", err)
        self.assertNotIn("Terminated", err)
        self.assertNotIn("/bin/sleep", err)

    # --- kill ---------------------------------------------------------------

    def test_kill_signal_options(self):
        """kill -s SIG / -n N deliver that signal; an invalid spec reports
        and sends nothing (it used to fall through and send SIGTERM)."""
        out, err, _ = _run_psh(
            """
            sh -c 'trap "echo got-HUP; exit 0" HUP; trap "echo got-TERM; exit 0" TERM; while :; do sleep 0.05; done' > kout &
            import time; time.sleep(0.6)
            kill -s FOO %1; echo rc=$?
            kill -s; echo rc=$?
            kill abc; echo rc=$?
            time.sleep(0.3)
            kill -s HUP %1; echo rc=$?
            fg
            cat kout
            sh -c 'trap "echo got-INT; exit 0" INT; while :; do sleep 0.05; done' > kout2 &
            time.sleep(0.6)
            kill -n 2 %%; echo rc=$?
            fg
            cat kout2
            """,
            self.d,
        )
        self.assertEqual(re.findall(r"rc=(\d+)", out), ["1", "1", "1", "0", "0"])
        self.assertIn("FOO: invalid signal specification", err)
        self.assertIn("-s: option requires an argument", err)
        self.assertIn("abc: arguments must be process or job IDs", err)
        self.assertIn("got-HUP", out)
        self.assertNotIn("got-TERM", out)
        self.assertIn("got-INT", out)

    # --- pushd / popd -----------------------------------------------------

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores dir permissions")
    def test_pushd_popd_failures_leave_stack_alone(self):
        os.mkdir(self.p("locked"))
        os.chmod(self.p("locked"), 0)
        os.mkdir(self.p("g1"))
        out, err, _ = _run_psh(
            """
            pushd locked; echo rc=$?
            dirs
            cd g1
            pushd ..
            rmdir g1
            popd; echo rc=$?
            dirs
            pwd
            """,
            self.d,
        )
        lines = out.splitlines()
        self.assertEqual(lines[0], "rc=1")
        self.assertEqual(lines[1], self.d)  # stack untouched by the failed pushd
        self.assertEqual(lines[2], "rc=1")
        self.assertEqual(lines[3], f"{self.d} {self.p('g1')}")  # entry kept
        self.assertEqual(lines[4], self.d)
        self.assertIn("pyshell: pushd: locked: Permission denied", err)
        self.assertIn("pyshell: popd:", err)
        self.assertNotIn("Errno", err)

    # --- mkdir ------------------------------------------------------------

    def test_mkdir_common_options(self):
        out, err, _ = _run_psh(
            """
            mkdir -pv a/b; echo rc=$?
            mkdir -m 700 m1; echo rc=$?
            mkdir -m755 m2; echo rc=$?
            mkdir -- -dash; echo rc=$?
            mkdir -m u+x bad; echo rc=$?
            """,
            self.d,
        )
        self.assertEqual(re.findall(r"rc=(\d+)", out), ["0", "0", "0", "0", "1"])
        self.assertTrue(os.path.isdir(self.p("a/b")))
        self.assertIn("a/b", out)  # -v lists what it created
        self.assertEqual(stat.S_IMODE(os.stat(self.p("m1")).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.p("m2")).st_mode), 0o755)
        self.assertTrue(os.path.isdir(self.p("-dash")))
        self.assertIn("invalid mode", err)
        self.assertFalse(os.path.exists(self.p("bad")))

    # --- type / which cache -----------------------------------------------

    def test_type_which_do_not_report_stale_lookups(self):
        os.mkdir(self.p("bin"))
        out, err, _ = _run_psh(
            """
            import os; os.environ["PATH"] = os.getcwd() + "/bin:" + os.environ["PATH"]
            printf '#!/bin/sh\\necho t\\n' > bin/tmpcmd_q
            chmod +x bin/tmpcmd_q
            which tmpcmd_q; echo rc=$?
            rm bin/tmpcmd_q
            which tmpcmd_q; echo rc=$?
            type ./errout; echo rc=$?
            cd bin
            type ./errout; echo rc=$?
            """,
            self.d,
        )
        self.assertEqual(re.findall(r"rc=(\d+)", out), ["0", "1", "0", "1"])
        self.assertIn("type: ./errout: not found", err)


# --- interactive job control on a pty ---------------------------------------

# A minimal job-control parent: it runs pyshell in its own process group in
# the foreground of the pty (like a login shell running a program), so a
# SIGTSTP that wrongly reaches pyshell's group really stops pyshell — the
# parent then prints a marker and kills it (a session-leader pyshell would
# sit in an orphaned group, where the kernel discards stop signals).
_LAUNCHER = r"""
import os, signal, sys
child = os.fork()
if child == 0:
    os.setpgid(0, 0)
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    os.tcsetpgrp(0, os.getpgrp())
    signal.signal(signal.SIGTTOU, signal.SIG_DFL)
    os.execv(sys.executable, [sys.executable, "-m", "pyshell", "--no-rc"])
try:
    os.setpgid(child, child)
except OSError:
    pass
while True:
    try:
        pid, st = os.waitpid(child, os.WUNTRACED)
    except ChildProcessError:
        break
    if os.WIFSTOPPED(st):
        os.write(1, b"\n@@PYSHELL-SUSPENDED@@\n")
        os.kill(child, signal.SIGKILL)
        continue
    break
"""

SUSPENDED = "@@PYSHELL-SUSPENDED@@"


class _PtyShell:
    """An interactive pyshell on a pty, driven line by line."""

    def __init__(self, cwd: str):
        import pty

        env = dict(os.environ, TERM="dumb", HOME=cwd)
        pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover - child
            try:
                os.chdir(cwd)
                os.execve(PY, [PY, "-c", _LAUNCHER], env)
            finally:
                os._exit(127)
        self.pid = pid
        self.fd = fd
        self.buf = ""

    def _pump(self, timeout: float) -> None:
        r, _, _ = select.select([self.fd], [], [], timeout)
        if r:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return
            self.buf += data.decode(errors="replace").replace("\r", "")

    def expect(self, pattern: str, timeout: float = 10.0) -> re.Match:
        deadline = time.monotonic() + timeout
        rx = re.compile(pattern)
        while True:
            m = rx.search(self.buf)
            if m:
                return m
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"timed out waiting for {pattern!r}; output:\n{self.buf}")
            self._pump(min(left, 0.2))

    def wait_prompt(self, timeout: float = 10.0) -> None:
        self.expect(r">>> $", timeout)

    def send(self, line: str) -> None:
        self.buf = ""
        os.write(self.fd, line.encode() + b"\r")

    def control(self, char: str) -> None:
        os.write(self.fd, {"z": b"\x1a", "c": b"\x03"}[char])

    def settle(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self._pump(max(0.0, min(0.1, deadline - time.monotonic())))

    def close(self) -> None:
        # Kill everything in the pty's session (pyshell, jobs, stages).
        pids: set[int] = set()
        if shutil.which("pgrep"):
            try:
                r = subprocess.run(
                    ["pgrep", "-s", str(self.pid)], capture_output=True, text=True, timeout=5
                )
                pids = {int(x) for x in r.stdout.split()}
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
        for p in pids:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass


def _pkill(pattern: str) -> None:
    if shutil.which("pkill"):
        subprocess.run(["pkill", "-f", pattern], capture_output=True, timeout=5)


@unittest.skipUnless(POSIX and hasattr(os, "tcsetpgrp"), "POSIX job control on a pty")
class TestInteractiveJobControl(unittest.TestCase):
    """Ctrl-Z / bg / fg / Ctrl-C against an interactive pyshell."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.sh = _PtyShell(os.path.realpath(self._tmp.name))
        self.patterns: list[str] = []
        try:
            self.sh.wait_prompt(timeout=20)
        except BaseException:
            self.sh.close()
            raise

    def tearDown(self):
        self.sh.close()
        for pat in self.patterns:
            _pkill(pat)
        self._tmp.cleanup()

    def run_line(self, line: str, timeout: float = 10.0) -> str:
        self.sh.send(line)
        self.sh.wait_prompt(timeout)
        return self.sh.buf

    def test_ctrl_z_stops_pipeline_not_shell_then_bg(self):
        """Regression: Ctrl-Z during a foreground pipeline suspended pyshell
        itself. Now the pipeline becomes a Stopped job, the shell stays at
        its prompt, `jobs` says Stopped and `bg` resumes it."""
        self.patterns.append("sleep 30.51")
        self.sh.send("sleep 30.51 | cat")
        self.sh.settle(0.7)
        self.sh.control("z")
        self.sh.expect(r"\[1\]\+\s+Stopped\s+sleep 30\.51 \| cat")
        self.sh.wait_prompt()
        out = self.run_line('print("AL" + "IVE", last_exit_code)')
        self.assertNotIn(SUSPENDED, out)
        self.assertRegex(out, r"ALIVE 14[68]")  # 128 + SIGTSTP
        self.assertRegex(self.run_line("jobs"), r"\[1\] \d+ Stopped sleep 30\.51 \| cat")
        self.assertIn("[1]+ sleep 30.51 | cat &", self.run_line("bg"))
        self.assertRegex(self.run_line("jobs"), r"\[1\] \d+ Running sleep 30\.51 \| cat")
        self.run_line("kill %1")

    def test_ctrl_z_single_command_then_bg(self):
        """Regression: after Ctrl-Z, `jobs` said Running and `bg` refused
        ("job not stopped") — the stop status was consumed by the wait."""
        self.patterns.append("sleep 30.52")
        self.sh.send("sleep 30.52")
        self.sh.settle(0.7)
        self.sh.control("z")
        self.sh.expect(r"Stopped\s+sleep 30\.52")
        self.sh.wait_prompt()
        self.assertRegex(self.run_line("jobs"), r"Stopped sleep 30\.52")
        out = self.run_line("bg")
        self.assertNotIn("not stopped", out)
        self.assertIn("[1]+ sleep 30.52 &", out)
        self.assertRegex(self.run_line("jobs"), r"Running sleep 30\.52")
        self.run_line("kill %1")

    def test_fg_pipeline_status_is_last_stage(self):
        """Regression: `fg` on a pipeline job reported the FIRST stage's
        status (0 here) instead of the last stage's."""
        self.run_line("sleep 0.3 | sh -c 'exit 3' &")
        self.run_line("fg", timeout=15)
        self.assertIn("RC 3", self.run_line('print("RC", last_exit_code)'))

    def test_ctrl_c_reaches_foreground_pipeline(self):
        self.patterns.append("sleep 30.53")
        self.sh.send("sleep 30.53 | cat")
        self.sh.settle(0.7)
        self.sh.control("c")
        self.sh.wait_prompt()
        self.assertIn("RC 130", self.run_line('print("RC", last_exit_code)'))
        if shutil.which("pgrep"):
            r = subprocess.run(["pgrep", "-f", "sleep 30.53"], capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "")

    def test_ctrl_z_mixed_pipeline_does_not_suspend_shell(self):
        """A pipeline with an in-process (Python) stage cannot be suspended;
        Ctrl-Z must not stop the shell either — the pipeline just runs on."""
        self.sh.send("sleep 1 | sys.stdin.read()")
        self.sh.settle(0.4)
        self.sh.control("z")
        self.sh.wait_prompt(timeout=10)
        out = self.run_line('print("AL" + "IVE")')
        self.assertIn("ALIVE", out)
        self.assertNotIn(SUSPENDED, self.sh.buf)


if __name__ == "__main__":
    unittest.main()
