"""Read and rewrite UTF-8 text files without altering their line endings.

Matching and rewriting stay on LF text so regex anchors (``$``, ``\\n``) and
YAML dumpers behave identically on LF and CRLF files. On write, the existing
file on disk is inspected so each line keeps its original ending:

- An all-LF file is written byte-for-byte as LF (fast path, no platform
  newline translation even on Windows).
- A file with one uniform line ending (such as CRLF or CR) writes every line
  break with that ending.
- A file with mixed line endings preserves line *i*'s ending when the line
  count did not change, and otherwise aligns lines with
  :class:`difflib.SequenceMatcher` (``autojunk=False``) so untouched lines keep
  their original endings and newly inserted lines take the dominant ending.
"""

from __future__ import annotations

import difflib
import os
import pathlib
import re
from collections import Counter

_LINE_RE = re.compile(r"([^\r\n]*)(\r\n|\r|\n)?")


def _split_lines(text: str) -> list[tuple[str, str]]:
    """Split ``text`` into ``(body, ending)`` pairs on ``\\r\\n``, ``\\r``, ``\\n`` only.

    Unlike :meth:`str.splitlines`, control characters such as ``\\f`` or
    ``\\u2028`` stay inside ``body`` to match Python's universal newline rules.
    """
    lines: list[tuple[str, str]] = []
    for match in _LINE_RE.finditer(text):
        if not match.group(0):
            break
        lines.append((match.group(1), match.group(2) or ""))
    return lines


def _dominant_ending(lines: list[tuple[str, str]]) -> str:
    """Most frequent non-empty line ending in ``lines`` (first seen breaks ties)."""
    counts = Counter(eol for _, eol in lines if eol)
    return counts.most_common(1)[0][0] if counts else "\n"


def _apply(body: str, new_eol: str, orig_eol: str, fallback: str) -> str:
    if not new_eol:
        return body
    return body + (orig_eol or fallback)


def restore_line_endings(original: str, updated: str) -> str:
    """Apply ``original``'s line endings to LF-normalised ``updated`` text."""
    if "\r" not in original and "\r" not in updated:
        return updated

    orig_lines = _split_lines(original)
    endings = {eol for _, eol in orig_lines if eol}
    if not endings:
        return updated

    new_lines = _split_lines(updated)
    if len(endings) == 1:
        eol = next(iter(endings))
        return "".join(body + (eol if new_eol else "") for body, new_eol in new_lines)

    fallback = _dominant_ending(orig_lines)
    if len(orig_lines) == len(new_lines):
        return "".join(
            _apply(new_body, new_eol, orig_eol, fallback)
            for (_, orig_eol), (new_body, new_eol) in zip(orig_lines, new_lines, strict=True)
        )

    orig_bodies = [body for body, _ in orig_lines]
    new_bodies = [body for body, _ in new_lines]
    matcher = difflib.SequenceMatcher(None, orig_bodies, new_bodies, autojunk=False)
    out: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2), strict=True):
                new_body, new_eol = new_lines[j]
                out.append(_apply(new_body, new_eol, orig_lines[i][1], fallback))
        elif tag == "replace":
            last_orig_eol = orig_lines[i2 - 1][1] if i2 > i1 else ""
            for k, j in enumerate(range(j1, j2)):
                new_body, new_eol = new_lines[j]
                orig_eol = orig_lines[i1 + k][1] if i1 + k < i2 else last_orig_eol
                out.append(_apply(new_body, new_eol, orig_eol, fallback))
        elif tag == "insert":
            for j in range(j1, j2):
                new_body, new_eol = new_lines[j]
                out.append(_apply(new_body, new_eol, fallback, fallback))
    return "".join(out)


def read_text(path: str | os.PathLike[str]) -> str:
    """Read UTF-8 text from ``path`` with line endings normalised to ``\\n``."""
    raw = pathlib.Path(path).read_bytes().decode("utf-8")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def write_text(path: str | os.PathLike[str], text: str) -> None:
    """Write UTF-8 ``text`` to ``path``, preserving any existing file's line endings."""
    p = pathlib.Path(path)
    try:
        existing = p.read_bytes().decode("utf-8", errors="replace")
    except FileNotFoundError:
        existing = None
    out = restore_line_endings(existing, text) if existing is not None else text
    p.write_bytes(out.encode("utf-8"))
