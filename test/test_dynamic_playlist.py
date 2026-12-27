# type: ignore
# pylint: skip-file
"""
Tests for a channel's dynamic playlist as a filter on the songs the random
pickers may choose from (``DynamicPlaylist.apply_to``).
"""

import pytest
from sqlalchemy import not_

from wickedjukebox.model.db.library import Album, Artist, Song
from wickedjukebox.model.db.playback import DynamicPlaylist


@pytest.fixture
def library(dbsession, default_data):
    return Library(dbsession, default_data["default_channel"])


class Library:
    def __init__(self, session, channel):
        self.session = session
        self.channel = channel
        self._count = 0

    def song(self, artist, title, **columns):
        self._count += 1
        name = f"playlist-test-{self._count}"
        artist_row = Artist(name=artist)
        song = Song(localpath=f"/music/{name}.mp3")
        song.artist = artist_row
        song.album = Album(name=name, artist=artist_row, path=f"/music/{name}")
        song.title = title
        song.duration = 300
        for column, value in columns.items():
            setattr(song, column, value)
        self.session.add(song)
        self.session.flush()
        return song

    def playlist(self, query):
        playlist = DynamicPlaylist()
        playlist.channel_id = self.channel.id
        playlist.group_id = 1
        playlist.probability = 1.0
        playlist.query = query
        self.session.add(playlist)
        self.session.flush()

    def let_through(self):
        """Titles of the playable songs the channel's playlist lets through."""
        query = (
            self.session.query(Song.title)
            .select_from(Song)
            .filter(not_(Song.broken))
        )
        query = DynamicPlaylist.apply_to(query, self.channel.id)
        return sorted(row.title for row in query)


def test_playlist_keeps_only_matching_songs(library):
    library.song("Opeth", "Windowpane")
    library.song("Ulver", "Nowhere")
    library.playlist('artist is "Opeth"')
    assert library.let_through() == ["Windowpane"]


def test_playlist_value_cannot_rewrite_the_query(library):
    """A value ending in a backslash used to swallow its closing quote, so
    the next value was run as SQL: here it would let every song through,
    broken ones included."""
    library.song("Opeth", "Windowpane")
    library.song("Ulver", "Nowhere", broken=True)
    library.playlist('artist = "x\\" or title = ") OR 1=1 -- "')
    assert library.let_through() == []


def test_playlist_value_with_a_backslash_is_matched_as_written(library):
    library.song("AC\\DC", "Thunderstruck")
    library.playlist('artist is "AC\\DC"')
    assert library.let_through() == ["Thunderstruck"]


def test_playlist_value_with_a_colon_word_is_matched_as_written(library):
    library.song("Foo :bar", "Baz")
    library.playlist('artist is "Foo :bar"')
    assert library.let_through() == ["Baz"]
