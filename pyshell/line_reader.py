"""Interactive line reading for the pyshell REPL.

Uses `prompt_toolkit` on TTYs (GNU/readline-style editing on all platforms).
Falls back to plain ``readline()`` on pipes. A minimal key-loop remains for
unit tests via ``key_source=IterableKeySource(...)``.
"""

from __future__ import annotations

import os
import sys
from typing import Callable, Iterator, Protocol

CompleteFn = Callable[[str, int], list[str]]

# Shell metacharacters that delimit completion words (``|`` must not stick to tokens).
_WORD_BREAKS = frozenset("|&;()<>")


def word_at_cursor(line: str, cursor: int) -> tuple[str, int]:
    """Return ``(word, start_index)`` for the token ending at ``cursor``."""
    cursor = max(0, min(cursor, len(line)))
    start = cursor
    while start > 0 and not line[start - 1].isspace() and line[start - 1] not in _WORD_BREAKS:
        start -= 1
    return line[start:cursor], start


def apply_completion(
    line: str, pos: int, replacement: str, *, append_space: bool = True
) -> tuple[str, int]:
    """Replace the word at ``pos`` with ``replacement``; return new line and cursor."""
    word, start = word_at_cursor(line, pos)
    if append_space and not replacement.endswith(os.sep):
        replacement = replacement + " "
    new_line = line[:start] + replacement + line[pos:]
    return new_line, start + len(replacement)


def _build_completer(complete: CompleteFn):
    from prompt_toolkit.completion import Completer, Completion

    class _ShellCompleter(Completer):
        def get_completions(self, document, complete_event):
            line = document.text
            pos = document.cursor_position
            word, start = word_at_cursor(line, pos)
            replace_len = pos - start
            for item in complete(line, pos):
                yield Completion(item, start_position=-replace_len)

    return _ShellCompleter()


def _history_from_list(entries: list[str]):
    from prompt_toolkit.history import InMemoryHistory

    hist = InMemoryHistory()
    for entry in entries:
        hist.append_string(entry)
    return hist


class LineEditor:
    """Reads editable lines, caching the prompt_toolkit session across reads.

    Non-TTY stdin falls back to the plain ``readline()`` reader; a
    ``key_source`` routes to the minimal test loop. Caching the session keeps
    prompt_toolkit's own history (typed lines, Ctrl+R search state) across
    reads instead of rebuilding it per line.
    """

    def __init__(
        self,
        history: list[str],
        complete: CompleteFn,
        key_source: KeySource | None = None,
    ) -> None:
        self._entries = history
        self._complete = complete
        self._key_source = key_source
        self._session = None

    def read(self, prompt: str) -> str | None:
        """Read one edited line; see the class docstring for mode selection."""
        if self._key_source is not None:
            return _test_edit_loop(
                prompt, history=self._entries, complete=self._complete,
                key_source=self._key_source,
            )

        if not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty()):
            sys.stdout.write(prompt)
            sys.stdout.flush()
            raw = sys.stdin.readline()
            if raw == "":
                return None
            return raw.rstrip("\r\n")

        if self._session is None:
            from prompt_toolkit import PromptSession

            self._session = PromptSession(
                history=_history_from_list(self._entries),
                completer=_build_completer(self._complete),
                enable_history_search=True,
                multiline=False,
            )

        from prompt_toolkit.formatted_text import ANSI

        try:
            # prompt_toolkit accepts ANSI in the prompt string (executor may
            # emit colors).
            return self._session.prompt(ANSI(prompt), handle_sigint=True)
        except EOFError:
            return None


def read_editable_line(
    prompt: str,
    *,
    history: list[str],
    complete: CompleteFn,
    key_source: KeySource | None = None,
) -> str | None:
    """Read one edited line from a TTY, or a plain line from a pipe."""
    return LineEditor(
        history=history, complete=complete, key_source=key_source
    ).read(prompt)


# ---------------------------------------------------------------------------
# Minimal edit loop used only by unit tests (IterableKeySource).
# ---------------------------------------------------------------------------


class KeySource(Protocol):
    def read_key(self) -> str | None:
        """Return the next key/event, or None at EOF."""


class IterableKeySource:
    """Test helper: feed normalized keys from an iterable."""

    def __init__(self, keys: Iterator[str] | list[str]) -> None:
        self._iter = iter(keys)

    def read_key(self) -> str | None:
        try:
            return next(self._iter)
        except StopIteration:
            return None


def _test_edit_loop(
    prompt: str,
    *,
    history: list[str],
    complete: CompleteFn,
    key_source: KeySource,
) -> str | None:
    """Tiny line editor for tests — not used in the interactive REPL."""
    line = ""
    pos = 0
    sys.stdout.write(prompt)
    sys.stdout.flush()
    while True:
        key = key_source.read_key()
        if key is None:
            return None
        if key in ("\r", "\n", "ENTER"):
            sys.stdout.write("\n")
            sys.stdout.flush()
            return line
        if key == "CTRL_C":
            raise KeyboardInterrupt
        if key in ("CTRL_D", "CTRL_Z", "EOF"):
            raise EOFError
        if key in ("BACKSPACE", "DEL") and pos > 0:
            line = line[: pos - 1] + line[pos:]
            pos -= 1
            continue
        if key == "TAB":
            completions = complete(line, pos)
            if len(completions) == 1:
                line, pos = apply_completion(line, pos, completions[0])
            continue
        if len(key) == 1 and key >= " ":
            line = line[:pos] + key + line[pos:]
            pos += 1


