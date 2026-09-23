from hayes_bot.parsing import parse_employee_record


def test_parses_the_standard_pasted_block() -> None:
    text = (
        "Character Name : Dmitri Sarkaar\n"
        "Character ID : 2501\n"
        "Phone Number : 177-2962 \n"
        "Rockstar License : aea0c8f9deba3032636ab71b546cd2bac8d5c433\n"
        "Discord : 706477292737527829\n"
    )

    fields = parse_employee_record(text)

    assert fields == {
        "character_name": "Dmitri Sarkaar",
        "character_id": "2501",
        "phone_number": "177-2962",
        "rockstar_license": "aea0c8f9deba3032636ab71b546cd2bac8d5c433",
        "discord_id": "706477292737527829",
    }


def test_is_case_insensitive_and_tolerates_aliases() -> None:
    text = "name: Robin Mutneja\ncid: 4345\nphone: 555-0100\ndiscord id: 111"

    fields = parse_employee_record(text)

    assert fields["character_name"] == "Robin Mutneja"
    assert fields["character_id"] == "4345"
    assert fields["phone_number"] == "555-0100"
    assert fields["discord_id"] == "111"


def test_skips_unrecognized_lines_and_missing_fields() -> None:
    text = "Character Name : Solo Entry\nSome Other Field : whatever\nCharacter ID : 9001"

    fields = parse_employee_record(text)

    assert fields == {"character_name": "Solo Entry", "character_id": "9001"}


def test_empty_text_returns_an_empty_dict() -> None:
    assert parse_employee_record("") == {}
