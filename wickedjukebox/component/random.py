"""
This module contains implementations for "random" queues.
"""

import logging
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import fields
from datetime import datetime
from os.path import abspath
from pathlib import Path
from queue import Queue
from random import Random, sample
from threading import Thread
from typing import Any, Deque, Dict, List, Mapping, Optional, Set

from wickedjukebox.config import Config, ConfigKeys
from wickedjukebox.core.smartfind import ScoringConfig, find_song
from wickedjukebox.core.weightedpick import (
    PickSettings,
    Play,
    parse_option,
    pick_song,
)
from wickedjukebox.exc import ConfigError
from wickedjukebox.logutil import qualname, qualname_repr
from wickedjukebox.model.db.library import Song
from wickedjukebox.model.db.playback import Channel
from wickedjukebox.model.db.sameta import Session

#: How many glob candidates a single pick may probe against the mood window
#: before giving up and playing the first sample anyway (never silent).
MOOD_SAMPLE_SIZE = 50

#: How many of its own latest picks ``weighted_random`` remembers. A pick only
#: reaches the play statistics when its song ends, so until then the picker
#: itself has to know that the song is taken.
PENDING_PICKS = 3


@qualname_repr
class AbstractRandom(ABC):
    """
    This class provides the interface for random implementations
    """

    #: The names of the config-keys that this instance requires to be
    #: successfully configured.
    CONFIG_KEYS: Set[str] = set()

    def __init__(self, config: Optional[Config], channel_name: str) -> None:
        super().__init__()
        self._log = logging.getLogger(qualname(self))
        self._config = config or Config()
        self.channel_name = channel_name

    @abstractmethod
    def pick(self) -> str:  # pragma: no cover
        """
        Return the filename of a song to play next.
        """

    @abstractmethod
    def configure(self, cfg: Dict[str, Any]) -> None:
        """
        Process configuration data from a configuration mapping. The
        required keys depend on the specific random type.
        """
        # TODO: This can be implemented in the top-class (i.e. here) by defining
        #       the expected keys as a class-variable and then "pulling them in"
        #       using setattr


class NullRandom(AbstractRandom):
    """
    Dummy implementation resulting in no-ops.

    This always returns a song with an empty filename. This may very well lead
    to errors downstream. This implementation is primarily intended for use in a
    test-harness.

    .. code-block:: ini
        :caption: Configuration Example

        [channel:example:autoplay]
        type = null
    """

    def pick(self) -> str:
        self._log.debug("Random mode is disabled. Not queueing anything")
        return ""

    def configure(self, cfg: Dict[str, Any]) -> None:
        pass


class AllFilesRandom(AbstractRandom):
    """
    An implementation of random picking based on a file-tree.

    It builds possible file-names recursively from a root and picks one file at
    random.

    .. code-block:: ini
        :caption: Configuration Example

        [channel:example:autoplay]
        type = allfiles_random
        root = /path/to/music/files
    """

    CONFIG_KEYS = {"root"}

    def __init__(self, config: Optional[Config], channel_name: str) -> None:
        super().__init__(config, channel_name)
        self.root = ""

    def configure(self, cfg: Dict[str, Any]) -> None:
        self.root = cfg["root"].strip()

    def pick(self) -> str:
        if self.root == "":
            self._log.error(
                "%r has no 'root folder' configured. Cannot find files!", self
            )
            return ""
        pth = Path(self.root)
        candidates = list(pth.glob("**/*.mp3"))
        if not candidates:
            self._log.info(
                "Files configured using random in %r but no files "
                "found in that folder!",
                self.root,
            )
            return ""
        samples = sample(candidates, min(MOOD_SAMPLE_SIZE, len(candidates)))
        pick = self._apply_mood_filter(samples)
        output = str(pick.resolve())
        self._log.debug(
            "Picked %r as random file from all files in %r",
            output,
            pth.resolve(),
        )
        return output

    def _apply_mood_filter(self, samples: "List[Path]") -> Path:
        """
        Return the first sampled file inside the channel's mood window.

        Best-effort by design: files unknown to the DB and songs without a
        mood score always pass, an exhausted sample falls back to the first
        sample, and ANY database trouble degrades to an unfiltered pick —
        this picker must keep working without a DB (see the integration
        contract: never go silent). The window is read fresh on every pick.
        """
        try:
            with Session() as session:  # type: ignore
                mood_range = Channel.mood_range(session, self.channel_name)
                if mood_range is None:
                    return samples[0]
                low, high = mood_range
                for candidate in samples:
                    song = Song.by_filename(session, str(candidate.absolute()))
                    if (
                        song is None
                        or song.mood_score is None
                        or low <= song.mood_score <= high
                    ):
                        return candidate
                self._log.info(
                    "No sampled file inside mood range %r; picking "
                    "unfiltered",
                    mood_range,
                )
        except Exception:  # pylint: disable=broad-except
            self._log.warning(
                "Mood filter unavailable; picking unfiltered", exc_info=True
            )
        return samples[0]


class SmartPrefetchThread(Thread):
    """
    A daemon thread which runs the expensive "smart random" query in the
    background, ensuring that a result is prefetched and readily available when
    needed.

    :param channel_name: The name of the channel that is used to fetch
        statistics from
    :param queue: A concurrency queue. This thread provides the prefetched
        filename onto this queue. If the queue is full, the thread waits until
        it becomes available again.
    """

    daemon = True

    def __init__(
        self,
        config: Config,
        channel_name: str,
        queue: Queue[str],
        scoring_config: Mapping[ScoringConfig, int],
    ) -> None:
        super().__init__()
        self.channel_name = channel_name
        self.queue = queue
        self.scoring_config = scoring_config
        self._log = logging.getLogger(qualname(self))
        self._config = config

    def run(self) -> None:
        self._log.info("Smart random prefetcher started")
        with Session() as session:  # type: ignore
            # We use a "naive" random first so we have something quickly. The
            # "smart" query is much slower.
            mood_range = Channel.mood_range(session, self.channel_name)
            song = Song.random(  # type: ignore
                session,
                self.scoring_config[ScoringConfig.MAX_DURATION],
                mood_range=mood_range,
            )
            if song is None:
                self._log.error(
                    "Unable to prefetch a song using pure random. Is the DB "
                    "empty?"
                )
                return
            self._log.debug("Quick prefetch found song %r", song)
            self.queue.put(abspath(song.localpath), block=True, timeout=None)

        is_mysql = (
            self._config.get(ConfigKeys.DSN, "").lower().startswith("mysql")
        )

        # Now that we have something on the (threading) queue the player should
        # have picked this up and play that song. While that song is playing, we
        # can run the slow query to fetch the next song and put it on the queue.
        # The queue is blocking which will take care of proper
        # waiting/prefetching only if needed.
        while True:
            self._log.debug("Prefetching next song via smart random...")
            with Session() as session:  # type: ignore
                song = find_song(
                    session,  # type: ignore
                    self.scoring_config,
                    is_mysql,
                    channel_name=self.channel_name,
                )
            if song is None:
                self._log.error(
                    "Smart random did not find any songs. Is the DB empty?"
                )
                time.sleep(5)
            else:
                self._log.debug("Smart prefetch found song %r", song)
                self.queue.put(
                    abspath(song.localpath), block=True, timeout=None
                )


class SmartPrefetch(AbstractRandom):
    """
    An implementation which queries the database for a song that make "the most
    sense" to play next according to currently connected listeners and
    persistent state of songs.

    As the query can take a long time to execute, one result will always be
    prefetched ahead of time. So the *exact* calculation is always off by one
    "play".

    The same one-pick lag applies to the channel's mood window
    (``channel.mood_low``/``mood_high``): a threshold change from the web UI
    can take effect one song late, because one pick is already buffered.

    .. code-block:: ini
        :caption: Configuration Example

        [channel:example:autoplay]
        type = smart_prefetch

        ; No songs longer than this amount of seconds is returned
        max_duration = 600

        ; Bound the "smart random" scan to a random pool of this many candidate
        ; songs (fast + flat as the library grows). 0 or omitted = disabled
        ; (score the whole table). Only applies when no mood window is active.
        ; A few hundred is plenty; keep it modest, there is no hard upper clamp.
        candidate_pool_size = 500

        ; Consider users that have been offline since this amount of seconds to
        ; be "inactive"
        proofoflife_timeout = 120

        ; The "weight_*" variables define how important a given score is. The
        ; higher the value the more important it is. There is no upper bound. It
        ; uses a simple weighing calculation based on the sum of all weights.

        ; Negatively impacts song that have been played very recently
        weight_last_played = 10

        ; Positively impacts songs that have never been played
        weight_never_played = 4

        ; Positively affects songs that have been "liked" by users (only for
        ; those users that are actively listening)
        weight_user_rating = 4

        ; Adds additional randomness
        weight_randomness = 1
    """

    CONFIG_KEYS = {
        "max_duration",
        "proofoflife_timeout",
        "weight_last_played",
        "weight_never_played",
        "weight_randomness",
        "weight_user_rating",
    }

    def __init__(self, config: Optional[Config], channel_name: str) -> None:
        super().__init__(config, channel_name)
        self.queue: Queue[str] = Queue(maxsize=1)
        self.scoring_config: Dict[ScoringConfig, int] = {}

    def configure(self, cfg: Dict[str, Any]) -> None:
        self.scoring_config = {
            ScoringConfig.MAX_DURATION: int(cfg["max_duration"]),
            ScoringConfig.PROOF_OF_LIFE_TIMEOUT: int(
                cfg["proofoflife_timeout"]
            ),
            ScoringConfig.LAST_PLAYED: int(cfg["weight_last_played"]),
            ScoringConfig.NEVER_PLAYED: int(cfg["weight_never_played"]),
            ScoringConfig.RANDOMNESS: int(cfg["weight_randomness"]),
            ScoringConfig.USER_RATING: int(cfg["weight_user_rating"]),
            ScoringConfig.CANDIDATE_POOL_SIZE: self._config.get(
                ConfigKeys.CANDIDATE_POOL_SIZE,
                fallback=0,
                channel=self.channel_name,
                converter=int,
            ),
        }
        self._prefetcher = SmartPrefetchThread(
            self._config, self.channel_name, self.queue, self.scoring_config
        )
        self._prefetcher.start()

    def pick(self) -> str:
        item = self.queue.get(block=True, timeout=None)
        self.queue.task_done()
        return item


class WeightedRandom(AbstractRandom):
    """
    Picks the next song by weighted chance (see
    :mod:`wickedjukebox.core.weightedpick`). Every playable song can come up;
    how likely depends on when it last played, how recently its artist and
    album were heard, how big the artist's catalogue is and what people think
    of the song. Music that never played on the channel gets a fixed share of
    the picks.

    The pick is made at the moment a song is needed, so it knows everything
    that played before it (queued songs included) and follows a change of the
    channel's mood window (``channel.mood_low``/``mood_high``) immediately.

    It never goes silent: if nothing is playable inside the mood window, the
    window is ignored for that pick, and if the weighting fails for any reason
    a plain random song is played instead.

    Only ``type`` is required. Everything else has a default:

    .. code-block:: ini
        :caption: Configuration Example (the values shown are the defaults)

        [channel:example:autoplay]
        type = weighted_random

        ; Never pick songs of this many seconds or longer
        max_duration = 600

        ; How many randomly drawn songs are weighed against each other for
        ; one pick. A few hundred is plenty.
        pool_size = 400

        ; The share of picks that goes to music that never played on this
        ; channel, while there is any (0.15 = about one song in seven).
        ; 0 = new music gets no extra turns.
        fresh_share = 0.15

        ; How many never-played songs are weighed against each other
        fresh_pool_size = 60

        ; A song is back at about 63% of its weight this many days after it
        ; played, and practically at full weight after twice as long. It
        ; returns slowly at first: a week after it played it is at about 5%.
        song_recovery_days = 30

        ; An artist / an album is back at full weight this many songs after
        ; it was heard (0 = off). Right after, its weight is 0.
        artist_gap = 40
        album_gap = 60

        ; Artists / albums with more songs than this are damped, so a huge
        ; catalogue doesn't crowd out everybody else (0 = off). An artist
        ; with four times the cap gets half the weight per song.
        artist_cap = 100
        album_cap = 30

        ; Songs people love come up more often: the weight grows by this
        ; much per person (net of hates, up to 3 people).
        love_boost = 0.5

        ; The same for people who queued the song themselves (up to 2).
        queued_boost = 0.25

        ; Songs with more hates than loves: the weight is multiplied by this
        ; per person (up to 2 people). They are not removed altogether.
        hate_factor = 0.1

        ; yes = leave out the loves and hates of users whose old switch
        ; "my loves/hates affect random" is off for this channel.
        respect_user_switches = no

    Loves and hates of every user count, whether they are listening or not.

    The old web site had a per-user switch for that (the settings
    ``loves_affect_random`` and ``hates_affect_random``, which
    ``smart_prefetch`` obeys). No page can change those switches any more, so
    by default they are not looked at; ``respect_user_switches = yes`` brings
    them back.
    """

    CONFIG_KEYS: Set[str] = set()

    def __init__(self, config: Optional[Config], channel_name: str) -> None:
        super().__init__(config, channel_name)
        self.settings = PickSettings()
        self._rng = Random()
        self._pending: Deque[Play] = deque(maxlen=PENDING_PICKS)

    def configure(self, cfg: Dict[str, Any]) -> None:
        parser = self._config.load_config()
        section = f"channel:{self.channel_name}:autoplay"
        values: Dict[str, Any] = {}
        for field in fields(PickSettings):
            raw = parser.get(section, field.name, fallback=None)
            if raw is None:
                continue
            try:
                values[field.name] = parse_option(field.name, raw)
            except ValueError as exc:
                raise ConfigError(
                    f"The config-section {section!r} has an unusable value "
                    f"for {field.name!r}: {raw!r}"
                ) from exc
        try:
            self.settings = PickSettings(**values)
        except ValueError as exc:
            raise ConfigError(
                f"The config-section {section!r} is not usable: {exc}"
            ) from exc

    def pick(self) -> str:
        try:
            with Session() as session:  # type: ignore
                picked = pick_song(
                    session,
                    self.channel_name,
                    self.settings,
                    self._rng,
                    pending=list(self._pending),
                )
                if picked is not None:
                    self._pending.appendleft(
                        Play(
                            picked.song_id,
                            picked.artist_id,
                            picked.album_id,
                            datetime.now(),
                        )
                    )
                    self._log.info(
                        "Picked song %d (%s): last played %s, loved by %d, "
                        "hated by %d, queued by %d",
                        picked.song_id,
                        picked.localpath,
                        picked.last_played or "never",
                        picked.loves,
                        picked.hates,
                        picked.requesters,
                    )
                    return abspath(picked.localpath)
            self._log.warning(
                "The weighted pick found nothing. Playing a plain random "
                "song instead."
            )
        except Exception:  # pylint: disable=broad-except
            self._log.exception(
                "The weighted pick failed. Playing a plain random song "
                "instead."
            )
        return self._plain_random()

    def _plain_random(self) -> str:
        """
        The last resort: any playable song (inside the mood window if
        possible). An empty name when even that fails.
        """
        try:
            with Session() as session:  # type: ignore
                song = Song.random(  # type: ignore
                    session,
                    self.settings.max_duration,
                    mood_range=Channel.mood_range(session, self.channel_name),
                )
                if song is not None:
                    return abspath(song.localpath)
            self._log.error("No playable song found. Is the DB empty?")
        except Exception:  # pylint: disable=broad-except
            self._log.exception("The plain random pick failed as well.")
        return ""
