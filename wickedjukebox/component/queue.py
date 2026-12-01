"""
This module contains implementations for user-based queuing systems.
"""

import logging
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional, Set

from sqlalchemy.exc import OperationalError

from wickedjukebox.config import Config
from wickedjukebox.logutil import qualname, qualname_repr
from wickedjukebox.model.db.playback import QueueItem
from wickedjukebox.model.db.sameta import Session

#: MariaDB errors which are solved by running the transaction again: "Record has
#: changed since last read" and "Deadlock found".
RETRY_ERRORS = {1020, 1213}
MAX_ATTEMPTS = 3


@qualname_repr
class AbstractQueue(ABC):
    """
    This class provides the interface for queuing implementations
    """

    CONFIG_KEYS: Set[str] = set()

    def __init__(self, config: Optional[Config], channel_name: str) -> None:
        self._channel_name = channel_name
        self._config = config or Config()
        self._log = logging.getLogger(qualname(self))
        self.last_dequeued_user_id: Optional[int] = None

    def configure(self, cfg: Dict[str, Any]) -> None:
        """
        Process configuration data from a configuration mapping. The
        required keys depend on the specific random type.
        """

    @abstractmethod
    def dequeue(self) -> str:
        """
        Return the filename of the song that should be played next.
        """


class NullQueue(AbstractQueue):
    """
    A queue which only logs operations, but always returns an empty filename.

    .. code-block:: ini
        :caption: Configuration Example

        [channel:example:queue]
        type = null
    """

    def dequeue(self) -> str:
        self._log.debug("Dequeuing nothing")
        return ""


class DatabaseQueue(AbstractQueue):
    """
    A queue which is backed by a database storage. This uses the ``queue`` table
    from the default DB-Schema.

    .. code-block:: ini
        :caption: Configuration Example

        [channel:example:queue]
        type = db
    """

    def dequeue(self) -> str:
        attempt = 1
        while True:
            try:
                return self._dequeue()
            except OperationalError as exc:
                # Without a retry, we would only try again on the next tick,
                # which can leave a gap in the music.
                code = exc.orig.args[0] if exc.orig and exc.orig.args else None
                if code not in RETRY_ERRORS or attempt >= MAX_ATTEMPTS:
                    raise
                self._log.info(
                    "Error %s while dequeuing (attempt %d of %d). Retrying.",
                    code,
                    attempt,
                    MAX_ATTEMPTS,
                )
                attempt += 1

    def _dequeue(self) -> str:
        with Session() as session:  # type: ignore
            QueueItem.lock(session, self._channel_name)  # type: ignore
            queue_item = QueueItem.next(session, self._channel_name)  # type: ignore
            if not queue_item:
                self._log.debug("No item on queue at position 0")
                self.last_dequeued_user_id = None
                return ""
            # Read everything we need before the commit. After that, djukebox
            # can remove the item, but we still need to play its song.
            user_id = queue_item.user_id  # type: ignore
            song = repr(queue_item.song)  # type: ignore
            filename = queue_item.song.localpath  # type: ignore
            QueueItem.advance(session, self._channel_name)  # type: ignore
            session.commit()  # type: ignore
            self.last_dequeued_user_id = user_id
            self._log.debug("Dequeued %s", song)
            return filename
