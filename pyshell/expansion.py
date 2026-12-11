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
    """Return the escape mask for a token, or an all-normal mask for plain strs."""
    m = getattr(item, "esc", "") or ""
    if len(m) != len(text):
        return "n" * len(text)
    return m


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
    """Variable expansion that skips '$' characters marked literal in mask."""
    result: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "$" and i + 1 < n:
            if mask[i] == _LITERAL:
                result.append("$")
                i += 1
                continue
            if s[i + 1] == "{":
                end = s.find("}", i + 2)
                if end != -1:
                    key = s[i + 2 : end]
                    if _SIMPLE_NAME_RE.match(key):
                        result.append(str(env.get(key, os.environ.get(key, ""))))
                    else:
                        # Operator/length/substring/positional form: not
                        # supported — loud, not silent-empty (rule 3).
                        _warn_unsupported_expansion(s[i : end + 1], "expanding to empty")
                        result.append("")
                    i = end + 1
                    continue
            elif s[i + 1] == "?":
                # bash-style $? : the shell's last exit code.
                code = env.get("last_exit_code")
                result.append(str(code) if code is not None else "")
                i += 2
                continue
            elif s[i + 1].isalnum() or s[i + 1] == "_":
                j = i + 1
                while j < n and (s[j].isalnum() or s[j] == "_"):
                    j += 1
                key = s[i + 1 : j]
                if key[0].isdigit():
                    # Positional parameter ($1...$9): not supported — warn,
                    # keep the silent-empty output so lines do not change.
                    _warn_unsupported_expansion("$" + key, "expanding to empty")
                    result.append("")
                else:
                    result.append(str(env.get(key, os.environ.get(key, ""))))
                i = j
                continue
            elif s[i + 1] == "$":
                # $$ (PID): not supported — warn, keep the literal.
                _warn_unsupported_expansion("$$", "leaving it literal")
                result.append("$$")
                i += 2
                continue
            elif s[i + 1] in "*@#!-":
                # $* $@ $# $! $-: not supported — warn, keep the literal (the
                # character itself is appended by the next loop iteration).
                _warn_unsupported_expansion("$" + s[i + 1], "leaving it literal")
                result.append("$")
                i += 1
                continue
        result.append(s[i])
        i += 1
    return "".join(result)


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

    Quote-aware like expand_command_argv, but never globs: single-quoted
    words stay literal, double-quoted and unquoted words get $VAR expansion,
    and an unquoted value starting with ~ also expands the tilde. Backslash
    escapes are preserved as literal characters.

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
    quote = _quote_of(item)
    if quote == "'":
        return text[offset:]
    mask = _mask_of(item, text)
    s = _expand_vars_masked(text[offset:], env, mask[offset:])
    if quote == '"':
        return s
    # Unquoted: tilde at the value's start (bash expands X=~/bin), never glob.
    if text[offset:].startswith("~") and mask[offset] == "n":
        s = os.path.expanduser(s)
    return s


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
    """Apply quote-aware variable, tilde, then glob expansion to command words.

    Args:
        argv: Tokens (Word or plain str) before expansion.
        env: Environment for $VAR expansion.

    Returns:
        New list of strings: single-quoted words pass through literally;
        double-quoted words get $VAR expansion only; unquoted words get
        $VAR, ~, and glob expansion. Backslash-escaped characters are never
        expanded or globbed.
    """
    out: list[str] = []
    for item in argv:
        text = str(item)
        quote = _quote_of(item)
        if quote == "'":
            out.append(text)
            continue
        mask = _mask_of(item, text)
        s = _expand_vars_masked(text, env, mask)
        if quote == '"':
            out.append(s)
            continue
        # Unquoted: tilde (word-initial and unescaped), then glob.
        if text.startswith("~") and mask[0] == "n":
            s = os.path.expanduser(s)
        # Glob when at least one glob character is unescaped. An escaped
        # glob character is neutralized as a character class ([*], [?]) so
        # the rest of the pattern still globs — bash judges each character
        # on its own, and Python's glob does not honor backslash escapes on
        # POSIX. When variable expansion changed the word's length the
        # escape mask no longer maps onto s, so s is globbed as-is (bash
        # globs expansion results too).
        has_unescaped_glob = any(mask[k] != _LITERAL for k, ch in enumerate(text) if ch in "*?")
        if ("*" in s or "?" in s) and (has_unescaped_glob or len(s) != len(text)):
            if len(s) == len(text):
                pattern = "".join(
                    ("[*]" if ch == "*" else "[?]")
                    if mask[k] == _LITERAL and ch in "*?"
                    else ch
                    for k, ch in enumerate(s)
                )
            else:
                pattern = s
            matches = glob_module.glob(pattern, recursive="**" in pattern)
            if matches:
                out.extend(sorted(matches))
            else:
                out.append(s)
        else:
            out.append(s)
    return out


def expand_redirect_path(path: str | None, env: dict[str, Any]) -> str | None:
    """Expand a redirect file path or here-string content, honoring quotes.

    Args:
        path: Redirect target or <<< string content (Word or str); None for 2>&1.
        env: Environment for $VAR expansion.

    Returns:
        Expanded string (single-quoted targets stay literal; double-quoted
        get $VAR only; unquoted get $VAR and ~), or None if path is None.
    """
    if path is None:
        return None
    text = str(path)
    quote = _quote_of(path)
    if quote == "'":
        return text
    mask = _mask_of(path, text)
    s = _expand_vars_masked(text, env, mask)
    if quote == '"':
        return s
    return os.path.expanduser(s)