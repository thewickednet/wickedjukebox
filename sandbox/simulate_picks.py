#!/usr/bin/env python3
"""
Read-only dry run of the ``weighted_random`` picker against a real database.

It makes N picks in a row, as the daemon would, and reports what you would
have heard: how much new music, how often a song or an artist came back, how
the loved and hated songs fared compared with a random sample of the library,
and how long a pick takes on this machine.

It is SAFE FOR PRODUCTION: it only issues SELECTs on a connection that is
switched to read-only. Nothing is queued, played or recorded. The picks made
during the run are remembered in memory only, the same way the daemon
remembers the picks it handed out.

Usage (with the jukebox's Python, so the package and DB driver are there)
-----
  python simulate_picks.py                         # channel "wicked", 500 picks
  python simulate_picks.py --channel wicked --picks 2000
  python simulate_picks.py fresh_share=0.25 artist_gap=60   # try other values
  python simulate_picks.py --dsn "mysql+pymysql://user:pw@127.0.0.1/jukebox"

Every option of the picker can be overridden as ``name=value`` (see the
``WeightedRandom`` docs for the names).
"""

import argparse
import logging
import os
import statistics
import sys
import time
from collections import Counter
from dataclasses import fields, replace
from datetime import datetime, timedelta
from random import Random

from sqlalchemy import text
from sqlalchemy.orm import Session

from wickedjukebox.config import Config, ConfigKeys
from wickedjukebox.core.weightedpick import (
    PickSettings,
    Play,
    annotate,
    load_pool,
    parse_option,
    pick_song,
)
from wickedjukebox.model.db import sameta
from wickedjukebox.model.db.library import Artist
from wickedjukebox.model.db.playback import Channel

# A pre-existing DynamicPlaylist problem can log a traceback on every pick.
logging.disable(logging.CRITICAL)

DESCRIPTION = "Read-only dry run of the weighted_random picker."

#: How many random songs stand in for "the library" in the comparison.
SAMPLE_SIZE = 5000

GROUPS = (
    ("never played", lambda song: song.last_played is None),
    ("loved", lambda song: song.loves > song.hates),
    ("hated", lambda song: song.hates > song.loves),
    ("queued by a person", lambda song: song.requesters > 0),
)


def parse_settings(pairs):
    known = sorted(field.name for field in fields(PickSettings))
    values = {}
    for pair in pairs:
        name, _, raw = pair.partition("=")
        if name not in known:
            sys.exit(f"Unknown option {name!r}. Known: {known}")
        try:
            values[name] = parse_option(name, raw)
        except ValueError as exc:
            sys.exit(f"Unusable value in {pair!r}: {exc}")
    try:
        return PickSettings(**values)
    except ValueError as exc:
        sys.exit(f"Unusable settings: {exc}")


def percent(part, whole):
    return f"{100.0 * part / whole:.1f}%" if whole else "n/a"


def library_sample(session, channel, settings, rng):
    """A random sample of the songs the picker may choose from, with the
    same facts attached that the picker sees (so the comparison is fair)."""
    sample = load_pool(
        session,
        channel.id,
        replace(settings, pool_size=SAMPLE_SIZE),
        Channel.mood_range(session, channel.name),
        rng,
    )
    annotate(
        session,
        sample,
        channel.id if settings.respect_user_switches else None,
    )
    return sample


def main():
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("--channel", default="wicked")
    parser.add_argument("--picks", type=int, default=500)
    parser.add_argument(
        "--minutes", type=float, default=4.0, help="pretend song length"
    )
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--dsn", default=os.environ.get("WJ_DSN"))
    parser.add_argument("settings", nargs="*", metavar="name=value")
    args = parser.parse_args()

    settings = parse_settings(args.settings)
    sameta.connect(args.dsn or Config().get(ConfigKeys.DSN))
    connection = sameta.Session.bind.connect()
    connection.execute(text("SET SESSION TRANSACTION READ ONLY"))
    session = Session(bind=connection)

    channel = Channel.by_name(session, args.channel)
    if channel is None:
        sys.exit(f"Unknown channel {args.channel!r}.")

    rng = Random(args.seed)
    now = datetime.now()
    pending, picks, timings = [], [], []
    #: Per pick: how long ago (in days, at the pretended time of the pick)
    #: the song had played before. None = never.
    ages = []
    for _ in range(args.picks):
        started = time.perf_counter()
        picked = pick_song(
            session, args.channel, settings, rng, pending=pending, now=now
        )
        timings.append((time.perf_counter() - started) * 1000)
        if picked is None:
            sys.exit("Nothing playable was found.")
        picks.append(picked)
        ages.append(
            None
            if picked.last_played is None
            else (now - picked.last_played).total_seconds() / 86400
        )
        pending.insert(
            0, Play(picked.song_id, picked.artist_id, picked.album_id, now)
        )
        now += timedelta(minutes=args.minutes)

    count = len(picks)
    sample = library_sample(session, channel, settings, rng)
    artists = [pick.artist_id for pick in picks]
    back_to_back = sum(1 for a, b in zip(artists, artists[1:]) if a == b)
    within_10 = sum(
        1 for i, a in enumerate(artists) if a in artists[max(0, i - 10) : i]
    )
    within_gap = sum(
        1
        for i, a in enumerate(artists)
        if a in artists[max(0, i - settings.artist_gap) : i]
    )
    per_artist = Counter(artists)
    names = dict(
        session.query(Artist.id, Artist.name)
        .filter(Artist.id.in_([a for a, _ in per_artist.most_common(8)]))
        .all()
    )
    played_before = sorted(age for age in ages if age is not None)

    print(f"channel {args.channel!r}: {count} picks")
    print(f"settings: {settings}")
    print()
    print("what you would have heard")
    if played_before:
        print(
            "  days since the song last played: "
            f"median {statistics.median(played_before):.0f}, "
            f"shortest {played_before[0]:.1f}"
        )
        for days in (1, 7, 30):
            again = sum(1 for age in played_before if age < days)
            print(
                f"  heard again within {days:2d} days:   "
                f"{again} of {count} ({percent(again, count)})"
            )
    print(
        "  same song twice in this run: "
        f"{count - len({pick.song_id for pick in picks})}"
    )
    print(f"  same artist back to back:    {back_to_back}")
    print(f"  artist again within 10:      {percent(within_10, count)}")
    print(
        f"  artist again within {settings.artist_gap}:      "
        f"{percent(within_gap, count)}"
    )
    print(
        f"  different artists:           {len(per_artist)}"
        f" (albums: {len({pick.album_id for pick in picks})})"
    )
    print(
        "  most played artists:         "
        + ", ".join(
            f"{names.get(a, a)} ({n})" for a, n in per_artist.most_common(8)
        )
    )
    print()
    print(
        "share of                  picks   library "
        f"(a random sample of {len(sample)} playable songs)"
    )
    for label, test in GROUPS:
        print(
            f"  {label:22s} "
            f"{percent(sum(1 for pick in picks if test(pick)), count):>6s}"
            f"   {percent(sum(1 for song in sample if test(song)), len(sample)):>6s}"
        )
    print()
    timings.sort()
    print(
        "time per pick:            "
        f"median {statistics.median(timings):.0f} ms, "
        f"95% under {timings[int(0.95 * (count - 1))]:.0f} ms, "
        f"slowest {timings[-1]:.0f} ms"
    )
    session.close()
    connection.close()


if __name__ == "__main__":
    main()
