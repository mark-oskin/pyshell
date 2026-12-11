"""Expand $VAR, ~, and globs in command arguments.

Used by the executor for command argv and redirect paths. Expansion honors
the tokenizer's quote context: single-quoted words are literal, double-quoted
words get $VAR expansion only, and unquoted words get variable, tilde, and
glob expansion. Characters produced by backslash escapes (the Word.esc mask)
are never expanded or globbed.
"""

import glob as glob_module
import os
import re
import sys
from typing import Any

_LITERAL = "l"

# A ${...} body that names a variable outright. Anything else (operator
# forms like :- :? := :+ # % ## %%, length ${#X}, positional ${1}) is an
# unsupported expansion — warned, not silently empty (DESIGN.md §1.1 rule 3).
_SIMPLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _warn_unsupported_expansion(text: str, effect: str) -> None:
    """Name an unsupported parameter expansion on stderr (rule 3: loud).

    Output behavior is deliberately unchanged — operator forms expand to
    empty, special parameters stay literal — so the warning adds signal
    without altering what lines print.
    """
    print(
        f"pyshell: warning: unsupported parameter expansion {text}; {effect}",
        file=sys.stderr,
    )


def _quote_of(item: Any) -> str:
    """Return the quote context of a token ("", "'", or '"'); plain strs are unquoted."""
    return getattr(item, "quote", "") or ""


def _mask_of(item: Any, text: str) -> str:
    """Return the per-character context mask for a token.

    Mask characters: ``n`` unquoted, ``l`` backslash-escaped, ``s``
    single-quoted, ``d`` double-quoted (see tokenizer.Word). Plain strs are
    all-unquoted.
    """
    m = getattr(item, "esc", "") or ""
    if len(m) != len(text):
        return "n" * len(text)
    return m


def _is_literal_ctx(c: str) -> bool:
    """True for mask contexts where '$' is never expanded (escaped, '...')."""
    return c in ("l", "s")


def expand_vars_in_string(s: str, env: dict[str, Any]) -> str:
    """Replace $VAR, ${VAR}, and $? with values from env.

    $? expands to the shell's last exit code (the "last_exit_code" entry of
    env, which the executor's namespace always carries); a plain env dict
    without that key expands $? to empty.

    Args:
        s: String possibly containing $VAR, ${VAR}, or $?.
        env: Dict used for lookup; falls back to os.environ for missing keys.

    Returns:
        New string with substitutions; unknown vars become empty.
    """
    return _expand_vars_masked(s, env, "n" * len(s))


def _expand_vars_masked(s: str, env: dict[str, Any], mask: str) -> str:
    """Variable expansion that skips '$' characters in literal context."""
    return _expand_vars_ctx(s, env, mask)[0]


def _lookup_var(env: dict[str, Any], key: str) -> str:
    return str(env.get(key, os.environ.get(key, "")))


def _expand_vars_ctx(s: str, env: dict[str, Any], mask: str) -> tuple[str, str]:
    """Expand $VAR / ${VAR} / $? per character context; return (text, mask).

    A '$' in literal context (escaped or single-quoted) stays literal.
    Expanded values inherit the context of their '$' (unquoted values may
    glob; double-quoted values never do), so the returned mask keeps
    describing every output character for the glob step.
    """
    out: list[str] = []
    out_mask: list[str] = []

    def emit(text: str, ctx: str) -> None:
        out.append(text)
        out_mask.append(ctx * len(text))

    i = 0
    n = len(s)
    while i < n:
        ctx = mask[i]
        if s[i] == "$" and i + 1 < n and not _is_literal_ctx(ctx):
            nxt = s[i + 1]
            if nxt == "{":
                end = s.find("}", i + 2)
                if end != -1:
                    key = s[i + 2 : end]
                    if _SIMPLE_NAME_RE.match(key):
                        emit(_lookup_var(env, key), ctx)
                    else:
                        # Operator/length/substring/positional form: not
                        # supported — loud, not silent-empty (rule 3).
                        _warn_unsupported_expansion(s[i : end + 1], "expanding to empty")
                    i = end + 1
                    continue
            elif nxt == "?":
                # bash-style $? : the shell's last exit code.
                code = env.get("last_exit_code")
                emit(str(code) if code is not None else "", ctx)
                i += 2
                continue
            elif nxt.isdigit():
                # Positional parameter: one digit, like bash ($1st is $1
                # followed by "st"). Not supported — warn, expand to empty.
                _warn_unsupported_expansion("$" + nxt, "expanding to empty")
                i += 2
                continue
            elif nxt.isalpha() or nxt == "_":
                j = i + 1
                while j < n and (s[j].isalnum() or s[j] == "_"):
                    j += 1
                emit(_lookup_var(env, s[i + 1 : j]), ctx)
                i = j
                continue
            elif nxt == "$":
                # $$ (PID): not supported — warn, keep the literal.
                _warn_unsupported_expansion("$$", "leaving it literal")
                emit("$$", "s")
                i += 2
                continue
            elif nxt in "*@#!-":
                # $* $@ $# $! $-: not supported — warn, keep the literal.
                _warn_unsupported_expansion("$" + nxt, "leaving it literal")
                emit("$" + nxt, "s")
                i += 2
                continue
        out.append(s[i])
        out_mask.append(ctx)
        i += 1
    return "".join(out), "".join(out_mask)


def _expand_tilde_prefix(text: str, mask: str, stops: str = "/") -> tuple[str, str]:
    """Expand an unquoted word-initial ``~`` / ``~user`` prefix (bash).

    The tilde-prefix runs up to the first character in ``stops``; it expands
    only when every character in it is unquoted and it contains no ``$``.
    Returns (text, mask) with the expansion marked literal (a home directory
    never globs).
    """
    if not text.startswith("~") or mask[:1] != "n":
        return text, mask
    k = 1
    while k < len(text) and text[k] not in stops:
        k += 1
    prefix = text[:k]
    if any(c != "n" for c in mask[:k]) or "$" in prefix:
        return text, mask
    home = os.path.expanduser(prefix)
    if home == prefix:
        return text, mask
    return home + text[k:], "s" * len(home) + mask[k:]


def _glob_pattern(s: str, mask: str) -> str | None:
    """Return a glob pattern for s, or None when no glob character is live.

    Only unquoted, unescaped ``*`` / ``?`` trigger globbing; every glob
    special character in any other context is neutralized as a one-char
    class (``[*]``, ``[?]``, ``[[]``) so the rest of the word still globs —
    bash judges each character on its own.
    """
    if not any(ch in "*?" and mask[k] == "n" for k, ch in enumerate(s)):
        return None
    return "".join(
        ("[" + ch + "]" if ch in "*?[" else ch) if mask[k] != "n" else ch
        for k, ch in enumerate(s)
    )


def expand_tilde(s: str) -> str:
    """Expand ~ and ~user to home directory.

    Args:
        s: Path that may start with ~ or ~username.

    Returns:
        Path with tilde expanded via os.path.expanduser.
    """
    return os.path.expanduser(s)


def expand_assignment_value(item: Any, env: dict[str, Any], offset: int = 0) -> str:
    """Expand the right-hand side of a shell-side assignment (bash rule).

    Per-character quote context like expand_command_argv, but never globs or
    word-splits: single-quoted and escaped characters stay literal, others
    get $VAR expansion, and an unquoted ``~`` at the value's start or right
    after an unquoted ``:`` expands (bash: ``PATH=~/bin:~/.local/bin``).

    Args:
        item: Token (Word or plain str) holding the assignment value.
        env: Environment for $VAR expansion (namespace-first).
        offset: Index within the token where the value starts (``len(name) + 1``
            for a full ``NAME=value`` word); the prefix is passed through
            unexpanded.

    Returns:
        The expanded value as a plain string.
    """
    text = str(item)
    mask = _mask_of(item, text)
    value, vmask = text[offset:], mask[offset:]
    # Tilde-prefixes: at the start and after each unquoted ':'.
    parts: list[tuple[str, str]] = []
    start = 0
    for k, ch in enumerate(value):
        if ch == ":" and vmask[k] == "n":
            parts.append((value[start:k], vmask[start:k]))
            start = k + 1
    parts.append((value[start:], vmask[start:]))
    out_text: list[str] = []
    out_mask: list[str] = []
    for idx, (ptext, pmask) in enumerate(parts):
        if idx:
            out_text.append(":")
            out_mask.append("n")
        ptext, pmask = _expand_tilde_prefix(ptext, pmask, stops="/:")
        out_text.append(ptext)
        out_mask.append(pmask)
    return _expand_vars_ctx("".join(out_text), env, "".join(out_mask))[0]


def expand_glob_argv(argv: list[str]) -> list[str]:
    """Expand tokens containing *, ?, or ** into matching file paths.

    Args:
        argv: List of tokens (e.g. command args).

    Returns:
        New list with glob patterns replaced by sorted matches; no match keeps token.
    """
    out: list[str] = []
    for token in argv:
        if "*" in token or "?" in token:
            if "**" in token:
                matches = glob_module.glob(token, recursive=True)
            else:
                matches = glob_module.glob(token)
            if matches:
                out.extend(sorted(matches))
            else:
                out.append(token)
        else:
            out.append(token)
    return out


def expand_command_argv(argv: list[str], env: dict[str, Any]) -> list[str]:
    """Apply quote-aware tilde, variable, then glob expansion to command words.

    Each character is judged by its own quote context (tokenizer.Word.esc),
    as bash does: ``'user='$HOME`` expands ``$HOME``; ``"$d"/*.txt`` globs
    the unquoted ``*``; an escaped or quoted glob character stays literal even
    when a variable in the same word expands (``\\*.$ext`` is the literal
    ``*.txt``, never every .txt file).

    Args:
        argv: Tokens (Word or plain str) before expansion.
        env: Environment for $VAR expansion.

    Returns:
        New list of strings. An unquoted word that expands to nothing is
        dropped (bash: ``ls $UNSET f`` runs ``ls f``); a quoted empty word
        (``""``) stays an argument.
    """
    out: list[str] = []
    for item in argv:
        text = str(item)
        mask = _mask_of(item, text)
        t_text, t_mask = _expand_tilde_prefix(text, mask)
        s, smask = _expand_vars_ctx(t_text, env, t_mask)
        if not s:
            if text and _quote_of(item) == "" and not any(c in "sd" for c in mask):
                continue  # unquoted expansion to nothing: no argument
            out.append(s)
            continue
        pattern = _glob_pattern(s, smask)
        if pattern is None:
            out.append(s)
            continue
        matches = glob_module.glob(pattern, recursive="**" in pattern)
        if matches:
            out.extend(sorted(matches))
        else:
            out.append(s)
    return out


def expand_redirect_path(path: str | None, env: dict[str, Any]) -> str | None:
    """Expand a redirect file path or here-string content, honoring quotes.

    Args:
        path: Redirect target or <<< string content (Word or str); None for 2>&1.
        env: Environment for $VAR expansion.

    Returns:
        Expanded string, judged per character (quoted and escaped characters
        stay literal; unquoted ones get $VAR and a word-initial ~), or None
        if path is None. Redirect targets are never globbed.
    """
    if path is None:
        return None
    text = str(path)
    mask = _mask_of(path, text)
    t_text, t_mask = _expand_tilde_prefix(text, mask)
    return _expand_vars_ctx(t_text, env, t_mask)[0]
