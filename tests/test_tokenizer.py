"""Tests for the command-line tokenizer."""

import unittest

from pyshell.tokenizer import (
    Word,
    has_top_level_shell_op,
    is_comment_at,
    tokenize,
)


class TestWord(unittest.TestCase):
    def test_word_is_str(self):
        w = Word("ls")
        self.assertIsInstance(w, str)
        self.assertEqual(w, "ls")
        self.assertEqual(w.quote, "")
        self.assertEqual(w.esc, "nn")

    def test_word_quote_and_mask(self):
        w = Word("a b", "'")
        self.assertEqual(w, "a b")
        self.assertEqual(w.quote, "'")


class TestTokenize(unittest.TestCase):
    def test_simple(self):
        self.assertEqual(tokenize("ls -la"), [Word("ls"), Word("-la")])

    def test_single_quote_literal(self):
        words = tokenize("echo '$HOME'")
        self.assertEqual(words[1], "$HOME")
        self.assertEqual(words[1].quote, "'")

    def test_double_quote_context(self):
        words = tokenize('echo "$HOME"')
        self.assertEqual(words[1], "$HOME")
        self.assertEqual(words[1].quote, '"')

    def test_backslash_escape_space(self):
        words = tokenize("echo hello\\ world")
        self.assertEqual(words[1], "hello world")
        self.assertEqual(words[1].esc, "nnnnnlnnnnn")

    def test_backslash_dollar_masked(self):
        words = tokenize("echo \\$HOME")
        self.assertEqual(words[1], "$HOME")
        self.assertEqual(words[1].esc[0], "l")

    def test_operators_split_without_spaces(self):
        self.assertEqual(
            [str(w) for w in tokenize("echo hi >out.txt")],
            ["echo", "hi", ">", "out.txt"],
        )
        self.assertEqual(
            [str(w) for w in tokenize("echo 2>err.txt")],
            ["echo", "2>", "err.txt"],
        )
        self.assertEqual(
            [str(w) for w in tokenize('cat <<< "hello"')],
            ["cat", "<<<", "hello"],
        )
        self.assertEqual([str(w) for w in tokenize("a|b")], ["a", "|", "b"])
        self.assertEqual([str(w) for w in tokenize("a&&b")], ["a", "&&", "b"])
        self.assertEqual([str(w) for w in tokenize("sleep 5 &")], ["sleep", "5", "&"])

    def test_fd_dup(self):
        self.assertEqual(
            [str(w) for w in tokenize("cmd 2>&1")],
            ["cmd", "2>&1"],
        )

    def test_digits_not_operator(self):
        self.assertEqual([str(w) for w in tokenize("echo 2")], ["echo", "2"])

    def test_comment_dropped(self):
        self.assertEqual(
            [str(w) for w in tokenize("echo hi # trailing comment")],
            ["echo", "hi"],
        )
        self.assertEqual([str(w) for w in tokenize("echo a#b")], ["echo", "a#b"])

    def test_quoted_operator_is_word(self):
        words = tokenize('echo "a > b"')
        self.assertEqual(words[1], "a > b")
        self.assertEqual(words[1].quote, '"')

    def test_semicolon_operator(self):
        self.assertEqual([str(w) for w in tokenize("a;b")], ["a", ";", "b"])
        self.assertEqual(
            [str(w) for w in tokenize("echo a; echo b")],
            ["echo", "a", ";", "echo", "b"],
        )

    def test_quoted_semicolon_is_word(self):
        words = tokenize('echo "a; b"')
        self.assertEqual([str(w) for w in words], ["echo", "a; b"])
        self.assertEqual(words[1].quote, '"')


class TestHasTopLevelShellOp(unittest.TestCase):
    def test_pipe(self):
        self.assertTrue(has_top_level_shell_op("ls | wc"))
        self.assertTrue(has_top_level_shell_op("ls|wc"))

    def test_conditionals(self):
        self.assertTrue(has_top_level_shell_op("a && b"))
        self.assertTrue(has_top_level_shell_op("a||b"))

    def test_trailing_background(self):
        self.assertTrue(has_top_level_shell_op("sleep 5 &"))
        self.assertFalse(has_top_level_shell_op("sleep 5 & echo"))

    def test_quoted_ops_not_detected(self):
        self.assertFalse(has_top_level_shell_op('echo "a | b"'))
        self.assertFalse(has_top_level_shell_op("echo 'a && b'"))

    def test_bracketed_ops_not_detected(self):
        self.assertFalse(has_top_level_shell_op("print(1 | 2)"))
        self.assertFalse(has_top_level_shell_op("x = (a | b)"))

    def test_comment_ops_not_detected(self):
        self.assertFalse(has_top_level_shell_op("x = 1  # a | b"))

    def test_triple_quote_ops_not_detected(self):
        self.assertFalse(has_top_level_shell_op('x = """a | b"""'))

    def test_redirect_alone_not_detected(self):
        """'>' is decided by command resolution, not by position."""
        self.assertFalse(has_top_level_shell_op("ls > out.txt"))

    def test_bitwise_and_not_detected(self):
        self.assertFalse(has_top_level_shell_op("m = a & b"))


class TestFdPrefixBareness(unittest.TestCase):
    """Only bare digits form an fd prefix; quoted/escaped digits are arguments."""

    def test_bare_digits_are_fd_prefix(self):
        words = [str(w) for w in tokenize("echo 2>err")]
        self.assertEqual(words, ["echo", "2>", "err"])

    def test_quoted_digits_are_argument(self):
        """bash: `echo "2">f` writes 2 to f — "2" is an argument, >f a redirect."""
        words = tokenize('echo "2">out')
        self.assertEqual([str(w) for w in words], ["echo", "2", ">", "out"])
        self.assertEqual(words[1].quote, '"')

    def test_escaped_digits_are_argument(self):
        words = tokenize("echo \\2>out")
        self.assertEqual([str(w) for w in words], ["echo", "2", ">", "out"])
        self.assertIn("l", words[1].esc)

    def test_quoted_digits_with_dup_op(self):
        """`echo "2">&1` keeps "2" as an argument; the dup is the operator."""
        words = [str(w) for w in tokenize('echo "2">&1')]
        self.assertEqual(words, ["echo", "2", ">&1"])


class TestHashAfterQuotedWord(unittest.TestCase):
    """# is a comment only at word start — an empty quoted word still starts one."""

    def test_empty_double_quoted_word_then_hash(self):
        """bash: `echo ""#x` passes the literal #x."""
        self.assertEqual([str(w) for w in tokenize('echo ""#x')], ["echo", "#x"])

    def test_empty_single_quoted_word_then_hash(self):
        self.assertEqual([str(w) for w in tokenize("echo ''#x")], ["echo", "#x"])

    def test_space_then_hash_is_comment(self):
        self.assertEqual([str(w) for w in tokenize("echo a # x")], ["echo", "a"])

    def test_line_start_hash_is_comment(self):
        self.assertEqual(tokenize("# comment"), [])


class TestUnclosedQuote(unittest.TestCase):
    """An unclosed quote at end of input keeps the quote character (bash errors)."""

    def test_apostrophe_kept(self):
        words = tokenize("echo don't")
        self.assertEqual([str(w) for w in words], ["echo", "don't"])
        self.assertEqual(words[1].quote, "'")

    def test_unclosed_double_quote_kept(self):
        words = tokenize('echo "abc')
        self.assertEqual([str(w) for w in words], ["echo", '"abc'])

    def test_closed_quotes_still_stripped(self):
        self.assertEqual([str(w) for w in tokenize("echo 'a b'")], ["echo", "a b"])

    def test_unclosed_quote_after_closed_one(self):
        words = tokenize("""echo 'a'"b""")
        # 'a' closes; the trailing " is unclosed and kept in place.
        self.assertEqual([str(w) for w in words], ["echo", 'a"b'])


class TestIsCommentAtNewline(unittest.TestCase):
    """A newline ends the previous line, so '#' after one starts a comment."""

    def test_hash_after_newline(self):
        self.assertTrue(is_comment_at("a\n#b", 2))

    def test_hash_after_newline_with_space(self):
        self.assertTrue(is_comment_at("a\n  #b", 4))

    def test_inline_hash_still_literal_context(self):
        # '#' directly after a word character is not a comment start.
        self.assertFalse(is_comment_at("a#b", 1))


class TestEmptyQuotedWord(unittest.TestCase):
    """bash passes empty quoted words through as real arguments
    (`set -- ""; echo $#` → 1); they must not be dropped."""

    def test_empty_double_quote_kept(self):
        self.assertEqual([str(w) for w in tokenize('echo ""')], ["echo", ""])

    def test_empty_single_quote_kept(self):
        self.assertEqual([str(w) for w in tokenize("''")], [""])

    def test_empty_between_args(self):
        self.assertEqual(
            [str(w) for w in tokenize('echo "" x')], ["echo", "", "x"]
        )

    def test_whitespace_only_quoted_kept(self):
        self.assertEqual([str(w) for w in tokenize('cd "  "')], ["cd", "  "])

    def test_bare_whitespace_is_not_a_word(self):
        self.assertEqual(tokenize("   "), [])

class TestAuditFixes20261211(unittest.TestCase):
    """Regressions from the 2026-12-11 audit (tokenizer layer)."""

    def test_per_character_quote_context(self):
        # Mixed quoting: each character keeps its own context, so expansion
        # can expand the unquoted $HOME in 'user='$HOME.
        (w,) = tokenize("'user='$HOME")
        self.assertEqual(w, "user=$HOME")
        self.assertEqual(w.esc, "sssss" + "nnnnn")
        (w,) = tokenize('"$d"/x\\*')
        self.assertEqual(w.esc, "dd" + "nn" + "l")

    def test_direct_word_quote_marks_every_character(self):
        self.assertEqual(Word("ab", "'").esc, "ss")
        self.assertEqual(Word("ab", '"').esc, "dd")

    def test_substitution_is_opaque_word_content(self):
        # Operators and quotes inside $( ) / backticks belong to the
        # substituted command, not to this line.
        self.assertEqual(tokenize("echo $(a | b; c) x"), ["echo", "$(a | b; c)", "x"])
        self.assertEqual(tokenize("echo `a | b` x"), ["echo", "`a | b`", "x"])
        self.assertEqual(tokenize('echo "$(echo "a|b")"'), ["echo", '$(echo "a|b")'])

    def test_backslash_newline_after_space_adds_no_argument(self):
        self.assertEqual(tokenize("cp data \\\n    data3"), ["cp", "data", "data3"])
        self.assertEqual(tokenize('echo "x\\\ny"'), ["echo", "xy"])

    def test_ansi_c_quoting(self):
        (w,) = tokenize("$'a\\tb\\n\\x41\\'q'")
        self.assertEqual(w, "a\tb\nA'q")
        self.assertEqual(w.quote, "'")

    def test_ampersand_greater_is_a_redirect_operator(self):
        self.assertEqual(tokenize("ls x &> out"), ["ls", "x", "&>", "out"])
        self.assertEqual(tokenize("ls x &>>out"), ["ls", "x", "&>>", "out"])
        self.assertEqual(tokenize("ls x & echo"), ["ls", "x", "&", "echo"])

    def test_backtick_pipe_is_not_top_level(self):
        self.assertFalse(has_top_level_shell_op("echo `a | b`"))
