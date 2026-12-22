import re
import unicodedata
from pathlib import Path

from app.schemas.bug_report import SourceSnippet


STOP_WORDS = {
    "the", "and", "for", "this", "that", "with", "from", "when", "then",
    "does", "not", "are", "was", "is", "bug", "should", "after", "before", "into",
    "va", "la", "cua", "cho", "voi", "trong", "tren", "duoi", "mot", "nhung",
    "cac", "khi", "thi", "da", "se", "duoc", "khong", "nay", "do", "tu",
    "và", "là", "của", "cho", "với", "trong", "trên", "dưới", "một",
    "những", "các", "khi", "thì", "đã", "sẽ", "được", "không", "này",
    "đó", "từ", "ở", "tại", "về", "đang", "bị", "có", "nếu", "thì",
}


def _is_cjk(token: str) -> bool:
    return any(
        0x3400 <= ord(char) <= 0x9FFF
        or 0xF900 <= ord(char) <= 0xFAFF
        or 0x3040 <= ord(char) <= 0x30FF
        for char in token
    )


def search_keywords(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFC", text)
    # One Unicode-aware tokenization pass; CJK words are handled as bigrams below.
    words = re.findall(r"[^\\W\\d_][\\w]{1,63}", normalized, flags=re.UNICODE)
    terms = [
        word.casefold()
        for word in words
        if not _is_cjk(word)
    ]
    for run in re.findall(r"[\\u3040-\\u30ff\\u3400-\\u4dbf\\u4e00-\\u9fff]+", normalized):
        terms.extend(run[index:index + 2] for index in range(max(0, len(run) - 1)))
        if len(run) == 1:
            terms.append(run)
    return list(dict.fromkeys(
        term for term in terms
        if term.casefold() not in STOP_WORDS and len(term) >= 2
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
