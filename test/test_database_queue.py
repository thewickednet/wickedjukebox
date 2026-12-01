# type: ignore
# pylint: disable=redefined-outer-name
"""
Tests for taking songs from the queue while djukebox changes it.

These need real, simultaneous transactions, so they commit their data (and
delete it again) instead of using the ``dbsession`` fixture. Run them with
MariaDB's ``innodb_snapshot_isolation`` both on and off: if ``dequeue`` reads
the queue before locking it, it fails with error 1020 when that is on, and
skips or repeats songs when it is off.
"""

from contextlib import contextmanager
from threading import Thread
from time import sleep
from unittest.mock import patch

import pymysql
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import scoped_session, sessionmaker

import wickedjukebox.component.queue as queue_module
from wickedjukebox.component.queue import DatabaseQueue
from wickedjukebox.model.db.auth import Group, User
from wickedjukebox.model.db.library import Album, Artist, Song
from wickedjukebox.model.db.playback import Channel, QueueItem

CHANNEL = "queue-test"
SONGS = "abcdefghijklm"


class QueueFixture:
    """
    A channel with committed songs, and the connections to change its queue.
    """

    def __init__(self, engine, session_factory, channel_id, user_id, songs):
        self.engine = engine
        self.session_factory = session_factory
        self.channel_id = channel_id
        self.user_id = user_id
        self.songs = songs

    def fill(self, **positions):
        """
        Replace the queue, e.g. ``fill(a=0, b=1)``
        """
        with self.engine.begin() as connection:
            connection.execute(
                text("DELETE FROM queue WHERE channel_id = :channel"),
                {"channel": self.channel_id},
            )
            for name, position in positions.items():
                self.add(connection, name, position)

    def add(self, connection, name, position):
        connection.execute(
            text(
                "INSERT INTO queue (song_id, user_id, channel_id, position,"
                " added) VALUES (:song, :user, :channel, :position, NOW())"
            ),
            {
                "song": self.songs[name],
                "user": self.user_id,
                "channel": self.channel_id,
                "position": position,
            },
        )

    def move(self, connection, name, position):
        connection.execute(
            text(
                "UPDATE queue SET position = :position"
                " WHERE song_id = :song AND channel_id = :channel"
            ),
            {
                "song": self.songs[name],
                "channel": self.channel_id,
                "position": position,
            },
        )

    def remove(self, connection, name):
        connection.execute(
            text(
                "DELETE FROM queue"
                " WHERE song_id = :song AND channel_id = :channel"
            ),
            {"song": self.songs[name], "channel": self.channel_id},
        )

    def positions(self):
        names = {song_id: name for name, song_id in self.songs.items()}
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT song_id, position FROM queue"
                    " WHERE channel_id = :channel"
                ),
                {"channel": self.channel_id},
            ).fetchall()
        return {names[song_id]: position for song_id, position in rows}

    @contextmanager
    def djukebox_transaction(self):
        """
        Take the same locks as djukebox's ``Queue.lock_channel``, in the same
        order and with the same isolation level.
        """
        connection = self.engine.connect().execution_options(
            isolation_level="READ COMMITTED"
        )
        with connection, connection.begin():
            connection.execute(
                text("SELECT id FROM channel WHERE id = :channel FOR UPDATE"),
                {"channel": self.channel_id},
            ).fetchall()
            connection.execute(
                text(
                    "SELECT id FROM queue WHERE channel_id = :channel"
                    " ORDER BY id FOR UPDATE"
                ),
                {"channel": self.channel_id},
            ).fetchall()
            yield connection

    def dequeue_during(self, change):
        """
        Run ``dequeue`` while djukebox has made ``change`` but not yet
        committed it, and return what it returned or raised.
        """
        result = []

        def dequeue():
            try:
                result.append(DatabaseQueue(None, CHANNEL).dequeue())
            except Exception as exc:  # pylint: disable=broad-except
                result.append(exc)
            finally:
                queue_module.Session.remove()

        with self.djukebox_transaction() as connection:
            change(connection)
            thread = Thread(target=dequeue)
            thread.start()
            sleep(0.5)
            assert not result, f"dequeue did not wait for djukebox: {result}"
        thread.join(10)
        return result[0]


@pytest.fixture
def queue(setup_database, db_connection):
    # pylint: disable=unused-argument
    engine = db_connection.engine
    session_factory = sessionmaker(bind=engine)
    with session_factory() as session:
        channel = Channel(CHANNEL, "mpd")
        user = User("queue-test-user", Group("queue-test-group"))
        artist = Artist(name="Queue Test Artist")
        album = Album(name="Queue Test", artist=artist, path="/queue-test")
        songs = {}
        for name in SONGS:
            songs[name] = Song(localpath=f"/queue-test/{name}.mp3")
            songs[name].artist = artist
            songs[name].album = album
            songs[name].title = name
            songs[name].duration = 180
        rows = [channel, user, artist, album, *songs.values()]
        session.add_all(rows)
        session.commit()
        fixture = QueueFixture(
            engine,
            session_factory,
            channel.id,
            user.id,
            {name: song.id for name, song in songs.items()},
        )
        group = user.group
        try:
            with patch.object(
                queue_module, "Session", scoped_session(session_factory)
            ):
                yield fixture
                queue_module.Session.remove()
        finally:
            session.rollback()
            fixture.fill()
            for row in [*songs.values(), album, artist, user, group, channel]:
                session.delete(row)
                session.flush()
            session.commit()


@pytest.fixture
def other_queue(queue):
    """
    The queue of a second channel, with the same songs and user
    """
    with queue.session_factory() as session:
        channel = Channel("queue-test-other", "mpd")
        session.add(channel)
        session.commit()
        fixture = QueueFixture(
            queue.engine,
            queue.session_factory,
            channel.id,
            queue.user_id,
            queue.songs,
        )
        try:
            yield fixture
        finally:
            session.rollback()
            fixture.fill()
            session.delete(channel)
            session.commit()


def database_error(code):
    return OperationalError(
        "SELECT 1", {}, pymysql.err.OperationalError(code, "test error")
    )


def test_dequeue_takes_the_next_song(queue):
    queue.fill(a=0, b=1)
    database_queue = DatabaseQueue(None, CHANNEL)

    assert database_queue.dequeue() == "/queue-test/a.mp3"

    assert queue.positions() == {"a": -1, "b": 0}
    assert database_queue.last_dequeued_user_id == queue.user_id


def test_dequeue_from_an_empty_queue(queue):
    queue.fill(a=-1)
    database_queue = DatabaseQueue(None, CHANNEL)
    database_queue.last_dequeued_user_id = queue.user_id

    assert database_queue.dequeue() == ""

    assert queue.positions() == {"a": -1}
    assert database_queue.last_dequeued_user_id is None


def test_reorder_during_dequeue(queue):
    """
    The new first song is played. No song is skipped or stays in the queue.
    """
    queue.fill(a=0, b=1, c=2)

    def reorder(connection):
        queue.move(connection, "b", 0)
        queue.move(connection, "a", 1)

    assert queue.dequeue_during(reorder) == "/queue-test/b.mp3"
    assert queue.positions() == {"b": -1, "a": 0, "c": 1}


def test_removal_during_dequeue(queue):
    """
    The next song is played instead of being skipped.
    """
    queue.fill(a=0, b=1, c=2)

    def remove(connection):
        queue.remove(connection, "a")
        queue.move(connection, "b", 0)
        queue.move(connection, "c", 1)

    assert queue.dequeue_during(remove) == "/queue-test/b.mp3"
    assert queue.positions() == {"b": -1, "c": 0}


def test_addition_during_dequeue(queue):
    """
    A song added while the last one is taken becomes the next song.
    """
    queue.fill(a=0)

    result = queue.dequeue_during(lambda c: queue.add(c, "b", 1))

    assert result == "/queue-test/a.mp3"
    assert queue.positions() == {"a": -1, "b": 0}


def test_removal_right_after_dequeue(queue):
    """
    A song that was already taken still plays if its entry is removed as soon
    as the change is committed.
    """
    queue.fill(a=0, b=1)

    def remove_entry(_session):
        with queue.engine.begin() as connection:
            queue.remove(connection, "a")

    session = queue_module.Session()
    event.listen(session, "after_commit", remove_entry, once=True)
    database_queue = DatabaseQueue(None, CHANNEL)

    assert database_queue.dequeue() == "/queue-test/a.mp3"

    assert queue.positions() == {"b": 0}
    assert database_queue.last_dequeued_user_id == queue.user_id


def test_dequeue_prunes_only_its_own_channel(queue, other_queue):
    queue.fill(a=0, b=-10)
    other_queue.fill(c=-11)

    DatabaseQueue(None, CHANNEL).dequeue()

    assert queue.positions() == {"a": -1}
    assert other_queue.positions() == {"c": -11}


def test_dequeue_does_not_wait_for_other_channels(queue, other_queue):
    """
    Each daemon locks its own channel first. If it also had to lock the entries
    of other channels, two daemons could deadlock. This needs enough entries
    for MariaDB to read the whole table for a bulk UPDATE or DELETE, even when
    filtering by channel.
    """
    full = dict(zip(SONGS, range(-10, 3)))
    queue.fill(**full)
    other_queue.fill(**full)
    result = []

    def dequeue():
        try:
            result.append(DatabaseQueue(None, CHANNEL).dequeue())
        finally:
            queue_module.Session.remove()

    with other_queue.djukebox_transaction():
        thread = Thread(target=dequeue)
        thread.start()
        thread.join(2)
        finished_without_waiting = list(result)
    thread.join(15)

    assert finished_without_waiting == ["/queue-test/k.mp3"]
    assert queue.positions() == dict(zip(SONGS[1:], range(-10, 2)))
    assert other_queue.positions() == full


@pytest.mark.parametrize("code", [1020, 1213])
def test_dequeue_retries_conflicts(queue, code):
    """
    "Record has changed" and deadlocks are retried straight away. The queue
    only moves once.
    """
    queue.fill(a=0, b=1)
    advance = QueueItem.advance

    def fail_after_moving(session, channel_name):
        advance(session, channel_name)
        raise database_error(code)

    steps = iter([fail_after_moving, advance])
    with patch.object(
        QueueItem, "advance", side_effect=lambda *args: next(steps)(*args)
    ):
        result = DatabaseQueue(None, CHANNEL).dequeue()

    assert result == "/queue-test/a.mp3"
    assert queue.positions() == {"a": -1, "b": 0}


def test_dequeue_gives_up_on_repeated_conflicts(queue):
    queue.fill(a=0)

    with patch.object(
        QueueItem, "next", side_effect=database_error(1213)
    ) as patched:
        with pytest.raises(OperationalError):
            DatabaseQueue(None, CHANNEL).dequeue()

    assert patched.call_count == 3
    assert queue.positions() == {"a": 0}


def test_dequeue_does_not_retry_other_errors(queue):
    queue.fill(a=0)

    with patch.object(
        QueueItem, "next", side_effect=database_error(2013)
    ) as patched:
        with pytest.raises(OperationalError):
            DatabaseQueue(None, CHANNEL).dequeue()

    assert patched.call_count == 1
