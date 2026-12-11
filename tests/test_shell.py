"""Tests for shell: history and script execution."""

import io
import os
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout

from pyshell.line_reader import IterableKeySource
from pyshell.shell import (
    Shell,
    run_script,
    main,
    _path_like,
    _ends_with_odd_backslashes,
    _protect_substitution_output,
    _SUBST_MAX_DEPTH,
)


class TestHistory(unittest.TestCase):
    """Command history is stored and available."""

    def test_history_starts_empty(self):
        shell = Shell()
        self.assertEqual(shell.get_history(), [])

    def test_add_history_append(self):
        shell = Shell()
        shell._add_history("ls")
        shell._add_history("pwd")
        self.assertEqual(shell.get_history(), ["ls", "pwd"])

    def test_history_after_eval(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        shell.executor.set_history_callback(shell.get_history)
        shell._eval("2+3")
        shell._add_history("2+3")
        self.assertIn("2+3", shell.get_history())
        shell._eval("x = 1")
        shell._add_history("x = 1")
        self.assertEqual(len(shell.get_history()), 2)


class TestPythonQuotedString(unittest.TestCase):
    """Python lines with quoted strings must not be mangled by redirect parsing."""

    def test_print_hello_works(self):
        import io
        from contextlib import redirect_stdout
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            result = shell._eval('print("hello")')
        self.assertEqual(out.getvalue().strip(), "hello")
        self.assertIsNone(result)


class TestAliasExpansion(unittest.TestCase):
    def test_expand_alias(self):
        shell = Shell()
        shell.executor._aliases["ll"] = "ls -la"
        expanded = shell._expand_aliases("ll")
        self.assertEqual(expanded, "ls -la")

    def test_expand_alias_with_args(self):
        shell = Shell()
        shell.executor._aliases["ll"] = "ls -la"
        expanded = shell._expand_aliases("ll /tmp")
        self.assertEqual(expanded, "ls -la /tmp")

    def test_no_expand_unknown(self):
        shell = Shell()
        self.assertEqual(shell._expand_aliases("ls"), "ls")

    def test_alias_chain_depth_limited(self):
        shell = Shell()
        shell.executor._aliases["a"] = "b"
        shell.executor._aliases["b"] = "a"
        expanded = shell._expand_aliases("a")
        self.assertIn(expanded, ("a", "b"))


class TestPromptWithSpaces(unittest.TestCase):
    """Prompt containing spaces (e.g. cwd 'Local Settings') must not be truncated when displayed."""

    def test_editable_line_writes_full_prompt(self):
        """Built-in editor writes the full prompt (never passes it to input/readline)."""
        from pyshell.line_reader import IterableKeySource

        shell = Shell()
        prompt_with_space = "[Local Settings] >>> "
        shell._line_key_source = IterableKeySource(["ENTER"])
        with unittest.mock.patch("sys.stdin.isatty", return_value=True):
            with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as mock_out:
                shell._read_editable(prompt_with_space)
        self.assertIn(prompt_with_space, mock_out.getvalue())

    def test_prompt_with_cwd_containing_space_shows_full_basename(self):
        """After cd into a dir with a space, get_prompt() includes the full basename."""
        import tempfile
        from pyshell.executor import Executor
        start = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="pyshell test ") as tmpdir:
            try:
                os.chdir(tmpdir)
                ex = Executor()
                p = ex.get_prompt()
                base = os.path.basename(tmpdir)
                self.assertIn(base, p, f"Prompt {p!r} should contain full basename {base!r}")
            finally:
                os.chdir(start)


class TestStartupConfig(unittest.TestCase):
    """Startup config .pyshellrc is run at REPL start."""

    def test_pyshellrc_from_cwd(self):
        with tempfile.TemporaryDirectory() as d:
            rc = os.path.join(d, ".pyshellrc")
            with open(rc, "w", encoding="utf-8") as f:
                f.write("alias ll=ls -la\n")
            start_cwd = os.getcwd()
            try:
                os.chdir(d)
                shell = Shell()
                shell.executor.set_exit_callback(lambda code: None)
                shell._run_startup_config()
                self.assertEqual(shell.executor._aliases.get("ll"), "ls -la")
            finally:
                os.chdir(start_cwd)

    def test_pyshellrc_skips_comments(self):
        with tempfile.TemporaryDirectory() as d:
            rc = os.path.join(d, ".pyshellrc")
            with open(rc, "w", encoding="utf-8") as f:
                f.write("# comment\nalias x=echo\n")
            start_cwd = os.getcwd()
            try:
                os.chdir(d)
                shell = Shell()
                shell.executor.set_exit_callback(lambda code: None)
                shell._run_startup_config()
                self.assertEqual(shell.executor._aliases.get("x"), "echo")
            finally:
                os.chdir(start_cwd)


class TestRunScript(unittest.TestCase):
    """Script execution runs a file of pyshell commands."""

    def test_run_script_simple(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False) as f:
            f.write("2+3\n")
            path = f.name
        try:
            exit_code = run_script(path)
            self.assertEqual(exit_code, 0)
        finally:
            os.unlink(path)

    def test_run_script_prints_result(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False) as f:
            f.write("2+3\n")
            path = f.name
        try:
            import io
            from contextlib import redirect_stdout
            out = io.StringIO()
            with redirect_stdout(out):
                # run_script prints result of last expression; we need to capture
                exit_code = run_script(path)
            self.assertEqual(out.getvalue().strip(), "5")
        finally:
            os.unlink(path)

    def test_run_script_sets_last_exit_code(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False) as f:
            f.write("print(last_exit_code)\n")
            path = f.name
        try:
            import io
            from contextlib import redirect_stdout
            out = io.StringIO()
            with redirect_stdout(out):
                run_script(path)
            # last_exit_code should be 0 after print
            self.assertIn("0", out.getvalue())
        finally:
            os.unlink(path)

    def test_run_script_nonexistent_returns_127(self):
        exit_code = run_script("/nonexistent/path/script.psh")
        self.assertEqual(exit_code, 127)

    def test_run_script_skips_comments(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False) as f:
            f.write("# comment\n1+1\n")
            path = f.name
        try:
            import io
            from contextlib import redirect_stdout
            out = io.StringIO()
            with redirect_stdout(out):
                run_script(path)
            self.assertEqual(out.getvalue().strip(), "2")
        finally:
            os.unlink(path)


class TestTabCompletion(unittest.TestCase):
    def test_get_completions_builtin_prefix(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        completions = shell._get_completions("pw", 2)
        self.assertIn("pwd", completions)

    def test_get_completions_empty_prefix(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        completions = shell._get_completions("", 0)
        self.assertIn("pwd", completions)
        self.assertIn("exit", completions)

    def test_get_completions_second_word_is_path(self):
        """After 'cat RE', completions should be path names matching RE, not commands."""
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        completions = shell._get_completions("cat RE", 6)
        # Should not complete to commands (e.g. run, readline)
        self.assertNotIn("run", completions)
        # Should complete to paths in cwd matching RE (case-insensitive)
        self.assertIn("README.md", completions)

    def test_get_completions_no_line_context_includes_paths(self):
        """When only a bare prefix is typed, path completions are still offered."""
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        completions = shell._get_completions("RE", 2)
        self.assertIn("README.md", completions)

    def test_get_completions_tilde_dir(self):
        """~/... completes against the home directory, not a literal cwd/~."""
        if os.name == "nt":
            self.skipTest("HOME-based tilde expansion is POSIX-only")
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        with tempfile.TemporaryDirectory() as td:
            open(os.path.join(td, "tilde_marker.txt"), "w").close()
            with unittest.mock.patch.dict(os.environ, {"HOME": td}):
                completions = shell._get_completions("cat ~/tilde_", 10)
        self.assertIn("~/tilde_marker.txt", completions)


class TestPipelinePython(unittest.TestCase):
    """Pipelines into Python stages receive prior stdout on sys.stdin."""

    def test_cat_pipe_for_loop(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("hello\nworld\n")
            path = f.name
        try:
            line = f"cat {path} |for f in sys.stdin:\n    print(f)"
            out = io.StringIO()
            with redirect_stdout(out):
                shell._eval(line)
            self.assertIn("hello", out.getvalue())
            self.assertIn("world", out.getvalue())
        finally:
            os.unlink(path)

    def test_pipe_python_multiline_with_quoted_print_after(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("a\n")
            path = f.name
        try:
            line = f"cat {path} |for f in sys.stdin: print(f)\nprint('done')"
            out = io.StringIO()
            with redirect_stdout(out):
                shell._eval(line)
            self.assertIn("a", out.getvalue())
            self.assertIn("done", out.getvalue())
        finally:
            os.unlink(path)

    def test_history_recall_multiline_pipeline(self):
        """Multi-line history from _read_editable is passed through without continuation."""
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        entry = f"cat README.md |for f in sys.stdin: print(f)\nprint('done')"
        with unittest.mock.patch.object(shell, "_read_editable", return_value=entry):
            line = shell._read_line()
        self.assertEqual(line, entry)


class TestConditionalExecution(unittest.TestCase):
    """&& and || short-circuit execution."""

    def test_and_stops_on_failure(self):
        import sys as _sys
        py = _sys.executable.replace("\\", "/")
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture(f'{py} -c "print(1)" && {py} -c "print(2)"')
        self.assertEqual(code, 0)
        self.assertIn("1", out)
        self.assertIn("2", out)
        out2, code2 = shell._run_and_capture(
            f'{py} -c "print(1)" && {py} -c "import sys; sys.exit(1)" && {py} -c "print(2)"'
        )
        self.assertEqual(code2, 1)
        self.assertIn("1", out2)
        self.assertNotIn("2", out2)

    def test_or_stops_on_success(self):
        import sys as _sys
        py = _sys.executable.replace("\\", "/")
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture(f'{py} -c "print(1)" || {py} -c "print(2)"')
        self.assertIn("1", out)
        self.assertNotIn("2", out)
        out2, code2 = shell._run_and_capture(
            f'{py} -c "import sys; sys.exit(1)" || {py} -c "print(3)"'
        )
        self.assertIn("3", out2)
        self.assertEqual(code2, 0)


class TestCommandSubstitution(unittest.TestCase):
    """$(...) and backticks expand to command output."""

    def test_dollar_paren_expands(self):
        import sys as _sys
        py = _sys.executable.replace("\\", "/")
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        # Use numeric output to avoid quote-stripping issues in subcommand
        expanded = shell._expand_command_substitution(f'prefix $({py} -c "print(42)") suffix')
        self.assertIn("42", expanded)
        self.assertIn("prefix", expanded)
        self.assertIn("suffix", expanded)

    def test_backtick_expands(self):
        import sys as _sys
        py = _sys.executable.replace("\\", "/")
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        expanded = shell._expand_command_substitution(f'x`{py} -c "print(99)"`y')
        self.assertIn("99", expanded)
        self.assertIn("x", expanded)
        self.assertIn("y", expanded)

    def test_pipeline_inside_command_substitution(self):
        """Pipeline inside backticks (e.g. echo `ls | wc`) must not raise 'fileno'."""
        import sys as _sys
        py = _sys.executable.replace("\\", "/")
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        # Simple pipeline: first prints 1, second prints 2; output is "2"
        sub = f'{py} -c "print(1)" | {py} -c "print(2)"'
        expanded = shell._expand_command_substitution("result: `" + sub + "`")
        self.assertIn("result:", expanded)
        self.assertIn("2", expanded)


class TestSource(unittest.TestCase):
    """source / . runs file in current shell."""

    def test_source_callback_called(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".rc", delete=False) as f:
            f.write("x = 42\n")
            path = f.name
        try:
            shell = Shell()
            shell.executor.set_exit_callback(lambda code: None)
            shell.executor.set_source_callback(shell._run_file_in_current_shell)
            shell.executor.run_command(["source", path])
            ns = shell.executor._get_namespace()
            self.assertEqual(ns.get("x"), 42)
        finally:
            os.unlink(path)

    def test_dot_same_as_source(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".rc", delete=False) as f:
            f.write("y = 99\n")
            path = f.name
        try:
            shell = Shell()
            shell.executor.set_exit_callback(lambda code: None)
            shell.executor.set_source_callback(shell._run_file_in_current_shell)
            shell.executor.run_command([".", path])
            ns = shell.executor._get_namespace()
            self.assertEqual(ns.get("y"), 99)
        finally:
            os.unlink(path)

    def test_source_no_args_prints_error(self):
        import io
        from contextlib import redirect_stderr
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        shell.executor.set_source_callback(shell._run_file_in_current_shell)
        err = io.StringIO()
        with redirect_stderr(err):
            shell.executor.run_command(["source"])
        self.assertIn("missing file operand", err.getvalue())
        self.assertEqual(shell.executor._last_exit_code, 1)


class TestMultilinePythonBlock(unittest.TestCase):
    def test_for_loop_executes(self):
        import io
        from contextlib import redirect_stdout
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        source = "for i in range(3):\n    print(i * i)"
        out = io.StringIO()
        with redirect_stdout(out):
            shell.executor.run_python(source, source)
        self.assertEqual(out.getvalue().strip(), "0\n1\n4")


class TestMultilineDelimiters(unittest.TestCase):
    """Unclosed brackets/quotes trigger continuation prompt."""

    def test_unclosed_paren(self):
        shell = Shell()
        self.assertTrue(shell._has_unclosed_delimiters("print("))

    def test_closed_paren(self):
        shell = Shell()
        self.assertFalse(shell._has_unclosed_delimiters("print(1)"))

    def test_unclosed_double_quote(self):
        shell = Shell()
        self.assertTrue(shell._has_unclosed_delimiters('echo "hello'))

    def test_triple_quote_unclosed(self):
        shell = Shell()
        self.assertTrue(shell._has_unclosed_delimiters('"""x'))


class TestHelpBuiltins(unittest.TestCase):
    """help lists all builtins with one-line descriptions."""

    def test_help_command_lists_all_builtins(self):
        import io
        from contextlib import redirect_stdout
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            shell.executor.run_command(["help"])
        text = out.getvalue()
        for name in ("source", "type", "which", "pushd", "popd", "dirs", "help"):
            self.assertIn(name, text, f"help output should mention {name}")

    def test_help_with_topic(self):
        import io
        from contextlib import redirect_stdout
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            shell.executor.run_command(["help", "source"])
        self.assertIn("source", out.getvalue())
        self.assertIn("script", out.getvalue().lower())


class TestSubshell(unittest.TestCase):
    """( ... ) runs commands in a subshell (new pyshell process)."""

    def test_subshell_runs_in_child(self):
        import io
        from contextlib import redirect_stdout
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out = io.StringIO()
        with redirect_stdout(out):
            shell._eval("( pwd )")
        self.assertIn(os.getcwd(), out.getvalue() or "")

    def test_subshell_not_command_substitution(self):
        # ( echo x ) is subshell; $( echo x ) is command substitution
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        self.assertTrue(shell._is_subshell("( pwd )"))
        self.assertFalse(shell._is_subshell("$( pwd )"))

    def test_subshell_extract_content(self):
        shell = Shell()
        self.assertEqual(shell._extract_subshell_content("( cd /tmp && pwd )"), "cd /tmp && pwd")

    def test_subshell_with_shadowing_pyshell_dir(self):
        """( ... ) must work when cwd contains a sibling pyshell/ directory."""
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as parent:
            shadow = os.path.join(parent, "pyshell")
            os.mkdir(shadow)
            try:
                os.chdir(parent)
                shell = Shell()
                shell.executor.set_exit_callback(lambda code: None)
                import io
                from contextlib import redirect_stdout, redirect_stderr
                err = io.StringIO()
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    shell._eval("( pwd )")
                self.assertNotIn("ImportError", err.getvalue())
                self.assertIn(parent, out.getvalue() or "")
            finally:
                os.chdir(start)


class TestCLI(unittest.TestCase):
    """pyshell --help, --version, -c, --no-rc."""

    def test_help_flag(self):
        import io
        from contextlib import redirect_stdout
        with unittest.mock.patch("sys.argv", ["pyshell", "--help"]):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main()
        self.assertEqual(code, 0)
        self.assertIn("Usage:", out.getvalue())
        self.assertIn("-c", out.getvalue())
        self.assertIn("--no-rc", out.getvalue())

    def test_version_flag(self):
        import io
        from contextlib import redirect_stdout
        with unittest.mock.patch("sys.argv", ["pyshell", "--version"]):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main()
        self.assertEqual(code, 0)
        self.assertIn("0.1.0", out.getvalue())

    def test_c_flag_runs_command(self):
        import io
        from contextlib import redirect_stdout
        with unittest.mock.patch("sys.argv", ["pyshell", "-c", "print(42)"]):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main()
        self.assertEqual(code, 0)
        self.assertIn("42", out.getvalue())

    def test_no_rc_skips_startup(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        with unittest.mock.patch.object(shell, "_run_startup_config") as m_rc:
            with unittest.mock.patch.object(shell, "_read_line", return_value=None):
                code = shell.run(run_rc=False)
        m_rc.assert_not_called()
        self.assertEqual(code, 0)


class TestPythonShellDispatch(unittest.TestCase):
    """AST-aware dispatch: variables and expressions evaluate as Python."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_bare_variable_evaluates(self):
        self.shell._eval("total = 15")
        self.assertEqual(self.shell._eval("total"), 15)

    def test_last_exit_code_in_namespace_bare(self):
        ns = self.shell.executor._get_namespace()
        self.assertIn("last_exit_code", ns)

    def test_comparison_with_spaces(self):
        self.shell._eval("x = 5")
        self.assertEqual(self.shell._eval("x > 3"), True)

    def test_conditional_expression_gt_not_eaten_as_redirect(self):
        self.shell._eval("a = 1")
        self.shell._eval("x = 1 if a > 2 else 3")
        self.assertEqual(self.shell._eval("x"), 3)

    def test_identifier_arithmetic(self):
        self.shell._eval("a = 1")
        self.shell._eval("b = 2")
        self.assertEqual(self.shell._eval("a + b"), 3)

    def test_builtin_command_wins_over_namespace(self):
        """'pwd' is both a namespace name and a builtin command; the command runs."""
        self.assertEqual(self.shell._eval("pwd"), os.getcwd())

    def test_unknown_bare_name_is_name_error(self):
        with self.assertRaises(NameError):
            self.shell._eval("definitely_not_a_command_xyz")

    def test_incomplete_block_raises_syntax_error(self):
        with self.assertRaises(SyntaxError):
            self.shell._eval("for i in range(3):")

    def test_bare_callable_is_invoked(self):
        self.shell.executor.run_python("def zero():\n    return 'called'", "x")
        self.assertEqual(self.shell._eval("zero"), "called")

    def test_dotted_call_with_path_argument_is_python(self):
        """The '/' inside an argument must not make the line look like a path command."""
        self.shell._eval("import os")
        self.assertEqual(
            self.shell._eval('os.path.basename("pyshell/x.py")'), "x.py"
        )


class TestQuotedSubstitution(unittest.TestCase):
    """Command substitution respects quoting."""

    def test_single_quote_literal(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture("echo '$(echo nope)'")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "$(echo nope)")

    def test_double_quote_expands(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, _ = shell._run_and_capture('echo "$(echo yes)"')
        self.assertEqual(out.strip(), "yes")

    def test_single_quote_dollar_var_literal(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, _ = shell._run_and_capture("echo '$HOME'")
        self.assertEqual(out.strip(), "$HOME")

    def test_backslash_space_argument(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, _ = shell._run_and_capture("echo hello\\ world")
        self.assertEqual(out.strip(), "hello world")

    def test_dangling_redirect_no_crash(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture("echo 2>")
        self.assertEqual(code, 0)
        self.assertIn("2>", out)
        out, code = shell._run_and_capture("echo 2 >")
        self.assertEqual(code, 0)
        self.assertIn("2 >", out)


class TestConditionalChainSemantics(unittest.TestCase):
    """&& / || chains follow bash: a skipped segment does not change status."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_and_fail_then_or_runs(self):
        out, code = self.shell._run_and_capture("false && echo A || echo B")
        self.assertEqual(out.strip(), "B")
        self.assertEqual(code, 0)

    def test_and_success_then_or_skipped(self):
        out, code = self.shell._run_and_capture("true && echo A || echo B")
        self.assertEqual(out.strip(), "A")
        self.assertEqual(code, 0)

    def test_or_success_skips_then_and_runs(self):
        out, code = self.shell._run_and_capture("true || echo A && echo B")
        self.assertEqual(out.strip(), "B")
        self.assertEqual(code, 0)

    def test_or_fail_runs_both(self):
        out, code = self.shell._run_and_capture("false || echo A && echo B")
        self.assertEqual(out.strip(), "A\nB")
        self.assertEqual(code, 0)


class TestRunBuiltinExitCode(unittest.TestCase):
    """run()/run_capture() update last_exit_code."""

    def test_run_updates_last_exit_code(self):
        import sys as _sys

        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        ns = shell.executor._get_namespace()
        ns["run"](_sys.executable, "-c", "import sys; sys.exit(7)")
        self.assertEqual(shell.executor._last_exit_code, 7)
        ns["run_capture"](_sys.executable, "-c", "pass")
        self.assertEqual(shell.executor._last_exit_code, 0)


class TestPipelineStageBuiltins(unittest.TestCase):
    """true/false and quoted operators behave as pipeline stages."""

    def test_pipeline_true_stage(self):
        """true/false work as pipeline stages (also on Windows, no external)."""
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture("true | cat")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "")
        # A pipeline whose last stage is external still flows its output.
        out, code = shell._run_and_capture("pwd | cat")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), os.getcwd())

    def test_quoted_conditional_not_split(self):
        """'&&' inside quotes is a literal argument, not a conditional."""
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture('echo "a && b"')
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "a && b")


class TestScriptMode(unittest.TestCase):
    """Script files support multiline Python and correct exit codes."""

    def _write(self, content, suffix=".psh"):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False)
        f.write(content)
        f.close()
        return f.name

    def test_multiline_python_block(self):
        path = self._write("for i in range(3):\n    print(i)\n")
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_script(path)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "0\n1\n2")
        finally:
            os.unlink(path)

    def test_explicit_exit_zero_wins(self):
        path = self._write("false\nexit(0)\n")
        try:
            self.assertEqual(run_script(path), 0)
        finally:
            os.unlink(path)

    def test_explicit_exit_code(self):
        path = self._write("exit(3)\n")
        try:
            self.assertEqual(run_script(path), 3)
        finally:
            os.unlink(path)

    def test_backslash_continuation_python(self):
        path = self._write("total = 1 + 2 + 3 + \\\n    4 + 5\nprint(total)\n")
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_script(path)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "15")
        finally:
            os.unlink(path)

    def test_source_multiline_block(self):
        src = self._write("for i in range(2):\n    print('s', i)\n", suffix=".rc")
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        shell.executor.set_source_callback(shell._run_file_in_current_shell)
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                shell.executor.run_command(["source", src])
            self.assertEqual(out.getvalue().strip(), "s 0\ns 1")
        finally:
            os.unlink(src)


class TestReadLineContinuation(unittest.TestCase):
    """REPL continuation keeps backslashes and ignores comment delimiters."""

    def test_backslash_continuation_kept_for_python(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        entries = ["total = 1 + 2 + 3 + \\", "    4 + 5"]
        with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
            line = shell._read_line()
        self.assertEqual(line, "total = 1 + 2 + 3 + \\\n    4 + 5")
        shell._eval(line)
        self.assertEqual(shell._eval("total"), 15)

    def test_comment_does_not_trigger_continuation(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        self.assertFalse(shell._has_unclosed_delimiters("x = 1  # don't do that"))
        self.assertFalse(shell._has_unclosed_delimiters("# (unclosed"))
        self.assertTrue(shell._has_unclosed_delimiters("print("))
        with unittest.mock.patch.object(
            shell, "_read_editable", side_effect=["x = 1  # don't"]
        ):
            line = shell._read_line()
        self.assertEqual(line, "x = 1  # don't")


class TestBlockCompletion(unittest.TestCase):
    """Multiline blocks end at a blank line or a dedented line, not at the
    first parseable body line (which would truncate the block)."""

    def test_repl_while_block_with_two_body_lines(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        entries = ["n = 0", "while n < 3:", "    print(n)", "    n += 1", "2 + 40"]
        with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
            first = shell._read_line()
            self.assertEqual(first, "n = 0")
            shell._eval(first)
            block = shell._read_line()
            self.assertEqual(block, "while n < 3:\n    print(n)\n    n += 1")
            out = io.StringIO()
            with redirect_stdout(out):
                shell._eval(block)
            self.assertEqual(out.getvalue().strip(), "0\n1\n2")
            # The dedented line was pushed back for the next logical line.
            self.assertEqual(shell._read_line(), "2 + 40")

    def test_repl_block_ends_at_blank_line(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        entries = ["for i in range(2):", "    print(i)", "", "1 + 1"]
        with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
            block = shell._read_line()
            self.assertEqual(block, "for i in range(2):\n    print(i)")
            self.assertEqual(shell._read_line(), "1 + 1")

    def test_script_while_block(self):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False)
        f.write("n = 0\nwhile n < 3:\n    print(n)\n    n += 1\nprint('done')\n")
        f.close()
        path = f.name
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_script(path)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "0\n1\n2\ndone")
        finally:
            os.unlink(path)

    def test_pipeline_python_stage_with_backslash_continuations(self):
        """The README pipeline example: each continued line ends with '\\'."""
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("a b c\nd e\n")
            path = f.name
        try:
            entries = [
                f"cat {path} | \\",
                "x = 0 \\",
                "for f in sys.stdin: \\",
                "    x = x + len(f.split(' ')) \\",
                "print(x)",
            ]
            out = io.StringIO()
            with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
                line = shell._read_line()
                with redirect_stdout(out):
                    shell._eval(line)
            self.assertEqual(out.getvalue().strip(), "5")
        finally:
            os.unlink(path)

    def test_script_nested_block(self):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False)
        f.write("for i in range(2):\n    for j in range(2):\n        print(i, j)\nprint('end')\n")
        f.close()
        path = f.name
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_script(path)
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "0 0\n0 1\n1 0\n1 1\nend")
        finally:
            os.unlink(path)


class TestOddQuoteLines(unittest.TestCase):
    """Command lines with unmatched quotes run as shell, not Python.

    "echo don't" must print don't — the stray apostrophe is an argument,
    not an unterminated Python string (and must not swallow the rest of
    piped input or a script).
    """

    def test_apostrophe_argument(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture("echo don't")
        self.assertEqual(code, 0)
        # The unmatched quote character is kept as part of the argument
        # (lenient; bash errors instead) — the point is that the line RUNS
        # as shell and prints don't.
        self.assertEqual(out.strip(), "don't")

    def test_unclosed_double_quote_argument(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture('echo "unclosed')
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), '"unclosed')

    def test_line_complete_with_command_quote(self):
        shell = Shell()
        # A stray mid-word quote is an argument: the line is complete.
        self.assertTrue(shell._line_complete("echo don't"))
        self.assertTrue(shell._line_complete("echo 5\" monitor"))
        # A quote opened at a word start continues the line until it closes
        # (bash): `python3 -c "` + code lines + `"` is one command.
        self.assertFalse(shell._line_complete("echo \"unclosed"))
        self.assertFalse(shell._line_complete('python3 -c "'))
        self.assertTrue(shell._line_complete('python3 -c "\nprint(1)\n"'))
        self.assertFalse(shell._line_complete("print("))
        self.assertFalse(shell._line_complete("x = 'abc"))

    def test_script_not_swallowed_by_odd_quote(self):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False)
        f.write("echo don't\npwd\n")
        f.close()
        path = f.name
        try:
            from contextlib import redirect_stderr

            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = run_script(path)
            self.assertEqual(rc, 0)
            lines = out.getvalue().splitlines()
            self.assertEqual(lines[0], "don't")
            self.assertEqual(lines[1], os.getcwd())
        finally:
            os.unlink(path)

    def test_run_missing_command_returns_127(self):
        import sys as _sys

        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        ns = shell.executor._get_namespace()
        from contextlib import redirect_stderr

        err = io.StringIO()
        with redirect_stderr(err):
            code = ns["run"]("definitely_not_a_command_xyz")
        self.assertEqual(code, 127)
        self.assertEqual(shell.executor._last_exit_code, 127)
        self.assertIn("command not found", err.getvalue())

    def test_run_capture_missing_command_returns_127(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        ns = shell.executor._get_namespace()
        from contextlib import redirect_stderr

        err = io.StringIO()
        with redirect_stderr(err):
            out, errtxt, code = ns["run_capture"]("definitely_not_a_command_xyz")
        self.assertEqual(code, 127)
        self.assertEqual(out, "")
        self.assertEqual(shell.executor._last_exit_code, 127)


class TestSequentialCommands(unittest.TestCase):
    """`cmd1; cmd2` runs segments in order, each with its own redirects."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_two_commands(self):
        out, code = self.shell._run_and_capture("echo a; echo b")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "a\nb")

    def test_all_segments_run(self):
        out, code = self.shell._run_and_capture("false; echo after")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "after")

    def test_quoted_semicolon_literal(self):
        out, code = self.shell._run_and_capture('echo "a; b"')
        self.assertEqual(out.strip(), "a; b")

    def test_with_conditional_segment(self):
        out, code = self.shell._run_and_capture("true && echo b; echo c")
        self.assertEqual(out.strip(), "b\nc")

    def test_per_segment_redirect(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            path = f.name
        try:
            out, code = self.shell._run_and_capture(f"echo hi > {path}; cat {path}")
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), "hi")
        finally:
            os.unlink(path)

    def test_semicolon_still_python_for_valid_python(self):
        """`x = 1; y = 2` is valid Python and runs as Python."""
        self.shell._eval("x = 1; y = 2")
        self.assertEqual(self.shell._eval("x + y"), 3)


class TestFinishedJobPruning(unittest.TestCase):
    """Finished background jobs are dropped with a bash-style notice."""

    def test_done_notice_and_removal(self):
        import sys as _sys
        from contextlib import redirect_stderr

        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            shell._eval(f'{_sys.executable} -c "pass" &')
            self.assertEqual(len(shell.executor._jobs), 1)
            shell.executor._jobs[0]["procs"][0].wait()
            shell._eval("true")
        self.assertEqual(shell.executor._jobs, [])
        self.assertIn("Done", err.getvalue())

    @unittest.skipIf(os.name == "nt", "POSIX signal exit codes")
    def test_killed_job_shows_terminated(self):
        import sys as _sys
        from contextlib import redirect_stderr

        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            shell._eval(f'{_sys.executable} -c "import time; time.sleep(5)" &')
            proc = shell.executor._jobs[0]["procs"][0]
            proc.terminate()
            proc.wait()
            shell._eval("true")
        self.assertIn("Terminated", err.getvalue())
        self.assertEqual(shell.executor._jobs, [])


class TestScriptArguments(unittest.TestCase):
    """`pyshell script.psh a b` exposes the extra args as sys.argv[1:]."""

    def _write(self, content):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".psh", delete=False)
        f.write(content)
        f.close()
        return f.name

    def test_argv_exposed_and_restored(self):
        import sys

        path = self._write("import sys\nprint(sys.argv[1])\nprint(sys.argv[2])\n")
        try:
            old = list(sys.argv)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_script(path, ["a", "b"])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().split(), ["a", "b"])
            self.assertEqual(sys.argv, old)
        finally:
            os.unlink(path)

    def test_main_passes_script_args(self):
        path = self._write("import sys\nprint(len(sys.argv))\n")
        try:
            with unittest.mock.patch("sys.argv", ["pyshell", path, "x", "y"]):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main()
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue().strip(), "3")
        finally:
            os.unlink(path)

    def test_double_dash_ends_options(self):
        with unittest.mock.patch("sys.argv", ["pyshell", "--", "--version"]):
            code = main()
        self.assertEqual(code, 127)  # "--version" is treated as a script path


class TestExitCodeExpansionE2E(unittest.TestCase):
    """$? expands to the last exit code at the shell level."""

    def test_dollar_question_after_false(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        shell._eval("false")
        out, code = shell._run_and_capture("echo $?")
        self.assertEqual(out.strip(), "1")
        shell._eval("true")
        out, code = shell._run_and_capture("echo $?")
        self.assertEqual(out.strip(), "0")

    def test_dollar_question_after_run_builtin(self):
        import sys as _sys

        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        shell._eval(f'run("{_sys.executable}", "-c", "import sys; sys.exit(5)")')
        out, code = shell._run_and_capture("echo $?")
        self.assertEqual(out.strip(), "5")


class TestConsecutiveBlocks(unittest.TestCase):
    """A pushed-back line that is itself a block header still gets its body."""

    def test_two_blocks_in_a_row(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        entries = [
            "for i in range(2):",
            "    print(i)",
            "if True:",
            "    print('yes')",
            "print('end')",
        ]
        with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
            out = io.StringIO()
            with redirect_stdout(out):
                for _ in range(3):
                    shell._eval(shell._read_line())
        self.assertEqual(out.getvalue().strip(), "0\n1\nyes\nend")


class TestCommentOperators(unittest.TestCase):
    """Operators inside # comments neither split nor execute."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_sequential_comment(self):
        out, code = self.shell._run_and_capture("echo a; # x; y")
        self.assertEqual(out.strip(), "a")
        self.assertEqual(code, 0)

    def test_conditional_comment(self):
        out, code = self.shell._run_and_capture("true && echo b # c && d")
        self.assertEqual(out.strip(), "b")

    def test_pipeline_comment(self):
        out, code = self.shell._run_and_capture("echo e | cat # f | g")
        self.assertEqual(out.strip(), "e")

    def test_quoted_hash_not_comment(self):
        out, code = self.shell._run_and_capture('echo "a; b # c"')
        self.assertEqual(out.strip(), "a; b # c")


class TestModuleEntryPoint(unittest.TestCase):
    """python -m pyshell propagates main()'s exit code."""

    def test_exit_code_propagates(self):
        import subprocess
        import sys as _sys

        proc = subprocess.run(
            [_sys.executable, "-m", "pyshell", "--no-rc", "-c", "false"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        proc = subprocess.run(
            [_sys.executable, "-m", "pyshell", "--no-rc", "-c", "2+3"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("5", proc.stdout)


class TestLargeOutputNoDeadlock(unittest.TestCase):
    """Capture paths must drain pipes while the writer runs (>64KB output)."""

    def test_large_capture_and_python_stage(self):
        import subprocess
        import sys as _sys

        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = (
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pyshell.shell import Shell\n"
            "s = Shell(); s.executor.set_exit_callback(lambda c: None)\n"
            "out1, code1 = s._run_and_capture('echo $(seq 1 20000)')\n"
            "out2 = s.executor._run_python_pipeline_stage(\n"
            "    'for i in range(30000):\\n    print(i)', None)\n"
            "print('OK', len(out1) > 65536, len(out2) > 65536)\n"
        )
        proc = subprocess.run(
            [_sys.executable, "-c", script, repo],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK True True", proc.stdout)


class TestEscapedOperators(unittest.TestCase):
    """Backslash-escaped operators are literal arguments, never operators."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_escaped_semicolon_is_literal(self):
        # Regression: an escaped ';' used to recurse forever (detection fired
        # on the escaped word, split_sequential refused to split it).
        out, code = self.shell._run_and_capture("echo a \\; b")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "a ; b")

    def test_escaped_pipe_is_literal(self):
        out, code = self.shell._run_and_capture("echo a \\| b")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "a | b")

    def test_escaped_trailing_ampersand_is_literal(self):
        out, code = self.shell._run_and_capture("echo x \\&")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "x &")
        self.assertEqual(self.shell.executor.get_jobs(), [])

    def test_unescaped_operators_still_act(self):
        out, code = self.shell._run_and_capture("echo a; echo b")
        self.assertEqual(out.strip(), "a\nb")
        out, _ = self.shell._run_and_capture("echo a | cat")
        self.assertEqual(out.strip(), "a")


class TestRedirectErrors(unittest.TestCase):
    """A failed redirect open reports cleanly and closes what it opened."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_unwritable_stdout_redirect(self):
        from contextlib import redirect_stderr
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture("echo hi > /no_such_dir_xyz/f.txt")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("No such file or directory", err.getvalue())
        self.assertIn("/no_such_dir_xyz/f.txt", err.getvalue())

    def test_unwritable_stderr_redirect(self):
        from contextlib import redirect_stderr
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture("echo hi 2> /no_such_dir_xyz/f.txt")
        self.assertEqual(code, 1)
        self.assertIn("No such file or directory", err.getvalue())

    def test_partial_redirect_set_closed_on_failure(self):
        """`> ok 2> bad` must not leak the already-opened ok.txt fd."""
        if os.name == "nt":
            self.skipTest("/dev/fd counting is POSIX-only")
        with tempfile.TemporaryDirectory() as d:
            good = os.path.join(d, "ok.txt")
            bad = os.path.join(d, "no_dir", "f.txt")
            from contextlib import redirect_stderr
            before = len(os.listdir("/dev/fd"))
            with redirect_stderr(io.StringIO()):
                for _ in range(3):
                    _, code = self.shell._run_and_capture(f"echo hi > {good} 2> {bad}")
                    self.assertEqual(code, 1)
            after = len(os.listdir("/dev/fd"))
            self.assertLessEqual(after - before, 1)


class TestSubstitutionSafety(unittest.TestCase):
    """Command-substitution output is not re-parsed as shell syntax."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    @staticmethod
    def _py(code):
        import sys as _sys
        py = _sys.executable.replace("\\", "/")
        return f'{py} -c "{code}"'

    def test_output_with_semicolon_is_literal(self):
        # Regression: the ';' in the output was re-tokenized as a command
        # separator, producing a NameError instead of printing "x;y".
        inner = self._py("print(';')")
        out, code = self.shell._run_and_capture("echo x$(" + inner + ")y")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "x;y")

    def test_quoted_paren_in_dollar_paren(self):
        # Regression: the $( scan was not quote-aware; the ')' inside the
        # inner single quotes ended the substitution early.
        inner = self._py("print('a)b')")
        out, code = self.shell._run_and_capture("echo $(" + inner + ")")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "a)b")

    def test_quoted_paren_inside_double_quotes(self):
        inner = self._py("print('a)b')")
        out, _ = self.shell._run_and_capture('echo "$(' + inner + ')"')
        self.assertEqual(out.strip(), "a)b")

    def test_output_variable_not_reexpanded(self):
        dollar = chr(36)
        py = self._py("x").split(" -c")[0]
        inner = py + " -c 'print(\"" + dollar + "NO_SUCH_VAR_XYZ\")'"
        out, _ = self.shell._run_and_capture("echo $(" + inner + ")")
        self.assertEqual(out.strip(), dollar + "NO_SUCH_VAR_XYZ")


class TestCdMissingDir(unittest.TestCase):
    """cd to a missing dir is a shell error: bash-style message, $?=1, no raise."""

    def test_cd_missing_relative_dir(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            result = shell._eval("cd no_such_dir_xyz_123")
        self.assertIsNone(result)
        self.assertEqual(shell.executor._last_exit_code, 1)
        self.assertIn("pyshell: cd:", err.getvalue())
        self.assertIn("No such file or directory", err.getvalue())


class TestCdDash(unittest.TestCase):
    """cd - goes to OLDPWD (bash semantics); every successful cd sets OLDPWD."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self._cwd = os.getcwd()
        self._oldpwd = os.environ.pop("OLDPWD", None)

    def tearDown(self):
        if os.getcwd() != self._cwd:
            os.chdir(self._cwd)
        os.environ.pop("OLDPWD", None)
        if self._oldpwd is not None:
            os.environ["OLDPWD"] = self._oldpwd

    def test_cd_sets_oldpwd_and_dash_returns(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out = self.shell._eval(f"cd {tmpdir}")
            self.assertIsNone(out)  # cd is silent on success
            self.assertEqual(os.environ["OLDPWD"], self._cwd)
            out = self.shell._eval("cd -")
            # bash prints the new directory
            self.assertEqual(out, self._cwd)
            self.assertEqual(os.getcwd(), self._cwd)
            self.assertEqual(os.environ["OLDPWD"], os.path.realpath(tmpdir))

    def test_cd_dash_oldpwd_unset(self):
        err = io.StringIO()
        with redirect_stderr(err):
            result = self.shell._eval("cd -")
        self.assertIsNone(result)
        self.assertEqual(self.shell.executor._last_exit_code, 2)
        self.assertIn("OLDPWD not set", err.getvalue())

    def test_cd_dash_in_command_list(self):
        """cd - works as a ; segment (cwd change persists between segments)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = self.shell._eval(f"cd {tmpdir}; pwd")
            self.assertEqual(out, os.getcwd())
            out = self.shell._eval("cd -; pwd")
            self.assertEqual(out, self._cwd)

    def test_python_cd_tracks_oldpwd_and_dash(self):
        ns = self.shell.executor._get_namespace()
        with tempfile.TemporaryDirectory() as tmpdir:
            ns["cd"](tmpdir)
            self.assertEqual(os.environ["OLDPWD"], self._cwd)
            ns["cd"]("-")
            self.assertEqual(os.getcwd(), self._cwd)

    def test_python_cd_dash_unset(self):
        ns = self.shell.executor._get_namespace()
        err = io.StringIO()
        with redirect_stderr(err):
            ns["cd"]("-")
        self.assertEqual(self.shell.executor._last_exit_code, 2)
        self.assertIn("OLDPWD not set", err.getvalue())
        self.assertEqual(os.getcwd(), self._cwd)


class TestCLIEmptyMinusC(unittest.TestCase):
    """`pyshell -c ""` runs the empty command and exits 0 (no REPL)."""

    def test_c_empty_string_exits_zero(self):
        with unittest.mock.patch("sys.argv", ["pyshell", "-c", ""]):
            with unittest.mock.patch.object(
                Shell, "run", side_effect=AssertionError("REPL should not start")
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main()
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "")


class TestPipelineStageFixes(unittest.TestCase):
    """Regression tests: pipeline stage dispatch, capture, aliases."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_capture_catches_returning_builtin_output(self):
        """$(pwd)-style capture: builtins that *return* output land in it.

        Regression: _run_and_capture dropped the _eval result, so $(pwd)
        substituted an empty string.
        """
        out, code = self.shell._run_and_capture("pwd")
        self.assertEqual(out, os.getcwd() + "\n")
        self.assertEqual(code, 0)

    def test_alias_expands_in_command_list(self):
        """Aliases expand inside `;`-separated segments.

        Regression: _eval_one did not expand aliases, so
        `alias ll=...; ll` failed with "command not found: ll".
        """
        out, code = self.shell._run_and_capture("alias ll=echo hi; ll")
        self.assertEqual(out.strip(), "hi")
        self.assertEqual(code, 0)

    def test_alias_expands_in_pipeline_segments(self):
        """A pipeline built from a `;` segment expands aliases too."""
        out, code = self.shell._run_and_capture("alias ll=echo hi; ll | pwd")
        self.assertEqual(out.strip(), os.getcwd())
        self.assertEqual(code, 0)

    def test_exit_in_pipeline_stage_keeps_shell_alive(self):
        """`exit` in a pipeline stage ends the stage, not the shell.

        Regression: SystemExit propagated out of run_pipeline and killed
        the whole shell.
        """
        _out, code = self.shell._run_and_capture("pwd | exit")
        self.assertEqual(code, 0)
        out, code2 = self.shell._run_and_capture("echo alive")
        self.assertEqual(out.strip(), "alive")
        self.assertEqual(code2, 0)

    def test_per_stage_redirects_end_to_end(self):
        """Each pipeline stage applies its own redirects (bash)."""
        with tempfile.TemporaryDirectory() as td:
            fa = os.path.join(td, "a")
            fb = os.path.join(td, "b")
            self.shell._eval(f"echo one > {fa} | echo two > {fb}")
            with open(fa) as f:
                self.assertEqual(f.read().strip(), "one")
            with open(fb) as f:
                self.assertEqual(f.read().strip(), "two")

    def test_exit_in_command_substitution_keeps_shell_alive(self):
        """`exit` inside $(...) ends only the substitution (bash).

        Regression: SystemExit propagated out of _run_and_capture and
        killed the whole shell, dropping the outer command's output.
        """
        out, _code = self.shell._run_and_capture("echo a $(exit 1)")
        self.assertEqual(out.strip(), "a")
        out2, code2 = self.shell._run_and_capture("echo alive")
        self.assertEqual(out2.strip(), "alive")
        self.assertEqual(code2, 0)

    def test_pipeline_stage_uses_repl_dispatch(self):
        """Pipeline stages classify Python with the same dispatcher the
        REPL uses, not parse_line alone.

        Regression: `x = 5` then `x | cat` ran stage 1 through
        parse_line, which classified `x` as a command → "command not
        found: x". The shell now passes segment_python so a bare
        namespace name is a Python stage, exactly like the standalone line.
        """
        self.shell._eval("x = 5")
        err = io.StringIO()
        with redirect_stderr(err):
            _out, code = self.shell._run_and_capture("x | cat")
        self.assertEqual(code, 0)
        self.assertNotIn("not found", err.getvalue())


class TestBuiltinRedirectEndToEnd(unittest.TestCase):
    """Builtin redirects through the full shell path (_eval)."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_pwd_redirect_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "p.txt")
            out = io.StringIO()
            with redirect_stdout(out):
                self.shell._eval(f"pwd > {path}")
            self.assertEqual(out.getvalue(), "")
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), os.getcwd() + "\n")

    def test_pushd_quoted_dollar_path(self):
        """pushd does not re-expand its already-expanded arguments.

        Regression: run_command expanded args quote-aware once, then the
        pushd handler expanded again, emptying a single-quoted '$dir'
        component (pushd 'lit $dir' failed with "Not a directory").
        """
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            lit = os.path.join(td, "lit $dir")
            os.mkdir(lit)
            try:
                self.shell._eval(f"pushd '{lit}'")
                self.assertEqual(self.shell.executor._last_exit_code, 0)
                self.assertEqual(
                    os.path.realpath(os.getcwd()), os.path.realpath(lit)
                )
            finally:
                os.chdir(start)
                self.shell.executor._dir_stack.clear()


class TestPathLikeRouting(unittest.TestCase):
    """Arithmetic is Python; only real path-shaped words are commands."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_path_like_forms(self):
        self.assertTrue(_path_like("./tool"))
        self.assertTrue(_path_like("../tool"))
        self.assertTrue(_path_like("/bin/ls"))
        self.assertTrue(_path_like("~/tool"))
        self.assertFalse(_path_like("ls"))
        self.assertFalse(_path_like("1/0"))

    def test_path_like_needs_existing_dir_head(self):
        """A bare `dir/tool` is a path only when dir exists; otherwise the
        separators are Python binops (1/0 must not become "command not found")."""
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "bin"))
            old = os.getcwd()
            os.chdir(td)
            try:
                self.assertTrue(_path_like("bin/tool"))
                self.assertFalse(_path_like("nodir/tool"))
            finally:
                os.chdir(old)

    def test_arithmetic_is_python(self):
        self.assertTrue(self.shell._wants_python("1/0"))

    def test_path_command_is_shell(self):
        self.assertFalse(self.shell._wants_python("./nonexistent_tool_xyz"))


class TestBackslashContinuationParity(unittest.TestCase):
    """A trailing backslash run continues the line only when odd (bash)."""

    def test_odd_run_continues(self):
        self.assertTrue(_ends_with_odd_backslashes("echo a \\"))

    def test_even_run_is_escaped_backslashes(self):
        # bash: `echo a \\` is a complete line whose last argument is a
        # literal backslash — not a continuation.
        self.assertFalse(_ends_with_odd_backslashes("echo a \\\\"))

    def test_plain_and_empty(self):
        self.assertFalse(_ends_with_odd_backslashes("echo a"))
        self.assertFalse(_ends_with_odd_backslashes(""))


class TestGluedOperatorDispatch(unittest.TestCase):
    """A command glued to ; stays a shell command list (bash: `pwd;`)."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_glued_semicolon_is_shell(self):
        self.assertFalse(self.shell._wants_python("pwd;"))
        self.assertFalse(self.shell._wants_python("history; pwd"))

    def test_glued_semicolon_runs_as_shell(self):
        # End to end: `pwd;` runs the shell builtin and returns its output.
        out = self.shell._eval("pwd;")
        self.assertEqual(out, os.getcwd())

    def test_command_list_prints_all_but_last(self):
        # Each executed segment's output prints as it runs; only the last
        # result is returned for the REPL to print.
        out = io.StringIO()
        with redirect_stdout(out):
            result = self.shell._eval("pwd ; pwd")
        self.assertEqual(result, os.getcwd())
        self.assertEqual(out.getvalue().strip(), os.getcwd())


class TestConditionalChainResults(unittest.TestCase):
    """&&/|| chains print every executed segment's output, return the last."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_chain_prints_all_but_last(self):
        out = io.StringIO()
        with redirect_stdout(out):
            result = self.shell._eval("pwd && pwd")
        self.assertEqual(result, os.getcwd())
        self.assertEqual(out.getvalue().strip(), os.getcwd())

    def test_skipped_segment_does_not_print(self):
        out = io.StringIO()
        with redirect_stdout(out):
            result = self.shell._eval("false && pwd")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(result, None)

    def test_chain_background_is_not_a_phantom_job(self):
        # bash backgrounds the whole `a && b &` list; pyshell runs the chain
        # in the foreground but must not detach a phantom background job.
        out = io.StringIO()
        with redirect_stdout(out):
            self.shell._eval("true && echo done &")
        self.assertIn("done", out.getvalue())
        self.assertEqual(self.shell.executor._jobs, [])


class TestSubshellSupport(unittest.TestCase):
    """( ... ) subshells honor trailing redirects; piped/backgrounded forms
    are reported instead of mis-parsed."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_subshell_stdout_redirect(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "out.txt")
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.shell._eval(f"(echo hi) > {target}")
            with open(target, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "hi")
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")

    def test_subshell_stderr_redirect_keeps_stdout(self):
        # bash: `(echo hi) 2> f` — echo writes stdout, so f stays empty and
        # hi goes to the terminal.
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "err.txt")
            out = io.StringIO()
            with redirect_stdout(out):
                self.shell._eval(f"(echo hi) 2> {target}")
            with open(target, encoding="utf-8") as f:
                self.assertEqual(f.read(), "")
            self.assertEqual(out.getvalue().strip(), "hi")

    def test_subshell_with_pipe_warns_and_fails(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.shell._eval("(echo hi) | cat")
        self.assertIn("not supported", err.getvalue())
        self.assertEqual(self.shell.executor._last_exit_code, 127)

    def test_subshell_background_warns_and_fails(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.shell._eval("(echo hi) &")
        self.assertIn("not supported", err.getvalue())
        self.assertEqual(self.shell.executor._last_exit_code, 127)


class TestSubstitutionProtection(unittest.TestCase):
    """Substitution output is re-quoted per word so it cannot re-parse."""

    def test_plain_words_pass_through(self):
        self.assertEqual(
            _protect_substitution_output("a b-c/d.txt", False), "a b-c/d.txt"
        )

    def test_syntax_words_are_quoted_per_word(self):
        # Only the word with syntax characters is quoted; the others splice
        # through so field splitting still applies.
        self.assertEqual(
            _protect_substitution_output("a ; b", False), "a ';' b"
        )

    def test_embedded_quote_uses_escape_trick(self):
        self.assertEqual(
            _protect_substitution_output("x'y;z", False), "'x'\\''y;z'"
        )

    def test_in_double_quotes_escapes_only_special_chars(self):
        self.assertEqual(
            _protect_substitution_output('a"b\\c$d`e', True),
            'a\\"b\\\\c\\$d\\`e',
        )

    def test_semicolon_in_output_does_not_split_commands(self):
        # Without per-word protection the expanded line would run
        # `echo x` and `echo y` as two commands.
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, rc = shell._run_and_capture("echo $(echo 'x;echo y')")
        self.assertEqual(out, "x;echo y\n")
        self.assertEqual(rc, 0)


class TestSubstitutionDepthGuard(unittest.TestCase):
    """Runaway $( nesting stops with a warning instead of echoing syntax."""

    def test_guard_warns_and_leaves_line_unexpanded(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        shell._subst_depth = _SUBST_MAX_DEPTH
        err = io.StringIO()
        with redirect_stderr(err):
            out = shell._expand_command_substitution("$(echo x)")
        self.assertEqual(out, "$(echo x)")
        self.assertIn("nested too deeply", err.getvalue())


class TestShellHelperRun(unittest.TestCase):
    """shell.run maps an unknown command to bash's 127 and prints returned
    builtin output."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def test_unknown_command_returns_127(self):
        from pyshell.shell import ShellHelper

        helper = ShellHelper(self.shell)
        err = io.StringIO()
        with redirect_stderr(err):
            code = helper.run("nosuch_command_xyz")
        self.assertEqual(code, 127)
        self.assertIn("command not found: nosuch_command_xyz", err.getvalue())

    def test_builtin_output_is_printed(self):
        from pyshell.shell import ShellHelper

        helper = ShellHelper(self.shell)
        out = io.StringIO()
        with redirect_stdout(out):
            code = helper.run("pwd")
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().strip(), os.getcwd())

    def test_repl_survives_exit_in_substitution(self):
        # bash: `echo a $(exit())` prints a and keeps the shell alive.
        out = io.StringIO()
        with redirect_stdout(out):
            self.shell._eval("echo a $(exit())")
        self.assertIn("a", out.getvalue())
        self.assertEqual(self.shell._eval("2 + 3"), 5)


class TestCompletionFilePathPrefix(unittest.TestCase):
    """Path completion matches the file part of the word, not the whole
    word including its directory prefix."""

    def test_completion_matches_file_part(self):
        shell = Shell()
        with tempfile.TemporaryDirectory() as d:
            old = os.getcwd()
            os.chdir(d)
            try:
                os.mkdir("sub")
                open(os.path.join("sub", "alpha.txt"), "w").close()
                comps = shell._get_completions("ls sub/al", len("ls sub/al"))
                self.assertIn("sub/alpha.txt", comps)
            finally:
                os.chdir(old)


@unittest.skipIf(not hasattr(os, "fork"), "fork-based capture requires POSIX")
class TestSubstitutionIsolation(unittest.TestCase):
    """Regression (side-effect leaks): $( ) runs in a forked child (bash subshell).

    The child inherits the namespace (so $(pwd), $vars and functions work),
    but its mutations — cwd, aliases, os.environ, assignments — die with it,
    and a failing line inside the substitution does not kill the outer shell.
    """

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self.shell.executor.set_history_callback(self.shell.get_history)

    def test_cd_inside_substitution_does_not_leak(self):
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            out, code = self.shell._run_and_capture(f"cd {d}; pwd")
            self.assertEqual(code, 0)
            self.assertIn(os.path.realpath(d), out)  # the child saw its own cd
            self.assertEqual(os.getcwd(), start)  # the parent's cwd is untouched

    def test_alias_inside_substitution_does_not_leak(self):
        self.shell._eval("alias zzq_iso=echo ORIGINAL")
        self.shell._run_and_capture("alias zzq_iso=echo CHILD")
        self.assertEqual(
            self.shell.executor.get_aliases().get("zzq_iso"), "echo ORIGINAL"
        )

    def test_assignment_inside_substitution_does_not_leak(self):
        self.shell._run_and_capture("zzq_var = 41")
        self.assertNotIn("zzq_var", self.shell.executor._get_namespace())

    def test_substitution_sees_parent_namespace(self):
        self.shell._eval("zzq_seen = 7")
        out, code = self.shell._run_and_capture("echo $zzq_seen")
        self.assertEqual(out.strip(), "7")
        self.assertEqual(code, 0)

    def test_exit_inside_substitution_contained(self):
        out, code = self.shell._run_and_capture("exit 3")
        self.assertEqual(code, 3)
        self.assertTrue(self.shell._running)  # the REPL survives a captured exit

    def test_failing_command_reports_once_and_keeps_shell(self):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture(
                "echo a; /no_such_cmd_xyz_qqq; echo b"
            )
        self.assertEqual(out.strip(), "a\nb")  # bash (no set -e): keeps going
        self.assertEqual(code, 0)  # the last command's status
        self.assertEqual(err.getvalue().count("no_such_cmd_xyz_qqq"), 1)

    def test_exception_inside_substitution_reported_once(self):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture("print(")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(err.getvalue().count("Error:"), 1)

    def test_cd_then_substituted_cd_keeps_shell_cwd(self):
        """Original bug: `cd d1; echo $(cd ..); pwd` — the inner cd used to
        leak into the parent, so the outer pwd printed the wrong directory."""
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            sub = os.path.join(d, "inner")
            os.mkdir(sub)
            out, code = self.shell._run_and_capture(f"cd {sub}; echo $(cd ..); pwd")
            self.assertEqual(code, 0)
            lines = out.splitlines()
            self.assertEqual(lines[0], "")  # echo $(cd ..) prints nothing
            self.assertEqual(lines[1], os.path.realpath(sub))  # pwd is the inner dir
            self.assertEqual(os.getcwd(), start)


class TestSourceContinuesAfterErrors(unittest.TestCase):
    """Regression (double report + abort): source reports each failing line
    once (Error: …, $?=1) and keeps going, like bash and like run_script."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self.shell.executor.set_history_callback(self.shell.get_history)
        self.shell.executor.set_source_callback(self.shell._run_file_in_current_shell)

    def _write(self, d, name, content):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return p

    def test_error_reported_once_and_file_continues(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write(d, "s.psh", "x = 1\nraise NameError('boom_xyz')\ny = 2\n")
            err = io.StringIO()
            with redirect_stderr(err):
                self.shell._eval(f"source {p}")
            self.assertEqual(err.getvalue().count("boom_xyz"), 1)  # reported once
            self.assertIn("Error:", err.getvalue())
            ns = self.shell.executor._get_namespace()
            self.assertEqual(ns.get("x"), 1)
            self.assertEqual(ns.get("y"), 2)  # continued past the failing line
            # $? is the last evaluated line's status (y = 2 succeeded).
            self.assertEqual(self.shell.executor._last_exit_code, 0)

    def test_failing_last_line_sets_code_1(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write(d, "bad.psh", "x = 1\nraise NameError('fin_xyz')\n")
            err = io.StringIO()
            with redirect_stderr(err):
                self.shell._eval(f"source {p}")
            self.assertEqual(self.shell.executor._last_exit_code, 1)

    def test_missing_file_reported_once(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.shell._eval("source /no_such_xyz_file.psh")
        self.assertEqual(err.getvalue().count("pyshell: source:"), 1)
        self.assertIn("cannot read", err.getvalue())
        self.assertEqual(self.shell.executor._last_exit_code, 1)

    def test_empty_file_succeeds(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._write(d, "empty.psh", "")
            self.shell._eval(f"source {p}")
            self.assertEqual(self.shell.executor._last_exit_code, 0)


class TestCommandListContinuesAfterErrors(unittest.TestCase):
    """Regression (list aborts on a raising segment): `echo a; nosuchword; echo b`
    used to skip `echo b` — the NameError propagated to the REPL and killed the
    rest of the list. Bash (and the REPL loop) continues: the failing segment
    reports once (Error: …, $?=1) and the list goes on. SystemExit still stops
    everything (`exit`, and by extension Ctrl-C, is not a failed command)."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self.shell.executor.set_history_callback(self.shell.get_history)

    def test_raising_middle_segment_does_not_abort(self):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture(
                "echo a; nosuchword_zzz_qq; echo b"
            )
        self.assertEqual(out.strip(), "a\nb")  # both neighbors ran
        self.assertEqual(err.getvalue().count("Error:"), 1)  # reported once
        self.assertIn("nosuchword_zzz_qq", err.getvalue())
        self.assertEqual(code, 0)  # the last segment's status, as in bash

    def test_failing_last_segment_sets_code_1(self):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture(
                "echo a; nosuchword_zzz_qq"
            )
        self.assertEqual(out.strip(), "a")
        self.assertEqual(err.getvalue().count("Error:"), 1)
        self.assertEqual(code, 1)

    def test_raising_python_segment_does_not_abort(self):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture(
                "echo a; print(1/0); echo b"
            )
        self.assertEqual(out.strip(), "a\nb")
        self.assertIn("division", err.getvalue())
        self.assertEqual(code, 0)

    def test_system_exit_propagates_through_list(self):
        with redirect_stderr(io.StringIO()):
            out, code = self.shell._run_and_capture(
                "echo a; raise SystemExit(3); echo b"
            )
        self.assertEqual(code, 3)  # exit ends the line, not a failed segment
        self.assertNotIn("b", out)


class TestStartupConfigReportsErrors(unittest.TestCase):
    """Regression (silently swallowed errors): .pyshellrc failures were
    invisible (`except Exception: pass`). The rc now follows the `source`
    contract: reported once on stderr, the file continues, and an unreadable
    file is reported instead of skipped in silence."""

    def _run_rc(self, content, wire_exit=False):
        with tempfile.TemporaryDirectory() as d:
            rc = os.path.join(d, ".pyshellrc")
            with open(rc, "w", encoding="utf-8") as f:
                f.write(content)
            start_cwd = os.getcwd()
            shell = Shell()
            if wire_exit:
                def _req_exit(code):
                    raise SystemExit(code)
                shell.executor.set_exit_callback(_req_exit)
            else:
                shell.executor.set_exit_callback(lambda code: None)
            try:
                os.chdir(d)
                err = io.StringIO()
                with redirect_stderr(err):
                    shell._run_startup_config()
                return shell, err.getvalue()
            finally:
                os.chdir(start_cwd)

    def test_error_reported_once_and_rc_continues(self):
        shell, err = self._run_rc(
            "zzq_a = 1\nraise NameError('boom_rc_zzz')\nzzq_b = 2\n"
        )
        self.assertEqual(err.count("boom_rc_zzz"), 1)  # reported once
        ns = shell.executor._get_namespace()
        self.assertEqual(ns.get("zzq_a"), 1)
        self.assertEqual(ns.get("zzq_b"), 2)  # the file continued
        # source contract: $? is the last evaluated line's code (zzq_b = 2)
        self.assertEqual(shell.executor._last_exit_code, 0)

    def test_unreadable_rc_reported(self):
        if os.name == "nt":
            self.skipTest("POSIX permissions")
        if getattr(os, "geteuid", lambda: 1)() == 0:
            self.skipTest("root ignores file permissions")
        with tempfile.TemporaryDirectory() as d:
            rc = os.path.join(d, ".pyshellrc")
            with open(rc, "w", encoding="utf-8") as f:
                f.write("zzq_x = 1\n")
            os.chmod(rc, 0)
            start_cwd = os.getcwd()
            shell = Shell()
            shell.executor.set_exit_callback(lambda code: None)
            try:
                os.chdir(d)
                err = io.StringIO()
                with redirect_stderr(err):
                    shell._run_startup_config()
                self.assertIn("cannot read", err.getvalue())
            finally:
                os.chmod(rc, 0o644)
                os.chdir(start_cwd)

    def test_exit_in_rc_still_ends_shell(self):
        with self.assertRaises(SystemExit) as cm:
            self._run_rc("exit 7\n", wire_exit=True)
        self.assertEqual(cm.exception.code, 7)


class TestShellAssignmentDispatch(unittest.TestCase):
    """Regression (shell-side assignment): `x=$(echo hello)` dispatched the
    expanded word `x=hello` as a command (command not found), and `FOO=bar
    cmd` did the same. Lines that cannot parse as Python now route leading
    NAME=value words to the executor's assignment handling: a bare assignment
    stores a shell variable in the namespace (the substitution RHS is quoted
    as one field, so multi-word output binds whole), and a prefix joins only
    the command's environment. Lines that parse as Python stay Python
    (Python-first): `X=abc` is still a Python assignment."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self.shell.executor.set_history_callback(self.shell.get_history)

    def test_substitution_assignment(self):
        out, code = self.shell._run_and_capture("zzq_s=$(echo hello_zz)")
        self.assertEqual((out, code), ("", 0))
        self.shell._eval("zzq_t=$(echo val_zz)")
        self.assertEqual(self.shell.executor._get_namespace().get("zzq_t"), "val_zz")

    def test_substituted_value_visible_to_later_segment(self):
        out, code = self.shell._run_and_capture("zzq_l=$(echo hi); echo $zzq_l")
        self.assertEqual(out.strip(), "hi")
        self.assertEqual(code, 0)

    def test_multiword_substitution_is_one_value(self):
        out, code = self.shell._run_and_capture(
            "zzq_m=$(echo hello world_zz); echo [$zzq_m]"
        )
        self.assertEqual(out.strip(), "[hello world_zz]")

    def test_prefix_reaches_child_env(self):
        if os.name == "nt":
            self.skipTest("sh is not available on Windows")
        out, code = self.shell._run_and_capture("zzq_p=bar_zz sh -c 'echo $zzq_p'")
        self.assertEqual(out.strip(), "bar_zz")
        self.assertEqual(code, 0)

    def test_prefix_does_not_persist(self):
        os.environ.pop("zzq_np", None)
        self.shell._run_shell_line("zzq_np=1 true")
        self.assertNotIn("zzq_np", os.environ)
        self.assertNotIn("zzq_np", self.shell.executor._get_namespace())

    def test_pipeline_stage_prefix(self):
        if os.name == "nt":
            self.skipTest("sh is not available on Windows")
        out, code = self.shell._run_and_capture(
            "zzq_H=pipe_zz sh -c 'echo $zzq_H' | cat"
        )
        self.assertEqual(out.strip(), "pipe_zz")
        self.assertEqual(code, 0)

    def test_all_assignment_stage_is_noop(self):
        # bash runs every stage in a subshell: `X= | cat` prints nothing and
        # the variable dies with the stage.
        out, code = self.shell._run_and_capture("zzq_N= | cat")
        self.assertEqual(out.strip(), "")
        self.assertEqual(code, 0)

    def test_plain_name_stays_python(self):
        # Python-first: a valid Python assignment is never taken by the shell.
        self.assertTrue(self.shell._wants_python("zzq_v=zzq_w"))
        self.assertFalse(self.shell._wants_python("zzq_v=$(echo x)"))
        with self.assertRaises(NameError):
            self.shell._eval("zzq_ne=zzq_missing_zzq")

    def test_protected_name_reported(self):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture("sys=/tmp_zz")
        self.assertEqual(code, 1)
        self.assertIn("shell-managed", err.getvalue())

    def test_single_quoted_rhs_stays_literal(self):
        out, code = self.shell._run_and_capture(
            "zzq_q='lit $zzq_nothing_zz'; echo [$zzq_q]"
        )
        self.assertEqual(out.strip(), "[lit $zzq_nothing_zz]")


class TestBashKeywordDiagnostic(unittest.TestCase):
    """Regression (TODO item 4): a bash control-flow line was shredded by the
    `;`/`|` splitters into per-fragment "command not found" / NameError
    (`if true; then echo yes; fi` → three errors). One diagnostic now names
    the construct and points at the Python equivalent (DESIGN.md §1.1 rules
    2-3). Valid Python lines never reach the check; a keyword as an argument
    or quoted is data, as in bash; a bash `for` loop is caught by its
    do/done (Python owns the word `for`)."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self.shell.executor.set_history_callback(self.shell.get_history)

    def _run(self, line):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture(line)
        return out, code, err.getvalue()

    def test_if_then_fi_diagnosed_once(self):
        out, code, err = self._run("if true; then echo yes; fi")
        self.assertEqual(out, "")
        self.assertEqual(code, 1)
        self.assertIn("bash control-flow syntax isn't supported", err)
        self.assertIn("use Python blocks", err)
        self.assertIn("'if'", err)
        # No shredded fragments anymore.
        self.assertNotIn("command not found", err)
        self.assertNotIn("Error:", err)

    def test_while_do_done_diagnosed(self):
        out, code, err = self._run("while true; do echo x; done")
        self.assertEqual(code, 1)
        self.assertIn("bash control-flow syntax isn't supported", err)
        self.assertNotIn("command not found", err)

    def test_for_loop_caught_by_do(self):
        out, code, err = self._run("for x in a b; do echo $x; done")
        self.assertEqual(code, 1)
        self.assertIn("bash control-flow syntax isn't supported", err)

    def test_case_esac_diagnosed(self):
        out, code, err = self._run("case x in y) echo z;; esac")
        self.assertEqual(code, 1)
        self.assertIn("bash control-flow syntax isn't supported", err)

    def test_keyword_after_and_is_diagnosed_when_reached(self):
        out, code, err = self._run("true && if true")
        self.assertEqual(code, 1)
        self.assertIn("bash control-flow syntax isn't supported", err)

    def test_keyword_in_chain_is_diagnosed_before_running(self):
        # bash parses before it runs: `false && if true` and `echo a && done`
        # are syntax errors and nothing executes — even a short-circuited
        # right side is diagnosed (the old "skip" premise was not bash).
        for line in ("false && if true", "echo a && done"):
            out, code, err = self._run(line)
            self.assertEqual(code, 1)
            self.assertIn("bash control-flow", err)
            self.assertEqual(out.strip(), "")

    def test_keyword_as_argument_is_not_diagnosed(self):
        out, code, err = self._run("echo if then fi")
        self.assertEqual(out.strip(), "if then fi")
        self.assertEqual(code, 0)
        self.assertNotIn("bash control-flow", err)

    def test_quoted_keyword_is_a_command_name(self):
        out, code, err = self._run('"if" true')
        self.assertEqual(code, 127)
        self.assertIn("command not found", err)
        self.assertNotIn("bash control-flow", err)

    def test_pipeline_stage_keyword_diagnosed(self):
        out, code, err = self._run("cat | if true")
        self.assertEqual(code, 1)
        self.assertIn("bash control-flow syntax isn't supported", err)

    def test_python_blocks_unaffected(self):
        self.assertTrue(self.shell._wants_python("if True: print(1)"))
        self.assertTrue(self.shell._wants_python("for i in range(3):"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.shell._eval('if True: print("py")')
        self.assertEqual(buf.getvalue().strip(), "py")

    def test_substitution_child_diagnoses_its_own_line(self):
        out, code, err = self._run("echo $(if true; then echo x; fi)")
        # The forked child reports the construct (stderr forwarded); the
        # outer echo still succeeds, as in bash.
        self.assertIn("bash control-flow syntax isn't supported", err)
        self.assertEqual(code, 0)

    def test_substituted_keyword_value_is_data(self):
        out, code, err = self._run("zzq_k=$(echo if); echo [$zzq_k]")
        self.assertEqual(out.strip(), "[if]")
        self.assertEqual(code, 0)
        self.assertNotIn("bash control-flow", err)


class TestErrorReportingContract(unittest.TestCase):
    """TODO item 11: the dispatch reporting contract (DESIGN.md §3.4). Every
    failure path reports exactly once on stderr, $? reflects the failure
    (1 for a Python error, 127 for a command miss, 128+N for a signal), and
    the line/list continues. The NameError on an unknown bare word is Python
    behavior, not a bug (DESIGN.md §1.1 rule 1)."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self.shell.executor.set_history_callback(self.shell.get_history)

    def _run(self, line):
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture(line)
        return out, code, err.getvalue()

    def test_unknown_name_reports_once_code_1(self):
        out, code, err = self._run("nosuchword_zz")
        self.assertEqual(code, 1)
        self.assertEqual(err.count("Error:"), 1)
        self.assertIn("nosuchword_zz", err)

    def test_path_like_miss_reports_127_once(self):
        out, code, err = self._run("./nosuchprog_zz")
        self.assertEqual(code, 127)
        self.assertEqual(err.count("command not found"), 1)
        self.assertIn("nosuchprog_zz", err)

    def test_list_continues_after_a_failing_segment(self):
        out, code, err = self._run("echo a; nosuchword_zz; echo b")
        self.assertEqual(out.strip(), "a\nb")
        self.assertEqual(code, 0)  # the last segment's status
        self.assertEqual(err.count("Error:"), 1)

    def test_substitution_child_reports_once_and_line_continues(self):
        out, code, err = self._run("echo a; echo $(nosuchword_zz); echo b")
        self.assertEqual(out, "a\n\nb\n")
        self.assertEqual(code, 0)  # the outer commands' statuses (bash)
        self.assertEqual(err.count("Error:"), 1)  # the child reported once

    def test_failing_command_is_silent_with_code(self):
        out, code, err = self._run("false")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")  # $? is the report; no error text


def _run_pyshell_script(text: str, cwd: str | None = None, env: dict | None = None):
    """Run text as a pyshell script in a real child process: (out, err, rc).

    End-to-end: exercises the same path a user's script takes, including
    child processes writing straight to the inherited fds.
    """
    import subprocess
    import sys as _sys

    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "script.psh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        argv = [_sys.executable]
        if _sys.version_info >= (3, 11):
            argv.append("-P")
        argv += ["-m", "pyshell", "--no-rc", path]
        proc = subprocess.run(
            argv, cwd=cwd or td, capture_output=True, text=True, timeout=60,
            env=env,
        )
    return proc.stdout, proc.stderr, proc.returncode


@unittest.skipIf(os.name == "nt", "POSIX shell tools")
class TestAuditPythonPath20261211(unittest.TestCase):
    """Regressions (2026-12-11 audit): Python blocks, continuations, dispatch."""

    def test_if_else_try_except_finally_in_script(self):
        out, err, rc = _run_pyshell_script(
            "x = 0\n"
            "if x:\n    print('then')\nelif x == 1:\n    print('elif')\nelse:\n    print('else-ok')\n"
            "try:\n    1/0\nexcept ZeroDivisionError:\n    print('caught')\nfinally:\n    print('fin')\n"
            "for i in range(1):\n    pass\nelse:\n    print('for-else')\n"
        )
        self.assertEqual(out.split(), ["else-ok", "caught", "fin", "for-else"], err)
        self.assertEqual(rc, 0)

    def test_decorator_comment_and_column0_string_in_script(self):
        out, err, rc = _run_pyshell_script(
            "def deco(f):\n    return lambda: 'decorated'\n"
            "@deco\ndef g():\n    return 'plain'\nprint(g())\n"
            "def h():\n    a = 1\n# column-0 comment inside the body\n    return a + 1\nprint(h())\n"
            'def q():\n    sql = """\nSELECT 1\n\nFROM t"""\n    return sql\nprint(repr(q()))\n'
        )
        self.assertEqual(
            out.splitlines(), ["decorated", "2", repr("\nSELECT 1\n\nFROM t")], err
        )

    def test_repl_else_clause_and_decorator_join_their_blocks(self):
        shell = Shell()
        entries = ["if x:", "    print(1)", "else:", "    print(2)", ""]
        with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
            self.assertEqual(shell._read_line(), "if x:\n    print(1)\nelse:\n    print(2)")
        entries = ["@deco", "def f():", "    return 1", ""]
        with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
            self.assertEqual(shell._read_line(), "@deco\ndef f():\n    return 1")
        # A dedented statement still ends the block and is pushed back.
        entries = ["if x:", "    print(1)", "print(3)"]
        with unittest.mock.patch.object(shell, "_read_editable", side_effect=entries):
            self.assertEqual(shell._read_line(), "if x:\n    print(1)")
            self.assertEqual(shell._read_line(), "print(3)")

    def test_backslash_continuation_follows_python(self):
        out, err, rc = _run_pyshell_script(
            "v = 1 \\\n+ 2\nprint(v)\n"
            "t = 3 \\\n        * 4\nprint(t)\n"
            # Newline reading when the Python joining would not parse.
            "p = 1 \\\nw = 2\nprint(p, w)\n"
        )
        self.assertEqual(out.splitlines(), ["3", "12", "1 2"], err)

    def test_shell_continuation_and_comment_backslash(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "data"), "w") as f:
                f.write("d\n")
            out, err, rc = _run_pyshell_script(
                "cp data \\\n    data3\ncat data3\n"
                "# a Windows path C:\\out\\\necho visible1\n"
                "echo a   # note \\\necho visible2\n",
                cwd=td,
            )
        self.assertEqual(out.splitlines(), ["d", "visible1", "a", "visible2"], err)

    def test_multiline_quoted_command_argument(self):
        import sys as _sys
        out, err, rc = _run_pyshell_script(
            f'{_sys.executable} -c "\nimport sys; print(\'child\', sys.argv)\n"\necho after\n'
        )
        self.assertEqual(out.splitlines(), ["child ['-c']", "after"], err)

    def test_pipe_and_escaped_quote_stay_python(self):
        out, err, rc = _run_pyshell_script(
            "def merge(a, b):\n    return a | b\nprint(sorted(merge({1}, {2})))\n"
            "s = 'it\\'s | x'\nprint(s)\n"
            "if 1 | 2:\n    print('or-ok')\n"
        )
        self.assertEqual(out.splitlines(), ["[1, 2]", "it's | x", "or-ok"], err)

    def test_python_statements_beat_same_named_commands(self):
        shell = Shell()
        for line in ("id = 5", "file = 'x'", "import os", "pass", "x = a | b"):
            self.assertTrue(shell._wants_python(line), line)
        self.assertFalse(shell._wants_python("ls -la"))
        self.assertFalse(shell._wants_python("ls | wc"))

    def test_paren_lines_python_vs_subshell(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        self.assertEqual(shell._eval("(1 + 2) * 3"), 9)
        shell._eval("zzq_p = 41")
        self.assertEqual(shell._eval("(zzq_p + 1)"), 42)
        shell._eval("(zzq_a, zzq_b) = 1, 2")
        self.assertEqual(shell.executor._get_namespace()["zzq_b"], 2)
        self.assertEqual(shell._eval("(zzq_w := 3)"), 3)
        out, code = shell._run_and_capture("(cd / && pwd); echo after")
        self.assertEqual(out.split(), ["/", "after"])
        out, code = shell._run_and_capture("(false) || echo or-ran")
        self.assertEqual(out.strip(), "or-ran")

    def test_tilde_word_is_python_invert(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        shell._eval("zzq_t = 5")
        self.assertEqual(shell._eval("~zzq_t"), -6)
        self.assertTrue(_path_like("~"))
        self.assertTrue(_path_like("~/x"))

    def test_glued_redirect_runs_as_command(self):
        with tempfile.TemporaryDirectory() as td:
            out, err, rc = _run_pyshell_script("pwd>out1\ncat<out1\n", cwd=td)
        self.assertEqual(os.path.realpath(out.strip()), os.path.realpath(td), err)

    def test_operators_inside_parentheses_in_lists(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        out, code = shell._run_and_capture("echo s; print(5 & 3)")
        self.assertEqual(out.split(), ["s", "1"])
        out, code = shell._run_and_capture("echo s && print(6 & 3)")
        self.assertEqual(out.split(), ["s", "2"])

    def test_raising_segment_in_chain_counts_as_failure(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = shell._run_and_capture("print(1/0) || echo fallback")
        self.assertEqual(out.strip(), "fallback")
        self.assertIn("division by zero", err.getvalue())

    def test_sys_exit_message(self):
        out, err, rc = _run_pyshell_script("import sys\nsys.exit('fatal: bad')\necho no\n")
        self.assertEqual((out, rc), ("", 1))
        self.assertIn("fatal: bad", err)
        err_io = io.StringIO()
        with unittest.mock.patch("sys.argv", ["pyshell", "-c", "import sys; sys.exit('m2')"]):
            with redirect_stderr(err_io):
                self.assertEqual(main(), 1)
        self.assertIn("m2", err_io.getvalue())


@unittest.skipIf(os.name == "nt", "forked substitution is POSIX-only")
class TestAuditSubstitution20261211(unittest.TestCase):
    """Regressions (2026-12-11 audit): command substitution and assignment."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)

    def ns(self):
        return self.shell.executor._get_namespace()

    def test_substitution_in_comment_never_runs(self):
        with tempfile.TemporaryDirectory() as td:
            marker = os.path.join(td, "ran")
            out, code = self.shell._run_and_capture(f"echo hi # $(touch {marker}) `touch {marker}`")
            self.assertEqual(out.strip(), "hi")
            self.assertFalse(os.path.exists(marker))

    def test_adjacent_substitutions_bind_as_one_value(self):
        with tempfile.TemporaryDirectory() as td:
            marker = os.path.join(td, "pwned")
            self.shell._eval(f'zzq_l=$(echo first)$(echo "second touch {marker}")')
            self.assertFalse(os.path.exists(marker))
            self.assertEqual(self.ns()["zzq_l"], f"firstsecond touch {marker}")
        self.shell._eval("zzq_x=$(echo a b)$(echo c d)")
        self.assertEqual(self.ns()["zzq_x"], "a bc d")

    def test_assignment_keeps_other_expansions_in_the_word(self):
        home = os.path.expanduser("~")
        self.shell._eval("zzq_h=$HOME/$(echo sub)")
        self.assertEqual(self.ns()["zzq_h"], os.environ["HOME"] + "/sub")
        self.shell._eval("zzq_t=~/$(echo sub)")
        self.assertEqual(self.ns()["zzq_t"], home + "/sub")

    def test_assignment_status_is_the_substitutions(self):
        self.shell._eval("zzq_f=$(false)")
        self.assertEqual(self.shell.executor._last_exit_code, 1)
        self.shell._eval("zzq_f=$(true)")
        self.assertEqual(self.shell.executor._last_exit_code, 0)
        out, code = self.shell._run_and_capture("$(false) && echo yes")
        self.assertEqual((out, code), ("", 1))
        with tempfile.TemporaryDirectory() as td:
            self.shell._eval(f"> {td}/f$(false)")
            self.assertEqual(self.shell.executor._last_exit_code, 1)
            self.assertTrue(os.path.exists(os.path.join(td, "f")))

    def test_prefix_assignment_does_not_affect_own_arguments(self):
        os.environ.pop("ZZQ_PFX", None)
        out, code = self.shell._run_and_capture('ZZQ_PFX=bar echo "[$ZZQ_PFX]"')
        self.assertEqual(out.strip(), "[]")
        out, code = self.shell._run_and_capture("ZZQ_PFX=bar sh -c 'echo $ZZQ_PFX'")
        self.assertEqual(out.strip(), "bar")

    def test_substituted_text_is_never_reread_as_python(self):
        self.shell._eval("zzq_r = 1")
        err = io.StringIO()
        with redirect_stderr(err):
            self.shell._eval("true; $(echo zzq_r = 7)")
        self.assertEqual(self.ns()["zzq_r"], 1)
        self.assertIn("command not found", err.getvalue())

    def test_substitution_runs_at_its_segments_turn(self):
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "dzz"))
            try:
                os.chdir(td)
                out, code = self.shell._run_and_capture("cd dzz; echo $(basename $(pwd))")
                self.assertEqual(out.strip(), "dzz")
            finally:
                os.chdir(start)

    def test_arithmetic_sees_shell_variables(self):
        self.shell._eval("zzq_n=$(echo 4)")
        out, code = self.shell._run_and_capture(
            "echo $((zzq_n + 1)) $(( $zzq_n * 2 )) $((zzq_unset_q + 1)) $((7 // 2)) $((3 > 2))"
        )
        self.assertEqual(out.split(), ["5", "8", "1", "3", "1"])
        err = io.StringIO()
        with redirect_stderr(err):
            out, code = self.shell._run_and_capture("echo [$((1 +))]")
        self.assertEqual(out.strip(), "[]")
        self.assertIn("arithmetic", err.getvalue())

    def test_backticks_process_backslashes(self):
        out, code = self.shell._run_and_capture("echo `echo \\$HOME`")
        self.assertEqual(out.strip(), os.environ["HOME"])

    def test_substituted_assignment_text_is_a_command_word(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.shell._eval("$(echo ZZQ_S=1) true")
        self.assertEqual(self.shell.executor._last_exit_code, 127)
        self.assertNotIn("ZZQ_S", self.ns())
        with redirect_stderr(io.StringIO()):
            self.shell._eval("'ZZQ_S'=1 true")
        self.assertEqual(self.shell.executor._last_exit_code, 127)

    def test_word_splitting_outside_assignments(self):
        out, code = self.shell._run_and_capture("printf '[%s]\\n' V=$(echo a b)")
        self.assertEqual(out.split(), ["[V=a]", "[b]"])

    def test_negation(self):
        self.shell._eval("! false")
        self.assertEqual(self.shell.executor._last_exit_code, 0)
        self.shell._eval("! true")
        self.assertEqual(self.shell.executor._last_exit_code, 1)

    def test_no_bogus_job_notice_from_substitution(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.shell.executor.run_command(["sleep", "3"], background=True)
            try:
                out, code = self.shell._run_and_capture("echo hi")
                self.assertEqual(out.strip(), "hi")
            finally:
                for j in self.shell.executor._jobs:
                    for p in j.get("procs", []):
                        p.kill()
                        p.wait()
        self.assertNotIn("Done", err.getvalue())


@unittest.skipIf(os.name == "nt", "POSIX shell tools")
class TestAuditShellVariables20261211(unittest.TestCase):
    """Regressions (2026-12-11 audit): exported names, export builtin."""

    def setUp(self):
        self.shell = Shell()
        self.shell.executor.set_exit_callback(lambda code: None)
        self.names = ["ZZQ_EXP", "ZZQ_LOCAL", "ZZQ_NEW", "zzq_sv"]
        for n in self.names:
            os.environ.pop(n, None)

    def tearDown(self):
        for n in self.names:
            os.environ.pop(n, None)

    def test_assigning_an_exported_name_updates_the_environment(self):
        os.environ["ZZQ_EXP"] = "old"
        self.shell._eval("ZZQ_EXP=$(echo new):$ZZQ_EXP")
        self.assertEqual(os.environ["ZZQ_EXP"], "new:old")
        out, code = self.shell._run_and_capture("sh -c 'echo $ZZQ_EXP'")
        self.assertEqual(out.strip(), "new:old")

    def test_unexported_assignment_stays_a_shell_variable(self):
        self.shell._eval("ZZQ_LOCAL=$(echo v)")
        self.assertNotIn("ZZQ_LOCAL", os.environ)
        self.assertEqual(self.shell.executor._get_namespace()["ZZQ_LOCAL"], "v")

    def test_export_forms(self):
        self.shell._eval("export ZZQ_NEW=$(echo a b)")
        self.assertEqual(os.environ["ZZQ_NEW"], "a b")
        self.shell._eval("zzq_sv=$(echo hi)")
        self.shell._eval("export zzq_sv")
        out, code = self.shell._run_and_capture("sh -c 'echo $zzq_sv'")
        self.assertEqual(out.strip(), "hi")
        self.shell._eval("export -n zzq_sv")
        self.assertNotIn("zzq_sv", os.environ)
        self.assertEqual(self.shell.executor._get_namespace()["zzq_sv"], "hi")
        err = io.StringIO()
        with redirect_stderr(err):
            self.shell._eval("export 1bad")
        self.assertEqual(self.shell.executor._last_exit_code, 1)
        self.assertIn("not a valid identifier", err.getvalue())
        out, code = self.shell._run_and_capture("export | grep ZZQ_NEW")
        self.assertEqual(out.strip(), 'declare -x ZZQ_NEW="a b"')


class TestAuditMisc20261211(unittest.TestCase):
    """Regressions (2026-12-11 audit): history, script API, source, &>."""

    def test_history_survives_bad_bytes_and_nul(self):
        with tempfile.TemporaryDirectory() as td:
            hist = os.path.join(td, ".pyshell_history")
            with open(hist, "wb") as f:
                f.write(b"echo caf\xe9\necho a\\\\0b\n")
            with unittest.mock.patch.dict(os.environ, {"HOME": td}):
                s = Shell()
                s._load_history()
                self.assertEqual(s._history[1], "echo a\\0b")
                s._history.append("nul\x00here")
                s._history.append("lone\ud800")
                s._save_history()
                t = Shell()
                t._load_history()
                self.assertEqual(t._history[:3], s._history[:3])
                self.assertEqual(len(t._history), 4)
            with open(hist, "rb") as f:
                self.assertTrue(f.read().startswith(b"echo caf\xe9\n"))

    def test_shell_cd_path_is_literal(self):
        shell = Shell()
        shell.executor.set_exit_callback(lambda code: None)
        start = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "d$x"))
            try:
                os.chdir(td)
                from pyshell.shell import ShellHelper
                ShellHelper(shell).cd("d$x")
                self.assertEqual(os.path.basename(os.getcwd()), "d$x")
            finally:
                os.chdir(start)

    def test_source_arguments_become_sys_argv(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "s.psh")
            with open(path, "w") as f:
                f.write("import sys\nzzq_args = sys.argv[1:]\n")
            shell = Shell()
            shell.executor.set_exit_callback(lambda code: None)
            shell.executor.set_source_callback(shell._run_file_in_current_shell)
            import sys as _sys
            before = list(_sys.argv)
            shell._eval(f"source {path} a b")
            self.assertEqual(shell.executor._get_namespace()["zzq_args"], ["a", "b"])
            self.assertEqual(_sys.argv, before)

    @unittest.skipIf(os.name == "nt", "POSIX ls")
    def test_ampersand_greater_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            out, err, rc = _run_pyshell_script(
                "ls /nonexist_zzq &> out\necho rc=$?\ncat out\necho a >& out2\ncat out2\n",
                cwd=td,
            )
        lines = out.splitlines()
        self.assertEqual(lines[0], "rc=1", err)
        self.assertIn("nonexist_zzq", lines[1])
        self.assertEqual(lines[2], "a")
        self.assertNotIn("[1]", err)
