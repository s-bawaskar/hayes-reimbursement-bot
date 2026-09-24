from hayes_bot.parsing import parse_employee_record, parse_employee_records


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


def test_parses_a_numbered_bold_list_with_one_record_per_line() -> None:
    text = (
        "1. **Character Name :** Ajay Vagh **Character ID :** 9282 "
        "**Phone Number :** 766-5584 **Rockstar License :** 3324abc "
        "**Discord :** 1190883954807541860\n"
        "2. **Character Name :** Akash Patil **Character ID :** 7084 "
        "**Phone Number :** 117-8996 **Rockstar License :** e4d0def "
        "**Discord :** 1132981620773769297"
    )

    records = parse_employee_records(text)

    assert records == [
        {
            "character_name": "Ajay Vagh",
            "character_id": "9282",
            "phone_number": "766-5584",
            "rockstar_license": "3324abc",
            "discord_id": "1190883954807541860",
        },
        {
            "character_name": "Akash Patil",
            "character_id": "7084",
            "phone_number": "117-8996",
            "rockstar_license": "e4d0def",
            "discord_id": "1132981620773769297",
        },
    ]


def test_parses_several_line_per_field_blocks() -> None:
    text = (
        "Character Name : Dmitri Sarkaar\nCharacter ID : 2501\n\n"
        "Character Name : Dino James\nCharacter ID : 1684\nRockstar License : a35e"
    )

    records = parse_employee_records(text)

    assert [record["character_name"] for record in records] == ["Dmitri Sarkaar", "Dino James"]
    assert records[1]["rockstar_license"] == "a35e"
