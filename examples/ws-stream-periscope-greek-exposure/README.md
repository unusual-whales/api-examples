# Stream Periscope Greek Exposure to a Partitioned Parquet Store

This python script streams the `periscope` websocket channel to a Hive-partitioned Parquet store on local disk, and ships DuckDB views that query it **while the stream is still running**.

The intended reader is an AI agent working on someone's behalf, so this file states the schema, the file layout, and the things that are still unknown, rather than glossing over them.

## What this does

- Connects to the websocket and joins one channel: `periscope`.
  Unlike `gex_strike_expiry:{ticker}`, this channel takes no ticker suffix.
  One join gets you every ticker it publishes.
- Reassembles each logical snapshot from the several messages it arrives in.
- Writes one Parquet file per completed snapshot, atomically, into `data/parquet/snapshot_date=.../ticker=.../hour=.../`.
- Compacts each closed hour into a single `hour.parquet`, automatically.
- Automatic reconnect (tries 5 times before it quits).

## Why Parquet and not a DuckDB file

A DuckDB database file allows one writer **or** many readers, never both.
The streamer holding that file open would block exactly the intraday queries this example exists to serve.

Parquet takes no lock.
The streamer writes new files, and any number of readers query the finished ones at any time, including the DuckDB CLI in another terminal.

Parquet is also portable to pandas, polars, Spark and anything else, archiving or dropping a day is a directory move, and this narrow schema compresses well.

The one cost is that write-time deduplication is impossible, so it moves into a shipped view.
That view is needed anyway, to absorb duplicate snapshots after a reconnect replay.

## The channel

```
websocat "wss://api.unusualwhales.com/socket?token={MY_API_TOKEN}"
{"channel": "periscope", "msg_type": "join"}
```

Messages arrive as `["periscope", {payload}]`:

```json
["periscope", {
  "ticker": "SPX",
  "timestamp": 1726670396000,
  "total_rows": 11987,
  "has_more": true,
  "rows": [
    {"strike": "5200", "expiry": "2026-07-02", "gamma": 1234.5, "charm": -12.3, "vanna": 4.5}
  ]
}]
```

- One logical snapshot is split across several messages.
  `has_more` stays `true` until the final chunk, which carries `has_more: false`.
- `total_rows` is the expected row count for the whole snapshot, so the row counts across its chunks should sum to it.
- Chunks carry exactly 1,024 rows, except the last one of a snapshot.
- Tickers observed on 2026-08-20 are `SPX`, `XSP`, `VIX` and `NANOS`.
  Nothing here hard-codes that list: whatever arrives is persisted.
- `timestamp` is minute-aligned and shared by **every ticker in the same cycle**, so it identifies a cycle rather than a per-ticker publish time.
- Snapshots arrive every 60 seconds, and each one is delivered about 71 seconds after the timestamp it carries.
  Both figures held around the clock in testing, not just during market hours.

## Buffering: why one write per message fails

This is the most common way a streaming consumer falls over, so it is worth stating plainly.

One periscope snapshot does not arrive as one message.
The channel sends up to 1,024 rows per message and keeps `has_more` set to `true` until the last one.
A single SPX snapshot is therefore 17 separate websocket messages carrying one logical thing.

**The buffer is `state["pending"]`**, a dict keyed by `(ticker, snapshot_ms)`.
Each arriving message does only this:

```python
entry["rows"].extend(parse_payload(payload, logger))
entry["chunks"] += 1
```

A JSON decode, a validity check, and a list append.
No syscalls, no disk.
The write is gated on a completely different condition:

```python
if not has_more:
    pending.pop(key, None)
    finalize_snapshot(key, entry, state, logger, complete=True)
```

**The trigger is the snapshot being complete, not a message arriving.**
That one distinction is the whole strategy.

### What it saves

| | One write per message | This script |
|---|---|---|
| SPX, one snapshot | 17 writes | 1 |
| All four tickers, one cycle | 24 writes | 4 |
| Per day at a 60 second cadence | 34,560 | 5,760 |

For Parquet the naive cost is worse than that ratio suggests.
Every file carries its own schema, footer and row group statistics, so a 1,024 row fragment is mostly overhead.
Buffering to the full 16,386 rows is what lets zstd and dictionary encoding work at all: the snapshot lands as one 302 KB file instead of 17 fragments that together would be considerably larger.

### Why the naive version cannot keep up

A websocket connection has a bounded receive buffer.
Call `pq.write_table()` once per payload and you are sitting in a filesystem syscall while the server keeps sending.
The buffer fills, and you are either dropped or permanently behind.
Reconnecting makes it worse, because the server restarts a snapshot from the beginning after a fresh join, so you receive the same rows again while still behind.

Three things keep the receive loop free:

1. **Per-message cost is a list append.** Microseconds.
2. **The snapshot write is inline, but rare.** Measured in the committed log, SPX goes from `Completed` to `Wrote 16386 rows` in 26 to 54 ms, once a minute. That is affordable on the event loop.
3. **Compaction is not affordable, so it does not run there.** Merging 51 files and 835,688 rows took 506 ms. It runs in a worker thread through `asyncio.to_thread`, behind this guard:

```python
task = state.get("compaction_task")
if task and not task.done():
    return  # A previous compaction is still going, let it finish
```

If a merge runs long, cycles are skipped rather than queued behind each other.

### The buffer is bounded, which is the other half

Buffering until a completion signal is only safe if the buffer cannot grow without limit.
A final chunk lost to a mid-snapshot reconnect would otherwise pin its rows in memory forever.
Two guards prevent that:

- `reap_stale_snapshots()` runs after every message, and also on each 5 second `RECV_POLL` wake-up during silence.
  Anything older than `SNAPSHOT_TIMEOUT` (180 seconds) is written and dropped, logged as incomplete.
- `flush_pending()` drains everything on timeout, on error, and before every reconnect.

Memory is therefore capped at roughly one cycle of in-flight rows, and nothing buffered is ever silently discarded.

## Run the script

From the directory containing `ws_stream_periscope_greek_exposure.py` and `requirements.txt`:

1. Create a virtual environment using `venv`
```
$ python3 -m venv .venv
```

2. Activate the virtual environment
```
$ source .venv/bin/activate
```

3. Install the required packages
```
$ pip install -r requirements.txt
```

4. Put your API token in a `.env` file **in this directory**, alongside the script
```
$ cp .env.example .env
```
```
UW_TOKEN=your_token_here
```
`examples/.gitignore` ignores `.env` throughout the examples tree, so it cannot be committed by accident.

5. Launch the script
```
$ python ws_stream_periscope_greek_exposure.py
```

6. Exit the script with `Ctrl+C`

Progress goes to `periscope_greek_exposure.log`, not to the terminal.
Watch it with `tail -f periscope_greek_exposure.log`.

## File layout on disk

```
data/
  parquet/
    snapshot_date=2026-08-19/
      ticker=SPX/
        hour=14/
          s1755612000000.parquet     <- one file per completed snapshot
          s1755612060000.parquet
        hour=13/
          hour.parquet               <- compacted, replaced all s*.parquet
  _staging/                          <- in-flight writes, outside the read glob
```

- Files are named `s{snapshot_ms}.parquet`, not by minute, so a cadence hiccup that delivers two snapshots inside one minute cannot collide.
- `snapshot_date`, `ticker` and `hour` are derived from the snapshot's own `timestamp` **in UTC**, never from the wall clock.
  All rows in one file therefore share a single `snapshot_ms`, and hour pruning is exact.
- Everything under `data/parquet/**/*.parquet` is one glob, so the views never have to handle a glob matching zero files.

## Schema

Written inside each Parquet file:

| Column | Type | Source |
|---|---|---|
| `snapshot_ms` | BIGINT | payload `timestamp` |
| `snapshot_dt` | TIMESTAMP | `snapshot_ms` as UTC |
| `expiry` | DATE | row `expiry` |
| `strike` | DOUBLE | row `strike`, which arrives as a string |
| `gamma` | DOUBLE | row `gamma` |
| `charm` | DOUBLE | row `charm` |
| `vanna` | DOUBLE | row `vanna` |
| `inserted_at` | TIMESTAMP | write time, the deduplication tiebreaker |

**`gamma`, `charm` and `vanna` are net values.**
Each one is the combined put and call greek exposure at that strike, not the call side alone.
See [Known unknowns](#known-unknowns) for why the feed carries no call/put split.

Supplied by the directory path, not stored in the files:

| Column | Type |
|---|---|
| `snapshot_date` | DATE |
| `ticker` | VARCHAR |
| `hour` | BIGINT |

**Both timestamp columns are naive UTC.**
There is no local time anywhere in the store.

**The three partition columns only exist if you ask for them.**
That is standard Hive convention: they live in the directory names.
Use the shipped views, or pass `hive_partitioning = true` to `read_parquet` yourself.
Read the files directly without it and `ticker` simply will not be a column.

## Querying with DuckDB

Globs in `periscope_views.sql` are relative to DuckDB's working directory, so launch the CLI from this directory.
The streamer can be running the whole time.

1. If not already installed, install `duckdb` ([https://duckdb.org/](https://duckdb.org/))
```
$ curl https://install.duckdb.org | sh
```

2. Start the CLI and create the views (the DuckDB CLI turns your prompt into a `D` character)
```
$ cd examples/ws-stream-periscope-greek-exposure
$ duckdb
D .read periscope_views.sql
```

Three views are created:

| View | Use it for |
|---|---|
| `periscope_greeks` | **The default entry point.** Deduplicated, correct by default. |
| `periscope_latest` | The most recent snapshot per ticker, on the newest date only. |
| `periscope_raw` | Everything on disk, no deduplication. Faster, but see the warning below. |

The deduplication key is `(ticker, snapshot_ms, expiry, strike)`, which assumes one snapshot never lists the same strike and expiry twice.
**If periscope ever splits calls and puts into separate rows, this key stops being unique and the view would drop half the data, so recheck it if a new field appears.**

`periscope_raw` can double count during the sub-second window in which compaction has written `hour.parquet` and has not yet deleted its sources, and it double counts a snapshot replayed after a reconnect.
Only use it directly for queries already pinned to a single `snapshot_ms`.

**`periscope_latest` holds the newest row per strike, which is not the same as the newest snapshot.**
A strike and expiry pair that appears in one snapshot and then drops out of later ones keeps its old row, with its old `snapshot_dt`, until the day rolls over.
That is what you want for a per-strike profile, because the last known value is better than a gap.
It is wrong for any total, because the sum then mixes minutes.
Whenever you aggregate across strikes, pin to one `snapshot_ms` instead, as examples 7 and 8 do.

3. What has arrived so far
```
D SELECT ticker, count(*) AS rows, max(snapshot_dt) AS latest FROM periscope_greeks GROUP BY ticker;
```

4. Net gamma by expiry for one hour of one ticker.
   Filtering on `snapshot_date`, `ticker` and `hour` lets DuckDB prune whole directories instead of opening every file.
   On the store used to write this README that pruned 32 files down to the 1 file actually needed.
```
D SELECT expiry, sum(gamma) AS net_gamma
    FROM periscope_greeks
   WHERE ticker = 'SPX'
     AND snapshot_date = (now() AT TIME ZONE 'UTC')::DATE
     AND hour = 14
   GROUP BY expiry
   ORDER BY net_gamma DESC
   LIMIT 10;
```

**Do not write `snapshot_date = current_date` here.**
`current_date` is your local date, `snapshot_date` is UTC, and `hour` is a UTC hour.
Anywhere west of UTC the two disagree every evening, and the query silently returns nothing.
`(now() AT TIME ZONE 'UTC')::DATE` is the correct form.

5. The current gamma profile by strike, which is the intraday use case: pair this with your 1-minute chart.
```
D SELECT strike, sum(gamma) AS net_gamma, sum(charm) AS net_charm, sum(vanna) AS net_vanna
    FROM periscope_latest
   WHERE ticker = 'SPX'
   GROUP BY strike
   ORDER BY net_gamma DESC
   LIMIT 20;
```

6. How one strike's gamma moved through the session, one row per snapshot
```
D SELECT snapshot_dt, sum(gamma) AS net_gamma
    FROM periscope_greeks
   WHERE ticker = 'SPX' AND strike = 6500
     AND snapshot_date = (now() AT TIME ZONE 'UTC')::DATE
   GROUP BY snapshot_dt
   ORDER BY snapshot_dt;
```

7. The biggest strike-level moves between the two most recent snapshots.
   This is the "what just changed" query.
   `scope` narrows to the last 5 minutes so the row group statistics written by compaction can skip almost everything, then `snaps` takes the two newest snapshots actually present, which is robust to a missed snapshot.
   The `FILTER` clauses pivot the two snapshots into columns without a self join, and `coalesce` keeps a strike that appeared or disappeared between them rather than dropping it.**
```
D WITH latest_day AS (SELECT max(snapshot_date) AS d FROM periscope_raw),
  scope AS (
    SELECT * FROM periscope_greeks
     WHERE ticker = 'SPX' AND snapshot_date = (SELECT d FROM latest_day)
       AND snapshot_ms >= (SELECT max(snapshot_ms) FROM periscope_raw
                            WHERE ticker = 'SPX' AND snapshot_date = (SELECT d FROM latest_day)) - 300000
  ),
  snaps AS (SELECT DISTINCT snapshot_ms FROM scope ORDER BY snapshot_ms DESC LIMIT 2),
  pair  AS (SELECT max(snapshot_ms) AS cur, min(snapshot_ms) AS prev FROM snaps)
  SELECT expiry, strike,
         round(coalesce(sum(charm) FILTER (WHERE snapshot_ms = cur), 0), 0) AS charm_now,
         round(coalesce(sum(charm) FILTER (WHERE snapshot_ms = cur), 0)
             - coalesce(sum(charm) FILTER (WHERE snapshot_ms = prev), 0), 0) AS d_charm,
         round(coalesce(sum(gamma) FILTER (WHERE snapshot_ms = cur), 0)
             - coalesce(sum(gamma) FILTER (WHERE snapshot_ms = prev), 0), 1) AS d_gamma
    FROM scope, pair
   GROUP BY expiry, strike
   ORDER BY abs(d_charm) DESC
   LIMIT 10;
```

   Swap the `ORDER BY` to `abs(d_gamma)` or `abs(d_vanna)` to rank on a different greek.
   Widen the `- 300000` to compare against a snapshot further back, but remember it is milliseconds and that the two newest snapshots in the window are the ones compared, not the ends of the window.

8. The same question one level up: the biggest moves in greeks aggregated by expiry.
   Identical shape, minus `strike` from the `GROUP BY`, plus a days-to-expiry column, because the answer is almost always that the front two expiries own the move.
```
D WITH latest_day AS (SELECT max(snapshot_date) AS d FROM periscope_raw),
  scope AS (
    SELECT * FROM periscope_greeks
     WHERE ticker = 'SPX' AND snapshot_date = (SELECT d FROM latest_day)
       AND snapshot_ms >= (SELECT max(snapshot_ms) FROM periscope_raw
                            WHERE ticker = 'SPX' AND snapshot_date = (SELECT d FROM latest_day)) - 300000
  ),
  snaps AS (SELECT DISTINCT snapshot_ms FROM scope ORDER BY snapshot_ms DESC LIMIT 2),
  pair  AS (SELECT max(snapshot_ms) AS cur, min(snapshot_ms) AS prev FROM snaps)
  SELECT expiry,
         date_diff('day', (SELECT d FROM latest_day), expiry) AS dte,
         count(DISTINCT strike) AS strikes,
         round(coalesce(sum(charm) FILTER (WHERE snapshot_ms = cur), 0), 0) AS charm_now,
         round(coalesce(sum(charm) FILTER (WHERE snapshot_ms = cur), 0)
             - coalesce(sum(charm) FILTER (WHERE snapshot_ms = prev), 0), 0) AS d_charm,
         round(coalesce(sum(gamma) FILTER (WHERE snapshot_ms = cur), 0)
             - coalesce(sum(gamma) FILTER (WHERE snapshot_ms = prev), 0), 1) AS d_gamma
    FROM scope, pair
   GROUP BY expiry
   ORDER BY abs(d_charm) DESC
   LIMIT 8;
```

   Real output from this store, two consecutive snapshots one minute apart, pre-market on 2026-08-20.
   The front two expiries own almost the whole move, which is the usual shape:

```
┌────────────┬───────┬─────────┬─────────────┬─────────┬─────────┐
│   expiry   │  dte  │ strikes │  charm_now  │ d_charm │ d_gamma │
├────────────┼───────┼─────────┼─────────────┼─────────┼─────────┤
│ 2026-08-20 │     0 │     257 │ -11655933.0 │ 15328.0 │   -31.9 │
│ 2026-08-21 │     1 │     472 │  18976770.0 │  8328.0 │    -7.7 │
│ 2026-08-24 │     4 │     245 │   -175314.0 │  -494.0 │     0.8 │
│ 2026-09-18 │    29 │     531 │   -621816.0 │   418.0 │    -0.7 │
└────────────┴───────┴─────────┴─────────────┴─────────┴─────────┘
```

   Both queries ran in about 0.45 seconds against a 31 file day, with the streamer still writing.

### The front two expiries will drown out everything else

Both queries above will hand you 0DTE and 1DTE rows almost every time you run them, and that is not a quirk of the sample.
Measured on this store across 31 consecutive SPX snapshots, the front two expiries out of 302 accounted for:

| Measure | Share held by the front two expiries |
|---|---|
| Absolute charm | 87.3% (range 85.7% to 88.4%) |
| Minute-to-minute charm movement | 95.9% |
| Absolute gamma | 37.7% (range 33.6% to 39.6%) |

Charm is a decay term, so it concentrates where there is almost no time left.
Gamma does not, which is why it sits near 38% while charm sits near 87%.
The practical consequence is that an unfiltered `ORDER BY abs(d_charm)` is a 0DTE detector, not a discovery tool.

**To see activity further out, drop the nearest expiries by rank rather than by date.**
Add this CTE after `pair` and select from `ranked` instead of `scope`:

```
D , ranked AS (
    SELECT *, dense_rank() OVER (ORDER BY expiry) AS exp_rank FROM scope
  )
  -- then: FROM ranked, pair WHERE exp_rank > 2
```

The same snapshot pair, with the front two expiries removed:

```
┌────────────┬───────┬──────────┬─────────┐
│   expiry   │  dte  │ exp_rank │ d_charm │
├────────────┼───────┼──────────┼─────────┤
│ 2026-08-31 │    11 │        8 │  -509.0 │
│ 2026-09-04 │    15 │       12 │   327.0 │
│ 2026-08-24 │     4 │        3 │  -228.0 │
│ 2027-06-17 │   301 │      208 │   -39.0 │
└────────────┴───────┴──────────┴─────────┘
```

Note the scale.
The largest move in the whole book outside the front two expiries is about 500, against millions inside them.
A June 2027 expiry also surfaces, which no unfiltered ranking would ever have shown you.

Rank, not `date_diff`, because a calendar threshold breaks across weekends and holidays.
On a Friday the next expiry is three calendar days out, so `dte >= 2` keeps the very expiry you meant to exclude while `exp_rank > 2` still does the right thing.
Raise the `2` to look further out still.

## Compaction

One file per snapshot is about 1,215 files a day across three tickers, and roughly 25,000 a month.
Every query then pays to open every footer.
Compaction rewrites each closed hour into one sorted `hour.parquet`, taking a day down to about 21 files.

The streamer calls it after each completed snapshot, so normally you never think about it.
It is also a standalone command:

```
$ python compact_periscope.py                     # every closed hour it can find
$ python compact_periscope.py --date 2026-08-19   # one date
$ python compact_periscope.py --dry-run           # report, change nothing
```

Three properties make it safe to run at any time, including against a live streamer:

- **It only ever touches hours that have already closed in UTC.**
  The streamer only ever writes into the current hour, so they never touch the same directory.
- **It is idempotent.**
  An existing `hour.parquet` is included as a source of the next merge, so running it twice is a no-op, a crash mid-operation recovers, and a late snapshot that lands after the hour was first compacted is absorbed.
- **It refuses to lose rows.**
  The merged file's row count is compared against the sources before anything is replaced.
  On a mismatch it aborts and leaves the sources alone.

It uses an in-memory DuckDB connection, so no database file lock is taken anywhere.

An hour is sometimes compacted twice, about a minute apart.
That is the idempotency above doing its job, not a fault.
Because delivery lags the payload timestamp by about 71 seconds, the last snapshot of an hour lands well after that hour has closed in UTC, so it arrives as a loose file next to a `hour.parquet` that already exists and is merged in on the following pass.
Row counts are conserved throughout: in testing an SPX hour went 327,500 rows, then 343,875 after the straggler was absorbed, which is exactly 21 snapshots of 16,375.

## Using Polars instead

Parquet is the interface, so nothing above binds you to DuckDB.
Polars reads the same files with the same partition pruning:

```python
import polars as pl
df = pl.scan_parquet("data/parquet/**/*.parquet", hive_partitioning=True)
```

The two interoperate directly: DuckDB queries a Polars DataFrame by variable name, and any DuckDB result converts to Polars zero-copy with `.pl()`.

DuckDB is what this example ships because a named view with an introspectable schema is a better target for an agent than a Python API, because the DuckDB CLI lets a human query the store without writing a program, and because the sibling `ws-stream-spot-greeks-by-strike-by-expiry` example already uses it.

Polars genuinely wins the moment you align these 1-minute snapshots to 1-minute price bars, since that is an as-of join and `pl.join_asof` beats a SQL window function for it.
That work needs nothing changed here, which is why the choice is safely deferrable.

Polars is deliberately not in `requirements.txt`.
It is documented, not depended on.

## Measured volume

Measured over 113 snapshots per ticker on 2026-08-20, in two blocks: 05:39 to 06:24 UTC and 11:44 to 12:50 UTC.
That is 216 files and 29 MB on disk.

**None of it is during US market hours.**
The later block reaches 08:50 Eastern, forty minutes short of the open.
Treat every number here as a floor.
The Unusual Whales engineering team puts the SPX ceiling near 30,000 rows during the session, roughly double what is shown below.

| Ticker | Rows/snapshot | Snapshot file | Compacted, overnight | Compacted, pre-market |
|---|---|---|---|---|
| SPX | 16,375 to 16,388 | 302 KB | 75.9 KB | 126.8 KB |
| XSP | 4,148 to 4,153 | 108 KB | 8.9 KB | 53.2 KB |
| VIX | 117 to 130 | 5 KB | 0.3 KB | 1.4 KB |
| NANOS | 36 | 3 KB | 0.2 KB | 0.3 KB |
| **All four** | **20,676 to 20,707** | **418 KB** | **85.3 KB** | **181.7 KB** |

Three things to take from this table.

**Row counts are remarkably stable, but bytes are not.**
SPX moved by 13 rows across seven hours, yet its compacted cost per snapshot rose 67% from the overnight block to the pre-market block.
XSP rose 6x.
The cause is not row count and not empty rows: the all-zero share held at 46.1% and 46.2% across the two blocks.
It is that the greek values themselves take more distinct values as the market wakes up, which is exactly what Parquet dictionary encoding stops being able to exploit.

**So size your disk on activity, not on row count.**
At 1,440 snapshots per ticker per day, the overnight numbers give about 120 MB/day for all four tickers and the pre-market numbers give about 255 MB/day.
A full session will land above both.

**Compaction still shrinks the store about 3 to 4x**, on top of saving file handles.
SPX costs 302 KB as a standalone snapshot file but 75.9 KB per snapshot once merged into an hour.
Sorting by `snapshot_ms, expiry, strike` puts identical strike and expiry values next to each other, which is what zstd and dictionary encoding reward.
Note that a fuller hour compresses better, and no hour here held more than 25 of a possible 60 snapshots, so this understates the gain too.

**File counts, at a 60 second cadence across four tickers:**

| | Per day | Per month |
|---|---|---|
| Without compaction | 5,760 | ~175,000 |
| With compaction | 96 | ~2,900 |

## Known unknowns

Do not assume these away.
They are the first things to check if a number looks wrong.

- **Whether `gamma`, `charm` and `vanna` are net values or call-side only.**
  **Answered: they are net.**
  Each row is the combined put and call greek exposure at that strike.
  Unusual Whales confirmed on 2026-08-20 that it is not permitted to distribute exact put and call contract counts by strike through the API, but it is permitted to deliver the derived greek exposure by strike.
- **Roughly 46% of SPX rows are exactly `gamma = 0, charm = 0, vanna = 0`** (7,544 of 16,375 in the sample snapshot), all at far strikes and distant expiries.
  No nulls appear anywhere.
  These are real rows, not missing data, so an unfiltered `avg()` is dragged toward zero.
  Filter them out unless you want them.
- **Whether more row fields exist than the five seen so far.**
  The streamer warns in the log on any payload or row key outside the documented set, once per key.
  It also writes the first 20 messages to `raw_sample.jsonl`, with each message's row list truncated to 5 rows.
  That file is reset at the start of every run, so it always holds one run's opening messages and never grows.
  Read it first if you are picking this example up cold.
- **Whether `timestamp` is truly constant across all chunks of one snapshot.**
  Snapshot assembly keys on it.
  If it varies per chunk, `INCOMPLETE SNAPSHOT` warnings fire immediately in the log.
  **Checked on 2026-08-20 and it holds.**
  SPX assembled 16,375 rows across 16 chunks that all carried the same `timestamp`, matching `total_rows` exactly, and 108 consecutive snapshots produced zero incomplete-snapshot warnings.
  The timestamp is in fact shared across every ticker in the cycle, so it is even more stable than the design needed.
- **Push cadence outside 9:30am to 4:15pm Eastern.**
  **Answered: it is the same 60 seconds.**
  Measured at 1:00am Eastern on 2026-08-20, across 25 consecutive gaps per ticker: minimum 58.5s, average 60.0s, maximum 61.4s.
  Snapshots publish around the clock, not only between 9:30am and 4:15pm Eastern.
  Plan your disk budget on 1,440 snapshots per ticker per day, not on the ~405 that a market-hours-only feed would produce.

## The functions

- `setup_logging()`: creates and configures the `logger`
- `ensure_layout()`: creates the storage directories and sweeps staging debris left by a crash
- `validate_payload()`: validates the websocket message payload
- `check_schema_drift()`: warns once about any payload or row key outside the documented schema
- `capture_raw_message()`: writes the first few raw messages to `raw_sample.jsonl`
- `parse_payload()`: expands one message's `rows[]` into N records
- `write_snapshot_parquet()`: writes one completed snapshot to its partition, atomically
- `finalize_snapshot()`: writes an assembled snapshot and logs its cadence gap
- `reap_stale_snapshots()`: writes out any snapshot whose final chunk never arrived
- `flush_pending()`: writes every pending snapshot when the connection is going away
- `async maybe_compact()`: runs compaction of closed hours in a worker thread
- `async stream_websocket_to_store()`: assembles snapshots from messages and stores them
- `async connect_and_stream()`: connects to the websocket and handles reconnection logic
- `signal_handler()`: allows for "graceful" `Ctrl+C` shutdown of program
- `async main()`: the main loop

And in `compact_periscope.py`:

- `iter_hour_partitions()`: walks the Hive tree and returns every hour partition
- `hour_is_closed()`: reports whether an hour is strictly earlier than the current UTC hour
- `compact_hour()`: merges one hour partition into a single sorted `hour.parquet`
- `compact_closed_hours()`: compacts every closed hour that still holds loose snapshot files
- `main()`: the standalone command line entry point
