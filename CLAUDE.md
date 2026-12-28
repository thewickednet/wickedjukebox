# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Wicked Jukebox is a multi-channel music jukebox backend (v3 rewrite, package version `3.0.0a7`). A "channel" is a long-running process that plays music through a pluggable player backend (currently MPD), picking songs via configurable autoplay/queue strategies and committing playback statistics to a MariaDB/MySQL database. Targets Python 3.13 (`python_requires>=3.13`) and is pinned to **SQLAlchemy < 2.0**.

## Development Setup

The canonical environment is bootstrapped with [fabric](http://www.fabfile.org) (tasks live in `fabfile.py`). It creates a virtualenv at `./env`, so most tools are invoked as `./env/bin/<tool>`.

```bash
fab develop          # full setup: venv, pip install -e .[dev,test], DB container, dev seed, pre-commit, sampledata
fab run-db-container # start ephemeral MariaDB container + rewrite *.ini with the dynamic DB port + alembic upgrade head
fab build_mpd        # build the wickedjukebox/mpd docker image (Dockerfile)
fab run_mpd <mp3_path> [--port=6600]  # run MPD in an ephemeral container for testing
```

`db_container.sh` runs a throwaway MariaDB 10 container (db/user/pass all `jukebox`, root `rootpw`) on a **dynamic host port** — `fab run-db-container` discovers that port and substitutes it into `alembic.ini` and `.wicked/wickedjukebox/config.ini`. Data is **not** persistent. `makemusic.bash` uses ffmpeg to generate `sampledata/` (sine-wave MP3s with metadata) for testing.

## Configuration

Config is loaded via [config-resolver](https://config-resolver.readthedocs.io) under app `wickedjukebox`, group `wicked`, filename `config.ini` — i.e. the active file is typically `.wicked/wickedjukebox/config.ini` (or XDG paths). Copy from `config.ini.dist`. The database DSN lives in `[core] dsn=`. Alembic is configured separately via `alembic.ini` (copy from `alembic.ini.dist`); its `sqlalchemy.url` is read from the same config in `alembic/env.py`.

Component behaviour is selected per channel via ini sections `[channel:<channel-name>:<component>]`, each with a `type` option (see "Architecture"). A `type = null` disables that component.

## Running the Application

Two console entry points are installed (see `setup.py`):

```bash
run-channel -c <channel-name> [-v]   # run a channel's playback loop (-v repeatable for verbosity)
jukebox-admin rescan <path>          # scan a directory tree for .mp3 files and import metadata into the DB
```

## Testing

Tests **require a running MariaDB with migrations applied** — `conftest.py` reads the DSN from the resolved config, runs `alembic upgrade head`, and wraps each test in a transaction that is rolled back (fixtures: `dbsession`, `default_data`).

```bash
fab test                  # spin up DB container, then run pytest with the configured DSN
fab test --cover          # add coverage (term-missing + coverage.xml, branch coverage)
fab test --lf             # only re-run last-failed
fab test --autorun        # re-run on file changes via entr
./env/bin/pytest test/test_components.py::test_name   # run a single test (DB must already be up & migrated)
```

CI (`.github/workflows/ci.yaml`, Python 3.13) runs `pre-commit run --all`, then provisions MariaDB, configures the ini files, runs `alembic upgrade head`, and runs `pytest`.

## Linting & Formatting

`pre-commit` runs **black** and **isort** (both `line-length = 80`, isort uses the black profile) plus check-yaml and trailing-whitespace. `pylint` and `flake8` (max-line-length 80) are also used; VS Code is configured for `typeCheckingMode: strict`. Legacy files matching `wickedjukebox/demon*` are excluded from pre-commit.

## Architecture

### The channel tick loop (`channel.py`)
`Channel.run()` loops calling `tick()` every `tick_interval_s` seconds. Each tick: enqueues a next song if the player is empty (`queue.dequeue()` else `random.pick()`), starts playback if autoplay is on, relays IPC state (current song, progress) and handles SKIP commands, injects a jingle once `songs_since_last_jingle` exceeds the jingle interval, tops the player up when it is nearly out of music, and writes the songs that were played to the history (`ChannelStat`). The loop swallows exceptions per-tick so a single failure never kills the channel.

Writing the history (rules that are easy to break; tests in `test/test_play_history.py`, on a simulated player):

- **A song is written once, at whichever comes first:** the player is about to run out (`_record_plays()`, right before the next song is picked), or the player no longer holds the file (`_watch_player()`, at the end of every tick).
- **Never write `player.current_song` to the history.** When the player is nearly out of music, the file that plays is often the jingle queued behind the song, and a short song can come and go between two ticks. The old code did this and lost one play in three on the LAN box.
- **Write before `_enqueue()`.** The picker looks in the history for the songs before the one it picks.
- **A skipped song needs `_mark_skipped()`**, or it counts as played once the player has dropped it.
- **`player.unplayed` must drop a file when it is over or skipped** (MPD: consume mode, set in `connect()`). A player which keeps played files would get none of them recorded.
- **A failed history write is logged, never raised** (`_settle()`): it runs right before the next song is queued and must not delay it.

### Pluggable components (`component/`)
A `Channel` is composed of five swappable components, each an `ABC` with `Null*` no-op implementations:

| Component | Interface | Implementations (config `type`) |
|-----------|-----------|----------------------------------|
| Player    | `AbstractPlayer` (`player.py`) | `mpd` (`MpdPlayer`), `null` |
| Autoplay  | `AbstractRandom` (`random.py`) | `weighted_random`, `smart_prefetch`, `allfiles_random`, `null` |
| IPC       | `AbstractIPC` (`ipc.py`)       | `db`, `fs`, `null` |
| Queue     | `AbstractQueue` (`queue.py`)   | `db` (`DatabaseQueue`), `null` |
| Jingle    | `AbstractJingle` (`jingle.py`) | `fs` (`FileBasedJingles`), `null` |

Components are wired together by **`make_component_getter`** in `component/__init__.py`: it maps a config `type` string to a class, instantiates it, then calls `instance.configure(...)` with the keys declared in that class's `CONFIG_KEYS`. `cli/run_channel.py:make_channel` calls the resulting `get_player/get_autoplay/get_ipc/get_queue/get_jingle` factories to build a `Channel`. To add a new implementation: subclass the relevant `Abstract*`, declare `CONFIG_KEYS`, and register it in the `clsmap` of the matching getter.

### Taking songs from the queue (`DatabaseQueue.dequeue`)
djukebox changes the same `queue` table at the same time, so `dequeue` must follow these rules:

- **`QueueItem.lock()` must be the first query in the transaction.** It locks the channel, then its queue items, in the same order as djukebox's `Queue.lock_channel()`. A normal read before that can cause error 1020 (`innodb_snapshot_isolation` on) or skip or repeat songs (off).
- **Change queue items by ID, not with a bulk `UPDATE` or `DELETE`.** On a small table, MariaDB may read and lock every row, even when filtering by channel, and daemons for different channels can deadlock.
- **Read everything you need before the commit**, because djukebox can remove the item right after it.
- Errors 1020 and 1213 (deadlock) are retried straight away, but only as a backup: the retries can hide missing locks. Run `test/test_database_queue.py` with `innodb_snapshot_isolation` both on and off.

### Config abstraction (`config.py`)
`ConfigKeys` enumerates every config value and where it lives via `ConfigOption(scope, section, subsection)`. `ConfigScope.CORE` → `[core]`; `ConfigScope.CHANNEL` → `[channel:<channel-name>:<section>]`. Use `Config.get(...)` for single values and `Config.dictify(...)` to pull a whole component section (validates against expected keys, raises `ConfigError` on mismatch).

### Data model & migrations (`model/db/`)
SQLAlchemy declarative models split by domain (`library`, `playback`, `stats`, `auth`, `settings`, `lastfm`, `events`, `logging`, `webui`). The shared `Base`, `Session` (scoped session), and `connect(dsn)` live in `model/db/sameta.py`; entry points call `connect(dsn)` once at startup. `model/db/__init__.py` imports every module so **Alembic autogenerate can see the full schema** — any new model module must be added there. Migrations live in `alembic/versions/`; `alembic/env.py` binds `target_metadata = sameta.Base.metadata`. Models commonly expose `by_name`/`by_filename`/`by_song` classmethod finders.

### Weighted song selection (`core/weightedpick.py`, autoplay `weighted_random`)
The recommended picker. Each candidate gets a weight and is picked with a chance equal to its share of the total, so no rule "always wins". The rules: recency (a song recovers over weeks), spacing (artist and album stay away for a number of songs), catalogue size (huge artists/albums are damped), and the crowd (loves, hates, and who queued the song themselves; everyone counts, listening or not). Songs never played on the channel get a fixed share of picks (`fresh_share`). Every option has a default; `WeightedRandom`'s docstring lists them.

- **The weighting rules are plain functions with no database** (`choose()` and the `*_factor` functions): test them in `test/test_weightedpick.py`. The loaders and `pick_song()` are tested against MariaDB in `test/test_weightedpick_db.py`, the component in `test/test_weighted_random.py`.
- **The pick runs inside `Channel._enqueue()`, a few seconds before the music runs out.** Keep it fast: no query may read the whole `song` table on every pick (the pool is drawn by random ids; `ORDER BY RAND()` is only the fallback for small results). Check the time with `sandbox/simulate_picks.py`.
- **Play statistics are joined per channel** (`ChannelStat.channel_id == channel_id` in the join). `smart_prefetch` joins them for all channels, which mixes their histories.
- **A pick is only recorded when its song ends**, so the component remembers its latest picks (`pending`) and `pick_song()` treats them as just played. Without that the same song or artist can be handed out twice in a row.
- **Never silent:** nothing inside the mood window → the pick is repeated without it; the weighting fails or finds nothing → `Song.random()`; only an empty library gives `""`.
- **Everyone's loves and hates count.** The old per-user switches (settings `loves_affect_random`/`hates_affect_random`, which `smart_prefetch` obeys) are only read with `respect_user_switches = yes`, and then only the rows of the picking channel. No page can change those switches any more, and on the live database every stored one is off: obeying them by default would switch loves and hates off for nearly everybody.
- **Keep `expm1` in `recency_factor()`.** `1 - exp(...)` rounds plays of a moment ago to exactly 0, and a two-song library then can't tell which song is older and repeats one. The square in the formula is deliberate as well: without it a dry run on 75,000 songs repeated songs within days.
- **The new-music share uses `choose(strict=True)`**: a new album's songs are all by one artist, so without it "the least bad of them" would bring that artist back every few songs.
- `sandbox/simulate_picks.py` makes N picks against a real database without writing anything and reports what would have played. Use it before changing a default.

### Smart song selection (`core/smartfind.py`)
`smart_prefetch` autoplay scores candidate songs in SQL, weighting last-played recency, never-played status, randomness, and aggregated user ratings (love/hate "standings" from users whose `proof_of_listening` is recent). Weights and cutoffs come from the `[channel:*:autoplay]` config (`weight_*`, `max_duration`, `proofoflife_timeout`). `random.py` runs prefetch on a background thread.

Kept for rollback; two known limits are why `weighted_random` exists. **The highest score always wins**, so with the usual weights a never-played song beats every played one: after an upload it plays only the new songs until all were heard once. And **nothing updates `proof_of_listening` any more** (djukebox keeps presence in Redis), so loves and hates never count.

### Smart-playlist parser (`smartplaylist/parser.py`)
A `ply` (lex/yacc) grammar that compiles a human-friendly filter string (e.g. `artist contains "tool" and not genre is "pop"`) into a SQLAlchemy query for dynamic playlists.

**Values are bound parameters, never SQL text.** `parse_query()` returns a `Filter(sql, values)`: `sql` holds only column names (`COLUMNS`), operators and `:dpl_N` placeholders, and `DynamicPlaylist.apply_to` hands `values` to the database with `bindparams()`. Don't paste a value into the SQL again: a value ending in a backslash was enough to run the next value as SQL, in both random pickers (`test/test_dynamic_playlist.py`).

### Audio scanner (`scanner.py`)
Walks a path for `.mp3` files (`SUPPORTED_FILETYPES`), reads tags via `mutagen` into `Song` rows, and upserts them (`session.merge`). Invoked through `jukebox-admin rescan`.

## Notes

- `sandbox/` contains throwaway GStreamer experiments — not part of the application.
- Full prose docs are in `doc/` (Sphinx) and published at https://thewickednet.github.io/wickedjukebox/.
- `TODO.md` tracks known rough edges (e.g. timezone-aware datetimes, prefetch dedup, file-based IPC for easier testing).
