from hayes_bot.names import proper_name


def test_capitals_and_lowercase_become_first_last():
    assert proper_name("JOHN DOE") == "John Doe"
    assert proper_name("  john   doe ") == "John Doe"


def test_hyphen_and_apostrophe_parts_are_capitalised():
    assert proper_name("mary-JANE o'BRIEN") == "Mary-Jane O'Brien"
