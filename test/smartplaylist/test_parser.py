import logging

import pytest

from wickedjukebox.smartplaylist.parser import (
    ParserSyntaxError,
    get_tokens,
    parse_query,
)


def test_plparser_short_operators():
    query = (
        '(genre = rock | genre = "Heavy Metal" or genre = Industrial) & '
        "title ~ wicked"
    )
    result = parse_query(query)
    assert result.sql == (
        "(genre.name = :dpl_0 OR "
        "genre.name = :dpl_1 OR "
        "genre.name = :dpl_2) "
        "AND song.title LIKE :dpl_3"
    )
    assert result.values == {
        "dpl_0": "rock",
        "dpl_1": "Heavy Metal",
        "dpl_2": "Industrial",
        "dpl_3": "wicked",
    }


def test_plparser_long_operators():
    query = (
        'artist is "Nine Inch Nails" or '
        'artist is "Black Sabbath" or '
        "artist is Clawfinger or "
        'album contains "Nativity in Black" '
        "or artist is Incubus"
    )
    result = parse_query(query)
    assert result.sql == (
        "artist.name = :dpl_0 OR "
        "artist.name = :dpl_1 OR "
        "artist.name = :dpl_2 OR "
        "album.name LIKE :dpl_3 OR "
        "artist.name = :dpl_4"
    )
    assert result.values == {
        "dpl_0": "Nine Inch Nails",
        "dpl_1": "Black Sabbath",
        "dpl_2": "Clawfinger",
        "dpl_3": "Nativity in Black",
        "dpl_4": "Incubus",
    }


def test_plparser_invalid_character(caplog):
    caplog.set_level(logging.DEBUG)
    query = 'artist ´is "Nine Inch Nails"'
    result = parse_query(query)
    messages = [record.getMessage() for record in caplog.records]
    assert "Skipping illegal character '´'" in messages


def test_plparser_song_title():
    query = 'title is "Nine Inch Nails"'
    result = parse_query(query)
    assert result.sql == "song.title = :dpl_0"
    assert result.values == {"dpl_0": "Nine Inch Nails"}


def test_plparser_star_is_the_wildcard():
    result = parse_query('album contains "Nativity*"')
    assert result.sql == "album.name LIKE :dpl_0"
    assert result.values == {"dpl_0": "Nativity%"}


def test_plparser_values_never_become_sql():
    """Whatever a value holds, it comes back as a value: the SQL only ever
    holds column names, operators and placeholders."""
    result = parse_query('artist = "x\\" or title = ") OR 1=1 -- "')
    assert result.sql == "artist.name = :dpl_0 OR song.title = :dpl_1"
    assert result.values == {"dpl_0": "x\\", "dpl_1": ") OR 1=1 -- "}


def test_plparser_syntax_error():
    query = "title is title"
    with pytest.raises(ParserSyntaxError) as exc:
        result = parse_query(query)
    exc.match("Syntax error.*title")


def test_tokenizer():
    query = 'title is "Nine Inch Nails"'
    result = [vars(token) for token in get_tokens(query)]
    for item in result:
        # The "lexer" item is an object and we don't know the exact instance at
        # time of testing. And we really only care about the other values.
        item.pop("lexer")
    expected = [
        {"lexpos": 0, "lineno": 1, "type": "FIELD", "value": "title"},
        {"lexpos": 6, "lineno": 1, "type": "EQUALS", "value": "is"},
        {"lexpos": 9, "lineno": 1, "type": "VALUE", "value": "Nine Inch Nails"},
    ]
    assert result == expected
