import re
from pathlib import Path

from app.schemas.bug_report import SourceSnippet


STOP_WORDS = {
    "the", "and", "for", "this", "that", "with", "from", "when", "then",
    "does", "not", "are", "was", "bug", "should", "after", "before", "into",
}


def search_keywords(text: str) -> list[str]:
    return list(dict.fromkeys(
        word.lower()
        for word in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{2,63}", text)
        if word.lower() not in STOP_WORDS
    ))[:80]


def matched_snippet(
    path: Path, relative: str, keywords: list[str], max_chars: int, max_bytes: int
) -> tuple[int, SourceSnippet] | None:
    if path.stat().st_size > max_bytes:
        return None
    raw = path.read_bytes()
    if len(raw) > max_bytes:
        return None
    content = raw.decode("utf-8")
    lines = content.splitlines(keepends=True)
    if not lines:
        return None
    scores = [sum(word in line.lower() for word in keywords) for line in lines]
    path_score = sum(word in relative.lower() for word in keywords)
    score = sum(word in content.lower() for word in keywords) + path_score * 2
    if not score:
        return None
    best = max(range(len(lines)), key=scores.__getitem__)
    start = max(0, best - 8)
    # Very long/minified lines cannot provide a whole-line citation.
    while start < best and sum(len(line) for line in lines[start:best + 1]) > max_chars:
        start += 1
    selected = []
    size = 0
    for line in lines[start:]:
        if size + len(line) > max_chars:
            break
        selected.append(line)
        size += len(line)
    if not selected:
        return None
    return score, SourceSnippet(
        path=relative, start_line=start + 1,
        end_line=start + len(selected), content="".join(selected),
    )
