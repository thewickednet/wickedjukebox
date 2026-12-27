"""
The ``weighted_random`` picker: choose the next song by weighted chance.

Every candidate song gets a weight, and a song's chance of being picked is its
share of the total weight. Nothing "always wins": a rule makes a song more or
less likely, never certain. The rules are

* **recency** -- a song that just played is near zero and recovers over weeks;
* **spacing** -- the artist and the album that just played stay away for a
  number of songs and then come back gradually;
* **catalogue size** -- artists and albums with very many songs are damped, so
  they don't crowd out everybody else;
* **the crowd** -- songs people love or queue themselves come up more often,
  songs people hate come up rarely.

New music (songs that were never played on the channel) gets a fixed share of
the picks instead of all of them.

This module is split in two: the weighting rules are plain functions of
:class:`Candidate` objects and need no database; the loading functions fetch
the candidates and what is known about them.
"""

import logging
import math
from dataclasses import dataclass, fields
from datetime import datetime
from random import Random
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from sqlalchemy import orm
from sqlalchemy.orm.query import Query
from sqlalchemy.sql import func
from sqlalchemy.sql.expression import and_, distinct, not_, or_

from wickedjukebox.model.db.library import Song, UserSongStanding
from wickedjukebox.model.db.playback import Channel, DynamicPlaylist
from wickedjukebox.model.db.settings import Setting
from wickedjukebox.model.db.stats import ChannelStat, UserSongStat

LOG = logging.getLogger(__name__)

#: When the random-id draw finds fewer candidates than this, the pool is drawn
#: again with an exact (slower) query. Keeps small libraries and narrow mood
#: windows well served.
MIN_POOL = 20

#: A net standing (loves minus hates) counts up to this many people.
MAX_COUNTED_LOVES = 3
MAX_COUNTED_HATES = 2
#: Requests (people who queued the song themselves) count up to this many.
MAX_COUNTED_REQUESTERS = 2


@dataclass(frozen=True)
class PickSettings:
    """
    Everything that can be tuned. See :class:`WeightedRandom
    <wickedjukebox.component.random.WeightedRandom>` for the config keys.
    """

    #: Never pick songs that are this long (seconds) or longer.
    max_duration: int = 600
    #: How many randomly drawn songs are weighed against each other per pick.
    pool_size: int = 400
    #: The share of picks that goes to songs never played on the channel
    #: (while there are any). 0 turns the rule off.
    fresh_share: float = 0.15
    #: How many never-played songs are weighed against each other.
    fresh_pool_size: int = 60
    #: A song is back at ~63% of its weight this many days after it played
    #: and practically at full weight after twice as long. The return starts
    #: slowly: after a quarter of the time the weight is still only ~6%.
    song_recovery_days: float = 30.0
    #: An artist is back at full weight this many songs after it played.
    artist_gap: int = 40
    #: The same for an album (matters for soundtracks and compilations).
    album_gap: int = 60
    #: Artists with more songs than this are damped.
    artist_cap: int = 100
    #: Albums with more songs than this are damped.
    album_cap: int = 30
    #: Added to the weight per person who loves the song (net of hates).
    love_boost: float = 0.5
    #: Added to the weight per person who queued the song themselves.
    queued_boost: float = 0.25
    #: The weight is multiplied by this per person who hates the song (net of
    #: loves).
    hate_factor: float = 0.1
    #: Leave out the loves/hates of users whose old per-user switch
    #: (settings ``loves_affect_random``/``hates_affect_random`` of the
    #: channel) is off. By default everyone's standings count.
    respect_user_switches: bool = False

    def __post_init__(self) -> None:
        problems = []
        if self.max_duration <= 0:
            problems.append("max_duration must be above 0")
        if self.pool_size < 1:
            problems.append("pool_size must be at least 1")
        if self.fresh_pool_size < 1:
            problems.append("fresh_pool_size must be at least 1")
        if not 0 <= self.fresh_share <= 1:
            problems.append("fresh_share must be between 0 and 1")
        if not 0 < self.hate_factor <= 1:
            problems.append("hate_factor must be above 0 and at most 1")
        for name in (
            "song_recovery_days",
            "artist_gap",
            "album_gap",
            "artist_cap",
            "album_cap",
            "love_boost",
            "queued_boost",
        ):
            if getattr(self, name) < 0:
                problems.append(f"{name} must not be negative")
        if problems:
            raise ValueError("; ".join(problems))


_DEFAULTS = {field.name: field.default for field in fields(PickSettings)}

_SWITCH_WORDS = {
    "1": True,
    "yes": True,
    "true": True,
    "on": True,
    "0": False,
    "no": False,
    "false": False,
    "off": False,
}


def parse_option(name: str, raw: str) -> Any:
    """
    Turn the text of a config value into the type of the setting *name*.
    Raises a ``ValueError`` for text that is not usable.
    """
    default = _DEFAULTS[name]
    text = raw.strip()
    if isinstance(default, bool):
        if text.lower() not in _SWITCH_WORDS:
            raise ValueError(f"{name} must be yes or no, not {raw!r}")
        return _SWITCH_WORDS[text.lower()]
    return type(default)(text)


class Play(NamedTuple):
    """A song that played (or was handed out to be played) on the channel."""

    song_id: int
    artist_id: int
    album_id: Optional[int]
    played_at: datetime


@dataclass
class Candidate:
    """A song that could be picked, with what the weighting needs to know."""

    song_id: int
    localpath: str
    artist_id: int
    album_id: Optional[int]
    #: When it last played on this channel; ``None`` = never.
    last_played: Optional[datetime] = None
    #: How many songs the artist / the album has in the library.
    artist_songs: int = 1
    album_songs: int = 1
    #: How many people love / hate it, and how many queued it themselves.
    loves: int = 0
    hates: int = 0
    requesters: int = 0


def recency_factor(
    last_played: Optional[datetime], now: datetime, recovery_days: float
) -> float:
    """
    0 right after the song played, rising towards 1 as time passes
    (``1 - exp(-(days / recovery_days) ** 2)``). A song that never played is
    1.

    The square makes the return start slowly: with 30 days a song is at 0.4%
    after two days, 5% after a week, 63% after 30 days and 98% after 60. A
    plain ``exp(-days / recovery_days)`` gave 6% after two days, and a dry run
    on a 75,000 song library then repeated songs within days.
    """
    if last_played is None or recovery_days <= 0:
        return 1.0
    days = (now - last_played).total_seconds() / 86400
    if days <= 0:
        return 0.0
    # expm1 keeps tiny values apart, where "1 - exp(...)" rounds them to 0.
    return -math.expm1(-((days / recovery_days) ** 2))


def spacing_factor(plays_since: Optional[int], gap: int) -> float:
    """
    0 for the artist/album that played last, back at 1 after *gap* songs,
    rising with the square of the distance in between. *plays_since* is how
    many songs played after its latest appearance (``None`` = not among the
    recent plays). A *gap* of 0 turns the rule off.
    """
    if plays_since is None or gap <= 0 or plays_since >= gap:
        return 1.0
    return (plays_since / gap) ** 2


def size_factor(count: int, cap: int) -> float:
    """
    1 up to *cap* songs; above it ``sqrt(cap / count)``, so an artist with
    four times the cap gets half the weight per song. A *cap* of 0 turns the
    rule off.
    """
    if cap <= 0 or count <= cap:
        return 1.0
    return math.sqrt(cap / count)


def crowd_factor(
    loves: int, hates: int, requesters: int, settings: PickSettings
) -> float:
    """
    What people think of the song. More hates than loves: strongly reduced.
    Otherwise 1, plus a bit per (net) love and per person who queued it.
    """
    net = loves - hates
    if net < 0:
        return settings.hate_factor ** min(-net, MAX_COUNTED_HATES)
    return (
        1.0
        + settings.love_boost * min(net, MAX_COUNTED_LOVES)
        + settings.queued_boost * min(requesters, MAX_COUNTED_REQUESTERS)
    )


def _plays_since(
    recent: Sequence[Play],
) -> "tuple[Dict[int, int], Dict[int, int]]":
    """
    For each artist and album among the recent plays (newest first): how many
    songs played after its latest appearance.
    """
    artists: Dict[int, int] = {}
    albums: Dict[int, int] = {}
    for index, play in enumerate(recent):
        artists.setdefault(play.artist_id, index)
        if play.album_id is not None:
            albums.setdefault(play.album_id, index)
    return artists, albums


def choose(
    candidates: Sequence[Candidate],
    recent: Sequence[Play],
    now: datetime,
    settings: PickSettings,
    rng: Random,
    strict: bool = False,
) -> Optional[Candidate]:
    """
    Pick one of *candidates* by weighted chance. *recent* are the channel's
    latest plays, newest first.

    Normally this never comes back empty-handed when there are candidates: if
    the spacing rules leave nothing, they are dropped; if that still leaves
    nothing (all candidates just played), every candidate is equally likely.

    With *strict*, only candidates the spacing rules don't touch at all are
    considered, and the result is ``None`` when there are none. The new-music
    share uses this: a new album's songs are all by one artist, so "the least
    bad of them" would bring that artist back every few songs.
    """
    if not candidates:
        return None
    artist_since, album_since = _plays_since(recent)

    base: List[float] = []
    spaced: List[float] = []
    for candidate in candidates:
        weight = (
            recency_factor(
                candidate.last_played, now, settings.song_recovery_days
            )
            * size_factor(candidate.artist_songs, settings.artist_cap)
            * size_factor(candidate.album_songs, settings.album_cap)
            * crowd_factor(
                candidate.loves,
                candidate.hates,
                candidate.requesters,
                settings,
            )
        )
        base.append(weight)
        spacing = spacing_factor(
            artist_since.get(candidate.artist_id), settings.artist_gap
        ) * spacing_factor(
            (
                album_since.get(candidate.album_id)
                if candidate.album_id is not None
                else None
            ),
            settings.album_gap,
        )
        if strict and spacing < 1.0:
            spacing = 0.0
        spaced.append(weight * spacing)

    if sum(spaced) > 0:
        return rng.choices(candidates, weights=spaced, k=1)[0]
    if strict:
        return None
    if sum(base) > 0:
        return rng.choices(candidates, weights=base, k=1)[0]
    return rng.choice(candidates)


# ---------------------------------------------------------------------------
#  Loading candidates from the database
# ---------------------------------------------------------------------------


def _candidate_query(
    session: orm.Session,
    channel_id: int,
    settings: PickSettings,
    mood_range: Optional[Tuple[int, int]],
) -> "Query[Any]":
    """
    The songs the picker may play on the channel, each with the time it last
    played **on this channel** (the play statistics of other channels are
    left out on purpose).
    """
    query = (
        session.query(
            Song.id,
            Song.localpath,
            Song.artist_id,
            Song.album_id,
            ChannelStat.lastPlayed,
        )
        .select_from(Song)
        .outerjoin(
            ChannelStat,
            and_(
                ChannelStat.song_id == Song.id,
                ChannelStat.channel_id == channel_id,
            ),
        )
        .filter(not_(Song.broken))
        .filter(not_(Song.exclude_from_random))
        .filter(Song.duration < settings.max_duration)
    )
    query = DynamicPlaylist.apply_to(query, channel_id)
    if mood_range is not None:
        low, high = mood_range
        query = query.filter(
            or_(
                Song.mood_score.is_(None),
                Song.mood_score.between(low, high),
            )
        )
    return query


def _as_candidates(rows: Sequence[Any]) -> List[Candidate]:
    return [
        Candidate(
            song_id=row[0],
            localpath=row[1],
            artist_id=row[2],
            album_id=row[3],
            last_played=row[4],
        )
        for row in rows
    ]


def _random_ids(session: orm.Session, size: int, rng: Random) -> List[int]:
    """
    Up to *size* distinct ids drawn evenly from the range of song ids (two
    indexed lookups). Ids that don't exist or aren't playable simply match
    nothing later.
    """
    min_id, max_id = session.query(func.min(Song.id), func.max(Song.id)).one()
    if min_id is None or max_id is None:
        return []
    return list({rng.randint(min_id, max_id) for _ in range(size)})


def load_pool(
    session: orm.Session,
    channel_id: int,
    settings: PickSettings,
    mood_range: Optional[Tuple[int, int]],
    rng: Random,
) -> List[Candidate]:
    """
    A random sample of the playable songs, at most ``settings.pool_size``.

    Drawn by random ids, which costs the same however large the library is.
    If that finds too few (small library, narrow mood window, sparse ids), the
    sample is drawn again with ``ORDER BY RAND()``, which is exact but reads
    every matching song.
    """
    query = _candidate_query(session, channel_id, settings, mood_range)
    rows: Sequence[Any] = []
    ids = _random_ids(session, settings.pool_size, rng)
    if ids:
        rows = query.filter(Song.id.in_(ids)).all()
    if len(rows) < MIN_POOL:
        rows = query.order_by(func.rand()).limit(settings.pool_size).all()
    return _as_candidates(rows)


def load_fresh(
    session: orm.Session,
    channel_id: int,
    settings: PickSettings,
    mood_range: Optional[Tuple[int, int]],
) -> List[Candidate]:
    """
    A random sample of the playable songs that never played on this channel,
    at most ``settings.fresh_pool_size``.
    """
    query = _candidate_query(session, channel_id, settings, mood_range)
    rows = (
        query.filter(ChannelStat.lastPlayed.is_(None))
        .order_by(func.rand())
        .limit(settings.fresh_pool_size)
        .all()
    )
    return _as_candidates(rows)


def load_recent(
    session: orm.Session, channel_id: int, limit: int
) -> List[Play]:
    """The channel's latest plays, newest first."""
    rows = (
        session.query(
            ChannelStat.song_id,
            Song.artist_id,
            Song.album_id,
            ChannelStat.lastPlayed,
        )
        .join(Song, Song.id == ChannelStat.song_id)
        .filter(ChannelStat.channel_id == channel_id)
        .filter(ChannelStat.lastPlayed.isnot(None))
        .order_by(ChannelStat.lastPlayed.desc())
        .limit(limit)
        .all()
    )
    return [Play(*row) for row in rows]


def _standing_counts(
    session: orm.Session,
    song_ids: Sequence[int],
    standing: str,
    switches_of_channel: Optional[int],
) -> Dict[int, int]:
    """
    How many people gave each song the *standing* ("love"/"hate").

    With *switches_of_channel*, people whose per-user switch for that channel
    (setting ``loves_affect_random``/``hates_affect_random``) is off are left
    out. No switch stored means on.
    """
    query = (
        session.query(
            UserSongStanding.song_id,
            func.count(distinct(UserSongStanding.user_id)),
        )
        .filter(UserSongStanding.song_id.in_(song_ids))
        .filter(UserSongStanding.standing == standing)
    )
    if switches_of_channel is not None:
        query = query.outerjoin(
            Setting,
            and_(
                Setting.var == f"{standing}s_affect_random",
                Setting.user_id == UserSongStanding.user_id,
                Setting.channel_id == switches_of_channel,
            ),
        ).filter(func.ifnull(Setting.value, 1) == 1)
    rows = query.group_by(UserSongStanding.song_id).all()
    return dict(rows)


def annotate(
    session: orm.Session,
    candidates: Sequence[Candidate],
    switches_of_channel: Optional[int] = None,
) -> None:
    """
    Fill in what the weighting needs to know about each candidate: how many
    songs its artist and album have, how many people love or hate it, and how
    many people queued it themselves.

    Everyone's loves and hates count, unless *switches_of_channel* names a
    channel: then the users' old switches for that channel are respected (see
    :func:`_standing_counts`).
    """
    if not candidates:
        return
    song_ids = [candidate.song_id for candidate in candidates]
    artist_ids = list({candidate.artist_id for candidate in candidates})
    album_ids = list({c.album_id for c in candidates if c.album_id is not None})

    artist_songs = dict(
        session.query(Song.artist_id, func.count())
        .filter(Song.artist_id.in_(artist_ids))
        .group_by(Song.artist_id)
        .all()
    )
    album_songs: Dict[int, int] = {}
    if album_ids:
        album_songs = dict(
            session.query(Song.album_id, func.count())
            .filter(Song.album_id.in_(album_ids))
            .group_by(Song.album_id)
            .all()
        )
    loves = _standing_counts(session, song_ids, "love", switches_of_channel)
    hates = _standing_counts(session, song_ids, "hate", switches_of_channel)
    requesters = dict(
        session.query(
            UserSongStat.song_id, func.count(distinct(UserSongStat.user_id))
        )
        .filter(UserSongStat.song_id.in_(song_ids))
        .group_by(UserSongStat.song_id)
        .all()
    )

    for candidate in candidates:
        candidate.artist_songs = artist_songs.get(candidate.artist_id, 1)
        if candidate.album_id is not None:
            candidate.album_songs = album_songs.get(candidate.album_id, 1)
        candidate.loves = loves.get(candidate.song_id, 0)
        candidate.hates = hates.get(candidate.song_id, 0)
        candidate.requesters = requesters.get(candidate.song_id, 0)


# ---------------------------------------------------------------------------
#  The pick
# ---------------------------------------------------------------------------


def merge_recent(pending: Sequence[Play], recent: Sequence[Play]) -> List[Play]:
    """
    One list of plays, newest first, each song once (its newest play).
    *pending* are picks that were handed out but may not be in the play
    statistics yet.
    """
    merged: List[Play] = []
    seen = set()
    for play in sorted(
        [*pending, *recent], key=lambda play: play.played_at, reverse=True
    ):
        if play.song_id not in seen:
            seen.add(play.song_id)
            merged.append(play)
    return merged


def _pick(
    session: orm.Session,
    channel_id: int,
    settings: PickSettings,
    mood_range: Optional[Tuple[int, int]],
    rng: Random,
    pending: Sequence[Play],
    recent: Sequence[Play],
    now: datetime,
) -> Optional[Candidate]:
    handed_out = {play.song_id: play.played_at for play in pending}
    switches = channel_id if settings.respect_user_switches else None

    if settings.fresh_share > 0 and rng.random() < settings.fresh_share:
        fresh = [
            candidate
            for candidate in load_fresh(
                session, channel_id, settings, mood_range
            )
            if candidate.song_id not in handed_out
        ]
        annotate(session, fresh, switches)
        picked = choose(fresh, recent, now, settings, rng, strict=True)
        if picked is not None:
            return picked

    pool = load_pool(session, channel_id, settings, mood_range, rng)
    for candidate in pool:
        played_at = handed_out.get(candidate.song_id)
        if played_at is not None and (
            candidate.last_played is None or candidate.last_played < played_at
        ):
            candidate.last_played = played_at
    annotate(session, pool, switches)
    return choose(pool, recent, now, settings, rng)


def pick_song(
    session: orm.Session,
    channel_name: str,
    settings: PickSettings,
    rng: Random,
    pending: Sequence[Play] = (),
    now: Optional[datetime] = None,
) -> Optional[Candidate]:
    """
    Pick the next song for the channel, or ``None`` when the channel is
    unknown or nothing is playable.

    :param pending: Picks that were already handed out (newest first). They
        may not be in the play statistics yet (a song is only recorded when
        it ends), so they are treated as played at their ``played_at``.
    :param now: The current time (the time zone the daemon writes
        ``lastPlayed`` in, i.e. local time).

    The channel's mood window (``channel.mood_low``/``mood_high``) is read on
    every pick. If nothing is playable inside it, the pick is repeated
    without it: the jukebox never goes silent because of the window.
    """
    channel = Channel.by_name(session, channel_name)
    if channel is None:
        LOG.warning("Unknown channel %r: nothing picked", channel_name)
        return None
    now = now or datetime.now()
    mood_range = Channel.mood_range(session, channel_name)
    recent = merge_recent(
        pending,
        load_recent(
            session,
            channel.id,
            max(settings.artist_gap, settings.album_gap, 1),
        ),
    )

    picked = _pick(
        session, channel.id, settings, mood_range, rng, pending, recent, now
    )
    if picked is None and mood_range is not None:
        LOG.info(
            "Nothing playable inside mood range %r; picking without it",
            mood_range,
        )
        picked = _pick(
            session, channel.id, settings, None, rng, pending, recent, now
        )
    return picked
