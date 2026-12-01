from backend.support.adapters import normalize_message_text

def test_normalize_message_text_small_max_length():
    cleaned, original, was_truncated = normalize_message_text("hello world", max_length=3)
    assert was_truncated is True
    assert len(cleaned) == 3
    assert cleaned == "hel"

    cleaned2, _, was_truncated2 = normalize_message_text("hello world", max_length=1)
    assert was_truncated2 is True
    assert len(cleaned2) == 1
    assert cleaned2 == "h"

    cleaned3, _, was_truncated3 = normalize_message_text("hello world", max_length=0)
    assert was_truncated3 is True
    assert cleaned3 == ""
