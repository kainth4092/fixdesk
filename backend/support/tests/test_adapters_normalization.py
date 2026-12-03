from backend.support.adapters import normalize_message_text

def test_normalize_message_text_small_max_length():
    # When max_length is 3 or less, negative or zero slice indices can occur or result in unexpected truncation behavior.
    cleaned, original, was_truncated = normalize_message_text("Hello World", max_length=3)
    assert was_truncated is True
    assert len(cleaned) == 3
    assert cleaned == "Hel"

    cleaned2, _, was_truncated2 = normalize_message_text("Hello World", max_length=0)
    assert was_truncated2 is True
    assert cleaned2 == ""
