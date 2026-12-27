# type: ignore
# pylint: skip-file
"""
Tests for the database side of the ``weighted_random`` picker: which songs
become candidates, what is known about them, and the pick as a whole.
"""

import random
from datetime import datetime, timedelta

import pytest

from wickedjukebox.core.weightedpick import (
    PickSettings,
    Play,
    annotate,
    load_fresh,
    load_pool,
    load_recent,
    pick_song,
)
from wickedjukebox.model.db.auth import Group, User
from wickedjukebox.model.db.library import (
    Album,
    Artist,
    Song,
    UserSongStanding,
)
from wickedjukebox.model.db.playback import Channel, DynamicPlaylist
from wickedjukebox.model.db.settings import Setting
from wickedjukebox.model.db.stats import ChannelStat, UserSongStat

NOW = datetime(2026, 12, 27, 20, 0, 0)
LONG_AGO = NOW - timedelta(days=400)
SETTINGS = PickSettings()


@pytest.fixture
def lib(dbsession, default_data):
    """Helpers bound to the test session; the default song is removed so each
    test builds exactly the library it talks about."""
    dbsession.flush()  # write the default data's pending rows first
    dbsession.execute("DELETE FROM user_song_standing")
    dbsession.execute("DELETE FROM song")
    dbsession.flush()
    return Library(dbsession, default_data)


class Library:
    def __init__(self, dbsession, default_data):
        self.session = dbsession
        self.channel = default_data["default_channel"]
        self.user = default_data["default_user"]
        self._artists = {}
        self._albums = {}
        self._count = 0

    def artist(self, name):
        if name not in self._artists:
            self._artists[name] = Artist(name=f"artist-{name}")
            self.session.add(self._artists[name])
            self.session.flush()
        return self._artists[name]

    def album(self, name, artist):
        if name not in self._albums:
            self._albums[name] = Album(
                name=f"album-{name}", artist=artist, path=f"/music/{name}"
            )
            self.session.add(self._albums[name])
            self.session.flush()
        return self._albums[name]

    def song(self, artist=None, album=None, played=None, **columns):
        """Add a song. *artist*/*album* default to a new one per song.
        *played*: when it last played on the default channel."""
        self._count += 1
        name = f"s{self._count}"
        artist_row = self.artist(artist or name)
        song = Song(localpath=f"/music/{name}.mp3")
        song.artist = artist_row
        song.album = self.album(album or name, artist_row)
        song.title = name
        song.duration = 300
        for column, value in columns.items():
            setattr(song, column, value)
        self.session.add(song)
        self.session.flush()
        if played is not None:
            self.play(song, played)
        return song

    def play(self, song, when, channel=None):
        stat = ChannelStat(
            song_id=song.id, channel_id=(channel or self.channel).id
        )
        stat.lastPlayed = when
        self.session.add(stat)
        self.session.flush()
        return stat

    def other_channel(self):
        channel = Channel("other-channel", "mpd")
        self.session.add(channel)
        self.session.flush()
        return channel

    def new_user(self, name):
        group = self.session.query(Group).first()
        user = User(name, group)
        user.cookie = name  # unique in the schema
        self.session.add(user)
        self.session.flush()
        return user

    def stand(self, user, song, standing):
        self.session.add(
            UserSongStanding(
                user_id=user.id, song_id=song.id, standing=standing
            )
        )
        self.session.flush()

    def switch(self, user, var, value, channel=None):
        """The old web site's per-user switch ("my loves affect random")."""
        setting = Setting()
        setting.var, setting.value, setting.user_id = var, value, user.id
        setting.channel_id = (channel or self.channel).id
        self.session.add(setting)
        self.session.flush()

    def playlist(self, query):
        """Give the default channel an active dynamic playlist."""
        playlist = DynamicPlaylist()
        playlist.channel_id = self.channel.id
        playlist.group_id, playlist.probability = 1, 1.0
        playlist.query = query
        self.session.add(playlist)
        self.session.flush()

    def request(self, user, song, when):
        self.session.add(
            UserSongStat(user_id=user.id, song_id=song.id, when=when)
        )
        self.session.flush()

    def pool(self, mood_range=None, settings=SETTINGS):
        return load_pool(
            self.session,
            self.channel.id,
            settings,
            mood_range,
            random.Random(1),
        )

    def fresh(self, mood_range=None):
        return load_fresh(self.session, self.channel.id, SETTINGS, mood_range)

    def pick(self, settings=SETTINGS, seed=1, pending=(), rng=None):
        return pick_song(
            self.session,
            self.channel.name,
            settings,
            rng or random.Random(seed),
            pending=pending,
            now=NOW,
        )


def _ids(candidates):
    return sorted(candidate.song_id for candidate in candidates)


# --- which songs are candidates ---------------------------------------------


def test_pool_holds_the_playable_songs(lib):
    good = lib.song()
    lib.song(broken=True)
    lib.song(exclude_from_random=True)
    lib.song(duration=SETTINGS.max_duration)
    assert _ids(lib.pool()) == [good.id]


def test_pool_candidates_carry_what_identifies_them(lib):
    song = lib.song(played=LONG_AGO)
    (candidate,) = lib.pool()
    assert candidate.localpath == song.localpath
    assert candidate.artist_id == song.artist_id
    assert candidate.album_id == song.album_id
    assert candidate.last_played == LONG_AGO


def test_pool_only_knows_plays_on_its_own_channel(lib):
    song = lib.song()
    lib.play(song, NOW, channel=lib.other_channel())
    (candidate,) = lib.pool()
    assert candidate.last_played is None


def test_pool_lists_a_song_once_when_it_played_on_two_channels(lib):
    song = lib.song(played=LONG_AGO)
    lib.play(song, NOW, channel=lib.other_channel())
    assert _ids(lib.pool()) == [song.id]


def test_pool_mood_window_keeps_matching_and_unscored_songs(lib):
    calm = lib.song(mood_score=20)
    lib.song(mood_score=80)
    unscored = lib.song(mood_score=None)
    assert _ids(lib.pool(mood_range=(0, 40))) == sorted([calm.id, unscored.id])


def test_pool_follows_the_channels_dynamic_playlist(lib):
    wanted = lib.song(artist="a")
    lib.song(artist="b")
    lib.playlist('artist is "artist-a"')
    assert _ids(lib.pool()) == [wanted.id]


def test_pool_is_capped_at_the_pool_size(lib):
    for _ in range(30):
        lib.song()
    assert len(lib.pool(settings=PickSettings(pool_size=25))) <= 25


def test_pool_draws_from_a_library_larger_than_the_pool(lib):
    """Random ids miss some rows; the pool must still be well filled."""
    for _ in range(120):
        lib.song()
    assert len(lib.pool(settings=PickSettings(pool_size=60))) >= 20


# --- new music --------------------------------------------------------------


def test_fresh_are_the_songs_never_played_on_this_channel(lib):
    never = lib.song()
    lib.song(played=LONG_AGO)
    elsewhere = lib.song()
    lib.play(elsewhere, NOW, channel=lib.other_channel())
    assert _ids(lib.fresh()) == sorted([never.id, elsewhere.id])


def test_fresh_follows_the_same_rules_as_the_pool(lib):
    lib.song(broken=True)
    lib.song(exclude_from_random=True)
    lib.song(duration=SETTINGS.max_duration)
    lib.song(mood_score=80)
    calm = lib.song(mood_score=20)
    assert _ids(lib.fresh(mood_range=(0, 40))) == [calm.id]


# --- what played lately -----------------------------------------------------


def test_recent_plays_are_newest_first(lib):
    older = lib.song(played=NOW - timedelta(minutes=8))
    newer = lib.song(played=NOW - timedelta(minutes=4))
    lib.song()  # never played
    recent = load_recent(lib.session, lib.channel.id, 10)
    assert [play.song_id for play in recent] == [newer.id, older.id]
    assert recent[0] == Play(
        newer.id, newer.artist_id, newer.album_id, NOW - timedelta(minutes=4)
    )


def test_recent_plays_are_limited_and_per_channel(lib):
    for minutes in range(5):
        lib.song(played=NOW - timedelta(minutes=minutes))
    elsewhere = lib.song()
    lib.play(elsewhere, NOW, channel=lib.other_channel())
    recent = load_recent(lib.session, lib.channel.id, 3)
    assert len(recent) == 3
    assert elsewhere.id not in [play.song_id for play in recent]


# --- what is known about a candidate ----------------------------------------


def test_annotate_counts_the_songs_of_artist_and_album(lib):
    lib.song(artist="big", album="box")
    lib.song(artist="big", album="box")
    lib.song(artist="big", album="single")
    lib.song(artist="small", album="ep")
    pool = lib.pool()
    annotate(lib.session, pool)
    counts = sorted((c.artist_songs, c.album_songs) for c in pool)
    assert counts == [(1, 1), (3, 1), (3, 2), (3, 2)]


def test_annotate_counts_loves_and_hates(lib):
    song = lib.song()
    lib.stand(lib.user, song, "love")
    lib.stand(lib.new_user("second"), song, "love")
    lib.stand(lib.new_user("third"), song, "hate")
    (candidate,) = lib.pool()
    annotate(lib.session, [candidate])
    assert (candidate.loves, candidate.hates) == (2, 1)


def _loved_and_hated_with_switches_off(lib, channel=None):
    song = lib.song()
    lover, hater = lib.new_user("lover"), lib.new_user("hater")
    lib.stand(lover, song, "love")
    lib.stand(hater, song, "hate")
    lib.switch(lover, "loves_affect_random", "0", channel)
    lib.switch(hater, "hates_affect_random", "0", channel)
    (candidate,) = lib.pool()
    return candidate


def test_annotate_counts_everyone_whatever_the_old_switch_says(lib):
    """The old web site had a per-user switch "my loves/hates affect random".
    No page can change it any more and on the live database it is off for
    almost everybody, so by default it is not looked at."""
    candidate = _loved_and_hated_with_switches_off(lib)
    annotate(lib.session, [candidate])
    assert (candidate.loves, candidate.hates) == (1, 1)


def test_annotate_can_leave_out_people_whose_switch_is_off(lib):
    candidate = _loved_and_hated_with_switches_off(lib)
    annotate(lib.session, [candidate], switches_of_channel=lib.channel.id)
    assert (candidate.loves, candidate.hates) == (0, 0)


def test_annotate_switch_on_or_missing_counts(lib):
    song = lib.song()
    switched_on = lib.new_user("switched-on")
    lib.stand(switched_on, song, "love")
    lib.switch(switched_on, "loves_affect_random", "1")
    lib.stand(lib.new_user("no-switch"), song, "love")
    (candidate,) = lib.pool()
    annotate(lib.session, [candidate], switches_of_channel=lib.channel.id)
    assert candidate.loves == 2


def test_annotate_switches_belong_to_one_channel(lib):
    """The old site stored the switch per channel: one that is off elsewhere
    says nothing about this channel."""
    candidate = _loved_and_hated_with_switches_off(lib, lib.other_channel())
    annotate(lib.session, [candidate], switches_of_channel=lib.channel.id)
    assert (candidate.loves, candidate.hates) == (1, 1)


def _share_of_the_hated_song(lib, settings):
    hated = lib.song(played=LONG_AGO)
    lib.song(played=LONG_AGO)
    hater = lib.new_user("hater")
    lib.stand(hater, hated, "hate")
    lib.switch(hater, "hates_affect_random", "0")
    picks = [lib.pick(settings, seed=seed).song_id for seed in range(150)]
    return picks.count(hated.id) / len(picks)


def test_pick_counts_everyone_by_default(lib):
    settings = PickSettings(fresh_share=0.0, artist_gap=0, album_gap=0)
    assert _share_of_the_hated_song(lib, settings) < 0.2  # 0.1 / 1.1


def test_pick_can_respect_the_old_switches(lib):
    settings = PickSettings(
        fresh_share=0.0, artist_gap=0, album_gap=0, respect_user_switches=True
    )
    assert 0.35 < _share_of_the_hated_song(lib, settings) < 0.65


def test_annotate_counts_people_who_queued_the_song_not_plays(lib):
    song = lib.song()
    other = lib.new_user("second")
    lib.request(lib.user, song, NOW - timedelta(days=3))
    lib.request(lib.user, song, NOW - timedelta(days=2))
    lib.request(other, song, NOW - timedelta(days=1))
    (candidate,) = lib.pool()
    annotate(lib.session, [candidate])
    assert candidate.requesters == 2


def test_annotate_untouched_song_keeps_the_neutral_values(lib):
    lib.song()
    (candidate,) = lib.pool()
    annotate(lib.session, [candidate])
    assert (candidate.loves, candidate.hates, candidate.requesters) == (0, 0, 0)


# --- the pick as a whole ----------------------------------------------------


def test_pick_returns_a_playable_song(lib):
    song = lib.song(played=LONG_AGO)
    assert lib.pick().song_id == song.id


def test_pick_unknown_channel_gives_nothing(lib):
    lib.song()
    picked = pick_song(
        lib.session, "no-such-channel", SETTINGS, random.Random(1), now=NOW
    )
    assert picked is None


def test_pick_empty_library_gives_nothing(lib):
    assert lib.pick() is None


def test_pick_mood_window_is_honoured(lib):
    calm = lib.song(mood_score=20, played=LONG_AGO)
    lib.song(mood_score=80, played=LONG_AGO)
    lib.channel.mood_low, lib.channel.mood_high = 0, 40
    lib.session.flush()
    assert {lib.pick(seed=seed).song_id for seed in range(20)} == {calm.id}


def test_pick_is_never_silent_when_the_mood_window_matches_nothing(lib):
    song = lib.song(mood_score=80, played=LONG_AGO)
    lib.channel.mood_low, lib.channel.mood_high = 0, 10
    lib.session.flush()
    assert lib.pick().song_id == song.id


def test_pick_new_songs_do_not_take_over(lib):
    """The complaint that started this: after an upload, the old picker played
    nothing but the new songs. Here they get their share and no more."""
    new_ids = {lib.song().id for _ in range(10)}
    for _ in range(200):
        lib.song(played=LONG_AGO)
    rng = random.Random(7)
    pending, picks = [], []
    for _ in range(40):
        picked = lib.pick(pending=pending, rng=rng)
        picks.append(picked.song_id)
        pending.insert(
            0, Play(picked.song_id, picked.artist_id, picked.album_id, NOW)
        )
    new_picks = sum(1 for song_id in picks if song_id in new_ids)
    assert 1 <= new_picks <= 15  # ~15% + their share of the pool: about 8
    assert len(set(picks)) == len(picks)  # and no repeats along the way


def test_pick_fresh_share_one_plays_the_new_songs_first(lib):
    new = lib.song()
    for _ in range(5):
        lib.song(played=LONG_AGO)
    settings = PickSettings(fresh_share=1.0)
    picks = {
        lib.pick(settings=settings, seed=seed).song_id for seed in range(20)
    }
    assert picks == {new.id}


def test_pick_fresh_share_zero_gives_new_songs_no_extra_turn(lib):
    new = lib.song()
    old = lib.song(played=LONG_AGO)
    # spacing off: with only two songs the old one is "the last artist heard"
    settings = PickSettings(fresh_share=0.0, artist_gap=0, album_gap=0)
    picks = [
        lib.pick(settings=settings, seed=seed).song_id for seed in range(60)
    ]
    assert 15 <= picks.count(new.id) <= 45  # an even split with the old song
    assert old.id in picks


def test_pick_new_song_waits_while_its_artist_is_in_the_gap(lib):
    """A newly uploaded album must not come back every few songs just because
    it is new: its turn is skipped while the artist is still in the gap."""
    just_played = lib.song(artist="new-band", played=NOW)
    lib.song(artist="new-band")  # the rest of the new album
    old = lib.song(played=LONG_AGO)
    settings = PickSettings(fresh_share=1.0)
    picks = {
        lib.pick(settings=settings, seed=seed).song_id for seed in range(20)
    }
    assert picks == {old.id}
    assert just_played.id not in picks


@pytest.mark.parametrize(
    "settings",
    [
        PickSettings(fresh_share=1.0),
        # Without spacing nothing but the picker's own memory keeps it out.
        PickSettings(fresh_share=1.0, artist_gap=0, album_gap=0),
    ],
    ids=["default spacing", "spacing off"],
)
def test_pick_pending_song_counts_as_just_played(lib, settings):
    """A pick that was handed out but is not in the play statistics yet (it is
    still playing) must not be picked again, and is not "new" any more."""
    handed_out = lib.song()
    other = lib.song(played=LONG_AGO)
    pending = [
        Play(handed_out.id, handed_out.artist_id, handed_out.album_id, NOW)
    ]
    picks = {
        lib.pick(settings=settings, seed=seed, pending=pending).song_id
        for seed in range(20)
    }
    assert picks == {other.id}


def test_pick_single_song_library_keeps_playing(lib):
    only = lib.song(played=NOW)
    pending = [Play(only.id, only.artist_id, only.album_id, NOW)]
    assert lib.pick(pending=pending).song_id == only.id
