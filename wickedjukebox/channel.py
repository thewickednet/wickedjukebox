import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from time import sleep
from typing import Dict, List, Optional, Set

from sqlalchemy.orm import Session as TSession

from wickedjukebox.component.ipc import AbstractIPC, Command, NullIPC
from wickedjukebox.component.jingle import AbstractJingle, NullJingle
from wickedjukebox.component.player import AbstractPlayer, NullPlayer
from wickedjukebox.component.queue import AbstractQueue, NullQueue
from wickedjukebox.component.random import AbstractRandom, NullRandom
from wickedjukebox.exc import WickedJukeboxException
from wickedjukebox.logutil import qualname
from wickedjukebox.model.db.library import Song
from wickedjukebox.model.db.playback import Channel as DbChannel
from wickedjukebox.model.db.sameta import Session
from wickedjukebox.model.db.stats import ChannelStat, UserSongStat

LOG = logging.getLogger(__name__)


@dataclass
class _Held:
    """A file the player was seen to hold."""

    filename: str
    #: Whether the history is done with this file: either it is written
    #: there, or it has to stay out of it (a jingle, a skipped song).
    settled: bool = False


class Channel:
    def __init__(
        self,
        name: str = "",
        tick_interval_s: int = 5,
        autoplay: bool = True,
        queue: AbstractQueue = NullQueue(None, ""),
        random: Optional[AbstractRandom] = None,
        player: AbstractPlayer = NullPlayer(None, ""),
        ipc: AbstractIPC = NullIPC(None, ""),
        jingle: AbstractJingle = NullJingle(None, ""),
    ):
        self.name = name
        self.player = player
        self.ipc = ipc
        self.queue = queue
        self.random = random or NullRandom(None, name)
        self.jingle = jingle
        self.tick_interval_s = tick_interval_s
        self.autoplay = autoplay
        self.ticks = 0
        self.keep_running = True
        self._log = logging.getLogger(qualname(self))
        self._queued_songs: Dict[str, int] = {}  # Maps filename -> user_id
        self._held: List[_Held] = []  # What the player held at the last look
        self._jingles: Set[str] = set()  # Every jingle given to the player

    def _cleanup_queued_song(self, filename: str) -> None:
        """Remove a song from the tracking dictionary if present."""
        if filename in self._queued_songs:
            del self._queued_songs[filename]

    def _log_skip_stats(self, filename: str) -> None:
        """
        Count a skip for the song *filename*. The caller has to read the
        name **before** it tells the player to skip: afterwards the player
        already reports the next song.
        """
        if filename == "":
            LOG.debug(
                "Nothing is currently playing. Nothing committed to history"
            )
            return

        with Session() as session:  # type: ignore
            session: TSession
            song = Song.by_filename(session, filename)
            if song is None:
                LOG.warning(
                    (
                        "No song found with filename %r in database. "
                        "Not committing it to history."
                    ),
                    filename,
                )
                return
            channel = DbChannel.by_name(session, self.name)
            if channel is None:
                raise WickedJukeboxException(
                    f"No channel with name {self.name!r} found!"
                )
            stat = ChannelStat.by_song(session, song, channel)
            stat.skipped = (stat.skipped + 1) if stat.skipped else 1  # type: ignore
            session.commit()

        # Clean up tracking dict to prevent memory leak
        self._cleanup_queued_song(filename)

    def _settle(self, held: _Held) -> None:
        """
        Write the song *held* to the history, unless the history is done with
        it.
        """
        if held.settled:
            return
        held.settled = True
        try:
            self._commit_song_to_history(held.filename)
        except Exception:  # pylint: disable=broad-except
            # The music matters more than the history. This runs right before
            # the next song is queued: a play that cannot be written must not
            # hold that up. It is reported and not tried again.
            self._log.exception(
                "Could not write %r to the history", held.filename
            )

    def _record_plays(self) -> None:
        """
        Write every song to the history which the player was seen to hold.

        To call when the player runs out of music: those songs are over, or
        will be in a moment. The next song is picked right after, and the
        picker has to find them in the history.
        """
        for held in self._held:
            self._settle(held)

    def _watch_player(self) -> None:
        """
        Note which files the player holds. Songs it held at the last look and
        no longer holds were played: write them to the history.

        The file that is playing says nothing about what was played. It may be
        a jingle, and a short song can come and go between two ticks.
        """
        waiting = Counter(self.player.unplayed)
        held_now = []
        for held in self._held:
            if waiting[held.filename] > 0:
                waiting[held.filename] -= 1
                held_now.append(held)
            else:
                self._settle(held)
        for filename in waiting.elements():
            # Seen for the first time. This includes what a previous process
            # of this channel left in the player.
            held_now.append(_Held(filename, settled=filename in self._jingles))
        self._held = held_now

    def _mark_skipped(self, filename: str) -> None:
        """
        Keep the skipped song *filename* out of the history: it will be gone
        from the player without having been played.
        """
        for held in self._held:
            if held.filename == filename and not held.settled:
                held.settled = True
                return

    def _commit_song_to_history(self, filename: str) -> None:
        if filename == "":
            LOG.debug(
                "Nothing is currently playing. Nothing committed to history"
            )
            return

        with Session() as session:  # type: ignore
            session: TSession
            song = Song.by_filename(session, filename)
            if song is None:
                LOG.warning(
                    (
                        "No song found with filename %r in database. "
                        "Not committing it to history."
                    ),
                    filename,
                )
                return
            channel = DbChannel.by_name(session, self.name)
            if channel is None:
                raise WickedJukeboxException(
                    f"No channel with name {self.name!r} found!"
                )
            stat = ChannelStat.by_song(session, song, channel)
            stat.lastPlayed = datetime.now()
            stat.played = (stat.played + 1) if stat.played else 1  # type: ignore

            # Track user-queued song statistics
            user_id = self._queued_songs.get(filename)
            if user_id is not None:
                user_song_stat = UserSongStat(
                    user_id=user_id, song_id=song.id, when=datetime.now()
                )
                session.add(user_song_stat)

            # Clean up tracking dict to prevent memory leaks
            self._cleanup_queued_song(filename)

            session.commit()

    def _enqueue(self) -> None:
        next_song = self.queue.dequeue() or self.random.pick()
        if next_song:
            self.player.enqueue(next_song, is_jingle=False)
            # Track user_id for queued songs
            # Using getattr for backward compatibility with mocked queues in tests
            user_id = getattr(self.queue, "last_dequeued_user_id", None)
            if user_id is not None:
                self._queued_songs[next_song] = user_id

    def tick(self) -> None:
        self._log.debug("tick")

        if self.player.is_empty:
            self._record_plays()
            self._enqueue()

        if not self.player.is_playing:
            if not self.autoplay:
                self._log.info(
                    "Player is currently not playing (paused or stopped). "
                    "Autoplay is disabled -> Not doing anything."
                )
                return
            else:
                self.player.play()

        do_skip = self.ipc.get(Command.SKIP)
        self.ipc.set(Command.CURRENT_SONG, self.player.current_song)
        self.ipc.set(Command.PROGRESS, self.player.progress)

        if self.player.songs_since_last_jingle > self.jingle.interval:
            self._log.debug("Jingle interval surpassed. Enqueueing new jingle.")
            jingle = self.jingle.pick()
            if jingle:
                self._jingles.add(jingle)
                self.player.enqueue(jingle, is_jingle=True)
            else:
                self._log.debug("no jingle available.")

        if self.player.remaining_seconds <= self.tick_interval_s:
            self._log.debug(
                "Internal player only has %d seconds left on its queue. "
                "Enqueueing new song.",
                self.player.remaining_seconds,
            )
            self._record_plays()
            self._enqueue()

        if do_skip:
            self._log.info("Skipping (via external request)")
            skipped_song = self.player.current_song
            self._enqueue()
            self.player.skip()
            self._mark_skipped(skipped_song)
            self._log_skip_stats(skipped_song)
            self.ipc.set(Command.SKIP, False)

        self._watch_player()
        self.ticks += 1

    def run(self) -> None:
        self._log.info("Starting channel %r", self.name)
        self._log.info("Player type: %r", self.player)
        self._log.info("IPC type: %r", self.ipc)
        self._log.info("Queue type: %r", self.queue)
        self._log.info("Random type: %r", self.random)
        self._log.info("Jingle type: %r", self.jingle)
        self._log.info("Tick interval: %ss", self.tick_interval_s)
        while self.keep_running:
            try:
                self.tick()
            except KeyboardInterrupt:
                self._log.info("Caught SIGINT. Bye!")
                self.keep_running = False
            except Exception:  # pylint: disable=broad-except
                self._log.exception("Unhandled exception")
            sleep(self.tick_interval_s)
        self._log.info("Stopping channel %r", self.name)
