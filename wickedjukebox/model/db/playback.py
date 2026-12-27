# type: ignore
# pylint: disable=no-member, attribute-defined-outside-init
# pylint: disable=too-few-public-methods, invalid-name
#
# SQLAlchemy mapped classes have their members injected by the Base metaclass.
# Pylint does not see those and causes false "no-member" messages. Which is why
# they are disabled in this module. The same goes for variable initialisation.
# Additionally, mapped classes don't necessarily have public methods.
# "invalid-name" is disabled because these variables don't really have the role
# of constants. Renaming them now would just produce even more unnecessary
# git-churn.


"""
This module contains DB definitions for tables used to steer the music playback
"""

import logging
from datetime import datetime
from os.path import basename
from typing import Optional, Tuple

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    and_,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.orm import Session as TSession
from sqlalchemy.orm import relationship
from sqlalchemy.orm.query import Query
from sqlalchemy.sql.schema import ForeignKeyConstraint

from wickedjukebox.logutil import caller_source
from wickedjukebox.smartplaylist.parser import ParserSyntaxError, parse_query

from .sameta import Base

LOG = logging.getLogger(__name__)


class Channel(Base):
    __tablename__ = "channel"
    id = Column(Integer, primary_key=True)
    name = Column(String(32), nullable=False, unique=True)
    public = Column(Boolean, nullable=False, server_default=text("1"))
    backend = Column(String(64), nullable=False)
    backend_params = Column(Text())
    ping = Column(DateTime)
    active = Column(Boolean, nullable=False, server_default=text("0"))
    status = Column(Integer)
    owner_id = Column(Integer)  # FK users.id (ON DELETE SET NULL); owning user
    # Randomizer mood window (0-100), written by the djukebox web UI. Both
    # NULL = mood filtering off. Read fresh per pick via Channel.mood_range.
    mood_low = Column(SmallInteger)
    mood_high = Column(SmallInteger)

    def __init__(self, name, backend, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = name
        self.backend = backend

    def __repr__(self):
        return f"<Channel {self.id} name={repr(self.name)}>"

    @staticmethod
    def by_name(session: TSession, name: str) -> Optional["Channel"]:
        channel = session.query(Channel).filter_by(name=name).one_or_none()
        return channel

    @staticmethod
    def mood_range(session: TSession, name: str) -> Optional[Tuple[int, int]]:
        """
        The live randomizer mood window for the named channel.

        Returns ``(low, high)`` when both thresholds are set (apply as
        ``mood_score IS NULL OR mood_score BETWEEN low AND high`` — see the
        djukebox integration contract), or ``None`` when filtering is off or
        the channel is unknown. Read this fresh on every pick so threshold
        changes from the web UI apply immediately.
        """
        channel = Channel.by_name(session, name)
        if (
            channel is None
            or channel.mood_low is None
            or channel.mood_high is None
        ):
            return None
        return (channel.mood_low, channel.mood_high)


class State(Base):
    __tablename__ = "state"
    __table_args__ = (Index("channel_id", "channel_id", "state", unique=True),)

    id = Column(Integer, primary_key=True)
    channel_id = Column(Integer, nullable=False)
    state = Column(String(64), nullable=False)
    value = Column(String(255))

    # XXX channel = relation(
    # XXX     Channel,
    # XXX     foreign_keys=[channel_id],
    # XXX     primaryjoin="State.channel_id == Channel.id",
    # XXX )

    @classmethod
    def set(cls, statename, value, channel_id=0):
        """
        Saves a state variable into the database

        :param statename: The variable name
        :param value: The value of the state variable
        :param channel_id: (optional) For channel based states, use this to set
            the channel.
        """

        query = select([State.state])
        query = query.where(State.state == statename)
        query = query.where(State.channel_id == channel_id)
        result = query.execute()
        if result and result.fetchone():
            # the state exists, we need to update it
            query = update(State)
            query = query.values({"value": value, "channel_id": channel_id})
            query = query.where(State.state == statename)
            query = query.where(State.channel_id == channel_id)
            query.execute()
        else:
            # unknown state, store it in the DB
            ins_q = insert(State)
            ins_q = ins_q.values(
                {"state": statename, "value": value, "channel_id": channel_id}
            )
            ins_q.execute()

        if LOG.isEnabledFor(logging.DEBUG):
            source = caller_source()
            LOG.debug(
                "State %r stored with value %r for channel %r " "(from %s:%d)",
                statename,
                value,
                channel_id,
                basename(source[0]),
                source[1],
            )

    @classmethod
    def get(cls, statename, channel_id=0, default=None):
        """
        Retrieve a specific state.

        :param: The variable name
        :param: (optional) The channel id for states bound to a specific
            channel
        :param default: Return this value is the state is not found in the DB.
        :return: The state value
        """
        query = select([State.value])
        query = query.where(State.state == statename)
        query = query.where(State.channel_id == channel_id)
        result = query.execute()
        if result:
            row = result.fetchone()
            if row:
                return row[0]
        if LOG.isEnabledFor(logging.WARNING):
            source = caller_source()
            LOG.warning(
                "State %r not found for channel %r. "
                "Returning %r (from %s:%d)",
                statename,
                channel_id,
                default,
                basename(source[0]),
                source[1],
            )
        ins_q = insert(State)
        ins_q = ins_q.values(
            {"channel_id": channel_id, "state": statename, "value": default}
        )
        ins_q.execute()
        LOG.debug("    Inserted default value into the database!")
        return default


class QueueItem(Base):
    __tablename__ = "queue"
    __table_args__ = (
        Index("channel_id", "channel_id", unique=False),
        Index("song_id", "song_id", unique=False),
        Index("user_id", "user_id", unique=False),
        ForeignKeyConstraint(
            ["song_id"],
            ["song.id"],
            name="queue_ibfk_2",
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
        ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="queue_ibfk_1",
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
        ForeignKeyConstraint(
            ["channel_id"],
            ["channel.id"],
            name="queue_ibfk_3",
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
    )
    id = Column(Integer, primary_key=True)
    song_id = Column(Integer, nullable=False)
    user_id = Column(Integer)
    channel_id = Column(Integer, nullable=False)
    position = Column(Integer, server_default=text("0"))
    added = Column(DateTime, nullable=False)

    channel = relationship("Channel")
    song = relationship("Song")
    user = relationship("User")

    def __init__(self):
        self.added = datetime.now()

    def __repr__(self):
        return "<QueueItem id={!r} position={!r} song_id={!r}>".format(
            self.id,
            self.position,
            self.song_id,
        )

    @staticmethod
    def lock(session: TSession, channel_name: str) -> None:
        """
        Lock the channel and then its queue until the transaction ends.

        djukebox takes the same locks in the same order
        (``Queue.lock_channel``) before it changes the queue, so we wait for
        each other instead of using an outdated queue.

        This must be the first query in the transaction. A normal read would
        fix the data the transaction sees before it has the locks. MariaDB
        could then fail with error 1020, or we could take the wrong song.
        """
        channel = (
            session.query(Channel.id)
            .filter(Channel.name == channel_name)
            .with_for_update()
            .one()
        )
        session.query(QueueItem.id).filter(
            QueueItem.channel_id == channel.id
        ).order_by(QueueItem.id).with_for_update().all()

    @staticmethod
    def next(session: TSession, channel_name: str) -> Optional["QueueItem"]:
        """
        Return the next song on the queue or None if the queue is empty
        """
        channel = (
            session.query(Channel.id).filter(Channel.name == channel_name).one()
        )
        query = session.query(QueueItem).filter(
            and_(QueueItem.position == 0, QueueItem.channel_id == channel.id)
        )
        output = query.one_or_none()
        return output

    @staticmethod
    def advance(session: TSession, channel_name: str) -> None:
        """
        Advance the queue by one song. Keeps a "history" of 10 songs

        Call :py:meth:`lock` first.

        This changes each item by its ID. With a bulk UPDATE or DELETE,
        MariaDB often reads the whole table if it is small, even when
        filtering by channel. That also locks the items of other channels,
        which can deadlock with their daemons.
        """
        channel = (
            session.query(Channel.id).filter(Channel.name == channel_name).one()
        )
        items = session.query(QueueItem).filter(
            QueueItem.channel_id == channel.id, QueueItem.position.isnot(None)
        )
        for item in items.order_by(QueueItem.id).all():
            item.position -= 1
            if item.position < -10:
                session.delete(item)
        session.flush()


class DynamicPlaylist(Base):
    __tablename__ = "dynamicPlaylist"
    id = Column(Integer, primary_key=True)
    channel_id = Column(Integer)
    group_id = Column(Integer, nullable=False)
    probability = Column(
        Float,
        nullable=False,
        comment="Probability at which a song is picked from the playlisy (0.0-1.0)",
    )
    label = Column(String(64))
    query = Column(Text())

    def __repr__(self):
        return "<DynamicPlaylist %s>" % (self.id)

    @staticmethod
    def apply_to(query: Query, channel_id: Optional[int]) -> Query:
        """
        Modify *query* by applying the active dynamic playlist **of the given
        channel** (``group_id > 0``). With no channel (``channel_id is None``)
        or no active playlist for it, *query* is returned unchanged.
        """
        if channel_id is None:
            return query
        # TODO An issue with table-aliasing causes cartesian products.
        #      Investigate where this comes from.
        sel = select([DynamicPlaylist.query])
        sel = sel.where(DynamicPlaylist.channel_id == channel_id)
        sel = sel.where(DynamicPlaylist.group_id > 0)
        sel = sel.order_by("group_id")
        res = sel.execute().fetchall()
        for dpl in res:
            try:
                condition = parse_query(dpl["query"])
                if condition is not None:
                    # The generated filter references the ``artist`` and
                    # ``album`` tables (e.g. "artist.name = ..."). The base
                    # random query only selects from ``song``, so those tables
                    # must be joined in for the textual WHERE clause to resolve
                    # (otherwise MySQL raises "Unknown column 'artist.name'").
                    # Outer joins keep songs with a NULL album_id eligible, and
                    # explicit onclauses avoid the cartesian product noted above.
                    from wickedjukebox.model.db.library import (
                        Album,
                        Artist,
                        Song,
                    )

                    query = query.outerjoin(Artist, Artist.id == Song.artist_id)
                    query = query.outerjoin(Album, Album.id == Song.album_id)
                    # The playlist's own words reach the database as bound
                    # values only: ``condition.sql`` holds nothing but column
                    # names, operators and placeholders. Never paste a value
                    # into this text (a backslash in one was enough to run the
                    # next one as SQL).
                    query = query.where(
                        text("(" + condition.sql + ")").bindparams(
                            **condition.values
                        )
                    )
                break  # only one query will be parsed. for now.... this is a big TODO
                # as it triggers an unexpected behaviour (bug). i.e.: Why the
                # heck does it only activate one playlist?!?
            except ParserSyntaxError:
                LOG.error(
                    "Unable to process dynamic playlist %r",
                    dpl.query,
                    exc_info=True,
                )
            except Exception:  # pylint: disable=broad-except
                # catchall for graceful degradation
                LOG.exception("Unhandled exception")
        return query


class RandomSongsToUse(Base):
    __tablename__ = "randomSongsToUse"
    __table_args__ = (Index("used", "used", unique=False),)

    id = Column(Integer, primary_key=True)
    used = Column(Boolean, nullable=False, server_default=text("0"))
    in_string = Column(String(255), nullable=False)
