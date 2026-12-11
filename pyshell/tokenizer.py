"""Tokenize shell command lines into words with quote and escape context.

Unlike a plain whitespace split, the tokenizer:

- strips quotes but records per-word quote context (``Word.quote``): ``""``
  for unquoted, ``"'"`` for single, ``'"'`` for double;
- resolves backslash escapes outside single quotes, recording in a parallel
  mask (``Word.esc``) which characters came from an escape, so expansion can
  skip them (``\\$HOME`` stays literal; ``hello\\ world`` is one word);
- splits shell operators (``|``, ``||``, ``&&``, ``&``, ``>``, ``>>``,
  ``<``, ``<<<``, and fd forms ``2>``, ``2>>``, ``2>&1``, ``>&2``) into
  standalone words regardless of spacing (``>file``, ``2>err``, ``cmd&``,
  ``a|b``);
- drops ``#`` comments that start a word.

``Word`` subclasses ``str``, so code (and tests) that compare token lists to
plain string lists keeps working: ``Word("ls") == "ls"``.
"""

from __future__ import annotations

import re

QUOTE_NONE = ""
QUOTE_SINGLE = "'"
QUOTE_DOUBLE = '"'

PIPE = "|"
PIPE_OR = "||"
AND_AND = "&&"
BACKGROUND = "&"
SEMICOLON = ";"

# Redirect operator shapes recognized without an fd prefix.
REDIRECT_OPS = frozenset({">", ">>", "<", "<<<"})
# fd-prefixed redirect: "2>", "10>>", ...
FD_REDIRECT_RE = re.compile(r"^\d+(?:>>?|<<<)$")
# fd duplicate: "2>&1"
FD_DUP_RE = re.compile(r"^\d+>&\d+$")
# bare fd duplicate without a leading fd: ">&2", ">&1" (stdout -> fd N)
BARE_DUP_RE = re.compile(r"^>&\d+$")

_LITERAL = "l"
_NORMAL = "n"

_WHITESPACE = " \t\r\n"


class Word(str):
    """A command word; a ``str`` that also carries quote and escape context.

    Attributes:
        quote: ``""`` (unquoted), ``"'"`` (single-quoted), or ``'"'``
            (double-quoted). Single quoting anywhere in the word makes the
            whole word literal; otherwise double quoting anywhere allows
            ``$VAR`` but not globs or ``~``.
        esc: mask with the same length as the word text; ``"l"`` marks a
            character produced by a backslash escape (never expanded or
            globbed), ``"n"`` marks a normal character.
    """

    __slots__ = ("quote", "esc")

    def __new__(cls, text: str, quote: str = QUOTE_NONE) -> "Word":
        self = super().__new__(cls, text)
        self.quote = quote
        self.esc = _NORMAL * len(text)
        return self


def tokenize(line: str) -> list[Word]:
    """Split ``line`` into words, splitting operators and honoring quotes.

    Args:
        line: Raw command line.

    Returns:
        List of :class:`Word`; redirect/control operators appear as their own
        words (``quote`` empty) so callers can recognize them.
    """
    words: list[Word] = []
    buf: list[str] = []
    mask: list[str] = []
    word_quote = QUOTE_NONE
    quote = QUOTE_NONE
    pending_quote_idx: int | None = None  # re-insertion point for an unclosed quote char
    word_started = False  # True once the current word has any content (quotes count)
    i = 0
    n = len(line)

    def flush() -> None:
        nonlocal word_quote, word_started
        # word_started (not just buf) keeps empty quoted words ("" and ''):
        # bash passes them through as real arguments (`set -- ""; echo $#` → 1).
        if buf or word_started:
            w = Word("".join(buf), word_quote)
            w.esc = "".join(mask)
            words.append(w)
            buf.clear()
            mask.clear()
        word_quote = QUOTE_NONE
        word_started = False

    while i < n:
        c = line[i]
        if quote == QUOTE_SINGLE:
            # Inside single quotes every character is literal (no escapes).
            if c == "'":
                quote = QUOTE_NONE
                pending_quote_idx = None
            else:
                buf.append(c)
                mask.append(_NORMAL)
            i += 1
            continue
        if quote == QUOTE_DOUBLE:
            if c == "\\" and i + 1 < n and line[i + 1] in '"\\$`':
                buf.append(line[i + 1])
                mask.append(_LITERAL)
                word_quote = word_quote or QUOTE_DOUBLE
                i += 2
                continue
            if c == '"':
                quote = QUOTE_NONE
                pending_quote_idx = None
                if word_quote != QUOTE_SINGLE:
                    word_quote = QUOTE_DOUBLE
                i += 1
                continue
            if c == "\\" and i + 1 >= n:
                buf.append(c)
                mask.append(_NORMAL)
                i += 1
                continue
            buf.append(c)
            mask.append(_NORMAL)
            i += 1
            continue
        # Unquoted context.
        if c == "\\" and i + 1 < n:
            word_started = True
            nxt = line[i + 1]
            if nxt == "\n":
                i += 2  # line continuation
                continue
            buf.append(nxt)
            mask.append(_LITERAL)
            i += 2
            continue
        if c == "\\":
            word_started = True
            i += 1  # trailing backslash: drop
            continue
        if c in ("'", '"'):
            quote = c
            pending_quote_idx = len(buf)
            word_started = True
            if c == "'":
                word_quote = QUOTE_SINGLE
            elif word_quote != QUOTE_SINGLE:
                word_quote = QUOTE_DOUBLE
            i += 1
            continue
        if c in _WHITESPACE:
            flush()
            i += 1
            continue
        if c == "#":
            if not word_started:
                break  # comment: rest of line is ignored
            buf.append(c)
            mask.append(_NORMAL)
            i += 1
            continue
        if c in "|&<>;":
            prefix = "".join(buf)
            # An fd prefix counts only when the whole word is bare digits —
            # unquoted and unescaped (bash: `echo "2">f` passes "2" as an
            # argument and redirects stdout; `echo \2>f` likewise).
            bare_fd = (
                prefix.isdigit()
                and not word_quote
                and _LITERAL not in mask
            )
            if c == "|":
                flush()
                if i + 1 < n and line[i + 1] == "|":
                    words.append(Word(PIPE_OR))
                    i += 2
                else:
                    words.append(Word(PIPE))
                    i += 1
                continue
            if c == SEMICOLON:
                flush()
                words.append(Word(SEMICOLON))
                i += 1
                continue
            if c == "&" and not (bare_fd and i + 1 < n and line[i + 1] == ">"):
                flush()
                if i + 1 < n and line[i + 1] == "&":
                    words.append(Word(AND_AND))
                    i += 2
                else:
                    words.append(Word(BACKGROUND))
                    i += 1
                continue
            # "<", ">", or fd-prefixed redirect (digits belong to the
            # operator only when they are bare).
            if bare_fd:
                fd = prefix
                buf.clear()
                mask.clear()
                word_quote = QUOTE_NONE
                word_started = False
            else:
                fd = ""
                flush()
            op = [fd]
            j = i
            while j < n and line[j] in "<>":
                op.append(line[j])
                j += 1
            if j < n and line[j] == "&":
                k = j + 1
                while k < n and line[k].isdigit():
                    k += 1
                op.append("&" + line[j + 1 : k])
                j = k
            words.append(Word("".join(op)))
            i = j
            continue
        buf.append(c)
        mask.append(_NORMAL)
        word_started = True
        i += 1

    if quote and pending_quote_idx is not None:
        # Unclosed quote at end of input: bash errors on it, but pyshell
        # keeps a stray quote as a literal argument character (shell.py
        # documents this) — put the quote back where it was written.
        buf.insert(pending_quote_idx, quote)
        mask.insert(pending_quote_idx, _NORMAL)
    flush()
    return words


def is_plain_word(word: Word) -> bool:
    """True when ``word`` carries no quote or backslash-escape context.

    Operators (``|``, ``;``, ``&``, redirects) act only when written bare:
    a word produced from backslash escapes (``\\;``, ``\\|``, ``\\&``, ``2\\>``)
    is a literal argument, never an operator. Plain ``str`` items (no quote /
    esc attributes) count as plain.
    """
    return not getattr(word, "quote", "") and _LITERAL not in getattr(word, "esc", "")


def is_operator(word: Word, text: str) -> bool:
    """True when ``word`` is the unquoted, unescaped operator ``text``."""
    return is_plain_word(word) and word == text


def is_comment_at(line: str, i: int) -> bool:
    """True when ``line[i]`` is a ``#`` starting a comment.

    A ``#`` begins a comment at the start of the line or after whitespace or
    a shell operator (``;``, ``|``, ``&``, ``<``, ``>``) — bash word-start
    rules. Callers must already be outside quotes.
    """
    if line[i] != "#":
        return False
    if i == 0:
        return True
    prev = line[i - 1]
    return prev in " \t\r\n" or prev in "|&<>;"


def has_top_level_shell_op(line: str) -> bool:
    """True when the line has an unquoted top-level ``|``, ``&&``, ``||``, or trailing ``&``.

    Quotes (including triple-quoted strings), ``#`` comments, and bracketed
    regions are skipped. Redirect operators (``>``/``<``) are deliberately
    NOT included: whether ``>`` is a comparison or a redirect is decided by
    command resolution, not by position.
    """
    stripped = line.rstrip()
    n = len(stripped)
    i = 0
    depth = 0
    while i < n:
        c = stripped[i]
        if c == "#":
            if depth == 0 and is_comment_at(stripped, i):
                return False  # rest of line is a comment
            i += 1
            continue
        if c in "\"'":
            triple = stripped[i : i + 3]
            if triple in ('"""', "'''"):
                j = stripped.find(triple, i + 3)
                i = n if j == -1 else j + 3
                continue
            q = c
            i += 1
            while i < n:
                if q == '"' and stripped[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if stripped[i] == q:
                    break
                i += 1
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0:
            if c == "|":
                return True
            if c == "&":
                if i + 1 < n and stripped[i + 1] == "&":
                    return True
                if i == n - 1:
                    return True
        i += 1
    return False