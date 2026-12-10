import websockets  # pip install websockets
import asyncio
import json
import os
import random
import logging
import signal
import uuid
import pyarrow as pa  # pip install pyarrow
import pyarrow.parquet as pq
from logging.handlers import RotatingFileHandler
from dotenv import load_dotenv  # pip install python-dotenv
from pathlib import Path
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from compact_periscope import compact_closed_hours

env_path = Path(__file__).parent / ".env"
load_dotenv(env_path)  # .env alongside this script, kept out of git by examples/.gitignore

# Websocket channel. Unlike gex_strike_expiry, periscope takes no ticker
# suffix: one join gets you every ticker the channel publishes.
CHANNEL = "periscope"

# Storage layout. Parquet rather than a DuckDB file, because a DuckDB file
# allows one writer OR many readers, never both, and this example exists to be
# queried while it is still streaming.
DATA_DIR = Path("data")
PARQUET_DIR = DATA_DIR / "parquet"
STAGING_DIR = DATA_DIR / "_staging"  # in-flight writes, outside the read glob

# Reconnection details
TIMEOUT_LENGTH = 180  # Timeout for receiving messages in seconds
MAX_RECONNECT_ATTEMPTS = 5  # Max number of reconnection attempts
RECONNECT_DELAY = 5  # Base delay between reconnection attempts in seconds
RECONNECT_DELAY_MAX = 60  # Maximum delay between reconnection attempts
RECV_POLL = 5  # Wake up this often while waiting, to reap and to notice Ctrl+C

# Snapshot assembly
SNAPSHOT_TIMEOUT = 180  # Write a snapshot as incomplete after this many seconds

# Schema discovery
RAW_CAPTURE_MESSAGES = 20  # Write this many raw messages to raw_sample.jsonl
RAW_CAPTURE_ROWS = 5  # Rows kept per captured message, to keep the file small
RAW_SAMPLE_PATH = Path("raw_sample.jsonl")
EXPECTED_PAYLOAD_KEYS = {"ticker", "timestamp", "total_rows", "has_more", "rows"}
EXPECTED_ROW_KEYS = {"strike", "expiry", "gamma", "charm", "vanna"}

# Column layout of every Parquet file written. The three partition columns
# (snapshot_date, ticker, hour) are deliberately NOT in here: they live in the
# directory names, following standard Hive convention.
PARQUET_SCHEMA = pa.schema([
    ("snapshot_ms", pa.int64()),
    ("snapshot_dt", pa.timestamp("us")),  # naive UTC
    ("expiry", pa.date32()),
    ("strike", pa.float64()),
    ("gamma", pa.float64()),
    ("charm", pa.float64()),
    ("vanna", pa.float64()),
    ("inserted_at", pa.timestamp("us")),  # naive UTC
])

LOGGER_NAME = "periscope_greek_exposure"

# Global flag for graceful shutdown
shutdown_flag = False

# Schema drift keys already warned about, so the log records each surprise once
_reported_payload_keys = set()
_reported_row_keys = set()
_reported_bad_strike = False


def setup_logging(
    logger_name: str="periscope_greek_exposure",
    log_level: int=logging.DEBUG,
    log_file: str="periscope_greek_exposure.log",
    max_bytes: int=5 * 1024 * 1024,  # 5 MB
    backup_count: int=5
) -> logging.Logger:
    """
    Set up logging configuration with file handler only.

    Args:
        logger_name (string): Name of the logger
        log_level (int): Logging level for both the logger and handlers
        log_file (string): Path to the log file
        max_bytes (int): Maximum size of each log file before rotation
        backup_count (int): Number of backup log files to keep

    Returns:
        logging.Logger: Configured Logger instance
    """
    logger = logging.getLogger(logger_name)

    # Initial logger config
    if logger.handlers:
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)

    logger.setLevel(log_level)
    log_format = logging.Formatter("%(asctime)s|%(name)s|%(levelname)s|%(message)s")

    # Create and configure file handler
    file_handler = RotatingFileHandler(
        filename=log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
    )
    file_handler.setLevel(log_level)
    file_handler.setFormatter(log_format)

    # Add handler to logger
    logger.addHandler(file_handler)

    # Prevent propagation to the root logger if needed
    logger.propagate = False

    return logger


def ensure_layout(
    parquet_dir: Path = PARQUET_DIR,
    staging_dir: Path = STAGING_DIR,
) -> None:
    """
    Create the storage directories and sweep any staging files left by a crash.

    Staging files are always renamed into place with os.replace(), so anything
    still sitting in the staging directory at startup is the debris of a write
    that never finished. Nothing has ever read it, so deleting it is safe.

    Args:
        parquet_dir (Path): root of the Hive-partitioned Parquet tree
        staging_dir (Path): directory for in-flight writes

    Returns:
        None, creates the directories if they do not exist
    """
    logger = logging.getLogger(LOGGER_NAME)

    parquet_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    swept = 0
    for stale in staging_dir.glob("*.parquet"):
        try:
            stale.unlink()
            swept += 1
        except OSError as e:
            logger.warning(f"Could not sweep stale staging file {stale}: {e}")

    if swept:
        logger.info(f"Swept {swept} stale staging file(s) from {staging_dir}")

    # Start the raw sample fresh each run. It is opened in append mode, so
    # without this it accumulates RAW_CAPTURE_MESSAGES more lines on every
    # run and stops being the "first 20 messages of a run" it claims to be.
    try:
        RAW_SAMPLE_PATH.unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"Could not clear {RAW_SAMPLE_PATH}: {e}")

    # Show the path relative to the working directory when it sits underneath
    # it, which is the normal case and keeps local directory layout out of the
    # committed sample log. Fall back to absolute if the store lives elsewhere.
    try:
        location = parquet_dir.resolve().relative_to(Path.cwd())
    except ValueError:
        location = parquet_dir.resolve()
    logger.info(f"Storage ready at {location}")


def validate_payload(payload: Dict[str, Any]) -> bool:
    """
    Validate that the payload is a periscope data message.

    Non-data traffic (join acknowledgements, status messages) is filtered out
    here, exactly as in the sibling gex_strike_expiry example.

    Args:
        payload: Raw websocket message payload (dict)

    Returns:
        True if valid data message, False otherwise
    """
    if not isinstance(payload, dict):
        return False
    if "status" in payload and "timestamp" not in payload:
        return False
    if "timestamp" not in payload or "ticker" not in payload:
        return False
    if not isinstance(payload.get("rows"), list):
        return False

    return True


def check_schema_drift(payload: Dict[str, Any], logger: logging.Logger) -> None:
    """
    Warn once about any payload or row key the documented schema does not cover.

    The sample payload is small and may not be the whole story. If periscope
    adds a field, this says so on the first message that carries it rather than
    dropping it silently.

    Args:
        payload (dict): Validated websocket message payload
        logger: Logger instance

    Returns:
        None, writes warnings to the log
    """
    unknown_payload_keys = set(payload) - EXPECTED_PAYLOAD_KEYS - _reported_payload_keys
    if unknown_payload_keys:
        _reported_payload_keys.update(unknown_payload_keys)
        logger.warning(f"SCHEMA DRIFT: unexpected payload key(s): {sorted(unknown_payload_keys)}")

    # One row is enough to spot a new field, and checking every row of a
    # 25,000 row snapshot would cost more than it is worth
    first_row = payload["rows"][0] if payload["rows"] else None
    if isinstance(first_row, dict):
        unknown_row_keys = set(first_row) - EXPECTED_ROW_KEYS - _reported_row_keys
        if unknown_row_keys:
            _reported_row_keys.update(unknown_row_keys)
            logger.warning(f"SCHEMA DRIFT: unexpected row key(s): {sorted(unknown_row_keys)}")


def capture_raw_message(message: Any, captured: int, logger: logging.Logger) -> None:
    """
    Append one raw message to raw_sample.jsonl, with the row list truncated.

    This file is the ground truth about the real payload shape for whoever
    picks this example up next, human or agent.

    Args:
        message: Decoded websocket message, normally ["periscope", {payload}]
        captured (int): How many messages have already been captured
        logger: Logger instance

    Returns:
        None, appends one JSON line to RAW_SAMPLE_PATH
    """
    try:
        sample = {
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "message_index": captured,
            "message": message,
        }

        # Truncate rows so the file stays readable and small
        if isinstance(message, list) and len(message) > 1 and isinstance(message[1], dict):
            payload = dict(message[1])
            rows = payload.get("rows")
            if isinstance(rows, list):
                payload["rows"] = rows[:RAW_CAPTURE_ROWS]
                payload["_rows_in_message"] = len(rows)
                payload["_rows_truncated_to"] = RAW_CAPTURE_ROWS
            sample["message"] = [message[0], payload]

        with open(RAW_SAMPLE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(sample, default=str) + "\n")

    except Exception as e:
        logger.warning(f"Could not capture raw message: {e}")


def _to_float(value: Any) -> Optional[float]:
    """Convert a payload value to float, returning None rather than guessing."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_date(value: Any) -> Optional[date]:
    """Convert a payload expiry string to a date, returning None if unparsable."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_payload(payload: Dict[str, Any], logger: logging.Logger) -> List[Dict[str, Any]]:
    """
    Expand one validated periscope message into one record per row.

    The sibling example produces one record per message. Here a single message
    carries a slice of a much larger snapshot, so one message becomes N records
    that all share the snapshot's timestamp.

    Args:
        payload (dict): Validated websocket message payload
        logger: Logger instance

    Returns:
        List of dicts matching PARQUET_SCHEMA, ready to write
    """
    global _reported_bad_strike

    snapshot_ms = int(payload["timestamp"])
    snapshot_dt = datetime.fromtimestamp(snapshot_ms / 1000, tz=timezone.utc).replace(tzinfo=None)
    inserted_at = datetime.now(timezone.utc).replace(tzinfo=None)

    records = []
    for row in payload["rows"]:
        if not isinstance(row, dict):
            continue

        # A strike that will not parse means the field changed shape, most
        # likely to carry the call/put split (see SCHEMA CHANGE in the README).
        # Left silent it would null every strike and the periscope_greeks
        # dedup key would collapse to one row per expiry, so say so loudly.
        raw_strike = row.get("strike")
        strike = _to_float(raw_strike)
        if strike is None and raw_strike not in (None, "") and not _reported_bad_strike:
            _reported_bad_strike = True
            logger.error(
                f"SCHEMA CHANGE: strike {raw_strike!r} is not a number. "
                f"Every strike is being written as NULL and periscope_greeks "
                f"will collapse to one row per expiry. Stop and read the "
                f"'If the call/put split arrives' section of the README."
            )

        records.append({
            "snapshot_ms": snapshot_ms,
            "snapshot_dt": snapshot_dt,
            "expiry": _to_date(row.get("expiry")),
            "strike": strike,  # arrives as a string
            "gamma": _to_float(row.get("gamma")),
            "charm": _to_float(row.get("charm")),
            "vanna": _to_float(row.get("vanna")),
            "inserted_at": inserted_at,
        })

    return records


def write_snapshot_parquet(
    ticker: str,
    snapshot_ms: int,
    records: List[Dict[str, Any]],
    logger: logging.Logger,
    parquet_dir: Path = PARQUET_DIR,
    staging_dir: Path = STAGING_DIR,
) -> Optional[Path]:
    """
    Write one completed snapshot to its Hive partition, atomically.

    The write goes to the staging directory first and is then renamed into
    place. os.replace() is atomic within a filesystem, so a reader querying
    this tree never sees a half-written file, and a crash mid-write leaves
    debris only in the staging directory, which ensure_layout() sweeps.

    Partition values come from the snapshot's own timestamp in UTC, never from
    the wall clock, so a snapshot that arrives late still lands in the hour it
    describes.

    Args:
        ticker (string): Ticker the snapshot belongs to
        snapshot_ms (int): Snapshot timestamp in milliseconds
        records (list): Records from parse_payload()
        logger: Logger instance
        parquet_dir (Path): root of the Hive-partitioned Parquet tree
        staging_dir (Path): directory for the in-flight write

    Returns:
        Path of the written file, or None if nothing was written
    """
    if not records:
        return None

    safe_ticker = "".join(c for c in str(ticker) if c.isalnum() or c in "._-")
    if not safe_ticker:
        logger.warning(f"Refusing to write snapshot for unusable ticker: {ticker!r}")
        return None

    snapshot_dt = datetime.fromtimestamp(snapshot_ms / 1000, tz=timezone.utc)
    partition_dir = (
        parquet_dir
        / f"snapshot_date={snapshot_dt.strftime('%Y-%m-%d')}"
        / f"ticker={safe_ticker}"
        / f"hour={snapshot_dt.hour}"
    )
    # Named by snapshot timestamp, not by minute, so two snapshots inside one
    # minute cannot collide
    target_path = partition_dir / f"s{snapshot_ms}.parquet"
    staging_path = staging_dir / f"{uuid.uuid4().hex}.parquet"

    try:
        table = pa.Table.from_pylist(records, schema=PARQUET_SCHEMA)
        staging_dir.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, staging_path, compression="zstd")

        partition_dir.mkdir(parents=True, exist_ok=True)
        os.replace(staging_path, target_path)

        logger.info(
            f"Wrote {len(records)} rows to {target_path} "
            f"({target_path.stat().st_size / 1024:.0f} KB)"
        )
        return target_path

    except Exception as e:
        logger.error(f"Failed writing snapshot {safe_ticker} {snapshot_ms}: {e}")
        try:
            staging_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def finalize_snapshot(
    key: Tuple[str, int],
    entry: Dict[str, Any],
    state: Dict[str, Any],
    logger: logging.Logger,
    complete: bool,
) -> None:
    """
    Write one assembled snapshot and record its cadence.

    Args:
        key (tuple): (ticker, snapshot_ms)
        entry (dict): The pending entry being finalized
        state (dict): Streaming state, holding pending snapshots and last write times
        logger: Logger instance
        complete (bool): True if the final chunk arrived, False if it timed out

    Returns:
        None, writes a Parquet file and updates state
    """
    ticker, snapshot_ms = key
    rows = entry["rows"]
    total_rows = entry["total_rows"]
    label = f"{ticker} snapshot {snapshot_ms}"

    if total_rows is not None and len(rows) != total_rows:
        logger.warning(
            f"INCOMPLETE SNAPSHOT: {label} assembled {len(rows)} of {total_rows} rows "
            f"across {entry['chunks']} chunk(s)"
        )
    elif not complete:
        logger.warning(
            f"INCOMPLETE SNAPSHOT: {label} timed out after {SNAPSHOT_TIMEOUT}s "
            f"with {len(rows)} row(s) across {entry['chunks']} chunk(s)"
        )

    # Cadence, which is what answers the open question about how often
    # periscope pushes outside 9:30am to 4:15pm Eastern
    now = datetime.now(timezone.utc)
    previous = state["last_completed"].get(ticker)
    if previous:
        wall_gap = (now - previous["wall"]).total_seconds()
        stamp_gap = (snapshot_ms - previous["snapshot_ms"]) / 1000
        logger.info(
            f"CADENCE: {ticker} gap {wall_gap:.1f}s wall clock, "
            f"{stamp_gap:.1f}s by payload timestamp"
        )
    else:
        logger.info(f"CADENCE: {ticker} first completed snapshot of this run")

    # The periscope_greeks view deduplicates on (ticker, snapshot_ms, expiry,
    # strike), which assumes one snapshot never repeats an expiry and strike
    # pair. Verified true for all four tickers, but it stops being true the day
    # periscope splits calls and puts. Checking here turns a silent halving of
    # the data in the view into a loud line in the log on the very first
    # snapshot that breaks it.
    pairs = {(r["expiry"], r["strike"]) for r in rows}
    if len(pairs) != len(rows):
        logger.error(
            f"DEDUP KEY BROKEN: {label} holds {len(rows)} rows but only "
            f"{len(pairs)} distinct (expiry, strike) pairs. periscope_greeks "
            f"will keep one row per pair and drop the rest. Files on disk are "
            f"complete. Read the 'If the call/put split arrives' section of "
            f"the README before trusting any query."
        )

    state["last_completed"][ticker] = {"wall": now, "snapshot_ms": snapshot_ms}
    state["snapshots_written"] += 1

    logger.info(
        f"Completed {label}: {len(rows)} rows, {entry['chunks']} chunk(s), "
        f"assembled in {(now.timestamp() - entry['first_seen']):.1f}s"
    )
    write_snapshot_parquet(ticker, snapshot_ms, rows, logger)


def reap_stale_snapshots(state: Dict[str, Any], logger: logging.Logger) -> None:
    """
    Write out any pending snapshot that never received its final chunk.

    Without this, a final chunk lost to a mid-snapshot reconnect would pin its
    rows in memory forever.

    Args:
        state (dict): Streaming state, holding pending snapshots
        logger: Logger instance

    Returns:
        None, writes any timed-out snapshots and drops them from pending
    """
    now = datetime.now(timezone.utc).timestamp()
    stale_keys = [
        key for key, entry in state["pending"].items()
        if now - entry["first_seen"] > SNAPSHOT_TIMEOUT
    ]

    for key in stale_keys:
        entry = state["pending"].pop(key)
        finalize_snapshot(key, entry, state, logger, complete=False)


def flush_pending(state: Dict[str, Any], logger: logging.Logger, reason: str) -> None:
    """
    Write every pending snapshot, used when the connection is going away.

    Args:
        state (dict): Streaming state, holding pending snapshots
        logger: Logger instance
        reason (string): What triggered the flush, for the log

    Returns:
        None, empties the pending dict
    """
    if not state["pending"]:
        return

    logger.info(f"Flushing {len(state['pending'])} pending snapshot(s) due to {reason}")
    for key in list(state["pending"]):
        entry = state["pending"].pop(key)
        finalize_snapshot(key, entry, state, logger, complete=False)


def new_stream_state() -> Dict[str, Any]:
    """Build a state dict that survives reconnects"""
    return {
        # (ticker, snapshot_ms) -> {rows, total_rows, chunks, first_seen}
        "pending": {},
        # ticker -> {wall, snapshot_ms} for the last completed snapshot
        "last_completed": {},
        "raw_captured": 0,
        "snapshots_written": 0,
    }


async def maybe_compact(state: Dict[str, Any], logger: logging.Logger) -> None:
    """
    Kick off compaction of closed hours without blocking the websocket.

    Compaction only ever touches hours that have already closed in UTC, so it
    can never contend with the snapshot writes happening in the current hour.
    It runs in a worker thread because a large merge takes a second or two and
    the event loop should stay free to receive.

    Args:
        state (dict): Streaming state, which tracks the running compaction task
        logger: Logger instance

    Returns:
        None
    """
    task = state.get("compaction_task")
    if task and not task.done():
        return  # A previous compaction is still going, let it finish

    state["compaction_task"] = asyncio.create_task(
        asyncio.to_thread(compact_closed_hours, PARQUET_DIR, STAGING_DIR, None, False, logger)
    )


async def stream_websocket_to_store(
    websocket,
    state: Dict[str, Any],
    logger: logging.Logger
) -> None:
    """
    Assemble snapshots from websocket messages and write each one to Parquet.

    One logical snapshot is split across several messages: has_more stays true
    until the final chunk. Chunks are accumulated per (ticker, snapshot_ms) and
    written as a single Parquet file when the final chunk lands.

    Args:
        websocket: Active websocket connection
        state (dict): Streaming state from new_stream_state()
        logger: Logger instance

    Returns:
        None
    """
    global shutdown_flag

    pending = state["pending"]
    message_count = 0
    data_message_count = 0
    skipped_message_count = 0
    silence = 0  # Seconds since the last message of any kind

    try:
        while not shutdown_flag:
            # Wait in short slices rather than one long block, so that a
            # Ctrl+C is noticed promptly and the reaper still runs during a
            # quiet period
            try:
                raw_message = await asyncio.wait_for(websocket.recv(), timeout=RECV_POLL)
            except asyncio.TimeoutError:
                silence += RECV_POLL
                reap_stale_snapshots(state, logger)
                if silence >= TIMEOUT_LENGTH:
                    raise
                continue

            silence = 0

            # Parse message
            try:
                message = json.loads(raw_message)
                message_count += 1

                # Step 0: Capture the first few raw messages for schema discovery
                if state["raw_captured"] < RAW_CAPTURE_MESSAGES:
                    capture_raw_message(message, state["raw_captured"], logger)
                    state["raw_captured"] += 1

                # Step 1: Extract Payload
                # expected format: ["channel_name", {payload_dict}]
                if not isinstance(message, list) or len(message) < 2:
                    logger.warning(f"Unexpected message structure: {str(message)[:100]}")
                    continue  # Jump back to while loop and wait for next message

                payload = message[1]

                # Step 2: Verify Payload
                if not validate_payload(payload):
                    skipped_message_count += 1
                    if skipped_message_count <= 5:  # Log first few skips (likely connection msgs)
                        logger.debug(f"Skipped non-data message: {str(payload)[:200]}")
                    continue  # Jump back to while loop and wait for next message

                check_schema_drift(payload, logger)

                # Step 3: Accumulate this chunk against its snapshot
                ticker = payload["ticker"]
                snapshot_ms = int(payload["timestamp"])
                has_more = bool(payload.get("has_more"))
                key = (ticker, snapshot_ms)

                # Per-chunk detail only while raw capture is still running, which
                # covers the first full cycle. That is what you need to confirm
                # `timestamp` is constant across a snapshot's chunks. Logging it
                # forever would bury the log in ~3,800 lines an hour, and the
                # completed-snapshot line below already reports the chunk count.
                if state["raw_captured"] < RAW_CAPTURE_MESSAGES:
                    logger.debug(
                        f"Chunk: {ticker} snapshot {snapshot_ms} rows={len(payload['rows'])} "
                        f"total_rows={payload.get('total_rows')} has_more={has_more}"
                    )

                entry = pending.get(key)
                if entry is None:
                    entry = {
                        "rows": [],
                        "total_rows": None,
                        "chunks": 0,
                        "first_seen": datetime.now(timezone.utc).timestamp(),
                    }
                    pending[key] = entry

                entry["rows"].extend(parse_payload(payload, logger))
                entry["chunks"] += 1
                if payload.get("total_rows") is not None:
                    entry["total_rows"] = int(payload["total_rows"])

                data_message_count += 1

                # Step 4: Write the snapshot once its final chunk has arrived
                if not has_more:
                    pending.pop(key, None)
                    finalize_snapshot(key, entry, state, logger, complete=True)
                    await maybe_compact(state, logger)

                # Step 5: Drop any snapshot whose final chunk never came
                reap_stale_snapshots(state, logger)

            except json.JSONDecodeError as e:
                logger.error(f"Failed to decode message: {e}")
                logger.error(f"Raw message: {raw_message[:500]}")  # Log problematic message
            except KeyError as e:
                logger.error(f"Missing expected field in payload: {e}")
                logger.error(f"Payload: {str(message)[:500]}")
            except Exception as e:
                logger.error(f"Error processing message: {e}")
                logger.error(f"Payload type: {type(message)}, content: {str(message)[:500]}")

    except asyncio.TimeoutError:
        warning_message = f"No message received for {TIMEOUT_LENGTH} seconds"
        logger.warning(warning_message)

        info_message = (
            f"Stats before timeout: {data_message_count} data messages, "
            f"{message_count} total, {skipped_message_count} skipped, "
            f"{state['snapshots_written']} snapshots written"
        )
        logger.info(info_message)

        flush_pending(state, logger, "timeout")
        raise

    except Exception as e:
        logger.error(f"Websocket streaming error: {e}")
        flush_pending(state, logger, "error")
        raise


async def connect_and_stream(logger: logging.Logger) -> None:
    """
    Manage websocket connection with automatic reconnection.

    Args:
        logger: Logger instance
    """
    global shutdown_flag

    api_token = os.getenv("UW_TOKEN")
    if not api_token:
        logger.error("UW_TOKEN not found in environment")
        return

    ws_url = f"wss://api.unusualwhales.com/socket?token={api_token}"

    reconnect_attempts = 0
    state = new_stream_state()

    while not shutdown_flag and reconnect_attempts < MAX_RECONNECT_ATTEMPTS:
        try:
            logger.info(f"Connecting to websocket... (attempt {reconnect_attempts + 1})")

            async with websockets.connect(ws_url, compression="deflate") as websocket:
                logger.info("Connected to websocket")
                reconnect_attempts = 0  # Reset on successful connection

                # Join the one channel. periscope takes no ticker suffix.
                join_msg = json.dumps({"msg_type": "join", "channel": CHANNEL})
                await websocket.send(join_msg)
                logger.info(f"Joined channel: {CHANNEL}")

                # Assemble snapshots and write them to the Parquet store
                await stream_websocket_to_store(websocket, state, logger)

        except asyncio.TimeoutError:
            logger.warning("Connection timed out, reconnecting...")
            reconnect_attempts += 1

        except websockets.exceptions.ConnectionClosed as e:
            logger.warning(f"Connection closed: {e}, reconnecting...")
            reconnect_attempts += 1

        except Exception as e:
            logger.error(f"Unexpected error: {e}")
            reconnect_attempts += 1

        # Write out anything half-assembled before reconnecting, since the
        # server restarts a snapshot from the beginning after a fresh join
        flush_pending(state, logger, "reconnect")

        if not shutdown_flag and reconnect_attempts < MAX_RECONNECT_ATTEMPTS:
            # Exponential backoff with jitter
            delay = min(
                RECONNECT_DELAY * (2 ** reconnect_attempts) + random.uniform(0, 1),
                RECONNECT_DELAY_MAX
            )
            logger.info(f"Waiting {delay:.1f}s before reconnection attempt...")
            await asyncio.sleep(delay)

    if reconnect_attempts >= MAX_RECONNECT_ATTEMPTS:
        logger.error(f"Max reconnection attempts ({MAX_RECONNECT_ATTEMPTS}) reached")

    # Let a compaction started by the last snapshot finish before the loop closes
    task = state.get("compaction_task")
    if task and not task.done():
        try:
            await task
        except Exception as e:
            logger.warning(f"Compaction task ended with an error: {e}")


def signal_handler(signum, frame):
    """Handle shutdown signals gracefully."""
    global shutdown_flag
    logger = logging.getLogger(LOGGER_NAME)
    logger.info(f"Received signal {signum}, initiating graceful shutdown...")
    shutdown_flag = True


async def main():
    """
    Main entry point for websocket streaming application.
    """
    # Setup logging
    logger = setup_logging()
    logger.info("=" * 60)
    logger.info("Starting Periscope Greek Exposure Websocket Streamer")
    logger.info("=" * 60)

    # Setup storage
    ensure_layout()

    # Setup signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        # Start websocket streaming
        await connect_and_stream(logger)
    except Exception as e:
        logger.error(f"Fatal error in main: {e}")
    finally:
        logger.info("Shutting down gracefully...")
        logger.info("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
