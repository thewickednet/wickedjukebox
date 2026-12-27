# type: ignore
# pylint: skip-file
"""
Tests for the weighting rules of the ``weighted_random`` picker. These need no
database: they feed candidates straight into the weighting functions.
"""

import math
import random
from datetime import datetime, timedelta

import pytest

from wickedjukebox.core.weightedpick import (
    Candidate,
    PickSettings,
    Play,
    choose,
    crowd_factor,
    recency_factor,
    size_factor,
    spacing_factor,
)

NOW = datetime(2026, 12, 27, 20, 0, 0)
SETTINGS = PickSettings()


def _candidate(song_id, artist_id=None, album_id=None, **kwargs):
    return Candidate(
        song_id=song_id,
        localpath=f"/music/{song_id}.mp3",
        artist_id=artist_id if artist_id is not None else song_id,
        album_id=album_id if album_id is not None else song_id,
        **kwargs,
    )


def _play(song_id, artist_id=None, album_id=None, minutes_ago=0):
    return Play(
        song_id=song_id,
        artist_id=artist_id if artist_id is not None else song_id,
        album_id=album_id if album_id is not None else song_id,
        played_at=NOW - timedelta(minutes=minutes_ago),
    )


def _share(candidates, recent, wanted_id, draws=4000, settings=SETTINGS):
    """How often *wanted_id* wins, over many draws with a fixed seed."""
    rng = random.Random(20261227)
    hits = sum(
        choose(candidates, recent, NOW, settings, rng).song_id == wanted_id
        for _ in range(draws)
    )
    return hits / draws


# --- recency ----------------------------------------------------------------


def test_recency_never_played_is_not_reduced():
    assert recency_factor(None, NOW, 30) == 1.0


def test_recency_just_played_is_zero():
    assert recency_factor(NOW, NOW, 30) == 0.0


def test_recency_recovers_over_the_configured_days():
    after_30_days = recency_factor(NOW - timedelta(days=30), NOW, 30)
    assert after_30_days == pytest.approx(1 - 1 / math.e)
    assert recency_factor(NOW - timedelta(days=365), NOW, 30) > 0.99


def test_recency_stays_low_in_the_first_days():
    """A dry run on a real library replayed songs within days. The return has
    to start slowly: days after a play the song is practically out."""
    assert recency_factor(NOW - timedelta(days=2), NOW, 30) < 0.005
    assert recency_factor(NOW - timedelta(days=7), NOW, 30) < 0.06


def test_recency_is_practically_over_after_twice_the_configured_days():
    assert recency_factor(NOW - timedelta(days=60), NOW, 30) > 0.98


def test_recency_tells_plays_of_a_moment_ago_apart():
    """In a library of two songs both were "just played". The earlier one must
    still weigh more, or the same song can play twice in a row."""
    earlier = recency_factor(NOW - timedelta(milliseconds=2), NOW, 30)
    later = recency_factor(NOW - timedelta(milliseconds=1), NOW, 30)
    assert earlier > later > 0


def test_recency_grows_with_time():
    values = [
        recency_factor(NOW - timedelta(days=days), NOW, 30)
        for days in (0, 1, 7, 30, 90)
    ]
    assert values == sorted(values)
    assert len(set(values)) == len(values)


def test_recency_play_in_the_future_counts_as_just_played():
    """A clock that jumped back must not turn into a bonus."""
    assert recency_factor(NOW + timedelta(hours=1), NOW, 30) == 0.0


# --- spacing ----------------------------------------------------------------


def test_spacing_not_heard_recently_is_not_reduced():
    assert spacing_factor(None, 40) == 1.0


def test_spacing_just_heard_is_zero():
    assert spacing_factor(0, 40) == 0.0


def test_spacing_recovers_at_the_gap():
    assert spacing_factor(20, 40) == pytest.approx(0.25)
    assert spacing_factor(40, 40) == 1.0
    assert spacing_factor(400, 40) == 1.0


def test_spacing_gap_zero_turns_the_rule_off():
    assert spacing_factor(0, 0) == 1.0


# --- catalogue size ---------------------------------------------------------


def test_size_up_to_the_cap_is_not_reduced():
    assert size_factor(1, 100) == 1.0
    assert size_factor(100, 100) == 1.0


def test_size_above_the_cap_is_damped_by_the_square_root():
    assert size_factor(400, 100) == pytest.approx(0.5)


def test_size_cap_zero_turns_the_rule_off():
    assert size_factor(5000, 0) == 1.0


# --- loves, hates and requests ----------------------------------------------


def test_crowd_untouched_song_is_neutral():
    assert crowd_factor(0, 0, 0, SETTINGS) == 1.0


def test_crowd_loves_boost_up_to_three():
    assert crowd_factor(1, 0, 0, SETTINGS) == pytest.approx(1.5)
    assert crowd_factor(3, 0, 0, SETTINGS) == pytest.approx(2.5)
    assert crowd_factor(9, 0, 0, SETTINGS) == pytest.approx(2.5)


def test_crowd_requests_boost_up_to_two_people():
    assert crowd_factor(0, 0, 1, SETTINGS) == pytest.approx(1.25)
    assert crowd_factor(0, 0, 7, SETTINGS) == pytest.approx(1.5)


def test_crowd_more_hates_than_loves_is_strongly_reduced():
    assert crowd_factor(0, 1, 0, SETTINGS) == pytest.approx(0.1)
    assert crowd_factor(1, 3, 5, SETTINGS) == pytest.approx(0.01)
    assert crowd_factor(0, 9, 0, SETTINGS) == pytest.approx(0.01)


def test_crowd_love_and_hate_cancel_out():
    assert crowd_factor(2, 2, 0, SETTINGS) == 1.0


# --- choosing ---------------------------------------------------------------


def test_choose_nothing_to_choose_from():
    assert choose([], [], NOW, SETTINGS, random.Random(1)) is None


def test_choose_never_repeats_a_recent_song_when_there_is_another():
    candidates = [_candidate(1), _candidate(2)]
    recent = [_play(1, minutes_ago=300)]
    assert _share(candidates, recent, 2, draws=300) == 1.0


def test_choose_never_repeats_the_last_song_even_with_spacing_off():
    settings = PickSettings(artist_gap=0, album_gap=0)
    candidates = [_candidate(1, last_played=NOW), _candidate(2)]
    recent = [_play(1)]
    assert _share(candidates, recent, 2, draws=300, settings=settings) == 1.0


def test_choose_never_follows_an_artist_with_the_same_artist():
    candidates = [_candidate(1, artist_id=7), _candidate(2, artist_id=8)]
    recent = [_play(99, artist_id=7)]
    assert _share(candidates, recent, 2, draws=300) == 1.0


def test_choose_never_follows_an_album_with_the_same_album():
    """Soundtracks: same album, different artists."""
    candidates = [
        _candidate(1, artist_id=7, album_id=50),
        _candidate(2, artist_id=8, album_id=51),
    ]
    recent = [_play(99, artist_id=9, album_id=50)]
    assert _share(candidates, recent, 2, draws=300) == 1.0


def test_choose_artist_comes_back_gradually():
    """Half the gap later the artist is back at a quarter of the weight."""
    candidates = [_candidate(1, artist_id=7), _candidate(2, artist_id=8)]
    recent = [_play(100 + i, minutes_ago=4 * i) for i in range(20)]
    recent.append(_play(99, artist_id=7, minutes_ago=80))
    share = _share(candidates, recent, 1)
    assert 0.15 < share < 0.25  # 0.25 / 1.25 = 0.2


def test_choose_prefers_songs_that_were_not_played_for_long():
    candidates = [
        _candidate(1, last_played=NOW - timedelta(hours=6)),
        _candidate(2, last_played=NOW - timedelta(days=400)),
    ]
    assert _share(candidates, [], 2) > 0.98


def test_choose_never_played_is_only_as_good_as_long_idle():
    """The old picker let never-played songs always win."""
    candidates = [
        _candidate(1, last_played=None),
        _candidate(2, last_played=NOW - timedelta(days=400)),
    ]
    assert 0.45 < _share(candidates, [], 1) < 0.55


def test_choose_loved_songs_come_up_more_often():
    candidates = [_candidate(1, loves=1), _candidate(2)]
    assert 0.55 < _share(candidates, [], 1) < 0.65  # 1.5 / 2.5 = 0.6


def test_choose_hated_songs_come_up_rarely():
    candidates = [_candidate(1, hates=1), _candidate(2)]
    assert 0.05 < _share(candidates, [], 1) < 0.13  # 0.1 / 1.1 = 0.09


def test_choose_huge_catalogues_are_damped():
    candidates = [_candidate(1, artist_songs=400), _candidate(2)]
    assert 0.29 < _share(candidates, [], 1) < 0.38  # 0.5 / 1.5 = 0.33


def test_choose_huge_albums_are_damped():
    candidates = [_candidate(1, album_songs=120), _candidate(2)]
    assert 0.29 < _share(candidates, [], 1) < 0.38  # sqrt(30/120) = 0.5


def test_choose_is_never_silent_when_every_weight_is_zero():
    candidates = [_candidate(1), _candidate(2)]
    recent = [_play(1), _play(2, minutes_ago=4)]
    picked = choose(candidates, recent, NOW, SETTINGS, random.Random(1))
    assert picked in candidates


def test_choose_drops_spacing_first_and_keeps_the_other_rules():
    """Only the just-played artist is on offer: spacing can't hold, but a
    hated song must still lose against a neutral one."""
    candidates = [
        _candidate(1, artist_id=7, hates=1),
        _candidate(2, artist_id=7),
    ]
    recent = [_play(99, artist_id=7)]
    assert _share(candidates, recent, 2) > 0.85  # 1 / 1.1 = 0.91


def test_choose_same_seed_same_choice():
    candidates = [_candidate(i) for i in range(1, 50)]
    first = choose(candidates, [], NOW, SETTINGS, random.Random(5))
    second = choose(candidates, [], NOW, SETTINGS, random.Random(5))
    assert first is second


# --- strict spacing (used for the new-music share) --------------------------


def test_choose_strict_skips_everything_the_spacing_rules_touch():
    """Artist 7 played five songs ago: still inside the gap, so in strict
    mode it has no chance at all (normally it would have a small one)."""
    candidates = [_candidate(1, artist_id=7), _candidate(2, artist_id=8)]
    recent = [_play(100 + i, minutes_ago=4 * i) for i in range(5)]
    recent.append(_play(99, artist_id=7, minutes_ago=20))
    rng = random.Random(3)
    picks = {
        choose(candidates, recent, NOW, SETTINGS, rng, strict=True).song_id
        for _ in range(300)
    }
    assert picks == {2}


def test_choose_strict_gives_nothing_rather_than_break_the_spacing():
    candidates = [_candidate(1, artist_id=7)]
    recent = [_play(99, artist_id=7, minutes_ago=20)]
    rng = random.Random(3)
    assert choose(candidates, recent, NOW, SETTINGS, rng, strict=True) is None
    assert choose(candidates, recent, NOW, SETTINGS, rng) is candidates[0]
