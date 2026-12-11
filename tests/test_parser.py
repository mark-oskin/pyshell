"""Tests for pyshell parser: Python vs command classification, pipelines, redirects."""

import os
import tempfile
import unittest
from pyshell.parser import (
    parse_line,
    parse_redirects,
    has_conditional,
    has_unquoted_redirect_or_background,
    split_conditional,
    split_sequential,
    split_command_list,
    python_block_continuation_needed,
    _split_pipeline,
)


class TestParseLine(unittest.TestCase):
    """parse_line(line) -> ('python'|'command', payload)."""

    def test_single_identifier_is_command(self):
        """Single words like ls, pwd must be run as commands, not Python."""
        kind, payload = parse_line("ls")
        self.assertEqual(kind, "command")
        self.assertEqual(payload, ["ls"])

        kind, payload = parse_line("pwd")
        self.assertEqual(kind, "command")
        self.assertEqual(payload, ["pwd"])

        kind, payload = parse_line("  pwd  ")
        self.assertEqual(kind, "command")
        self.assertEqual(payload, ["pwd"])

    def test_expression_is_python(self):
        kind, payload = parse_line("2+3")
        self.assertEqual(kind, "python")
        self.assertEqual(payload, "2+3")

        kind, payload = parse_line("2 + 3")
        self.assertEqual(kind, "python")
        self.assertEqual(payload, "2 + 3")

    def test_assignment_is_python(self):
        kind, payload = parse_line("x = 1")
        self.assertEqual(kind, "python")
        self.assertIn("x", payload)
        self.assertIn("=", payload)

    def test_function_call_is_python(self):
        kind, payload = parse_line("print(1)")
        self.assertEqual(kind, "python")

    def test_command_with_args_is_command(self):
        kind, payload = parse_line("ls -la")
        self.assertEqual(kind, "command")
        self.assertEqual(payload, ["ls", "-la"])

    def test_path_qualified_command_not_python(self):
        """dir/script must run as a shell command, not Python binops.

        A separator-containing word is a path command when its first
        component is an existing directory.
        """
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "ollama-test"))
            old = os.getcwd()
            os.chdir(td)
            try:
                kind, payload = parse_line("ollama-test/agent --help")
            finally:
                os.chdir(old)
        self.assertEqual(kind, "command")
        self.assertEqual(payload, ["ollama-test/agent", "--help"])

    def test_single_path_token_is_command(self):
        """./tool is a path command (not Python division) without needing
        the directory to exist."""
        kind, payload = parse_line("./tool")
        self.assertEqual(kind, "command")
        self.assertEqual(payload, ["./tool"])

    def test_arithmetic_slash_is_python(self):
        """1/0 is Python arithmetic: the leading component is not a
        directory, so it must not be mistaken for a path command."""
        kind, payload = parse_line("1/0")
        self.assertEqual(kind, "python")

    def test_empty_returns_python(self):
        kind, payload = parse_line("")
        self.assertEqual(kind, "python")
        self.assertEqual(payload, "")

    def test_pipeline_two_commands(self):
        kind, payload = parse_line("ls | grep py")
        self.assertEqual(kind, "pipeline")
        self.assertEqual(len(payload), 2)
        self.assertEqual(payload[0], ["ls"])
        self.assertEqual(payload[1], ["grep", "py"])

    def test_pipeline_three_commands(self):
        kind, payload = parse_line("echo a | cat | cat")
        self.assertEqual(kind, "pipeline")
        self.assertEqual(len(payload), 3)
        self.assertEqual(payload[0], ["echo", "a"])
        self.assertEqual(payload[1], ["cat"])
        self.assertEqual(payload[2], ["cat"])

    def test_pipeline_no_spaces_around_pipe(self):
        """ls|wc (no spaces) must be pipeline, not Python (which would treat | as bitwise or)."""
        kind, payload = parse_line("ls|wc")
        self.assertEqual(kind, "pipeline")
        self.assertEqual(len(payload), 2)
        self.assertEqual(payload[0], ["ls"])
        self.assertEqual(payload[1], ["wc"])

    def test_pipe_inside_quotes_not_split(self):
        # The | is inside double quotes, so the tokenizer emits one word
        # "a|b" and no pipeline split happens: payload is ["echo", "a|b"]
        # (the tokenizer strips the quotes).
        kind, payload = parse_line('echo "a|b"')
        self.assertEqual(kind, "command")
        self.assertEqual(payload, ["echo", "a|b"])

    def test_for_loop_header_is_python(self):
        kind, payload = parse_line("for i in range(3):")
        self.assertEqual(kind, "python")
        self.assertIn("for i in range(3):", payload)

    def test_while_loop_header_is_python(self):
        kind, payload = parse_line("while n < 3:")
        self.assertEqual(kind, "python")

    def test_import_statement_is_python(self):
        kind, payload = parse_line("import os")
        self.assertEqual(kind, "python")

    def test_if_header_is_python(self):
        kind, payload = parse_line("if x > 1:")
        self.assertEqual(kind, "python")


class TestPythonBlockContinuation(unittest.TestCase):
    def test_for_header_needs_continuation(self):
        self.assertTrue(python_block_continuation_needed("for i in range(3):"))
        self.assertFalse(python_block_continuation_needed("for i in range(3):\n    pass"))

    def test_complete_line_no_continuation(self):
        self.assertFalse(python_block_continuation_needed("x = 1"))


class TestSplitPipeline(unittest.TestCase):
    def test_two_segments(self):
        self.assertEqual(_split_pipeline("ls | grep x"), ["ls", "grep x"])

    def test_three_segments(self):
        self.assertEqual(_split_pipeline("a | b | c"), ["a", "b", "c"])

    def test_preserves_closing_quotes_in_segment(self):
        line = 'cat f |for x in sys.stdin: print(x)\nprint("done")'
        segs = _split_pipeline(line)
        self.assertEqual(segs[1], 'for x in sys.stdin: print(x)\nprint("done")')
        self.assertEqual(parse_line(segs[1])[0], "python")


class TestParseRedirects(unittest.TestCase):
    def test_no_redirects(self):
        argv, redirects, bg = parse_redirects("echo hi")
        self.assertEqual(argv, ["echo", "hi"])
        self.assertEqual(redirects, [])
        self.assertFalse(bg)

    def test_stdout_redirect(self):
        argv, redirects, bg = parse_redirects("echo hi > out.txt")
        self.assertEqual(argv, ["echo", "hi"])
        self.assertEqual(redirects, [(">", "out.txt")])
        self.assertFalse(bg)

    def test_append_redirect(self):
        argv, redirects, _ = parse_redirects("echo x >> log.txt")
        self.assertEqual(argv, ["echo", "x"])
        self.assertEqual(redirects, [(">>", "log.txt")])

    def test_stdin_redirect(self):
        argv, redirects, _ = parse_redirects("cat < input.txt")
        self.assertEqual(argv, ["cat"])
        self.assertEqual(redirects, [("<", "input.txt")])

    def test_background(self):
        argv, redirects, bg = parse_redirects("sleep 1 &")
        self.assertEqual(argv, ["sleep", "1"])
        self.assertEqual(redirects, [])
        self.assertTrue(bg)

    def test_redirect_and_background(self):
        argv, redirects, bg = parse_redirects("echo hi > f.txt &")
        self.assertEqual(argv, ["echo", "hi"])
        self.assertEqual(redirects, [(">", "f.txt")])
        self.assertTrue(bg)


class TestConditional(unittest.TestCase):
    """has_conditional and split_conditional for && and ||."""

    def test_has_conditional_true(self):
        self.assertTrue(has_conditional("echo a && echo b"))
        self.assertTrue(has_conditional("false || echo ok"))

    def test_has_conditional_false(self):
        self.assertFalse(has_conditional("echo a"))
        self.assertFalse(has_conditional('echo "a && b"'))

    def test_split_conditional_two_and(self):
        segments = split_conditional("echo a && echo b")
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0], ("echo a", "&&"))
        self.assertEqual(segments[1], ("echo b", None))

    def test_split_conditional_or(self):
        segments = split_conditional("false || echo ok")
        self.assertEqual(segments[0], ("false", "||"))
        self.assertEqual(segments[1], ("echo ok", None))


class TestExpressionDispatch(unittest.TestCase):
    """Bare Python operators between words mark an expression, not a command."""

    def test_identifier_arithmetic_is_python(self):
        kind, payload = parse_line("a + b")
        self.assertEqual(kind, "python")

    def test_identifier_multiplication_is_python(self):
        kind, payload = parse_line("x * y")
        self.assertEqual(kind, "python")

    def test_flags_stay_shell(self):
        kind, payload = parse_line("ls -la")
        self.assertEqual(kind, "command")

    def test_command_flags_with_numbers_stay_shell(self):
        kind, payload = parse_line("git log -1 --oneline")
        self.assertEqual(kind, "command")


class TestParseRedirectsOperatorSplitting(unittest.TestCase):
    """Operators split from words regardless of spacing; malformed input degrades."""

    def test_redirect_without_space(self):
        argv, redirects, _ = parse_redirects("echo hi >out.txt")
        self.assertEqual(argv, ["echo", "hi"])
        self.assertEqual(redirects, [(">", "out.txt")])

    def test_stderr_without_space(self):
        argv, redirects, _ = parse_redirects("echo hi 2>err.txt")
        self.assertEqual(argv, ["echo", "hi"])
        self.assertEqual(redirects, [("2>", "err.txt")])

    def test_herestring(self):
        argv, redirects, _ = parse_redirects("cat <<< hello")
        self.assertEqual(redirects, [("<<<", "hello")])

    def test_dangling_redirect_operator_no_crash(self):
        argv, redirects, _ = parse_redirects("echo 2>")
        self.assertEqual(argv, ["echo", "2>"])
        self.assertEqual(redirects, [])
        argv, redirects, _ = parse_redirects("echo 2 >")
        self.assertEqual(argv, ["echo", "2", ">"])

    def test_quoted_operator_is_word(self):
        argv, redirects, _ = parse_redirects('echo "a > b"')
        self.assertEqual(argv, ["echo", "a > b"])
        self.assertEqual(redirects, [])


class TestHasUnquotedRedirect(unittest.TestCase):
    def test_dangling_forms_no_crash(self):
        self.assertTrue(has_unquoted_redirect_or_background("echo 2>"))
        self.assertTrue(has_unquoted_redirect_or_background("echo x 2>"))

    def test_quoted_not_detected(self):
        self.assertFalse(has_unquoted_redirect_or_background('echo "2>"'))


class TestSplitSequential(unittest.TestCase):
    """split_sequential splits on unquoted top-level ';'."""

    def test_basic(self):
        self.assertEqual(split_sequential("echo a; echo b"), ["echo a", "echo b"])

    def test_three_segments(self):
        self.assertEqual(split_sequential("a; b; c"), ["a", "b", "c"])

    def test_quoted_semicolon_not_split(self):
        self.assertEqual(split_sequential('echo "a; b"'), ['echo "a; b"'])

    def test_empty_segments_dropped(self):
        self.assertEqual(split_sequential("echo a;;"), ["echo a"])
        self.assertEqual(split_sequential(";echo a"), ["echo a"])
        self.assertEqual(split_sequential(""), [])


class TestCommentAwareSplitting(unittest.TestCase):
    """A # comment ends the line for all splitting scanners."""

    def test_pipeline_comment_not_split(self):
        self.assertEqual(_split_pipeline("echo e | cat # f | g"), ["echo e", "cat"])

    def test_conditional_comment_not_split(self):
        self.assertEqual(
            split_conditional("true && echo b # c && d"),
            [("true", "&&"), ("echo b", None)],
        )

    def test_sequential_comment_not_split(self):
        self.assertEqual(split_sequential("echo a; # x; y"), ["echo a"])

    def test_quoted_hash_not_comment(self):
        self.assertEqual(
            split_sequential('echo "a # b"; c'), ['echo "a # b"', "c"]
        )


class TestEscapedOperatorSplitting(unittest.TestCase):
    """Escaped operators are literal text: splitters must not act on them."""

    def test_is_operator_ignores_escaped_semicolon(self):
        from pyshell.tokenizer import is_operator, tokenize
        escaped = [w for w in tokenize("echo a \\; b") if str(w) == ";"]
        self.assertEqual(len(escaped), 1)
        self.assertFalse(is_operator(escaped[0], ";"))
        plain = [w for w in tokenize("echo a; b") if str(w) == ";"]
        self.assertTrue(is_operator(plain[0], ";"))

    def test_is_operator_ignores_escaped_pipe(self):
        from pyshell.tokenizer import is_operator, tokenize
        escaped = [w for w in tokenize("echo a \\| b") if str(w) == "|"]
        self.assertFalse(is_operator(escaped[0], "|"))

    def test_has_conditional_ignores_escaped(self):
        self.assertFalse(has_conditional("echo a \\&\\& echo b"))
        self.assertTrue(has_conditional("echo a && echo b"))

    def test_split_conditional_ignores_escaped(self):
        line = "echo a \\&\\& echo b"
        self.assertEqual(split_conditional(line), [(line, None)])

    def test_split_conditional_plain_still_splits(self):
        self.assertEqual(
            split_conditional("echo a && echo b"),
            [("echo a", "&&"), ("echo b", None)],
        )

    def test_split_pipeline_ignores_escaped_pipe(self):
        segs = _split_pipeline("echo a \\| b | wc")
        self.assertEqual(segs, ["echo a \\| b", "wc"])

    def test_split_conditional_escaped_quote_keeps_region(self):
        # \" inside double quotes must not end the quoted region, so the
        # && inside quotes is not a connector.
        line = 'echo "a\\" && b" && c'
        self.assertEqual(
            split_conditional(line),
            [('echo "a\\" && b"', "&&"), ("c", None)],
        )


class TestSplitCommandList(unittest.TestCase):
    """split_command_list splits on top-level ';' and bare '&' terminators."""

    def test_semicolon_terminator(self):
        self.assertEqual(split_command_list("a; b"), [("a", ";"), ("b", None)])

    def test_ampersand_terminator(self):
        self.assertEqual(
            split_command_list("echo a & echo b"),
            [("echo a", "&"), ("echo b", None)],
        )

    def test_double_ampersand_stays_in_segment(self):
        """&& is a conditional connector, not a list separator."""
        self.assertEqual(split_command_list("a && b"), [("a && b", None)])

    def test_double_pipe_stays_in_segment(self):
        self.assertEqual(split_command_list("a || b"), [("a || b", None)])

    def test_quoted_separators_not_split(self):
        self.assertEqual(
            split_command_list('echo "a & b"; c'),
            [('echo "a & b"', ";"), ("c", None)],
        )

    def test_quoted_ampersand_not_split(self):
        self.assertEqual(split_command_list('echo "a & b"'), [('echo "a & b"', None)])

    def test_trailing_ampersand(self):
        self.assertEqual(split_command_list("cmd &"), [("cmd", "&")])

    def test_mixed_terminators(self):
        self.assertEqual(
            split_command_list("a & b; c"),
            [("a", "&"), ("b", ";"), ("c", None)],
        )

    def test_escaped_separators_stay_literal(self):
        line = "echo a \\&\\& echo b"
        self.assertEqual(split_command_list(line), [(line, None)])

    def test_escaped_bare_ampersand_stays_literal(self):
        line = "echo a \\& b"
        self.assertEqual(split_command_list(line), [(line, None)])

    def test_comment_ends_list(self):
        self.assertEqual(split_command_list("echo a # & b"), [("echo a", None)])

    def test_empty_segments_dropped(self):
        self.assertEqual(split_command_list("&"), [])
        self.assertEqual(split_command_list(";;"), [])
        self.assertEqual(split_command_list(""), [])
        self.assertEqual(split_command_list("; echo a"), [("echo a", None)])


class TestStderrDupParsing(unittest.TestCase):
    """> &2 and 1>&2 parse as redirects with a None target."""

    def test_stdout_to_stderr(self):
        argv, redirects, bg = parse_redirects("echo hi >&2")
        self.assertEqual(argv, ["echo", "hi"])
        self.assertEqual(redirects, [(">&2", None)])
        self.assertFalse(bg)

    def test_stdout_to_stderr_explicit_fd(self):
        _, redirects, _ = parse_redirects("echo hi 1>&2")
        self.assertEqual(redirects, [("1>&2", None)])

    def test_stderr_to_stdout(self):
        _, redirects, _ = parse_redirects("echo hi 2>&1")
        self.assertEqual(redirects, [("2>&1", None)])

    def test_quoted_dup_is_word(self):
        argv, redirects, _ = parse_redirects('echo ">&2"')
        self.assertEqual(argv, ["echo", ">&2"])
        self.assertEqual(redirects, [])

    def test_has_unquoted_detects_dup(self):
        self.assertTrue(has_unquoted_redirect_or_background("echo x >&2"))
        self.assertTrue(has_unquoted_redirect_or_background("echo x 2>&1"))
        self.assertFalse(has_unquoted_redirect_or_background('echo ">&2"'))

    def test_bare_dup_no_fd(self):
        self.assertTrue(has_unquoted_redirect_or_background("cmd >&1"))
        self.assertTrue(has_unquoted_redirect_or_background("cmd >&3"))

    def test_escaped_operators_not_counted(self):
        """\\> and \\& are literal arguments, never operators."""
        self.assertFalse(has_unquoted_redirect_or_background("echo a \\> b"))
        self.assertFalse(has_unquoted_redirect_or_background("echo a \\&"))


class TestFdDupInCommandListSplit(unittest.TestCase):
    """The & inside 2>&1 / >&2 is part of the operator, not a terminator."""

    def test_dup_before_semicolon(self):
        self.assertEqual(
            split_command_list("echo x >&2; pwd"),
            [("echo x >&2", ";"), ("pwd", None)],
        )

    def test_fd_dup_before_semicolon(self):
        self.assertEqual(
            split_command_list("echo x 2>&1; pwd"),
            [("echo x 2>&1", ";"), ("pwd", None)],
        )

    def test_dup_before_background(self):
        self.assertEqual(
            split_command_list("echo x >&2 & pwd"),
            [("echo x >&2", "&"), ("pwd", None)],
        )

    def test_escaped_gt_then_bare_amp_terminates(self):
        # "\>" is a literal pair; the following & is a real terminator (bash).
        self.assertEqual(
            split_command_list("echo a \\>&2; pwd"),
            [("echo a \\>", "&"), ("2", ";"), ("pwd", None)],
        )


class TestPipelineVsConditional(unittest.TestCase):
    """|| is a connector, not a split point; conditional lines are not pipelines."""

    def test_split_pipeline_keeps_or(self):
        self.assertEqual(_split_pipeline("a || b"), ["a || b"])

    def test_split_pipeline_mixed(self):
        """bash binds | tighter than ||: the split leaves 'a || b' as one text."""
        self.assertEqual(_split_pipeline("a || b | c"), ["a || b", "c"])

    def test_parse_line_or_pipe_not_pipeline(self):
        kind, payload = parse_line("a || b | c")
        self.assertEqual(kind, "command")

    def test_parse_line_and_pipe_not_pipeline(self):
        kind, _ = parse_line("echo a && ls | wc")
        self.assertEqual(kind, "command")

    def test_parse_line_pure_pipeline_still_pipeline(self):
        kind, _ = parse_line("ls | wc")
        self.assertEqual(kind, "pipeline")

    def test_has_conditional_skips_comment(self):
        self.assertFalse(has_conditional("echo a # && b"))
        self.assertTrue(has_conditional("echo a && b"))


class TestBareDupRedirect(unittest.TestCase):
    """>&N without a leading fd is recognized as a duplicate redirect."""

    def test_dup_to_stdout(self):
        argv, redirects, _ = parse_redirects("cmd >&1")
        self.assertEqual([str(w) for w in argv], ["cmd"])
        self.assertEqual(redirects, [(">&1", None)])

    def test_dup_to_stderr(self):
        _, redirects, _ = parse_redirects("cmd >&2")
        self.assertEqual(redirects, [(">&2", None)])

    def test_quoted_dup_stays_argument(self):
        argv, redirects, _ = parse_redirects('cmd ">&2"')
        self.assertEqual([str(w) for w in argv], ["cmd", ">&2"])
        self.assertEqual(redirects, [])


class TestAuditFixes20261211(unittest.TestCase):
    """Regressions from the 2026-12-11 audit (splitters and redirects)."""

    def test_substitutions_are_opaque_to_splitters(self):
        self.assertEqual(
            split_command_list("echo $(a; b) & echo `c; d`"),
            [("echo $(a; b)", "&"), ("echo `c; d`", None)],
        )
        self.assertEqual(split_conditional("x=$(a && b) || c"),
                         [("x=$(a && b)", "||"), ("c", None)])
        self.assertEqual(_split_pipeline('echo "$(a | b)" | cat'),
                         ['echo "$(a | b)"', "cat"])
        self.assertFalse(has_conditional("echo $(a && b)"))

    def test_operators_inside_parentheses_do_not_split(self):
        # `echo s; print(5 & 3)` — the & is Python's, inside the call.
        self.assertEqual(split_command_list("echo s; print(5 & 3)"),
                         [("echo s", ";"), ("print(5 & 3)", None)])
        # A subshell group keeps its own && (bash).
        self.assertEqual(split_conditional("(cd d && make) || echo no"),
                         [("(cd d && make)", "||"), ("echo no", None)])
        self.assertEqual(split_command_list("(sleep 1 &); echo x"),
                         [("(sleep 1 &)", ";"), ("echo x", None)])

    def test_ampersand_greater_is_not_a_list_terminator(self):
        self.assertEqual(split_command_list("ls x &>out"), [("ls x &>out", None)])

    def test_ampersand_greater_redirects_both_streams(self):
        argv, redirects, bg = parse_redirects("ls x &> out")
        self.assertEqual(argv, ["ls", "x"])
        self.assertEqual(redirects, [(">", "out"), ("2>&1", None)])
        self.assertFalse(bg)
        _argv, redirects, _bg = parse_redirects("ls x &>> out")
        self.assertEqual(redirects, [(">>", "out"), ("2>&1", None)])
        _argv, redirects, _bg = parse_redirects("echo a >& out")
        self.assertEqual(redirects, [(">", "out"), ("2>&1", None)])
        self.assertTrue(has_unquoted_redirect_or_background("ls &>f"))
