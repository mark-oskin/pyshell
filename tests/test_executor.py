"""Tests for pyshell executor: Python eval and command execution."""

import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout

from pyshell.executor import Executor, _job_control_available, _exit_from_returncode
from pyshell.builtins import run_builtin_command, run_ls_dir, run_cat, update_pwd_env


class TestRunPython(unittest.TestCase):
    """run_python executes Python and returns expression values."""

    def test_expression_result(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        result = ex.run_python("2+3", "2+3")
        self.assertEqual(result, 5)

    def test_assignment_no_return(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        result = ex.run_python("x = 10", "x = 10")
        self.assertIsNone(result)

    def test_sys_in_namespace(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ns = ex._get_namespace()
        self.assertIs(ns["sys"], sys)

    def test_env_vars_in_namespace(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_python("1", "1")
        ns = ex._get_namespace()
        self.assertIn("PATH", ns)
        self.assertEqual(ns["PATH"], os.environ.get("PATH", ""))

    def test_last_exit_code_in_namespace(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.set_history_callback(lambda: [])
        ns = ex._get_namespace()
        self.assertIn("last_exit_code", ns)
        self.assertEqual(ns["last_exit_code"], 0)


class TestRunBuiltinCommand(unittest.TestCase):
    """run_builtin_command runs builtins by name."""

    def test_pwd_returns_cwd(self):
        result = run_builtin_command("pwd", [])
        self.assertEqual(result, os.getcwd())

    def test_cd_changes_dir(self):
        start = os.getcwd()
        tmpdir = tempfile.gettempdir()
        try:
            run_builtin_command("cd", [tmpdir])
            # Compare resolved paths: on macOS the temp dir is often behind a
            # symlink (/var -> /private/var) and os.getcwd() returns the real path.
            self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(tmpdir))
        finally:
            os.chdir(start)

    def test_cd_with_space_in_path(self):
        """cd works when path has a space (args passed as separate tokens)."""
        start = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="pyshell test ") as tmpdir:
            try:
                run_builtin_command("cd", tmpdir.split())
                self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(tmpdir))
            finally:
                os.chdir(start)

    def test_cd_dash_round_trip(self):
        """cd - returns to the previous directory, prints it, and swaps OLDPWD."""
        start = os.getcwd()
        old = os.environ.pop("OLDPWD", None)
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                result = run_builtin_command("cd", [tmpdir])
                self.assertEqual(result, "")
                self.assertEqual(os.environ["OLDPWD"], start)
                out = run_builtin_command("cd", ["-"])
                # bash prints the new directory and swaps OLDPWD
                self.assertEqual(out, start)
                self.assertEqual(os.getcwd(), start)
                self.assertEqual(os.environ["OLDPWD"], os.path.realpath(tmpdir))
            finally:
                os.chdir(start)
                os.environ.pop("OLDPWD", None)
                if old is not None:
                    os.environ["OLDPWD"] = old

    def test_cd_dash_oldpwd_unset_returns_2(self):
        """cd - with OLDPWD unset is a bash-style error with exit code 2."""
        old = os.environ.pop("OLDPWD", None)
        try:
            err = io.StringIO()
            with redirect_stderr(err):
                result = run_builtin_command("cd", ["-"])
            self.assertEqual(result, 2)
            self.assertIn("OLDPWD not set", err.getvalue())
        finally:
            if old is not None:
                os.environ["OLDPWD"] = old

    def test_unknown_is_none(self):
        result = run_builtin_command("nonexistent_builtin_xyz", [])
        self.assertIsNone(result)

    def test_ls_with_space_in_path(self):
        """ls works when path has a space and is passed as separate tokens (e.g. unquoted 'ls My Folder')."""
        start = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="pyshell test ") as parent:
            try:
                os.chdir(parent)
                dir_with_space = os.path.join(parent, "My Folder")
                os.mkdir(dir_with_space)
                with open(os.path.join(dir_with_space, "file.txt"), "w") as f:
                    f.write("x")
                # Simulate argv when user types "ls My Folder" (no quotes) -> two tokens
                out, rc = run_ls_dir(["ls", "My", "Folder"])
                self.assertIn("file.txt", out)
                self.assertEqual(rc, 0)
                self.assertNotIn("No such file", out)
            finally:
                os.chdir(start)


class TestRunCommand(unittest.TestCase):
    """Executor.run_command runs builtins or external commands."""

    def test_pwd_via_run_command(self):
        ex = Executor()
        result = ex.run_command(["pwd"])
        self.assertEqual(result, os.getcwd())

    @unittest.skipUnless(os.name == "nt", "ls/dir builtin only on Windows")
    def test_ls_dir_with_space_in_path_via_run_command(self):
        """On Windows, 'ls My Folder' (two tokens) lists directory 'My Folder' when it exists."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        start = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="pyshell test ") as parent:
            try:
                os.chdir(parent)
                dir_with_space = os.path.join(parent, "My Folder")
                os.mkdir(dir_with_space)
                with open(os.path.join(dir_with_space, "a.txt"), "w") as f:
                    f.write("a")
                result = ex.run_command(["ls", "My", "Folder"])
                self.assertIn("a.txt", result or "")
                self.assertEqual(ex._last_exit_code, 0)
            finally:
                os.chdir(start)

    def test_nonexistent_command_exits_127(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        result = ex.run_command(["this_command_does_not_exist_xyz"])
        self.assertIsNone(result)
        self.assertEqual(ex._last_exit_code, 127)

    def test_run_command_with_redirect(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            path = f.name
        try:
            ex.run_command(
                [sys.executable, "-c", "print('hello')"],
                redirects=[(">", path)],
            )
            with open(path, encoding="utf-8") as f2:
                self.assertEqual(f2.read().strip(), "hello")
        finally:
            os.unlink(path)

    def test_run_command_expands_var(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            path = f.name
        try:
            ex.run_command(
                [sys.executable, "-c", "import sys; print(sys.argv[1])", "$PATH"],
                redirects=[(">", path)],
            )
            with open(path, encoding="utf-8") as f2:
                self.assertEqual(f2.read().strip(), os.environ.get("PATH", ""))
        finally:
            os.unlink(path)

    def test_set_prompt(self):
        ex = Executor()
        ex.set_prompt("{base} $ ")
        p = ex.get_prompt()
        self.assertIn("$", p)
        self.assertNotIn("{base}", p)
        ex.set_prompt(None)
        self.assertIn(">>>", ex.get_prompt())

    def test_prompt_with_cwd_containing_space(self):
        """Prompt shows full directory name when cwd has a space (space-like char in path)."""
        start = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="pyshell test ") as tmpdir:
            try:
                os.chdir(tmpdir)
                ex = Executor()
                p = ex.get_prompt()
                # Base name is like "pyshell test abc123"
                base = os.path.basename(tmpdir)
                self.assertIn(base, p)
            finally:
                os.chdir(start)

    def test_alias_command_sets_and_lists(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_command(["alias", "ll=ls -la"])
        self.assertIn("ll", ex._aliases)
        self.assertEqual(ex._aliases["ll"], "ls -la")
        ex.run_command(["unalias", "ll"])
        self.assertNotIn("ll", ex._aliases)

    def test_last_exit_code_after_command(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_command(["pwd"])
        self.assertEqual(ex._last_exit_code, 0)
        ns = ex._get_namespace()
        self.assertEqual(ns["last_exit_code"], 0)


class TestRunPipeline(unittest.TestCase):
    """Executor.run_pipeline runs cmd1 | cmd2 | ..."""

    def test_pipeline_single_is_run_as_command(self):
        ex = Executor()
        result = ex.run_pipeline([["pwd"]])
        self.assertEqual(result, os.getcwd())

    def test_pipeline_two_stages(self):
        """pwd | consumer: pwd output is piped to a command that reads stdin."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        # Use python to consume stdin (cross-platform; cat may not exist on Windows)
        result = ex.run_pipeline([
            ["pwd"],
            [sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(0)"],
        ])
        self.assertIsNone(result)
        self.assertEqual(ex._last_exit_code, 0)

    def test_pipeline_sets_last_exit_code(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_pipeline([["pwd"], [sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(0)"]])
        self.assertEqual(ex._last_exit_code, 0)

    def test_pipeline_python_segment_classified_as_python(self):
        from pyshell.parser import _split_pipeline, parse_line

        seg = _split_pipeline("cat README.md | for f in sys.stdin:")[1]
        self.assertEqual(parse_line(seg)[0], "python")

    def test_pipeline_runs_python_stage_with_piped_stdout(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with unittest.mock.patch("pyshell.executor.subprocess.Popen") as mock_popen:
            proc = unittest.mock.MagicMock()
            proc.communicate.return_value = ("hello\n", "")
            proc.returncode = 0
            mock_popen.return_value = proc
            with unittest.mock.patch.object(
                ex, "_run_python_pipeline_stage", return_value="done"
            ) as mock_py:
                ex.run_pipeline(
                    [["cat", "README.md"], ["for", "f", "in", "sys.stdin:"]],
                    segment_sources=["cat README.md", "for f in sys.stdin:"],
                )
                # Consecutive external stages are fd-chained: the producer is
                # launched (not communicated), so the Python stage receives the
                # producer's stdout pipe as its stdin stream (third arg), not
                # materialized text (second arg is None). This is what lets an
                # infinite producer (`yes`) feed a Python stage without
                # deadlocking.
                mock_py.assert_called_once_with(
                    "for f in sys.stdin:", None, proc.stdout
                )

    def test_pipeline_python_last_stage_prints_stdout(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline(
                [
                    [sys.executable, "-c", "print('line1'); print('line2')"],
                    ["for", "x", "in", "sys.stdin:", "print(x,", "end='')"],
                ],
                segment_sources=[
                    f'{sys.executable} -c "print(\'line1\'); print(\'line2\')"',
                    "for x in sys.stdin: print(x, end='')",
                ],
            )
        self.assertIn("line1", out.getvalue())
        self.assertIn("line2", out.getvalue())

    def test_pipeline_python_multiline_segment(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        out = io.StringIO()
        source = "for line in sys.stdin:\n    print(line, end='')"
        with redirect_stdout(out):
            ex.run_pipeline(
                [
                    [sys.executable, "-c", "print('hi')"],
                    ["for", "line", "in", "sys.stdin:"],
                ],
                segment_sources=[
                    f'{sys.executable} -c "print(\'hi\')"',
                    source,
                ],
            )
        self.assertEqual(out.getvalue().strip(), "hi")

    def test_pipeline_printing_builtin_stage(self):
        """Printing builtins (type, history) run as pipeline stages.

        Regression: builtins that print instead of returning output fell
        through to external resolution ("command not found: type").
        """
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex._aliases["ll"] = "echo hi"
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline(
                [
                    ["type", "ll"],
                    [sys.executable, "-c", "import sys; sys.stdout.write('seen=' + sys.stdin.read())"],
                ],
            )
        self.assertIn("seen=ll is aliased to", out.getvalue())

    def test_pipeline_builtin_exit_stage_does_not_kill_shell(self):
        """`exit` in a pipeline stage ends the stage with its code."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_pipeline([["pwd"], ["exit", "3"]])
        self.assertEqual(ex._last_exit_code, 3)

    def test_pipeline_python_stage_exit_does_not_kill_shell(self):
        """SystemExit in a Python stage ends the stage, not the shell.

        (sys.exit raises SystemExit directly; the bare-Executor `exit`
        namespace helper only routes to the exit callback.)
        """
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_pipeline(
            [["sys.exit(3)"], ["print(1)"]],
            segment_sources=["sys.exit(3)", "print(1)"],
        )
        self.assertEqual(ex._last_exit_code, 3)

    def test_pipeline_per_stage_redirects(self):
        """segment_redirects wire each stage's own redirect (bash)."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with tempfile.TemporaryDirectory() as td:
            fa = os.path.join(td, "a")
            fb = os.path.join(td, "b")
            ex.run_pipeline(
                [["pwd"], ["pwd"]],
                segment_redirects=[[(">", fa)], [(">", fb)]],
            )
            with open(fa) as f:
                self.assertEqual(f.read().strip(), os.getcwd())
            with open(fb) as f:
                self.assertEqual(f.read().strip(), os.getcwd())

    def test_pipeline_nonlast_redirect_consumes_pipe(self):
        """A non-last stage's own redirect consumes its output (bash):
        the file gets it and the pipe to the next stage carries nothing."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with tempfile.TemporaryDirectory() as td:
            fa = os.path.join(td, "a")
            out = io.StringIO()
            with redirect_stdout(out):
                ex.run_pipeline(
                    [
                        ["pwd"],
                        [sys.executable, "-c", "import sys; sys.stdout.write('got[' + sys.stdin.read() + ']')"],
                    ],
                    segment_redirects=[[(">", fa)], []],
                )
            with open(fa) as f:
                self.assertEqual(f.read().strip(), os.getcwd())
            self.assertIn("got[]", out.getvalue())


class TestBackgroundJobs(unittest.TestCase):
    def test_jobs_initially_empty(self):
        ex = Executor()
        self.assertEqual(ex._jobs, [])

    def test_background_command_adds_job(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_command([sys.executable, "-c", "import time; time.sleep(0.05)"], background=True)
        self.assertEqual(len(ex._jobs), 1)
        self.assertIn("id", ex._jobs[0])
        self.assertIn("procs", ex._jobs[0])
        ex._jobs[0]["procs"][0].wait()
        ex._jobs.clear()

    def test_get_jobs_returns_snapshot(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        self.assertEqual(ex.get_jobs(), [])
        ex.run_command([sys.executable, "-c", "import time; time.sleep(0.1)"], background=True)
        jobs = ex.get_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertIn("id", jobs[0])
        self.assertIn("cmd", jobs[0])
        self.assertIn("status", jobs[0])
        self.assertIn("pid", jobs[0])
        self.assertIn("running", jobs[0]["status"])
        ex._jobs[0]["procs"][0].wait()
        ex._jobs.clear()

    def test_kill_builtin_accepts_job_spec(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_command([sys.executable, "-c", "import time; time.sleep(10)"], background=True)
        self.assertEqual(len(ex._jobs), 1)
        job_id = ex._jobs[0]["id"]
        ex.run_command(["kill", "%" + str(job_id)])
        # Process should be gone (or exit code 1 if already reaped)
        ex._jobs[0]["procs"][0].wait(timeout=2)
        self.assertIn(ex._last_exit_code, (0, 1))
        ex._jobs.clear()

    def test_background_exit_does_not_kill_shell(self):
        """`exit &` ends only the backgrounded subshell (bash), not this one.

        Regression: the builtin gate ignored `background`, so SystemExit
        propagated out of run_command and ended the whole shell/script.
        """
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        # Must not raise SystemExit...
        ex.run_command(["exit"], background=True)
        # ...and $? stays 0 (the launch "succeeded", like bash's fork).
        self.assertEqual(ex._last_exit_code, 0)
        ex.run_command(["exit", "3"], background=True)
        self.assertEqual(ex._last_exit_code, 0)
        # The shell still works afterwards.
        ex.run_command(["true"])
        self.assertEqual(ex._last_exit_code, 0)

    def test_foreground_exit_still_raises(self):
        """Containment is scoped to background: a plain `exit` still exits."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with self.assertRaises(SystemExit) as cm:
            ex.run_command(["exit", "2"])
        self.assertEqual(cm.exception.code, 2)


class TestJobControlSuspend(unittest.TestCase):
    """Suspend (Ctrl+Z) and job control: available on Unix with TTY, not on Windows."""

    def test_job_control_available_false_on_windows(self):
        """On Windows, job control (suspend) is not available."""
        if os.name != "nt":
            self.skipTest("Windows only")
        self.assertFalse(_job_control_available())

    def test_job_control_available_false_without_tty(self):
        """When stdin is not a TTY (e.g. pytest), job control is not used."""
        # In pytest stdin is typically not a TTY; so we expect False on both platforms
        if sys.stdin.isatty():
            self.skipTest("Requires non-TTY stdin (e.g. pytest)")
        self.assertFalse(_job_control_available())

    def test_background_then_fg_completes_on_windows(self):
        """On Windows, background job + fg still completes and sets exit code."""
        if os.name != "nt":
            self.skipTest("Windows only")
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_command(
            [sys.executable, "-c", "import sys; sys.exit(42)"],
            background=True,
        )
        self.assertEqual(len(ex._jobs), 1)
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_command(["fg"])
        self.assertEqual(ex._last_exit_code, 42)
        self.assertEqual(len(ex._jobs), 0)

    @unittest.skipIf(os.name == "nt", "Unix job control: suspend/fg with stopped jobs")
    def test_jobs_shows_stopped_on_unix(self):
        """On Unix, a stopped process in the job list is shown as 'stopped' by jobs."""
        if not hasattr(os, "WIFSTOPPED"):
            self.skipTest("No WIFSTOPPED (Unix job control)")
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        # SIGSTOP, not SIGTSTP: the new session's group is orphaned, and the
        # kernel discards terminal stop signals sent to orphaned groups.
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(999)"],
            start_new_session=True,
        )
        try:
            os.kill(proc.pid, signal.SIGSTOP)
            # Wait for the stop without consuming its wait status: `jobs`
            # must observe it by polling.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                r = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(proc.pid)], capture_output=True, text=True
                )
                if r.stdout.strip().startswith("T"):
                    break
                time.sleep(0.02)
            else:
                self.skipTest("Process did not stop")
            ex._jobs.append({
                "id": 1,
                "procs": [proc],
                "cmd": "sleep 999",
                "pgid": proc.pid,
            })
            out = io.StringIO()
            with redirect_stdout(out):
                ex.run_command(["jobs"])
            self.assertIn("stopped", out.getvalue().lower())
        finally:
            try:
                os.kill(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            try:
                proc.wait()
            except Exception:
                pass


class TestTypeWhich(unittest.TestCase):
    """type and which builtins."""

    def test_type_builtin(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_command(["type", "pwd"])
        self.assertIn("pwd is a shell builtin", out.getvalue())

    def test_type_alias(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.set_alias("ll", "ls -la")
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_command(["type", "ll"])
        self.assertIn("ll is aliased to", out.getvalue())

    def test_which_builtin(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_command(["which", "cd"])
        self.assertIn("cd", out.getvalue())
        self.assertIn("builtin", out.getvalue())


class TestDirectoryStack(unittest.TestCase):
    """pushd, popd, dirs."""

    def test_pushd_popd_dirs(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            try:
                ex.run_command(["pushd", d])
                # Resolve symlinks on both sides (macOS: /var -> /private/var).
                self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(d))
                self.assertEqual(len(ex._dir_stack), 1)
                self.assertEqual(ex._dir_stack[0], start)
                result = ex.run_command(["dirs"])
                self.assertIn(os.path.realpath(d), result)
                self.assertIn(start, result)
                ex.run_command(["popd"])
                self.assertEqual(os.getcwd(), start)
                self.assertEqual(len(ex._dir_stack), 0)
            finally:
                if os.getcwd() != start:
                    os.chdir(start)

    def test_pushd_popd_set_oldpwd(self):
        """pushd (both forms) and popd update OLDPWD, like bash."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        start = os.getcwd()
        old = os.environ.pop("OLDPWD", None)
        with tempfile.TemporaryDirectory() as d:
            try:
                ex.run_command(["pushd", d])
                self.assertEqual(os.environ["OLDPWD"], start)
                ex.run_command(["pushd"])  # swap with top
                self.assertEqual(os.environ["OLDPWD"], os.path.realpath(d))
                ex.run_command(["popd"])
                self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(d))
                self.assertEqual(os.environ["OLDPWD"], start)
            finally:
                if os.getcwd() != start:
                    os.chdir(start)
                os.environ.pop("OLDPWD", None)
                if old is not None:
                    os.environ["OLDPWD"] = old


class TestRedirectOrdering(unittest.TestCase):
    """2>&1 and stdout redirects honor bash ordering semantics."""

    def _run_writing_both(self, ex, redirects, path):
        py = sys.executable
        code = "import sys; sys.stdout.write('O'); sys.stderr.write('E')"
        ex.run_command([py, "-c", code], redirects=redirects)
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_stdout_then_dup_sends_both_to_file(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            path = f.name
        try:
            content = self._run_writing_both(ex, [(">", path), ("2>&1", None)], path)
            self.assertEqual(content.strip(), "OE")
        finally:
            os.unlink(path)

    def test_dup_then_stdout_sends_only_stdout_to_file(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            path = f.name
        try:
            # "2>&1 > f": stderr goes to the terminal, stdout to f.
            content = self._run_writing_both(ex, [("2>&1", None), (">", path)], path)
            self.assertEqual(content.strip(), "O")
        finally:
            os.unlink(path)


class TestBackgroundPipeline(unittest.TestCase):
    """A background pipeline runs as one job holding every stage."""

    def test_pipeline_background_job(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        py = sys.executable
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ex.run_pipeline(
                [
                    [py, "-c", "print('a')"],
                    [py, "-c", "import sys; sys.stdin.read()"],
                ],
                background=True,
            )
        self.assertEqual(len(ex._jobs), 1)
        job = ex._jobs[0]
        self.assertEqual(len(job["procs"]), 2)
        self.assertEqual(ex._last_exit_code, 0)
        # Job announcements go to stderr (bash-style) so they never
        # pollute captured stdout.
        self.assertIn("[1]", err.getvalue())
        self.assertNotIn("[1]", out.getvalue())
        ex.run_command(["fg"])
        self.assertEqual(ex._jobs, [])

    def test_unresolvable_stage_keeps_127(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        py = sys.executable
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline(
                [
                    [py, "-c", "print('a')"],
                    ["definitely_not_a_command_xyz"],
                    [py, "-c", "import sys; sys.stdin.read()"],
                ],
                background=True,
            )
        self.assertEqual(ex._last_exit_code, 127)
        self.assertEqual(len(ex._jobs), 1)  # spawned stages still form a job
        for p in ex._jobs[0]["procs"]:
            p.wait()
        ex._jobs.clear()

    def test_python_stage_background_warns_and_runs_foreground(self):
        from contextlib import redirect_stderr

        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_pipeline(
                [["pwd"], ["for", "f", "in", "sys.stdin:"]],
                background=True,
                segment_sources=["pwd", "for f in sys.stdin:\n    print(f)"],
            )
        self.assertIn("warning", err.getvalue().lower())
        self.assertEqual(ex._jobs, [])
        self.assertEqual(ex._last_exit_code, 0)

    def test_builtin_stage_background_warns_and_runs_foreground(self):
        """A builtin stage can't run as a background process: the spawn path
        would mis-resolve it (127, or an unrelated external program sharing
        the name — /bin/pwd on macOS). It warns and runs in the foreground
        like Python stages, output still feeding the next stage.

        Regression: `pwd | cat &` silently used /bin/pwd on macOS and would
        127 for builtins with no external namesake (`dirs | cat &`).
        """
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        err = io.StringIO()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ex.run_pipeline(
                [["pwd"], ["cat"]],
                background=True,
                segment_sources=["pwd", "cat"],
            )
        self.assertIn("builtin stages", err.getvalue())
        self.assertEqual(ex._jobs, [])
        self.assertEqual(ex._last_exit_code, 0)
        # The builtin's output still reached the next stage.
        self.assertIn(os.getcwd(), out.getvalue())

    def test_true_false_stages_still_run_in_background(self):
        """true/false no-op stages do NOT force the foreground: the spawn
        path handles them inline."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_pipeline(
                [["true"], [sys.executable, "-c", "import sys; sys.stdin.read()"]],
                background=True,
            )
        self.assertNotIn("warning", err.getvalue().lower())
        self.assertEqual(len(ex._jobs), 1)
        for p in ex._jobs[0]["procs"]:
            p.wait(timeout=5)
        ex._jobs.clear()


class TestLsFlags(unittest.TestCase):
    """ls long options are matched as whole words, not per-character."""

    def test_help_returns_usage(self):
        out, rc = run_ls_dir(["ls", "--help"])
        self.assertIn("Usage:", out)
        self.assertIn("--all", out)
        self.assertEqual(rc, 0)

    def test_unknown_long_option_warns_without_listing(self):
        """bash: an unrecognized option prints error + usage and lists nothing."""
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "f.txt"), "w").close()
            start = os.getcwd()
            try:
                os.chdir(d)
                err = io.StringIO()
                with redirect_stderr(err):
                    out, rc = run_ls_dir(["ls", "--bogus"])
                self.assertIn("unrecognized option", err.getvalue())
                self.assertIn("Usage:", err.getvalue())
                self.assertNotIn("f.txt", out)
                self.assertEqual(out, "")
                self.assertEqual(rc, 1)
            finally:
                os.chdir(start)

    def test_missing_file_reports_on_stderr_and_fails(self):
        """bash: ls lists what it can, reports misses on stderr, exits 1."""
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "f.txt"), "w").close()
            start = os.getcwd()
            try:
                os.chdir(d)
                err = io.StringIO()
                with redirect_stderr(err):
                    out, rc = run_ls_dir(["ls", "f.txt", "nope"])
                self.assertIn("f.txt", out)
                self.assertIn("No such file or directory", err.getvalue())
                self.assertNotIn("ls: nope", out)
                self.assertEqual(rc, 1)
            finally:
                os.chdir(start)

    def test_entries_sorted_interleaved_not_dirs_first(self):
        """bash ls sorts all entries interleaved by name; no dirs-first grouping."""
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "zdir"))
            open(os.path.join(d, "afile"), "w").close()
            open(os.path.join(d, "zfile"), "w").close()
            start = os.getcwd()
            try:
                os.chdir(d)
                out, rc = run_ls_dir(["ls", "-1"])
                self.assertEqual(rc, 0)
                # Interleaved: afile < zdir < zfile. (Dirs-first grouping
                # would put zdir ahead of afile.)
                self.assertEqual(out.splitlines(), ["afile", "zdir", "zfile"])
            finally:
                os.chdir(start)

    def test_all_does_not_enable_long_format(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "f.txt"), "w").close()
            start = os.getcwd()
            try:
                os.chdir(d)
                out, _rc = run_ls_dir(["ls", "--all"])
                self.assertIn("f.txt", out)
                for line in out.splitlines():
                    self.assertFalse(
                        line.startswith(("d ", "- ")),
                        f"--all should not produce long-format lines: {line!r}",
                    )
            finally:
                os.chdir(start)

    def test_combined_short_flags(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "f.txt"), "w").close()
            start = os.getcwd()
            try:
                os.chdir(d)
                out, _rc = run_ls_dir(["ls", "-a"])
                self.assertIn("f.txt", out)
                out, _rc = run_ls_dir(["ls", "-la"])
                self.assertTrue(out.splitlines()[0].startswith("- "), out)
            finally:
                os.chdir(start)


class TestJobStatusMultiProc(unittest.TestCase):
    """A pipeline job's status reflects all its stages."""

    def test_mixed_procs_running(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        py = sys.executable
        p1 = subprocess.Popen([py, "-c", "import time; time.sleep(0.05)"])
        p2 = subprocess.Popen([py, "-c", "import time; time.sleep(5)"])
        ex._jobs.append({"id": 1, "procs": [p1, p2], "cmd": "mixed"})
        try:
            time.sleep(0.5)
            self.assertEqual(ex.get_jobs()[0]["status"], "running")
        finally:
            p2.kill()
            p1.wait()
            p2.wait()
        ex._jobs.clear()


class TestHereStringLarge(unittest.TestCase):
    """A here-string larger than the pipe buffer must not block."""

    def test_large_here_string(self):
        import subprocess as _sp

        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = """
import io
import sys
sys.path.insert(0, sys.argv[1])
from contextlib import redirect_stdout
from pyshell.executor import Executor
ex = Executor()
ex.set_exit_callback(lambda c: None)
big = "x" * 200000
buf = io.StringIO()
with redirect_stdout(buf):
    ex.run_command(
        [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"],
        redirects=[("<<<", big)],
    )
print("LEN", buf.getvalue().strip())
"""
        proc = _sp.run(
            [sys.executable, "-c", script, repo],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LEN 200001", proc.stdout)


class TestRedirectsMisc(unittest.TestCase):
    """Small redirect/ls/namespace fixes."""

    def test_exit_non_numeric(self):
        from contextlib import redirect_stderr

        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                ex.run_command(["exit", "abc"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("numeric argument required", err.getvalue())

    def test_env_var_does_not_shadow_builtin(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with unittest.mock.patch.dict(os.environ, {"cd": "not-a-function"}):
            ns = ex._get_namespace()
            self.assertTrue(callable(ns["cd"]))


class TestBuiltinRedirects(unittest.TestCase):
    """Builtins honor the command's redirects (bash: `pwd > f` writes f)."""

    def setUp(self):
        self.ex = Executor()
        self.ex.set_exit_callback(lambda code: None)

    def test_pwd_redirect_writes_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.txt")
            out = io.StringIO()
            with redirect_stdout(out):
                self.ex.run_command(["pwd"], redirects=[(">", path)])
            self.assertEqual(self.ex._last_exit_code, 0)
            self.assertEqual(out.getvalue(), "")  # nothing leaks to the terminal
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), os.getcwd() + "\n")

    def test_env_redirect_writes_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "e.txt")
            out = io.StringIO()
            with unittest.mock.patch.dict(os.environ, {"PSHELL_REDICTEST": "v1"}):
                with redirect_stdout(out):
                    self.ex.run_command(["env"], redirects=[(">", path)])
            self.assertEqual(self.ex._last_exit_code, 0)
            self.assertEqual(out.getvalue(), "")
            with open(path, encoding="utf-8") as f:
                self.assertIn("PSHELL_REDICTEST=v1\n", f.read())

    def test_dirs_redirect_writes_file(self):
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dirs.txt")
            out = io.StringIO()
            try:
                with redirect_stdout(out):
                    self.ex.run_command(["pushd", d])
                self.ex.run_command(["dirs"], redirects=[(">", path)])
                self.assertEqual(out.getvalue(), "")
                with open(path, encoding="utf-8") as f:
                    content = f.read()
                self.assertIn(os.path.realpath(d), content)
                self.assertTrue(content.endswith("\n"))
            finally:
                if os.getcwd() != start:
                    os.chdir(start)
                self.ex._dir_stack.clear()

    def test_true_redirect_creates_empty_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.txt")
            with redirect_stdout(io.StringIO()):
                self.ex.run_command(["true"], redirects=[(">", path)])
            self.assertEqual(self.ex._last_exit_code, 0)
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "")

    def test_type_not_found_goes_to_stderr_redirect(self):
        with tempfile.TemporaryDirectory() as d:
            err = os.path.join(d, "e.txt")
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.ex.run_command(
                    ["type", "definitely_not_a_command_xyz"], redirects=[("2>", err)]
                )
            self.assertEqual(self.ex._last_exit_code, 1)
            with open(err, encoding="utf-8") as f:
                self.assertIn("not found", f.read())

    def test_unwritable_target_exit_1(self):
        with redirect_stderr(io.StringIO()):
            self.ex.run_command(
                ["pwd"], redirects=[(">", "/nonexistent_dir_xyz/p.txt")]
            )
        self.assertEqual(self.ex._last_exit_code, 1)

    def test_exit_with_redirect(self):
        """`exit` inside a redirect still raises SystemExit and creates the file."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.txt")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    self.ex.run_command(["exit", "3"], redirects=[(">", path)])
            self.assertEqual(cm.exception.code, 3)
            self.assertTrue(os.path.exists(path))


class TestPipelineRedirects(unittest.TestCase):
    """Redirects applied to pipelines (stdin to first, stdout/stderr from last)."""

    def test_pipeline_stdout_redirect(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            path = f.name
        try:
            # print hello | copy stdin to stdout, redirect to file
            ex.run_pipeline(
                [
                    [sys.executable, "-c", "print('hello')"],
                    [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
                ],
                redirects=[(">", path)],
            )
            with open(path, encoding="utf-8") as r:
                self.assertEqual(r.read().strip(), "hello")
        finally:
            os.unlink(path)


class TestMkdirBuiltin(unittest.TestCase):
    """mkdir reports unrecognized options and missing operands (exit code 1)."""

    def _run_mkdir(self, argv):
        from contextlib import redirect_stderr
        from pyshell.builtins import run_mkdir
        err = io.StringIO()
        with redirect_stderr(err):
            ok = run_mkdir(argv)
        return ok, err.getvalue()

    def test_unknown_flag_errors(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "x")
            ok, err = self._run_mkdir(["mkdir", "--bogus", target])
            self.assertFalse(ok)
            self.assertIn("unrecognized option", err)
            self.assertFalse(os.path.exists(target))  # nothing created

    def test_missing_operand_errors(self):
        ok, err = self._run_mkdir(["mkdir"])
        self.assertFalse(ok)
        self.assertIn("missing operand", err)

    def test_parents_still_creates(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "a", "b")
            ok, _ = self._run_mkdir(["mkdir", "-p", target])
            self.assertTrue(ok)
            self.assertTrue(os.path.isdir(target))

    def test_run_command_sets_exit_code_1(self):
        from contextlib import redirect_stderr
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        with redirect_stderr(io.StringIO()):
            ex.run_command(["mkdir", "--bogus", "x"])
        self.assertEqual(ex._last_exit_code, 1)


class TestStdoutToStderrRedirect(unittest.TestCase):
    """> &2 / 1>&2 send stdout to stderr, sharing an open stderr file."""

    def setUp(self):
        self.ex = Executor()
        self.ex.set_exit_callback(lambda code: None)

    def test_shares_open_stderr_file(self):
        from pyshell.executor import _apply_redirects

        with tempfile.TemporaryDirectory() as d:
            err = os.path.join(d, "err.txt")
            stdout_f, stderr_f, _, _ = _apply_redirects([("2>", err), (">&2", None)])
            try:
                self.assertIs(stdout_f, stderr_f)
            finally:
                stdout_f.close()

    def test_dup_without_stderr_file(self):
        """With no 2> file, >&2 dups the real stderr fd — never sys.stderr
        itself, so the caller can always close what it got."""
        from pyshell.executor import _apply_redirects

        stdout_f, stderr_f, _, _ = _apply_redirects([(">&2", None)])
        try:
            self.assertIsNotNone(stdout_f)
            self.assertIsNone(stderr_f)
            self.assertIsNot(stdout_f, sys.stderr)
        finally:
            if stdout_f is not None:
                stdout_f.close()

    def test_dup_before_stderr_file_not_shared(self):
        """bash ordering: `>&2 2>f` sends stdout to the terminal, stderr to f."""
        from pyshell.executor import _apply_redirects

        with tempfile.TemporaryDirectory() as d:
            err = os.path.join(d, "err.txt")
            stdout_f, stderr_f, _, _ = _apply_redirects([(">&2", None), ("2>", err)])
            try:
                self.assertIsNot(stdout_f, stderr_f)
            finally:
                for f in (stdout_f, stderr_f):
                    if f is not None:
                        f.close()

    def test_end_to_end_shared_file(self):
        with tempfile.TemporaryDirectory() as d:
            err = os.path.join(d, "err.txt")
            self.ex.run_command(
                ["echo", "hi"], redirects=[("2>", err), (">&2", None)]
            )
            self.assertEqual(self.ex._last_exit_code, 0)
            with open(err, encoding="utf-8") as f:
                self.assertEqual(f.read(), "hi\n")

    def test_bare_stdout_redirect_creates_file(self):
        """A redirect with no command still applies (bash: `> f` truncates)."""
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out.txt")
            self.ex.run_command([], redirects=[(">", out)])
            self.assertEqual(self.ex._last_exit_code, 0)
            self.assertTrue(os.path.exists(out))

    def test_bare_redirect_unwritable_target(self):
        """A bare redirect whose target cannot open exits 1, not a crash."""
        with redirect_stderr(io.StringIO()):
            self.ex.run_command([], redirects=[(">", "/nonexistent_dir_xyz/out.txt")])
        self.assertEqual(self.ex._last_exit_code, 1)


class TestBackgroundOutput(unittest.TestCase):
    """Background jobs write where the shell's output would (bash prints
    background output on the terminal, not into a void)."""

    def setUp(self):
        self.ex = Executor()
        self.ex.set_exit_callback(lambda code: None)

    def test_background_redirect_file_receives_output(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "bg.txt")
            self.ex.run_command(
                ["echo", "bg"], redirects=[(">", out)], background=True
            )
            self.ex._jobs[0]["procs"][0].wait(timeout=5)
            with open(out, encoding="utf-8") as f:
                self.assertEqual(f.read(), "bg\n")

    def test_background_inherits_shell_stdout(self):
        """A fileno-backed sys.stdout is inherited by the background job."""
        from pyshell.executor import _has_fileno

        rfd, wfd = os.pipe()
        old = sys.stdout
        buf = open(wfd, "w", encoding="utf-8")  # owns wfd; buf.close() closes it
        try:
            sys.stdout = buf
            self.assertTrue(_has_fileno(sys.stdout))
            self.ex.run_command(["echo", "bgpipe"], background=True)
            self.ex._jobs[0]["procs"][0].wait(timeout=5)
        finally:
            sys.stdout = old
            buf.close()
        with os.fdopen(rfd, "r", encoding="utf-8") as f:
            data = f.read()
        self.assertIn("bgpipe\n", data)

    def test_background_pipeline_stage_redirect(self):
        """Each background stage honors its own stdout redirect (bash:
        `cmd > f | next` writes f; the next stage sees EOF)."""
        py = sys.executable
        with tempfile.TemporaryDirectory() as d:
            f1 = os.path.join(d, "s1.txt")
            f2 = os.path.join(d, "s2.txt")
            self.ex.run_pipeline(
                [
                    [py, "-c", "print('hello')"],
                    [py, "-c", "import sys; print('GOT' + repr(sys.stdin.read()))"],
                ],
                background=True,
                segment_redirects=[[(">", f1)], [(">", f2)]],
            )
            for p in self.ex._jobs[0]["procs"]:
                p.wait(timeout=10)
            self.ex._jobs.clear()
            with open(f1, encoding="utf-8") as f:
                self.assertEqual(f.read(), "hello\n")
            with open(f2, encoding="utf-8") as f:
                # Stage 1's redirect consumed its output: no pipe, so stage 2
                # read EOF ("").
                self.assertEqual(f.read(), "GOT''\n")

    def test_background_pipeline_true_stage_creates_redirect_file(self):
        """A `true` stage in a background pipeline still creates its redirect
        target (bash: `true > f | cat &` creates f)."""
        py = sys.executable
        with tempfile.TemporaryDirectory() as d:
            f1 = os.path.join(d, "s1.txt")
            f2 = os.path.join(d, "s2.txt")
            self.ex.run_pipeline(
                [
                    ["true"],
                    [py, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
                ],
                background=True,
                segment_redirects=[[(">", f1)], [(">", f2)]],
            )
            for p in self.ex._jobs[0]["procs"]:
                p.wait(timeout=10)
            self.ex._jobs.clear()
            self.assertTrue(os.path.exists(f1))
            self.assertTrue(os.path.exists(f2))
            with open(f2, encoding="utf-8") as f:
                self.assertEqual(f.read(), "")


class TestEnvRefresh(unittest.TestCase):
    """os.environ mutations are visible to the namespace on next use."""

    def setUp(self):
        self.ex = Executor()
        self.ex.set_exit_callback(lambda code: None)

    def test_env_mutation_visible(self):
        key = "PSHELL_ENV_TEST"
        os.environ[key] = "first"
        try:
            ns = self.ex._get_namespace()
            self.assertEqual(ns[key], "first")
            os.environ[key] = "second"
            ns = self.ex._get_namespace()
            self.assertEqual(ns[key], "second")
        finally:
            os.environ.pop(key, None)

    def test_env_removal_drops_key(self):
        key = "PSHELL_ENV_REMOVED"
        os.environ[key] = "x"
        try:
            self.ex._get_namespace()
            del os.environ[key]
            ns = self.ex._get_namespace()
            self.assertNotIn(key, ns)
        finally:
            os.environ.pop(key, None)

    def test_python_assignment_not_clobbered(self):
        key = "PSHELL_ENV_USER"
        os.environ[key] = "envval"
        try:
            self.ex._get_namespace()
            self.ex.run_python(f"{key} = 'mine'", f"{key} = 'mine'")
            os.environ[key] = "envval2"
            ns = self.ex._get_namespace()
            self.assertEqual(ns[key], "mine")
        finally:
            os.environ.pop(key, None)

    def test_env_cannot_shadow_shell_state(self):
        with unittest.mock.patch.dict(os.environ, {"last_exit_code": "999"}):
            ns = self.ex._get_namespace()
            self.assertEqual(ns["last_exit_code"], 0)

    def test_dollar_var_sees_mutation(self):
        key = "PSHELL_ENV_DOLLAR"
        os.environ[key] = "old"
        try:
            self.ex._get_namespace()
            os.environ[key] = "new"
            with redirect_stdout(io.StringIO()) as buf:
                self.ex.run_command(["echo", f"${key}"])
            self.assertEqual(buf.getvalue().strip(), "new")
        finally:
            os.environ.pop(key, None)


class TestWaitpidStatusSync(unittest.TestCase):
    """Raw waitpid statuses are synced into Popen so poll() stays truthful.

    After os.waitpid reaps a Popen-managed child, CPython's poll()/wait()
    would hit ECHILD and report 0; _process_stopped and the fg wait loops
    now write the consumed status into proc.returncode.
    """

    def test_process_stopped_syncs_exit_status(self):
        if os.name == "nt":
            self.skipTest("waitpid semantics are Unix-only")
        from pyshell.executor import _process_stopped

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time, sys; time.sleep(0.15); sys.exit(3)"]
        )
        # Let the child exit without polling (poll would reap it first).
        time.sleep(0.6)
        self.assertFalse(_process_stopped(proc))
        self.assertEqual(proc.poll(), 3)

    def test_process_stopped_detects_stop(self):
        if os.name == "nt" or not hasattr(os, "WIFSTOPPED"):
            self.skipTest("Unix-only stop detection")
        from pyshell.executor import _process_stopped

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(5)"]
        )
        try:
            # SIGSTOP, not SIGTSTP: a stop event looks identical to waitpid
            # either way, but SIGTSTP can be SIG_IGN in non-terminal
            # environments (job-control signals are ignored in some sandboxes
            # and harnesses), which would make the child never stop.
            os.kill(proc.pid, signal.SIGSTOP)
            stopped = False
            deadline = time.time() + 5
            while time.time() < deadline:
                if _process_stopped(proc):
                    stopped = True
                    break
                time.sleep(0.02)
            self.assertTrue(stopped)
        finally:
            try:
                os.kill(proc.pid, signal.SIGCONT)
            except (ProcessLookupError, OSError):
                pass
            proc.wait(timeout=10)


class TestExitFromReturncode(unittest.TestCase):
    """Negative returncodes (signal death) normalize to bash's 128+N."""

    def test_normal_codes_pass_through(self):
        self.assertEqual(_exit_from_returncode(0), 0)
        self.assertEqual(_exit_from_returncode(2), 2)

    def test_none_is_zero(self):
        self.assertEqual(_exit_from_returncode(None), 0)

    def test_signal_becomes_128_plus_signum(self):
        self.assertEqual(_exit_from_returncode(-signal.SIGTERM), 143)
        self.assertEqual(_exit_from_returncode(-signal.SIGKILL), 137)


class TestRunCatBuiltin(unittest.TestCase):
    """run_cat returns (contents, exit code); errors go to stderr with a
    plain strerror, not an errno repr."""

    def test_success(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("hello\n")
            out, rc = run_cat(["cat", p])
            self.assertEqual(out, "hello\n")
            self.assertEqual(rc, 0)

    def test_missing_file_fails(self):
        missing = os.path.join(tempfile.gettempdir(), "no_such_file_xyz_q.txt")
        err = io.StringIO()
        with redirect_stderr(err):
            out, rc = run_cat(["cat", missing])
        self.assertEqual(out, "")
        self.assertEqual(rc, 1)
        self.assertIn("No such file or directory", err.getvalue())
        self.assertNotIn("[Errno", err.getvalue())

    def test_missing_file_still_concatenates_good_ones(self):
        with tempfile.TemporaryDirectory() as d:
            good = os.path.join(d, "g.txt")
            with open(good, "w", encoding="utf-8") as f:
                f.write("ok\n")
            missing = os.path.join(d, "m.txt")
            err = io.StringIO()
            with redirect_stderr(err):
                out, rc = run_cat(["cat", good, missing])
            self.assertEqual(out, "ok\n")
            self.assertEqual(rc, 1)


class TestBuiltinShellFixes(unittest.TestCase):
    """cd semantics, env operands, help exit code — bash parity."""

    def test_cd_empty_string_is_noop(self):
        # bash: `cd ""` stays put with rc 0 (no home jump).
        start = os.getcwd()
        result = run_builtin_command("cd", [""])
        self.assertEqual(result, "")
        self.assertEqual(os.getcwd(), start)

    def test_cd_whitespace_only_raises(self):
        # bash: `cd "  "` is a bad path — error, not home.
        start = os.getcwd()
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(FileNotFoundError):
                run_builtin_command("cd", ["  "])
        self.assertEqual(os.getcwd(), start)

    def test_cd_missing_dir_has_no_home_fallback(self):
        # Old pyshell silently cd'd into ~/target when ./target did not
        # exist; bash errors instead.
        home = tempfile.mkdtemp()
        work = tempfile.mkdtemp()
        target = os.path.join(home, "target")
        os.mkdir(target)
        old_home = os.environ.get("HOME")
        old_cwd = os.getcwd()
        try:
            os.environ["HOME"] = home
            os.chdir(work)
            with self.assertRaises(FileNotFoundError):
                run_builtin_command("cd", ["target"])
            # Compare resolved paths: macOS temp dirs are behind /var →
            # /private/var symlinks and getcwd() returns the real path.
            self.assertEqual(
                os.path.realpath(os.getcwd()), os.path.realpath(work)
            )
        finally:
            os.chdir(old_cwd)
            if old_home is not None:
                os.environ["HOME"] = old_home
            else:
                os.environ.pop("HOME", None)
            for p in (target, home, work):
                os.rmdir(p)

    def test_help_unknown_topic_returns_1(self):
        err = io.StringIO()
        with redirect_stderr(err):
            result = run_builtin_command("help", ["nosuchtopic_xyz"])
        self.assertEqual(result, 1)
        self.assertIn("nosuchtopic_xyz", err.getvalue())

    def test_env_with_operands_runs_external_command(self):
        # bash: `env FOO=1 echo hi` runs echo hi; the builtin is bare-env only.
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_command(["env", "FOO=1", "echo", "hi"])
        self.assertIn("hi", out.getvalue())
        self.assertEqual(ex._last_exit_code, 0)

    def test_env_bare_still_builtin(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_command(["env"])
        self.assertIn("=", out.getvalue())

    def test_signal_exit_code_is_128_plus_signum(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        code_py = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        with unittest.mock.patch(
            "pyshell.executor._job_control_available", lambda: False
        ):
            ex.run_command([sys.executable, "-c", code_py])
        self.assertEqual(ex._last_exit_code, 143)


class TestPythonPipelineStageFixes(unittest.TestCase):
    """A stage's value reaches the next stage; `<` redirects wire stdin."""

    def _stage(self, source, stdin_text=None, stdin_file=None):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        return ex._run_python_pipeline_stage(source, stdin_text, stdin_file)

    def test_expression_value_is_stage_output(self):
        # Old code dropped the run_python result: `x | cat` lost the value.
        self.assertEqual(self._stage("2 + 2"), "4\n")

    def test_statement_stage_captures_printed_output(self):
        self.assertEqual(self._stage("print('hi')"), "hi\n")

    def test_string_value_is_verbatim_data(self):
        # No added newline: the value IS pipe data.
        self.assertEqual(self._stage("sys.stdin.read()", "abc\n"), "abc\n")

    def test_redirect_file_beats_piped_input(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "in.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("from-file\n")
            f = open(p, "r", encoding="utf-8")
            try:
                self.assertEqual(
                    self._stage("sys.stdin.read()", "piped\n", f), "from-file\n"
                )
            finally:
                f.close()


class TestStdoutFlushOrdering(unittest.TestCase):
    """run_command flushes pending Python output before spawning a child,
    so piped output keeps source order."""

    def test_python_output_precedes_child_output(self):
        rfd, wfd = os.pipe()
        w = os.fdopen(wfd, "w", encoding="utf-8")
        old = sys.stdout
        sys.stdout = w
        try:
            print("parent")  # buffered — not yet in the pipe
            ex = Executor()
            ex.set_exit_callback(lambda code: None)
            with unittest.mock.patch(
                "pyshell.executor._job_control_available", lambda: False
            ):
                ex.run_command([sys.executable, "-c", "print('child')"])
            w.flush()
        finally:
            sys.stdout = old
            w.close()
        with os.fdopen(rfd, "r", encoding="utf-8") as r:
            data = r.read()
        self.assertEqual(data.splitlines(), ["parent", "child"])


class TestPipelineFdChaining(unittest.TestCase):
    """Regression: consecutive external stages are fd-chained, not serialized.

    The old code ran each stage's `communicate()` before starting the next,
    so an infinite producer (`yes | head -1`) deadlocked: the producer was
    waited on before the consumer ever ran. Chaining launches stages and
    wires stdout->stdin as pipes, so both run concurrently and the consumer's
    exit SIGPIPEs the producer.
    """

    # Rate-limited infinite producer: prints 1, 2, 3, ... flushed immediately
    # so a consumer reading one line gets it without waiting for the pipe to
    # fill, then dies of SIGPIPE when that consumer exits.
    _YES = (
        "import time\n"
        "n = 0\n"
        "while True:\n"
        "    n += 1\n"
        "    print(n, flush=True)\n"
        "    time.sleep(0.01)"
    )

    def _yes(self):
        return [sys.executable, "-c", self._YES]

    def test_infinite_producer_does_not_deadlock(self):
        """`yes | head -1` must return promptly (old code hung forever)."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        head = [sys.executable, "-c", "import sys; print(sys.stdin.readline(), end='')"]
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline([self._yes(), head])
        self.assertEqual(out.getvalue().strip(), "1")
        self.assertEqual(ex._last_exit_code, 0)

    def test_producer_into_true_does_not_deadlock(self):
        """`yes | true` must return: true closes the pipe, SIGPIPE kills yes."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_pipeline([self._yes(), ["true"]])
        self.assertEqual(ex._last_exit_code, 0)

    def test_producer_into_python_stage_does_not_deadlock(self):
        """An infinite external producer feeding a Python stage must not hang.

        Stage 0 is classified external (segment_python=False) so the producer
        runs as a subprocess; stage 1 is a Python stage (segment_python=True)
        that reads one line from the chained stream.
        """
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline(
                [self._yes(), ["python-stage"]],
                segment_sources=[
                    "yes-producer",
                    "import sys; line = sys.stdin.readline(); print(line, end='')",
                ],
                segment_python=[False, True],
            )
        # The Python stage read the producer's first line.
        self.assertIn("1", out.getvalue())

    def test_chained_stages_preserve_output(self):
        """Three-stage external chain: a | b | c wires stdout->stdin correctly."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline(
                [
                    [sys.executable, "-c", "print('alpha'); print('beta'); print('gamma')"],
                    [sys.executable, "-c", "import sys; [print(l.strip().upper()) for l in sys.stdin]"],
                    [sys.executable, "-c", "import sys; data = sys.stdin.read(); print(len(data.strip().splitlines()))"],
                ]
            )
        # Last stage counts 3 lines.
        self.assertEqual(out.getvalue().strip(), "3")

    def test_large_output_through_chain_no_deadlock(self):
        """More data than the pipe buffer: chaining must not deadlock."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        producer = [sys.executable, "-c", "for i in range(50000): print(i)"]
        counter = [sys.executable, "-c", "import sys; print(sum(1 for _ in sys.stdin))"]
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline([producer, counter])
        self.assertEqual(out.getvalue().strip(), "50000")

    def test_chain_exit_code_is_last_stage(self):
        """Pipeline exit code comes from the last stage, not a chained producer."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        ex.run_pipeline(
            [
                [sys.executable, "-c", "import sys; sys.exit(0)"],
                [sys.executable, "-c", "import sys; sys.exit(3)"],
            ]
        )
        self.assertEqual(ex._last_exit_code, 3)

    def test_chain_unresolvable_last_stage_127(self):
        """A chained producer feeding an unresolvable stage still reports 127."""
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_pipeline(
                [
                    [sys.executable, "-c", "print('data')"],
                    ["no_such_command_xyz_12345"],
                ]
            )
        self.assertEqual(ex._last_exit_code, 127)
        self.assertIn("no_such_command_xyz_12345", err.getvalue())


class TestPwdEnvUpdate(unittest.TestCase):
    """Regression: cd/pushd/popd keep $PWD in sync with the real cwd."""

    def test_cd_updates_pwd(self):
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                run_builtin_command("cd", [tmpdir])
                self.assertEqual(os.environ.get("PWD"), os.path.realpath(os.getcwd()))
            finally:
                os.chdir(start)
                update_pwd_env()

    def test_pushd_popd_update_pwd(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                ex.run_command(["pushd", tmpdir])
                self.assertEqual(os.environ.get("PWD"), os.path.realpath(os.getcwd()))
                ex.run_command(["popd"])
                self.assertEqual(os.environ.get("PWD"), os.path.realpath(os.getcwd()))
            finally:
                os.chdir(start)
                update_pwd_env()


class TestSelfDupRedirects(unittest.TestCase):
    """Regression: self-duplicate redirects (>&1, 1>&1, 2>&2) are bash no-ops.

    The old code warned "unsupported redirect: >&1" for every fd-dup form
    that was not exactly 2>&1 or >&2. Bash accepts self-dups silently.
    """

    def test_self_dups_are_silent(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_command(
                [sys.executable, "-c", "print('ok')"],
                redirects=[(">&1", None)],
            )
            ex.run_command(
                [sys.executable, "-c", "print('ok')"],
                redirects=[("1>&1", None)],
            )
            ex.run_command(
                [sys.executable, "-c", "print('ok')"],
                redirects=[("2>&2", None)],
            )
        self.assertEqual(err.getvalue(), "")

    def test_non_self_dups_still_warn(self):
        ex = Executor()
        ex.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_command(
                [sys.executable, "-c", "print('ok')"],
                redirects=[("1>&0", None)],
            )
        self.assertIn("unsupported redirect", err.getvalue())


class TestProcessGroupKwargs(unittest.TestCase):
    """Regression (preexec_fn in a threaded process): CPython documents
    preexec_fn as unsafe when the parent has other threads — and pyshell runs
    drain/feed/writer threads for captures, pipelines, and here-strings.
    3.11+ uses the native process_group parameter (setpgid in C in the child);
    3.10 keeps the preexec_fn fallback."""

    @unittest.skipIf(os.name == "nt", "POSIX process groups only")
    def test_kwargs_mapping(self):
        from pyshell.executor import _process_group_kwargs
        kw = _process_group_kwargs(None)
        self.assertEqual(len(kw), 1)
        if sys.version_info >= (3, 11):
            self.assertEqual(kw, {"process_group": 0})
        else:
            self.assertIn("preexec_fn", kw)
        kw = _process_group_kwargs(4321)
        if sys.version_info >= (3, 11):
            self.assertEqual(kw, {"process_group": 4321})
        else:
            self.assertIn("preexec_fn", kw)

    @unittest.skipIf(os.name == "nt", "POSIX process groups only")
    def test_child_leads_own_group(self):
        from pyshell.executor import _process_group_kwargs
        proc = subprocess.Popen(
            [sys.executable, "-c", "import os; print(os.getpgid(0), end='')"],
            stdout=subprocess.PIPE, text=True,
            **_process_group_kwargs(None),
        )
        try:
            out, _ = proc.communicate(timeout=20)
            self.assertEqual(int(out.strip()), proc.pid)
        finally:
            if proc.poll() is None:
                proc.kill()

    @unittest.skipIf(os.name == "nt", "POSIX process groups only")
    def test_later_child_joins_first_group(self):
        from pyshell.executor import _process_group_kwargs
        first = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            **_process_group_kwargs(None),
        )
        try:
            second = subprocess.Popen(
                [sys.executable, "-c", "import os; print(os.getpgid(0), end='')"],
                stdout=subprocess.PIPE, text=True,
                **_process_group_kwargs(first.pid),
            )
            try:
                out, _ = second.communicate(timeout=20)
                self.assertEqual(int(out.strip()), first.pid)
            finally:
                if second.poll() is None:
                    second.kill()
        finally:
            first.kill()
            first.wait(timeout=5)


class TestAliasQueryForm(unittest.TestCase):
    """Regression (silent no-op): `alias name` printed nothing even though the
    help text promised the query form; bash prints the definition and exits 1
    for a missing name. Several `a=1 b=2` definitions each take effect; the
    joined unquoted form (`alias ll=ls -la`) still defines ll="ls -la"."""

    def setUp(self):
        self.ex = Executor()
        self.ex.set_exit_callback(lambda code: None)

    def test_query_prints_definition(self):
        self.ex.run_command(["alias", "zzq=echo x"])
        out = io.StringIO()
        with redirect_stdout(out):
            self.ex.run_command(["alias", "zzq"])
        self.assertEqual(out.getvalue().strip(), "zzq=echo x")
        self.assertEqual(self.ex._last_exit_code, 0)

    def test_query_missing_name_exits_1(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.ex.run_command(["alias", "zzq_nope"])
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(self.ex._last_exit_code, 1)

    def test_multiple_definitions(self):
        self.ex.run_command(["alias", "zzq_a=1", "zzq_b=2"])
        self.assertEqual(self.ex._aliases.get("zzq_a"), "1")
        self.assertEqual(self.ex._aliases.get("zzq_b"), "2")

    def test_joined_definition_with_spaces(self):
        self.ex.run_command(["alias", "ll=ls", "-la"])
        self.assertEqual(self.ex._aliases.get("ll"), "ls -la")


class TestMkdirErrorMessage(unittest.TestCase):
    """Regression (raw errno repr): mkdir said `[Errno 17] File exists: 'md'`;
    bash says `mkdir: cannot create directory 'md': File exists` — plain
    strerror, like run_cat/run_ls_dir already do."""

    def test_existing_directory_message(self):
        from pyshell.builtins import run_mkdir
        with tempfile.TemporaryDirectory() as d:
            existing = os.path.join(d, "md")
            os.mkdir(existing)
            err = io.StringIO()
            with redirect_stderr(err):
                ok = run_mkdir(["mkdir", existing])
            self.assertFalse(ok)
            msg = err.getvalue()
            self.assertIn("cannot create directory", msg)
            self.assertIn("File exists", msg)
            self.assertNotIn("[Errno", msg)


class TestJobStatusVocabulary(unittest.TestCase):
    """Regression (mixed vocabulary): the jobs table printed lowercase
    'running'/'done' while prune notices said 'Done'/'Terminated'. User-facing
    text now derives from one place (_job_display/_finished_state, bash-style
    capitalized); the shell.jobs() API keeps its lowercase contract."""

    def test_finished_state_words(self):
        from pyshell.executor import _finished_state
        self.assertEqual(_finished_state(0), "Done")
        # bash: a nonzero normal exit is "Exit N", not "Done".
        self.assertEqual(_finished_state(1), "Exit 1")
        self.assertEqual(_finished_state(3), "Exit 3")
        self.assertEqual(_finished_state(-15), "Terminated")

    def test_jobs_table_uses_capitalized_words(self):
        from pyshell.executor import _run_builtin_jobs
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=20)
        buf = io.StringIO()
        with redirect_stdout(buf):
            _run_builtin_jobs([{"id": 1, "procs": [proc], "cmd": "true"}])
        self.assertIn("Done", buf.getvalue())

    def test_running_job_shows_running(self):
        from pyshell.executor import _job_display
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"])
        try:
            self.assertEqual(_job_display([proc], proc.pid), "Running")
        finally:
            proc.kill()
            proc.wait(timeout=5)


class TestShellAssignment(unittest.TestCase):
    """Shell-side assignment (bash convenience on shell-routed lines): leading
    ``NAME=value`` words are assignments, never command names. A bare
    assignment stores a shell variable in the shared namespace (visible to
    $VAR expansion and Python, not the environment — like bash, children see
    it only via export, which does not exist yet); assignments before a
    command join only that command's environment and do not persist. Values
    are var/tilde-expanded, never globbed (bash rule)."""

    def setUp(self):
        self.ex = Executor()
        self.ex.set_exit_callback(lambda code: None)

    def test_bare_assignment_stores_in_namespace(self):
        self.ex.run_command(["zzq_a=hello_zz"])
        self.assertEqual(self.ex._get_namespace().get("zzq_a"), "hello_zz")
        self.assertEqual(self.ex._last_exit_code, 0)

    def test_bare_assignment_empty_value(self):
        self.ex.run_command(["zzq_e="])
        self.assertEqual(self.ex._get_namespace().get("zzq_e"), "")
        self.assertEqual(self.ex._last_exit_code, 0)

    def test_bare_assignment_expands_vars(self):
        self.ex._get_namespace()["zzq_src"] = "from_zz"
        self.ex.run_command(["zzq_dst=$zzq_src"])
        self.assertEqual(self.ex._get_namespace().get("zzq_dst"), "from_zz")

    def test_bare_assignment_value_is_not_globbed(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "zzq_x1.py"), "w").close()
            start = os.getcwd()
            try:
                os.chdir(d)
                self.ex.run_command(["zzq_g=zzq_*.py"])
                self.assertEqual(self.ex._get_namespace().get("zzq_g"), "zzq_*.py")
            finally:
                os.chdir(start)

    def test_bare_assignment_applies_redirect(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "out_zz.txt")
            self.ex.run_command(["zzq_r=1"], redirects=[(">", p)])
            self.assertEqual(self.ex._last_exit_code, 0)
            self.assertTrue(os.path.exists(p))

    def test_prefix_does_not_persist(self):
        os.environ.pop("zzq_pre", None)
        self.ex.run_command(["zzq_pre=1_zz", "true"])
        self.assertEqual(self.ex._last_exit_code, 0)
        self.assertNotIn("zzq_pre", os.environ)
        self.assertNotIn("zzq_pre", self.ex._get_namespace())

    def test_prefix_restores_previous_value(self):
        os.environ["zzq_saved_zz"] = "orig_zz"
        try:
            self.ex.run_command(["zzq_saved_zz=new_zz", "true"])
            self.assertEqual(os.environ.get("zzq_saved_zz"), "orig_zz")
        finally:
            os.environ.pop("zzq_saved_zz", None)

    def test_prefix_missing_command_is_127(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.ex.run_command(["zzq_P=1", "nosuchcmd_zzq"])
        self.assertEqual(self.ex._last_exit_code, 127)
        self.assertIn("nosuchcmd_zzq", err.getvalue())

    def test_protected_name_refused(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.ex.run_command(["sys=/tmp_zz"])
        self.assertEqual(self.ex._last_exit_code, 1)
        self.assertIn("shell-managed", err.getvalue())
        self.assertIs(self.ex._get_namespace().get("sys"), sys)

    def test_assignment_after_command_is_plain_arg(self):
        # Only leading words are assignments: `true X=1` passes X=1 as an arg.
        self.ex.run_command(["true", "zzq_late=1"])
        self.assertEqual(self.ex._last_exit_code, 0)
        self.assertNotIn("zzq_late", self.ex._get_namespace())

    def test_split_helper(self):
        from pyshell.executor import _split_assignments
        env = {"zzq_k": "v_zz"}
        assigns, rest = _split_assignments(["zzq_x=1", "zzq_y=$zzq_k", "cmd"], env)
        self.assertEqual(assigns, [("zzq_x", "1"), ("zzq_y", "v_zz")])
        self.assertEqual(rest, ["cmd"])
        assigns, rest = _split_assignments(["cmd", "zzq_x=1"], env)
        self.assertEqual(assigns, [])
        self.assertEqual(rest, ["cmd", "zzq_x=1"])


# ---------------------------------------------------------------------------
# Command-execution audit fixes (redirect fd model, pipeline stage failures,
# exec fallbacks, job state/notices, kill/mkdir/pushd/lookup-cache).
# End-to-end coverage through real scripts and a pty: tests/test_e2e_jobs.py.
# ---------------------------------------------------------------------------


def _quiet_executor():
    ex = Executor()
    ex.set_exit_callback(lambda code: None)
    return ex


class TestOpenRedirectsFdModel(unittest.TestCase):
    """_open_redirects models fds 1/2 in order, like bash."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _open(self, redirects):
        from pyshell.executor import _open_redirects
        result = _open_redirects(redirects)
        self.addCleanup(lambda: [f.close() for f in result[:3] if f is not None])
        return result

    def test_dup_then_stdout_redirect_targets_original_stdout(self):
        e, o = os.path.join(self.d, "e"), os.path.join(self.d, "o")
        out_f, err_f, _in, to_stdout, to_orig = self._open([("2>", e), ("2>&1", None), (">", o)])
        self.assertTrue(to_orig)  # `2>e 2>&1 >o`: stderr → the original stdout, not e
        self.assertFalse(to_stdout)
        self.assertIsNone(err_f)
        self.assertEqual(out_f.name, o)
        self.assertTrue(os.path.exists(e))  # still created, like bash

    def test_dup_captures_stdout_file_at_that_point(self):
        a, b = os.path.join(self.d, "a"), os.path.join(self.d, "b")
        out_f, err_f, _in, to_stdout, to_orig = self._open([(">", a), ("2>&1", None), (">", b)])
        self.assertEqual(err_f.name, a)  # `>a 2>&1 >b`: stderr → a
        self.assertEqual(out_f.name, b)
        self.assertFalse(to_stdout or to_orig)

    def test_plain_dup_follows_stdout(self):
        _o, err_f, _in, to_stdout, to_orig = self._open([("2>&1", None)])
        self.assertTrue(to_stdout)
        self.assertFalse(to_orig)
        self.assertIsNone(err_f)

    def test_file_then_dup_shares_the_file(self):
        f = os.path.join(self.d, "f")
        out_f, err_f, _in, _s, _o = self._open([(">", f), ("2>&1", None)])
        self.assertIs(out_f, err_f)

    def test_apply_redirects_resolves_orig_stdout_to_a_dup(self):
        from pyshell.executor import _apply_redirects
        o = os.path.join(self.d, "o")
        out_f, err_f, _in, to_stdout = _apply_redirects([("2>&1", None), (">", o)])
        try:
            self.assertFalse(to_stdout)
            self.assertIsNotNone(err_f)  # a closable dup of the shell's stdout
            self.assertIsNot(err_f, sys.stdout)
        finally:
            out_f.close()
            err_f.close()

    def test_builtin_dup_then_redirect_writes_stderr_to_previous_stdout(self):
        ex = _quiet_executor()
        o = os.path.join(self.d, "o")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            ex.run_command(["type", "nosuch_cmd_zq"], redirects=[("2>&1", None), (">", o)])
        self.assertIn("nosuch_cmd_zq: not found", out.getvalue())
        self.assertEqual(err.getvalue(), "")


class TestPipelineStageRedirectsAndFailures(unittest.TestCase):
    """Per-stage stderr redirects are honored; a failed stage fails alone."""

    def test_builtin_stage_stderr_to_devnull(self):
        ex = _quiet_executor()
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            ex.run_pipeline(
                [["type", "nosuch_cmd_zq"], ["cat"]],
                segment_redirects=[[("2>", os.devnull)], []],
            )
        self.assertNotIn("nosuch_cmd_zq", err.getvalue())

    def test_builtin_stage_dup_feeds_pipe(self):
        ex = _quiet_executor()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            ex.run_pipeline(
                [["type", "nosuch_cmd_zq"], ["cat"]],
                segment_redirects=[[("2>&1", None)], []],
            )
        self.assertIn("nosuch_cmd_zq: not found", out.getvalue())
        self.assertNotIn("nosuch_cmd_zq", err.getvalue())

    def test_external_stage_stderr_redirect_wins_when_capturing(self):
        ex = _quiet_executor()
        code = "import sys; sys.stderr.write('ERRTEXT')"
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            ex.run_pipeline(
                [[sys.executable, "-c", "print(1)"], [sys.executable, "-c", code]],
                segment_redirects=[[], [("2>", os.devnull)]],
            )
        self.assertNotIn("ERRTEXT", err.getvalue())

    def test_unresolvable_first_stage_does_not_abort(self):
        ex = _quiet_executor()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            ex.run_pipeline(
                [
                    ["no_such_command_zq"],
                    [sys.executable, "-c", "import sys; print('n=%d' % len(sys.stdin.read()))"],
                ]
            )
        self.assertEqual(ex._last_exit_code, 0)  # the last stage's status
        self.assertIn("n=0", out.getvalue())  # it ran, reading EOF
        self.assertIn("command not found: no_such_command_zq", err.getvalue())

    def test_stage_redirect_failure_does_not_abort(self):
        ex = _quiet_executor()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            ex.run_pipeline(
                [["cat"], [sys.executable, "-c", "print('ran')"]],
                segment_redirects=[[("<", "/nonexistent_zq/in")], []],
            )
        self.assertEqual(ex._last_exit_code, 0)
        self.assertIn("ran", out.getvalue())

    def test_unresolvable_last_stage_still_127(self):
        ex = _quiet_executor()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            ex.run_pipeline([[sys.executable, "-c", "print(1)"], ["no_such_command_zq"]])
        self.assertEqual(ex._last_exit_code, 127)

    def test_classification_peek_does_not_repeat_warnings(self):
        """Known issue (d): the chaining peek re-expanded the next stage,
        printing its expansion warnings twice."""
        ex = _quiet_executor()
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            ex.run_pipeline([[sys.executable, "-c", "print(1)"], ["cat", "${NOPE_ZQ:-x}"]])
        self.assertEqual(err.getvalue().count("unsupported parameter expansion"), 1)


@unittest.skipIf(os.name == "nt", "POSIX exec semantics")
class TestExecFallbacks(unittest.TestCase):
    """ENOEXEC → /bin/sh; binaries, directories and other exec failures → 126."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _script(self, name, body, mode=0o755):
        path = os.path.join(self.d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(path, mode)
        return path

    def test_no_shebang_runs_via_sh(self):
        path = self._script("nosheb", "echo ran-$1\n")
        ex = _quiet_executor()
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_command([path, "x"])
        self.assertEqual(ex._last_exit_code, 0)
        self.assertIn("ran-x", out.getvalue())

    def test_no_shebang_in_pipeline_and_background(self):
        path = self._script("nosheb", "echo ran-$1\n")
        ex = _quiet_executor()
        out = io.StringIO()
        with redirect_stdout(out):
            ex.run_pipeline([[path, "p"], ["cat"]])
        self.assertIn("ran-p", out.getvalue())
        target = os.path.join(self.d, "bg.txt")
        with redirect_stderr(io.StringIO()):
            ex.run_command([path, "b"], redirects=[(">", target)], background=True)
        ex._jobs[0]["procs"][0].wait(timeout=10)
        ex._jobs.clear()
        with open(target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "ran-b\n")

    def test_binary_is_126(self):
        path = os.path.join(self.d, "bin")
        with open(path, "wb") as f:
            f.write(b"\x00\x7fELF-not-really\n")
        os.chmod(path, 0o755)
        ex = _quiet_executor()
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_command([path])
        self.assertEqual(ex._last_exit_code, 126)
        self.assertIn("cannot execute binary file", err.getvalue())

    def test_permission_denied_in_pipeline_is_126_not_python_error(self):
        path = self._script("ne", "echo hi\n", mode=0o644)
        ex = _quiet_executor()
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            ex.run_pipeline([["echo", "x"], [path]])
        self.assertEqual(ex._last_exit_code, 126)
        self.assertIn("permission denied", err.getvalue())

    def test_directory_command_is_126(self):
        sub = os.path.join(self.d, "sub")
        os.mkdir(sub)
        ex = _quiet_executor()
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_command([sub])
        self.assertEqual(ex._last_exit_code, 126)
        self.assertIn("is a directory", err.getvalue())

    def test_missing_interpreter_is_bad_interpreter_126(self):
        path = self._script("badinterp", "#!/nonexistent_zq/python\nprint(1)\n")
        ex = _quiet_executor()
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_command([path])
        self.assertEqual(ex._last_exit_code, 126)
        self.assertIn("bad interpreter", err.getvalue())


@unittest.skipIf(os.name == "nt", "POSIX process groups")
class TestBackgroundPipelineFailures(unittest.TestCase):
    """A background pipeline whose later stage cannot start keeps the
    started stages as a job (no orphan, no leaked pipe)."""

    def _producer(self):
        return [sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('y' * 4096)"]

    def _assert_job_finishes(self, ex, expected_tail):
        self.assertEqual(len(ex._jobs), 1)
        job = ex._jobs[0]
        for p in job["procs"]:
            p.wait(timeout=10)  # SIGPIPE: the read end was closed
        self.assertEqual(job.get("tail_code"), expected_tail)
        ex._jobs.clear()

    def test_redirect_failure_in_later_stage(self):
        ex = _quiet_executor()
        with redirect_stderr(io.StringIO()):
            ex.run_pipeline(
                [self._producer(), ["cat"]],
                background=True,
                segment_redirects=[[], [(">", "/nonexistent_zq/out")]],
            )
        self.assertEqual(ex._last_exit_code, 1)
        self._assert_job_finishes(ex, 1)

    def test_exec_failure_in_later_stage(self):
        with tempfile.TemporaryDirectory() as d:
            ne = os.path.join(d, "ne")
            with open(ne, "w", encoding="utf-8") as f:
                f.write("echo hi\n")
            os.chmod(ne, 0o644)
            ex = _quiet_executor()
            with redirect_stderr(io.StringIO()):
                ex.run_pipeline([self._producer(), [ne]], background=True)
            self.assertEqual(ex._last_exit_code, 126)
            self._assert_job_finishes(ex, 126)

    def test_trailing_false_sets_job_status(self):
        from pyshell.executor import _job_returncode, _finished_state
        ex = _quiet_executor()
        with redirect_stderr(io.StringIO()):
            ex.run_pipeline([[sys.executable, "-c", "pass"], ["false"]], background=True)
        job = ex._jobs[0]
        for p in job["procs"]:
            p.wait(timeout=10)
        self.assertEqual(_finished_state(_job_returncode(job)), "Exit 1")
        ex._jobs.clear()


class TestJobBookkeeping(unittest.TestCase):
    """Job ids, typed command text, last-stage status, durable stop state."""

    def test_job_ids_restart_when_list_empties(self):
        from pyshell.executor import _next_free_job_id
        self.assertEqual(_next_free_job_id([]), 1)
        self.assertEqual(_next_free_job_id([{"id": 1}, {"id": 3}]), 4)
        ex = _quiet_executor()
        with redirect_stderr(io.StringIO()):
            ex.run_command([sys.executable, "-c", "pass"], background=True)
            ex._jobs[0]["procs"][0].wait(timeout=10)
            ex._prune_finished_jobs()
            ex.run_command([sys.executable, "-c", "pass"], background=True)
        self.assertEqual(ex._jobs[0]["id"], 1)
        ex._jobs[0]["procs"][0].wait(timeout=10)
        ex._jobs.clear()

    def test_job_cmd_is_typed_text_not_resolved_path(self):
        ex = _quiet_executor()
        with redirect_stderr(io.StringIO()):
            ex.run_command(["sh", "-c", "exit 0"], background=True)
        job = ex._jobs[0]
        job["procs"][0].wait(timeout=10)
        self.assertEqual(job["cmd"], "sh -c exit 0")
        ex._jobs.clear()

    def test_pipeline_job_cmd_joined_with_pipe(self):
        ex = _quiet_executor()
        with redirect_stderr(io.StringIO()):
            ex.run_pipeline(
                [["sh", "-c", "exit 0"], ["cat"]],
                background=True,
                segment_sources=["sh -c 'exit 0' ", " cat"],
                segment_python=[False, False],
            )
        job = ex._jobs[0]
        for p in job["procs"]:
            p.wait(timeout=10)
        self.assertEqual(job["cmd"], "sh -c 'exit 0' | cat")
        ex._jobs.clear()

    def test_prune_notice_uses_last_stage_status(self):
        ex = _quiet_executor()
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_pipeline(
                [["sh", "-c", "exit 0"], ["sh", "-c", "exit 4"]], background=True
            )
            for p in ex._jobs[0]["procs"]:
                p.wait(timeout=10)
            ex._prune_finished_jobs()
        self.assertIn("Exit 4", err.getvalue())

    def test_find_job_current_and_previous(self):
        from pyshell.executor import _find_job
        jobs = [{"id": 1}, {"id": 2}]
        for spec in ("%", "%%", "%+", None):
            self.assertEqual(_find_job(jobs, spec)[0]["id"], 2)
        self.assertEqual(_find_job(jobs, "%-")[0]["id"], 1)
        self.assertEqual(_find_job(jobs, "%1")[0]["id"], 1)

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "WIFSTOPPED"), "Unix stop state")
    def test_stop_state_is_durable_and_bg_resumes(self):
        """Regression: once the stop status was consumed (by the foreground
        wait), `jobs` said Running and `bg` refused the stopped job."""
        from pyshell.executor import _job_status, _run_builtin_bg
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
        )
        try:
            os.kill(proc.pid, signal.SIGSTOP)
            _pid, st = os.waitpid(proc.pid, os.WUNTRACED)  # consume, like the fg wait
            self.assertTrue(os.WIFSTOPPED(st))
            job = {"id": 1, "procs": [proc], "cmd": "sleep", "pgid": proc.pid, "stopped": True}
            self.assertEqual(_job_status([proc], proc.pid, job), "stopped")
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(_run_builtin_bg([job], None), "ok")
            self.assertIn("[1]+ sleep &", err.getvalue())
            self.assertFalse(job["stopped"])
            self.assertEqual(_job_status([proc], proc.pid, job), "running")
        finally:
            proc.kill()
            proc.wait(timeout=10)


class TestKillArgumentParsing(unittest.TestCase):
    """kill -s / -n / -SIG; invalid specs send nothing (bash)."""

    def _kill(self, args, jobs=None):
        from pyshell.executor import _run_builtin_kill
        codes = []
        err = io.StringIO()
        with unittest.mock.patch("pyshell.executor.os.kill") as mkill, redirect_stderr(err):
            _run_builtin_kill(args, jobs or [], codes.append)
        return mkill, codes[-1], err.getvalue()

    def test_invalid_signal_sends_nothing(self):
        for args in (["-s", "FOO", "123"], ["-FOO", "123"], ["-n", "999", "123"]):
            mkill, code, err = self._kill(args)
            mkill.assert_not_called()
            self.assertEqual(code, 1)
            self.assertIn("invalid signal specification", err)

    def test_missing_option_argument(self):
        mkill, code, err = self._kill(["-s"])
        mkill.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("option requires an argument", err)

    def test_s_and_n_forms(self):
        mkill, code, _ = self._kill(["-s", "HUP", "123"])
        mkill.assert_called_once_with(123, signal.SIGHUP)
        self.assertEqual(code, 0)
        mkill, _, _ = self._kill(["-n", "9", "123"])
        mkill.assert_called_once_with(123, 9)
        mkill, _, _ = self._kill(["-INT", "--", "123"])
        mkill.assert_called_once_with(123, signal.SIGINT)

    def test_bad_target_skipped_others_signaled(self):
        mkill, code, err = self._kill(["abc", "123"])
        mkill.assert_called_once_with(123, signal.SIGTERM)
        self.assertEqual(code, 1)
        self.assertIn("abc: arguments must be process or job IDs", err)

    def test_job_spec_targets_group(self):
        if os.name == "nt":
            self.skipTest("POSIX process groups")
        job = {"id": 1, "procs": [unittest.mock.Mock(pid=4242)], "pgid": 4242}
        mkill, code, _ = self._kill(["-s", "TERM", "%1"], jobs=[job])
        mkill.assert_called_once_with(-4242, signal.SIGTERM)
        self.assertEqual(code, 0)

    def test_list(self):
        from pyshell.executor import _run_builtin_kill
        codes = []
        out = io.StringIO()
        with redirect_stdout(out):
            _run_builtin_kill(["-l", "15", "TERM"], [], codes.append)
        self.assertEqual(out.getvalue().split(), ["TERM", str(int(signal.SIGTERM))])
        self.assertEqual(codes[-1], 0)


class TestMkdirOptions(unittest.TestCase):
    """mkdir -v, -m MODE, --, and combined short flags."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _mkdir(self, *args):
        from pyshell.builtins import run_mkdir
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ok = run_mkdir(["mkdir", *args])
        return ok, out.getvalue(), err.getvalue()

    def test_combined_parents_verbose(self):
        target = os.path.join(self.d, "a", "b")
        ok, out, _ = self._mkdir("-pv", target)
        self.assertTrue(ok)
        self.assertTrue(os.path.isdir(target))
        self.assertIn(os.path.join(self.d, "a"), out)
        self.assertIn(target, out)

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_mode_forms(self):
        import stat as st
        for args, name, mode in (
            (("-m", "700"), "m1", 0o700),
            (("-m751",), "m2", 0o751),
            (("--mode=711",), "m3", 0o711),
            (("-pm", "750"), "m4", 0o750),
        ):
            target = os.path.join(self.d, name)
            ok, _, err = self._mkdir(*args, target)
            self.assertTrue(ok, err)
            self.assertEqual(st.S_IMODE(os.stat(target).st_mode), mode)

    def test_double_dash_ends_options(self):
        cwd = os.getcwd()
        os.chdir(self.d)
        try:
            ok, _, err = self._mkdir("--", "-dash")
        finally:
            os.chdir(cwd)
        self.assertTrue(ok, err)
        self.assertTrue(os.path.isdir(os.path.join(self.d, "-dash")))

    def test_invalid_mode_creates_nothing(self):
        target = os.path.join(self.d, "bad")
        ok, _, err = self._mkdir("-m", "u+x", target)
        self.assertFalse(ok)
        self.assertIn("invalid mode", err)
        self.assertFalse(os.path.exists(target))

    def test_parents_existing_file_still_fails(self):
        f = os.path.join(self.d, "file")
        open(f, "w").close()
        ok, _, err = self._mkdir("-p", f)
        self.assertFalse(ok)
        self.assertIn("File exists", err)


class TestDirectoryStackFailures(unittest.TestCase):
    """pushd/popd change the stack and OLDPWD only after a successful cd."""

    def test_pushd_missing_dir_leaves_state(self):
        ex = _quiet_executor()
        old = os.environ.get("OLDPWD")
        err = io.StringIO()
        with redirect_stderr(err):
            ex.run_command(["pushd", "/nonexistent_zq_dir"])
        self.assertEqual(ex._last_exit_code, 1)
        self.assertEqual(ex._dir_stack, [])
        self.assertEqual(os.environ.get("OLDPWD"), old)
        self.assertIn("pyshell: pushd: /nonexistent_zq_dir: No such file or directory", err.getvalue())

    def test_popd_to_vanished_dir_keeps_entry(self):
        ex = _quiet_executor()
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            gone = os.path.join(d, "gone")
            os.mkdir(gone)
            try:
                ex._dir_stack.append(gone)
                os.rmdir(gone)
                with redirect_stderr(io.StringIO()) as err:
                    ex.run_command(["popd"])
                self.assertEqual(ex._last_exit_code, 1)
                self.assertEqual(ex._dir_stack, [gone])
                self.assertEqual(os.getcwd(), start)
                self.assertIn("pyshell: popd:", err.getvalue())
                self.assertNotIn("Errno", err.getvalue())
            finally:
                os.chdir(start)
