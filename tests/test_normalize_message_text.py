import pytest
from backend.support.adapters import normalize_message_text


def test_normalize_message_text_small_max_length():
    # Test truncation when max_length is 3 or less
    text = "Hello World"
    
    cleaned_3, _, truncated_3 = normalize_message_text(text, max_length=3)
    assert truncated_3 is True
    assert len(cleaned_3) <= 3

    cleaned_2, _, truncated_2 = normalize_message_text(text, max_length=2)
    assert truncated_2 is True
    assert len(cleaned_2) <= 2

    cleaned_0, _, truncated_0 = normalize_message_text(text, max_length=0)
    assert truncated_0 is True
    assert cleaned_0 == ""
