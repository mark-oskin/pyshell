"""Tests for the command-line tokenizer."""

import unittest

from pyshell.tokenizer import (
    Word,
    has_top_level_shell_op,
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