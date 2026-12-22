import unicodedata

from app.tools.code_search import search_keywords


def test_search_keywords_supports_english_identifiers_and_vietnamese():
    terms = search_keywords("Premium không cập nhật tiền bảo hiểm khi số tiền thay đổi")
    assert "premium" in terms
    assert "không" not in terms
    assert "bảo" in terms
    assert "hiểm" in terms
    assert "cập" in terms
    assert "ng" not in terms
    assert "kh" not in terms
    assert "is" not in search_keywords("premium is updated")


def test_search_keywords_normalizes_vietnamese_unicode():
    composed = search_keywords("tiền bảo hiểm")
    decomposed = search_keywords(unicodedata.normalize("NFD", "tiền bảo hiểm"))
    assert composed == decomposed


def test_search_keywords_adds_japanese_bigrams_and_preserves_identifiers():
    terms = search_keywords("合計金額を更新する updatePremium")
    assert "合計" in terms
    assert "計金" in terms
    assert "金額" in terms
    assert "updatepremium" in terms
    mixed_terms = search_keywords("updatePremiumを修正")\n    assert "updatepremium" in mixed_terms\n    assert "update" not in mixed_terms\n

def test_search_keywords_is_bounded():
    assert len(search_keywords(" ".join(f"identifier{i}" for i in range(200)))) <= 80
