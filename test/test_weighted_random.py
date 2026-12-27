# type: ignore
# pylint: skip-file
"""
Tests for the ``weighted_random`` autoplay component: its configuration and
what ``pick()`` hands to the channel.
"""

from configparser import ConfigParser
from contextlib import contextmanager
from datetime import datetime, timedelta
from os.path import abspath
from unittest.mock import patch

import pytest

import wickedjukebox.component as comp
import wickedjukebox.component.random as rnd
from wickedjukebox.component.random import WeightedRandom
from wickedjukebox.config import Config
from wickedjukebox.core.weightedpick import PickSettings
from wickedjukebox.exc import ConfigError
from wickedjukebox.model.db.library import Album, Artist, Song
from wickedjukebox.model.db.stats import ChannelStat

LONG_AGO = datetime.now() - timedelta(days=400)


def _config(text):
    config = Config()
    config.config = ConfigParser()
    config.config.read_string(text)
    return config


def _component(options=""):
    config = _config(f"""
        [channel:test-channel:autoplay]
        type = weighted_random
        {options}
        """)
    return comp.get_autoplay(config, "test-channel")


@contextmanager
def _session_cm(dbsession):
    yield dbsession


@pytest.fixture
def library(dbsession, default_data):
    """Two playable songs by different artists, both played long ago, and a
    component whose database session is the test session."""
    dbsession.flush()
    dbsession.execute("DELETE FROM user_song_standing")
    dbsession.execute("DELETE FROM song")
    songs = []
    for name in ("one", "two"):
        artist = Artist(name=f"artist-{name}")
        song = Song(localpath=f"music/{name}.mp3")
        song.artist = artist
        song.album = Album(name=name, artist=artist, path=f"/music/{name}")
        song.title = name
        song.duration = 300
        dbsession.add(song)
        dbsession.flush()
        stat = ChannelStat(
            song_id=song.id, channel_id=default_data["default_channel"].id
        )
        stat.lastPlayed = LONG_AGO
        dbsession.add(stat)
        songs.append(song)
    dbsession.flush()
    with patch.object(rnd, "Session", lambda: _session_cm(dbsession)):
        yield songs


# --- configuration ----------------------------------------------------------


def test_type_alone_is_enough():
    """Every option has a default, so switching a channel over only needs the
    ``type`` line."""
    component = _component()
    assert isinstance(component, WeightedRandom)
    assert component.settings == PickSettings()


def test_every_option_can_be_set():
    component = _component("""
        max_duration = 450
        pool_size = 300
        fresh_share = 0.2
        fresh_pool_size = 40
        song_recovery_days = 45.5
        artist_gap = 25
        album_gap = 35
        artist_cap = 80
        album_cap = 20
        love_boost = 0.4
        queued_boost = 0.1
        hate_factor = 0.05
        respect_user_switches = yes
        """)
    assert component.settings == PickSettings(
        max_duration=450,
        pool_size=300,
        fresh_share=0.2,
        fresh_pool_size=40,
        song_recovery_days=45.5,
        artist_gap=25,
        album_gap=35,
        artist_cap=80,
        album_cap=20,
        love_boost=0.4,
        queued_boost=0.1,
        hate_factor=0.05,
        respect_user_switches=True,
    )


@pytest.mark.parametrize(
    "word, expected",
    [
        ("true", True),
        ("True", True),
        ("yes", True),
        ("on", True),
        ("1", True),
        ("false", False),
        ("no", False),
        ("off", False),
        ("0", False),
    ],
)
def test_a_switch_understands_the_usual_words(word, expected):
    component = _component(f"respect_user_switches = {word}")
    assert component.settings.respect_user_switches is expected


def test_leftover_options_of_other_pickers_are_ignored():
    """A section that was switched over from smart_prefetch keeps working."""
    component = _component("""
        proofoflife_timeout = 120
        weight_last_played = 10
        candidate_pool_size = 0
        max_duration = 450
        """)
    assert component.settings == PickSettings(max_duration=450)


@pytest.mark.parametrize(
    "option",
    [
        "pool_size = many",
        "fresh_share = 1.5",
        "fresh_share = -0.1",
        "pool_size = 0",
        "max_duration = 0",
        "artist_gap = -1",
        "hate_factor = 0",
        "hate_factor = 2",
        "love_boost = -1",
        "song_recovery_days = -3",
        "respect_user_switches = maybe",
    ],
)
def test_a_value_that_makes_no_sense_stops_the_start(option):
    with pytest.raises(ConfigError) as error:
        _component(option)
    assert option.split(" = ")[0] in str(error.value)


# --- picking ----------------------------------------------------------------


def test_pick_gives_the_absolute_path_of_a_playable_song(library):
    component = _component()
    assert component.pick() in {abspath(song.localpath) for song in library}


def test_pick_does_not_hand_out_the_same_song_twice_in_a_row(library):
    """Nothing records a pick until its song ends, so the component itself
    must remember what it just handed out."""
    component = _component()
    for _ in range(10):
        first = component.pick()
        second = component.pick()
        assert first != second


def test_pick_falls_back_to_a_plain_random_song_when_the_weighting_fails(
    library,
):
    component = _component()
    with patch.object(rnd, "pick_song", side_effect=RuntimeError("boom")):
        picked = component.pick()
    assert picked in {abspath(song.localpath) for song in library}


def test_pick_falls_back_when_the_weighting_finds_nothing(library):
    component = _component()
    with patch.object(rnd, "pick_song", return_value=None):
        picked = component.pick()
    assert picked in {abspath(song.localpath) for song in library}


def test_pick_with_nothing_playable_gives_an_empty_name(
    dbsession, default_data
):
    dbsession.flush()
    dbsession.execute("DELETE FROM user_song_standing")
    dbsession.execute("DELETE FROM song")
    component = _component()
    with patch.object(rnd, "Session", lambda: _session_cm(dbsession)):
        assert component.pick() == ""


def test_pick_never_raises_when_the_database_is_gone():
    def broken_session():
        raise RuntimeError("database is gone")

    component = _component()
    with patch.object(rnd, "Session", broken_session):
        assert component.pick() == ""
