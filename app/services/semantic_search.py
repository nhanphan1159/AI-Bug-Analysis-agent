from typing import Protocol


class EmbeddingSearch(Protocol):
    """Optional embedding scorer; the default implementation stays local."""

    def scores(self, query: str, documents: list[str]) -> list[float]: ...
