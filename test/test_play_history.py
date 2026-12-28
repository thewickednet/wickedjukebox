# type: ignore
# pylint: skip-file
"""
Every song that plays on a channel is written to the history, once.

The player in these tests behaves like MPD does for a channel: it plays its
files in the order it got them and drops each one when it is over. Time only
passes when a test says so.
"""

import logging
from contextlib import contextmanager
from math import floor
from random import Random
from unittest.mock import create_autospec, patch

import pytest

import wickedjukebox.channel as channel_module
from wickedjukebox.channel import Channel
from wickedjukebox.component.ipc import AbstractIPC, Command
from wickedjukebox.component.jingle import NullJingle
from wickedjukebox.component.player import NullPlayer
from wickedjukebox.component.random import AbstractRandom
from wickedjukebox.model.db.library import Song
from wickedjukebox.model.db.stats import ChannelStat, UserSongStat

TICK = 10
JINGLE = "/jingles/jingle.mp3"


class SimulatedPlayer(NullPlayer):
    def __init__(self, seconds):
        super().__init__(None, "test-channel")
        self.seconds = seconds  # how long each file plays
        self.files = []
        self.elapsed = 0.0
        self.started = False

    def enqueue(self, filename, is_jingle=False):
        self.files.append(filename)
        if is_jingle:
            self.songs_since_last_jingle = 0
        else:
            self.songs_since_last_jingle += 1

    def play(self):
        self.started = True

    def skip(self):
        self.files.pop(0)
        self.elapsed = 0.0

    def let_pass(self, seconds):
        if not self.is_playing:
            return
        self.elapsed += seconds
        while self.files and self.elapsed >= self.seconds[self.files[0]]:
            self.elapsed -= self.seconds[self.files.pop(0)]
        if not self.files:
            # Like MPD, it stops when it has nothing left.
            self.started = False
            self.elapsed = 0.0

    @property
    def unplayed(self):
        return list(self.files)

    @property
    def current_song(self):
        return self.files[0] if self.files else ""

    @property
    def remaining_seconds(self):
        return floor(sum(self.seconds[f] for f in self.files) - self.elapsed)

    @property
    def progress(self):
        return int(self.elapsed)

    @property
    def is_playing(self):
        return self.started and bool(self.files)

    @property
    def is_empty(self):
        return not self.files


class JingleAfterTwoSongs(NullJingle):
    def __init__(self):
        super().__init__(None, "test-channel")
        self.interval = 1

    def pick(self):
        return JINGLE


class Requests:
    """The songs people asked for, each with the id of who asked."""

    def __init__(self, *requests):
        self.requests = list(requests)
        self.last_dequeued_user_id = None

    def dequeue(self):
        if not self.requests:
            self.last_dequeued_user_id = None
            return ""
        filename, self.last_dequeued_user_id = self.requests.pop(0)
        return filename


class Jukebox:
    """A channel on a simulated player, and the songs it knows."""

    def __init__(self, dbsession, default_data, jingle_seconds=None, **parts):
        self.dbsession = dbsession
        self.default_data = default_data
        self.player = SimulatedPlayer({JINGLE: jingle_seconds})
        self.autoplay = create_autospec(AbstractRandom)
        self.autoplay.pick.side_effect = self._pick
        self.to_pick = []
        self.history_at_each_pick = []
        if jingle_seconds is not None:
            parts["jingle"] = JingleAfterTwoSongs()
        self.channel = self._channel(**parts)
        self.songs = []

    def _channel(self, **parts):
        return Channel(
            name=self.default_data["default_channel"].name,
            tick_interval_s=TICK,
            player=self.player,
            random=self.autoplay,
            **parts,
        )

    def restart(self):
        """A new channel process takes over the player as it is."""
        self.channel = self._channel()

    def song(self, name, seconds, autoplay=True):
        song = Song(localpath=f"/music/{name}.mp3")
        song.artist = self.default_data["default_artist"]
        song.title = name
        song.duration = seconds
        self.dbsession.add(song)
        self.dbsession.flush()
        self.player.seconds[song.localpath] = seconds
        self.songs.append(song)
        if autoplay:
            self.to_pick.append(song.localpath)
        return song

    def _pick(self):
        self.history_at_each_pick.append(self.plays())
        return self.to_pick.pop(0) if self.to_pick else ""

    def run(self, seconds, tick=TICK):
        @contextmanager
        def session():
            yield self.dbsession

        with patch.object(channel_module, "Session", session):
            for _ in range(seconds // tick):
                self.channel.tick()
                self.player.let_pass(tick)

    def _stat(self, song):
        return (
            self.dbsession.query(ChannelStat)
            .filter(ChannelStat.song_id == song.id)
            .one_or_none()
        )

    def plays(self):
        """How often the history says each song was played."""
        stats = [self._stat(song) for song in self.songs]
        return [(stat.played or 0) if stat else 0 for stat in stats]

    def skips(self):
        stats = [self._stat(song) for song in self.songs]
        return [(stat.skipped or 0) if stat else 0 for stat in stats]


def test_song_followed_by_a_long_jingle_is_recorded(dbsession, default_data):
    jukebox = Jukebox(dbsession, default_data, jingle_seconds=15)
    for name in ("one", "two", "three", "four"):
        jukebox.song(name, seconds=60)

    jukebox.run(seconds=400)

    assert jukebox.plays() == [1, 1, 1, 1]


def test_song_followed_by_a_short_jingle_is_recorded(dbsession, default_data):
    jukebox = Jukebox(dbsession, default_data, jingle_seconds=5)
    for name in ("one", "two", "three", "four"):
        jukebox.song(name, seconds=64)

    jukebox.run(seconds=400)

    assert jukebox.plays() == [1, 1, 1, 1]


def test_song_is_in_the_history_when_the_next_one_is_picked(
    dbsession, default_data
):
    """
    The picker reads the history to keep artists and albums apart, so a song
    has to be in it by the time the song after it is chosen.
    """
    jukebox = Jukebox(dbsession, default_data, jingle_seconds=15)
    for name in ("one", "two", "three", "four"):
        jukebox.song(name, seconds=60)

    jukebox.run(seconds=400)

    assert jukebox.history_at_each_pick[:5] == [
        [0, 0, 0, 0],
        [1, 0, 0, 0],
        [1, 1, 0, 0],
        [1, 1, 1, 0],
        [1, 1, 1, 1],
    ]


def test_song_shorter_than_a_tick_is_recorded(dbsession, default_data):
    jukebox = Jukebox(dbsession, default_data)
    jukebox.song("first", seconds=61)
    jukebox.song("short", seconds=6)
    jukebox.song("last", seconds=60)

    jukebox.run(seconds=200)

    assert jukebox.plays() == [1, 1, 1]


def test_song_is_recorded_when_a_tick_comes_late(dbsession, default_data):
    jukebox = Jukebox(dbsession, default_data)
    jukebox.song("one", seconds=100)
    jukebox.song("two", seconds=60)

    jukebox.run(seconds=80)
    jukebox.run(seconds=25, tick=25)  # "one" ends before the channel looks
    jukebox.run(seconds=100)

    assert jukebox.plays() == [1, 1]
    # ... and it was in the history when "two" was picked
    assert jukebox.history_at_each_pick[1] == [1, 0]


def test_song_played_twice_in_a_row_is_recorded_twice(dbsession, default_data):
    jukebox = Jukebox(dbsession, default_data)
    again = jukebox.song("again", seconds=60)
    jukebox.to_pick.append(again.localpath)

    jukebox.run(seconds=200)

    assert jukebox.plays() == [2]


@pytest.mark.parametrize("jingle_seconds", [None, 3, 10, 25, 50])
def test_every_song_is_recorded_once(dbsession, default_data, jingle_seconds):
    """Songs of all lengths, the shortest far shorter than a tick."""
    lengths = Random(jingle_seconds).sample(range(3, 300), 30)
    jukebox = Jukebox(dbsession, default_data, jingle_seconds=jingle_seconds)
    for number, seconds in enumerate(lengths):
        jukebox.song(f"song-{number}", seconds=seconds)

    jukebox.run(seconds=sum(lengths) + 15 * (jingle_seconds or 0) + 100)

    assert jukebox.plays() == [1] * 30


def test_jingle_is_not_reported_as_a_missing_song(
    dbsession, default_data, caplog
):
    jukebox = Jukebox(dbsession, default_data, jingle_seconds=15)
    for name in ("one", "two", "three", "four"):
        jukebox.song(name, seconds=60)

    with caplog.at_level(logging.WARNING, logger="wickedjukebox.channel"):
        jukebox.run(seconds=400)

    assert [record.getMessage() for record in caplog.records] == []


def test_requested_song_followed_by_a_jingle_is_credited_to_its_user(
    dbsession, default_data
):
    user = default_data["default_user"]
    jukebox = Jukebox(dbsession, default_data, jingle_seconds=15)
    first = jukebox.song("first", seconds=60, autoplay=False)
    second = jukebox.song("second", seconds=60, autoplay=False)
    jukebox.channel.queue = Requests(
        (first.localpath, user.id), (second.localpath, user.id)
    )

    jukebox.run(seconds=200)

    credited = dbsession.query(UserSongStat).filter_by(user_id=user.id).all()
    assert sorted(row.song_id for row in credited) == [first.id, second.id]


def test_skipped_song_is_not_recorded_as_played(dbsession, default_data):
    commands = {Command.SKIP: False}
    ipc = create_autospec(AbstractIPC)
    ipc.get.side_effect = commands.get
    ipc.set.side_effect = commands.__setitem__
    jukebox = Jukebox(dbsession, default_data, ipc=ipc)
    jukebox.song("skipped", seconds=300)
    jukebox.song("following", seconds=60)

    jukebox.run(seconds=20)
    commands[Command.SKIP] = True
    jukebox.run(seconds=100)

    assert jukebox.plays() == [0, 1]
    assert jukebox.skips() == [1, 0]


def test_song_that_was_playing_before_a_restart_is_recorded(
    dbsession, default_data
):
    jukebox = Jukebox(dbsession, default_data)
    jukebox.song("playing", seconds=60)
    jukebox.song("next", seconds=60)
    jukebox.run(seconds=30)

    jukebox.restart()
    jukebox.run(seconds=120)

    assert jukebox.plays() == [1, 1]


def test_music_goes_on_when_the_history_cannot_be_written(
    dbsession, default_data, caplog
):
    jukebox = Jukebox(dbsession, default_data)
    for name in ("one", "two", "three"):
        jukebox.song(name, seconds=64)
    jukebox.channel.name = "a channel the database does not know"

    with caplog.at_level(logging.ERROR, logger="wickedjukebox.channel"):
        jukebox.run(seconds=250)

    assert jukebox.to_pick == []  # every song was given to the player ...
    assert jukebox.player.files == []  # ... and played
    assert jukebox.plays() == [0, 0, 0]
    assert len(caplog.records) == 3  # each loss is reported, once
