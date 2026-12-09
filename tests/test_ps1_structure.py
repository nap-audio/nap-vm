"""Structural check for every guest *.ps1: braces/parens balance outside strings and comments.

pwsh is not installed in CI, so this catches the unclosed-block class of error
(a Step pasted inside another Step) that would make the whole script unparsable.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = sorted(ROOT.glob("**/*.ps1"))
SCRIPTS = [p for p in SCRIPTS if ".venv" not in p.parts and "target" not in p.parts]
PAIRS = {"}": "{", ")": "(", "]": "["}


def unbalanced(text: str) -> str | None:
    """Return a description of the first imbalance, or None."""
    stack: list[tuple[str, int]] = []
    i, line, n = 0, 1, len(text)
    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
        elif c == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif c == "<" and text.startswith("<#", i):
            end = text.find("#>", i + 2)
            end = n if end < 0 else end + 2
            line += text.count("\n", i, end)
            i = end
            continue
        elif c in "@" and re.match(r"@['\"]\r?\n", text[i : i + 4]):
            q = text[i + 1]
            m = re.compile(rf"\n{q}@").search(text, i)
            end = n if not m else m.end()
            line += text.count("\n", i, end)
            i = end
            continue
        elif c in "'\"":
            i += 1
            while i < n:
                if c == '"' and text[i] == "`":
                    i += 2
                    continue
                if text[i] == c:
                    if i + 1 < n and text[i + 1] == c:  # doubled quote
                        i += 2
                        continue
                    break
                if text[i] == "\n":
                    line += 1
                i += 1
        elif c in "{([":
            stack.append((c, line))
        elif c in PAIRS:
            if not stack or stack[-1][0] != PAIRS[c]:
                return f"unexpected {c!r} at line {line}"
            stack.pop()
        i += 1
    return f"unclosed {stack[-1][0]!r} from line {stack[-1][1]}" if stack else None


def test_detector_catches_unclosed_block():
    assert unbalanced("Step 'a' {\n  Step 'b' {\n  }\n") is not None
    assert unbalanced("Step 'a' {\n  '}' # }\n}\n@'\n{\n'@\n") is None


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_ps1_balanced(path):
    assert unbalanced(path.read_text(encoding="utf-8-sig")) is None
