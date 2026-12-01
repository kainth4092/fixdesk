from backend.support.adapters import normalize_message_text

def test_normalize_message_text_small_max_length() -> None:
    cleaned, original, was_truncated = normalize_message_text("Hello world", max_length=3)
    assert cleaned == "..."
    assert len(cleaned) == 3
    assert was_truncated is True

    cleaned2, _, was_truncated2 = normalize_message_text("Hello world", max_length=2)
    assert cleaned2 == ".."
    assert len(cleaned2) == 2
    assert was_truncated2 is True
