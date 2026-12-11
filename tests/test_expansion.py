"""Tests for $VAR, ~, and glob expansion in command arguments."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr

from pyshell.expansion import (
    expand_command_argv,
    expand_glob_argv,
    expand_redirect_path,
    expand_tilde,
    expand_vars_in_string,
)


class TestExpandVars(unittest.TestCase):
    def test_expand_simple(self):
        env = {"HOME": "/home/user", "PATH": "/bin"}
        self.assertEqual(expand_vars_in_string("$HOME", env), "/home/user")
        self.assertEqual(expand_vars_in_string("x$PATH", env), "x/bin")

    def test_expand_braced(self):
        env = {"VAR": "value"}
        self.assertEqual(expand_vars_in_string("${VAR}", env), "value")

    def test_unknown_empty(self):
        self.assertEqual(expand_vars_in_string("$UNKNOWN", {}), "")

    def test_mixed(self):
        env = {"A": "1", "B": "2"}
        self.assertEqual(expand_vars_in_string("$A:$B", env), "1:2")


class TestExpandTilde(unittest.TestCase):
    def test_tilde_expands(self):
        expanded = expand_tilde("~")
        self.assertTrue(os.path.isabs(expanded) or expanded.startswith("~"))


class TestExpandGlob(unittest.TestCase):
    def test_no_glob_unchanged(self):
        self.assertEqual(expand_glob_argv(["ls", "foo"]), ["ls", "foo"])

    def test_glob_star(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "a.py"), "w").close()
            open(os.path.join(d, "b.py"), "w").close()
            start_cwd = os.getcwd()
            try:
                os.chdir(d)
                out = expand_glob_argv(["*.py"])
                self.assertEqual(sorted(out), ["a.py", "b.py"])
            finally:
                os.chdir(start_cwd)

    def test_glob_no_match_keeps_token(self):
        out = expand_glob_argv(["*.nonexistent123"])
        self.assertEqual(out, ["*.nonexistent123"])


class TestExpandCommandArgv(unittest.TestCase):
    def test_var_and_tilde(self):
        env = dict(os.environ)
        env["HOME"] = os.path.expanduser("~")
        out = expand_command_argv(["echo", "$HOME"], env)
        self.assertEqual(out[0], "echo")
        self.assertEqual(out[1], env["HOME"])


class TestExpandRedirectPath(unittest.TestCase):
    def test_expand_var(self):
        env = {"X": "/tmp"}
        self.assertEqual(expand_redirect_path("$X/file", env), "/tmp/file")

    def test_none(self):
        self.assertIsNone(expand_redirect_path(None, {}))


class TestExitCodeExpansion(unittest.TestCase):
    """$? expands to the shell's last exit code."""

    def test_dollar_question(self):
        env = {"last_exit_code": 3}
        self.assertEqual(expand_vars_in_string("$?", env), "3")
        self.assertEqual(expand_vars_in_string("a$?b", env), "a3b")
        self.assertEqual(expand_vars_in_string("$?", {}), "")

    def test_quoted_dollar_question(self):
        from pyshell.tokenizer import tokenize

        env = {"last_exit_code": 1}
        self.assertEqual(expand_command_argv(tokenize("echo $?"), env), ["echo", "1"])
        self.assertEqual(expand_command_argv(tokenize("echo '$?'"), env), ["echo", "$?"])
        self.assertEqual(expand_command_argv(tokenize('echo "$?"'), env), ["echo", "1"])


class TestQuoteAwareExpansion(unittest.TestCase):
    """Expansion honors the tokenizer's quote context."""

    def test_single_quote_literal(self):
        from pyshell.tokenizer import tokenize

        out = expand_command_argv(tokenize("echo '$HOME'"), {"HOME": "/home/user"})
        self.assertEqual(out, ["echo", "$HOME"])

    def test_double_quote_vars_only_no_glob(self):
        from pyshell.tokenizer import tokenize

        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "a.py"), "w").close()
            start = os.getcwd()
            try:
                os.chdir(d)
                env = dict(os.environ)
                out = expand_command_argv(tokenize('echo "*.py"'), env)
                self.assertEqual(out, ["echo", "*.py"])
                out = expand_command_argv(tokenize("echo *.py"), env)
                self.assertEqual(out, ["echo", "a.py"])
            finally:
                os.chdir(start)

    def test_backslash_dollar_not_expanded(self):
        from pyshell.tokenizer import tokenize

        out = expand_command_argv(tokenize("echo \\$HOME"), {"HOME": "/home/user"})
        self.assertEqual(out, ["echo", "$HOME"])

    def test_backslash_space_joined_word(self):
        from pyshell.tokenizer import tokenize

        out = expand_command_argv(tokenize("echo hello\\ world"), {"HOME": "/h"})
        self.assertEqual(out, ["echo", "hello world"])

    def test_redirect_target_quotes(self):
        from pyshell.tokenizer import Word

        env = {"VAR": "value"}
        self.assertEqual(expand_redirect_path(Word("$VAR", "'"), env), "$VAR")
        self.assertEqual(expand_redirect_path(Word("$VAR", '"'), env), "value")
        self.assertEqual(expand_redirect_path(Word("$VAR"), env), "value")


class TestEscapedGlob(unittest.TestCase):
    """Backslash-escaped * and ? stay literal; unescaped ones still glob."""

    def setUp(self):
        from pyshell.tokenizer import tokenize

        self._tokenize = tokenize
        self._td = tempfile.TemporaryDirectory()
        self._old_cwd = os.getcwd()
        os.chdir(self._td.name)

    def tearDown(self):
        os.chdir(self._old_cwd)
        self._td.cleanup()

    def _expand(self, line, env=None):
        return expand_command_argv(self._tokenize(line), env or {})

    def test_escaped_star_is_literal(self):
        # A file literally named "*" exists to prove the escape works:
        # an unescaped * would glob to it.
        open(os.path.join(self._td.name, "*"), "w").close()
        self.assertEqual(self._expand("echo \\*"), ["echo", "*"])

    def test_unescaped_star_globs_escaped_lookalike(self):
        open(os.path.join(self._td.name, "*"), "w").close()
        open(os.path.join(self._td.name, "x"), "w").close()
        self.assertEqual(self._expand("echo *"), ["echo", "*", "x"])

    def test_escaped_star_in_word(self):
        open(os.path.join(self._td.name, "a*"), "w").close()
        open(os.path.join(self._td.name, "ax"), "w").close()
        # a\* matches only the literal name "a*"; "ax" must not appear.
        out = self._expand("echo a\\*")
        self.assertEqual(out, ["echo", "a*"])

    def test_mixed_escaped_and_unescaped(self):
        open(os.path.join(self._td.name, "p*q1"), "w").close()
        open(os.path.join(self._td.name, "pq1"), "w").close()
        # p\*q? : the \* is literal, the ? globs — matches "p*q1" only.
        self.assertEqual(self._expand("echo p\\*q?"), ["echo", "p*q1"])

    def test_escaped_question_is_literal(self):
        open(os.path.join(self._td.name, "q?1"), "w").close()
        open(os.path.join(self._td.name, "qX1"), "w").close()
        # q\?1 stays literal (class [?] matches "?"), so "q?1" is the match;
        # qX1 must NOT be included.
        self.assertEqual(self._expand("echo q\\?1"), ["echo", "q?1"])

    def test_no_match_keeps_escaped_word(self):
        self.assertEqual(self._expand("echo zzz\\*"), ["echo", "zzz*"])

    def test_var_expansion_length_change_globs_as_is(self):
        # When $VAR changes the word length, the escape mask no longer maps
        # onto the expanded word; bash globs expansion results too.
        open(os.path.join(self._td.name, "ab"), "w").close()
        out = self._expand("echo $X*", {"X": "a"})
        self.assertEqual(out, ["echo", "ab"])


class TestUnsupportedExpansionWarnings(unittest.TestCase):
    """Rule 3 (DESIGN.md §1.1): unsupported parameter expansions must be
    loud, not silent-empty. Output behavior is unchanged — ${...} operator/
    length/substring/positional forms expand to empty, special parameters
    ($* $@ $! $- $$) stay literal — but the warning names the construct."""

    def _capture(self, fn):
        err = io.StringIO()
        with redirect_stderr(err):
            out = fn()
        return out, err.getvalue()

    def test_braced_operator_form_warns(self):
        out, err = self._capture(lambda: expand_vars_in_string("${NOPE_XYZ:-default}", {}))
        self.assertEqual(out, "")
        self.assertIn("unsupported parameter expansion ${NOPE_XYZ:-default}", err)
        self.assertIn("expanding to empty", err)

    def test_braced_length_form_warns(self):
        out, err = self._capture(lambda: expand_vars_in_string("${#NOPE_XYZ}", {}))
        self.assertEqual(out, "")
        self.assertIn("${#NOPE_XYZ}", err)

    def test_substring_form_warns(self):
        out, err = self._capture(lambda: expand_vars_in_string("${X_Y%pat}", {"X_Y": "value"}))
        self.assertEqual(out, "")
        self.assertIn("${X_Y%pat}", err)

    def test_positional_warns_and_stays_empty(self):
        out, err = self._capture(lambda: expand_vars_in_string("$1", {}))
        self.assertEqual(out, "")
        self.assertIn("$1", err)

    def test_special_params_warn_and_stay_literal(self):
        out, err = self._capture(lambda: expand_vars_in_string("a$*b", {}))
        self.assertEqual(out, "a$*b")  # literal output preserved
        self.assertIn("$*", err)
        out, err = self._capture(lambda: expand_vars_in_string("$$", {}))
        self.assertEqual(out, "$$")
        self.assertIn("$$", err)
        out, err = self._capture(lambda: expand_vars_in_string("$# $@ $! $-", {}))
        self.assertEqual(out, "$# $@ $! $-")
        for form in ("$#", "$@", "$!", "$-"):
            self.assertIn(form, err)

    def test_simple_forms_stay_quiet(self):
        out, err = self._capture(lambda: (
            expand_vars_in_string("${HOME}", {"HOME": "/h"}),
            expand_vars_in_string("$HOME", {"HOME": "/h"}),
            expand_vars_in_string("$?", {"last_exit_code": 3}),
            expand_vars_in_string("$UNKNOWN_XYZ", {}),
        ))
        self.assertEqual(out, ("/h", "/h", "3", ""))
        self.assertEqual(err, "")

    def test_masked_literals_stay_quiet(self):
        # A single-quoted or backslash-escaped $ is data, never an expansion.
        from pyshell.tokenizer import tokenize
        out, err = self._capture(lambda: (
            expand_command_argv(tokenize("echo '${X:-y}'"), {}),
            expand_command_argv(tokenize("echo \\$1"), {}),
        ))
        self.assertEqual(out, (["echo", "${X:-y}"], ["echo", "$1"]))
        self.assertEqual(err, "")


class TestAuditFixes20261211(unittest.TestCase):
    """Regressions from the 2026-12-11 audit (per-character expansion)."""

    def setUp(self):
        from pyshell.tokenizer import tokenize
        self.tok = tokenize
        self.env = {"HOME": "/h", "ext": "txt", "d": "."}

    def test_mixed_quoting_expands_unquoted_part(self):
        self.assertEqual(expand_command_argv(self.tok("'user='$HOME"), self.env), ["user=/h"])
        self.assertEqual(expand_command_argv(self.tok("\"$HOME\"'$HOME'"), self.env), ["/h$HOME"])

    def test_escaped_glob_stays_literal_next_to_a_variable(self):
        # `rm \*.$ext` must name the literal *.txt, never every .txt file.
        with tempfile.TemporaryDirectory() as td:
            for name in ("*.txt", "a.txt", "b.txt", "ab1"):
                open(os.path.join(td, name), "w").close()
            start = os.getcwd()
            os.chdir(td)
            try:
                self.assertEqual(expand_command_argv(self.tok("\\*.$ext"), self.env), ["*.txt"])
                self.assertEqual(expand_command_argv(self.tok("'*'.$ext"), self.env), ["*.txt"])
                # An escaped [ is literal; the unescaped * still globs.
                self.assertEqual(expand_command_argv(self.tok("\\[ab\\]*"), self.env), ["[ab]*"])
                # A double-quoted variable next to an unquoted glob still globs.
                self.assertEqual(
                    expand_command_argv(self.tok('"$d"/*.txt'), self.env),
                    ["./*.txt", "./a.txt", "./b.txt"],
                )
            finally:
                os.chdir(start)

    def test_unquoted_empty_expansion_is_dropped(self):
        env = {}
        self.assertEqual(
            expand_command_argv(self.tok("a $NOPE_ZZQ b"), env), ["a", "b"]
        )
        # A quoted empty word stays an argument (bash).
        self.assertEqual(expand_command_argv(self.tok('a "$NOPE_ZZQ" b'), env), ["a", "", "b"])
        self.assertEqual(expand_command_argv(self.tok("a '' b"), env), ["a", "", "b"])

    def test_positional_parameter_is_one_digit(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(expand_command_argv(self.tok("$1st"), {}), ["st"])
        self.assertIn("$1;", err.getvalue())

    def test_assignment_tilde_after_colon(self):
        from pyshell.expansion import expand_assignment_value
        home = os.path.expanduser("~")
        (w,) = self.tok("X=/a:~/bin:~")
        self.assertEqual(expand_assignment_value(w, {}, offset=2), f"/a:{home}/bin:{home}")
        (w,) = self.tok("X='~'/a")
        self.assertEqual(expand_assignment_value(w, {}, offset=2), "~/a")

    def test_redirect_path_mixed_quotes(self):
        (w,) = self.tok("'out '$ext")
        self.assertEqual(expand_redirect_path(w, self.env), "out txt")
