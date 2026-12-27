# type: ignore
# pylint: skip-file
"""
A skip must be counted for the song that was skipped.
"""

from contextlib import contextmanager
from unittest.mock import create_autospec, patch

import wickedjukebox.channel as channel_module
from wickedjukebox.channel import Channel
from wickedjukebox.component.ipc import AbstractIPC, Command
from wickedjukebox.component.player import NullPlayer
from wickedjukebox.component.random import AbstractRandom
from wickedjukebox.model.db.library import Song
from wickedjukebox.model.db.stats import ChannelStat


class FakePlayer(NullPlayer):
    """Behaves like MPD in the one way that matters here: after ``skip()``
    the *next* song is the current one."""

    songs_since_last_jingle = 0
    remaining_seconds = 99
    progress = 0
    is_playing = True
    is_empty = False

    def __init__(self, playlist):
        super().__init__(None, "test-channel")
        self.playlist = list(playlist)

    @property
    def current_song(self):
        return self.playlist[0] if self.playlist else ""

    def enqueue(self, filename, is_jingle=False):
        self.playlist.append(filename)

    def skip(self):
        self.playlist.pop(0)


@contextmanager
def _session_cm(dbsession):
    yield dbsession


def _skips(dbsession, song):
    stat = (
        dbsession.query(ChannelStat)
        .filter(ChannelStat.song_id == song.id)
        .one_or_none()
    )
    return (stat.skipped or 0) if stat else 0


def test_skip_is_counted_for_the_song_that_was_playing(dbsession, default_data):
    playing = default_data["default_song"]
    following = Song(localpath="following.mp3")
    following.artist = default_data["default_artist"]
    following.title = "following"
    following.duration = 300
    dbsession.add(following)
    dbsession.flush()

    ipc = create_autospec(AbstractIPC)
    ipc.get.side_effect = {Command.SKIP: 1}.get
    autoplay = create_autospec(AbstractRandom)
    autoplay.pick.return_value = following.localpath
    channel = Channel(
        name=default_data["default_channel"].name,
        player=FakePlayer([playing.localpath]),
        ipc=ipc,
        random=autoplay,
    )

    with patch.object(
        channel_module, "Session", lambda: _session_cm(dbsession)
    ):
        channel.tick()

    assert _skips(dbsession, playing) == 1
    assert _skips(dbsession, following) == 0
