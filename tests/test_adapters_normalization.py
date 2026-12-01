from backend.support.adapters import normalize_message_text

def test_normalize_message_text_small_max_length():
    cleaned, original, was_truncated = normalize_message_text("Hello World", max_length=3)
    assert len(cleaned) <= 3
    assert cleaned == "Hel"
    assert was_truncated is True

    cleaned_zero, _, was_truncated_zero = normalize_message_text("Hello World", max_length=0)
    assert cleaned_zero == ""
    assert was_truncated_zero is True

    cleaned_one, _, was_truncated_one = normalize_message_text("Hello World", max_length=1)
    assert cleaned_one == "H"
    assert was_truncated_one is True

    cleaned_two, _, was_truncated_two = normalize_message_text("Hello World", max_length=2)
    assert cleaned_two == "He"
    assert was_truncated_two is True

    cleaned2, _, was_truncated2 = normalize_message_text("Hi", max_length=5)
    assert cleaned2 == "Hi"
    assert was_truncated2 is False
