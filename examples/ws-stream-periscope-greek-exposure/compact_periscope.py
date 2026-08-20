"""
Compact per-snapshot periscope Parquet files into one file per closed hour.

The streamer writes one small Parquet file per completed snapshot, which is
roughly 1,215 files a day across three tickers. Every query then pays to open
every footer. Compaction rewrites each closed hour into a single sorted
"hour.parquet", taking the day down to about 21 files.

Two ways to run it:

- The streamer calls compact_closed_hours() after each completed snapshot.
- You run this file directly:

      python compact_periscope.py                    # every closed hour found
      python compact_periscope.py --date 2026-08-19  # one date
      python compact_periscope.py --dry-run          # report, change nothing

Safety comes from one rule: an hour is only ever compacted after it has closed
in UTC. The streamer only ever writes into the current hour, so the two never
touch the same directory and need no coordination between them.
"""

import argparse
import duckdb  # pip install duckdb
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

# Directory layout, mirroring ws_stream_periscope_greek_exposure.py
DATA_DIR = Path("data")
PARQUET_DIR = DATA_DIR / "parquet"
STAGING_DIR = DATA_DIR / "_staging"

# Name of the compacted file inside an hour partition
COMPACTED_NAME = "hour.parquet"

# Partition directory patterns
DATE_DIR_RE = re.compile(r"^snapshot_date=(\d{4}-\d{2}-\d{2})$")
TICKER_DIR_RE = re.compile(r"^ticker=([A-Za-z0-9._-]+)$")
HOUR_DIR_RE = re.compile(r"^hour=(\d{1,2})$")

LOGGER_NAME = "periscope_greek_exposure"


def _sql_str(value) -> str:
    """Quote a string for inlining into SQL (COPY ... TO takes no parameters)."""
    return "'" + str(value).replace("'", "''") + "'"


def iter_hour_partitions(
    parquet_dir: Path = PARQUET_DIR,
    date_filter: Optional[str] = None,
) -> List[Dict]:
    """
    Walk the Hive tree and return every hour partition directory found.

    Args:
        parquet_dir (Path): root of the Hive-partitioned Parquet tree
        date_filter (string): optional "YYYY-MM-DD" to restrict the walk

    Returns:
        List of dicts with keys: path, snapshot_date, ticker, hour
    """
    partitions = []
    if not parquet_dir.is_dir():
        return partitions

    for date_dir in sorted(parquet_dir.iterdir()):
        date_match = DATE_DIR_RE.match(date_dir.name)
        if not date_dir.is_dir() or not date_match:
            continue
        snapshot_date = date_match.group(1)
        if date_filter and snapshot_date != date_filter:
            continue

        for ticker_dir in sorted(date_dir.iterdir()):
            ticker_match = TICKER_DIR_RE.match(ticker_dir.name)
            if not ticker_dir.is_dir() or not ticker_match:
                continue

            for hour_dir in sorted(ticker_dir.iterdir()):
                hour_match = HOUR_DIR_RE.match(hour_dir.name)
                if not hour_dir.is_dir() or not hour_match:
                    continue

                partitions.append({
                    "path": hour_dir,
                    "snapshot_date": snapshot_date,
                    "ticker": ticker_match.group(1),
                    "hour": int(hour_match.group(1)),
                })

    return partitions


def hour_is_closed(snapshot_date: str, hour: int, now: Optional[datetime] = None) -> bool:
    """
    Report whether an hour partition is strictly earlier than the current UTC hour.

    This is the whole concurrency story. The streamer only writes into the
    current UTC hour, so anything strictly before it is finished and safe to
    rewrite, whether the streamer is running or not.

    Args:
        snapshot_date (string): partition date as "YYYY-MM-DD"
        hour (int): partition hour, 0-23, in UTC
        now (datetime): override for the current time, useful for testing

    Returns:
        True if the hour has closed, False if it is the current hour or later
    """
    now = now or datetime.now(timezone.utc)
    current = (now.strftime("%Y-%m-%d"), now.hour)
    return (snapshot_date, hour) < current


def compact_hour(
    partition: Dict,
    staging_dir: Path = STAGING_DIR,
    dry_run: bool = False,
    logger: Optional[logging.Logger] = None,
) -> Dict:
    """
    Merge every "s*.parquet" in one hour partition into a single "hour.parquet".

    An existing "hour.parquet" is included as a source, which makes the
    operation idempotent, recovers correctly from a crash between the replace
    and the delete, and absorbs a late snapshot that landed after the hour was
    first compacted.

    Args:
        partition (dict): one entry from iter_hour_partitions()
        staging_dir (Path): directory for the in-flight write
        dry_run (bool): report what would happen without touching anything
        logger (logging.Logger): optional logger

    Returns:
        Dict with keys: status, path, sources, rows
    """
    logger = logger or logging.getLogger(LOGGER_NAME)
    hour_dir = partition["path"]
    label = f"{partition['snapshot_date']}/{partition['ticker']}/hour={partition['hour']}"

    if not hour_is_closed(partition["snapshot_date"], partition["hour"]):
        return {"status": "open_hour", "path": hour_dir, "sources": 0, "rows": 0}

    # Step 1: gather sources, the loose snapshot files plus any existing hour file
    snapshot_files = sorted(hour_dir.glob("s*.parquet"))
    if not snapshot_files:
        return {"status": "nothing_to_do", "path": hour_dir, "sources": 0, "rows": 0}

    compacted_path = hour_dir / COMPACTED_NAME
    sources = list(snapshot_files)
    if compacted_path.exists():
        sources.append(compacted_path)

    if dry_run:
        logger.info(f"[dry-run] would compact {len(sources)} files in {label}")
        return {"status": "dry_run", "path": hour_dir, "sources": len(sources), "rows": 0}

    staging_dir.mkdir(parents=True, exist_ok=True)
    staging_path = staging_dir / f"{uuid.uuid4().hex}.parquet"

    # Step 2: merge with an in-memory DuckDB, so no database file lock is taken
    # anywhere and readers of this tree are never blocked
    source_list = "[" + ", ".join(_sql_str(p) for p in sources) + "]"
    # union_by_name keeps the merge working if periscope ever adds a column
    # part-way through an hour, rather than failing the whole hour
    read_expr = f"read_parquet({source_list}, union_by_name = true)"
    conn = duckdb.connect(":memory:")

    try:
        source_rows = conn.execute(f"SELECT count(*) FROM {read_expr}").fetchone()[0]

        # The sort is not cosmetic. It lets Parquet row group statistics skip
        # most of a large hour file on a time-filtered query, which is what the
        # intraday use case depends on.
        conn.execute(f"""
            COPY (
                SELECT * FROM {read_expr}
                ORDER BY snapshot_ms, expiry, strike
            )
            TO {_sql_str(staging_path)}
            (FORMAT PARQUET, COMPRESSION ZSTD);
        """)

        # Step 3: prove the merge conserved rows before anything is replaced.
        # This reads the new file's footer only, so it is nearly free.
        merged_rows = conn.execute(
            f"SELECT count(*) FROM read_parquet({_sql_str(staging_path)})"
        ).fetchone()[0]

        if merged_rows != source_rows:
            logger.error(
                f"Compaction row mismatch in {label}: {source_rows} in, "
                f"{merged_rows} out. Leaving sources untouched."
            )
            staging_path.unlink(missing_ok=True)
            return {"status": "row_mismatch", "path": hour_dir, "sources": len(sources), "rows": 0}

    except Exception as e:
        logger.error(f"Compaction failed for {label}: {e}")
        staging_path.unlink(missing_ok=True)
        return {"status": "error", "path": hour_dir, "sources": len(sources), "rows": 0}
    finally:
        conn.close()

    # Step 4: swap the merged file in atomically, then drop exactly the loose
    # snapshot files that went into it. Nothing else in the directory is touched.
    os.replace(staging_path, compacted_path)
    for path in snapshot_files:
        try:
            path.unlink()
        except OSError as e:
            logger.warning(f"Could not remove compacted source {path}: {e}")

    logger.info(
        f"Compacted {label}: {len(sources)} files -> hour.parquet "
        f"({source_rows} rows, {compacted_path.stat().st_size / 1024:.0f} KB)"
    )
    return {"status": "compacted", "path": hour_dir, "sources": len(sources), "rows": source_rows}


def compact_closed_hours(
    parquet_dir: Path = PARQUET_DIR,
    staging_dir: Path = STAGING_DIR,
    date_filter: Optional[str] = None,
    dry_run: bool = False,
    logger: Optional[logging.Logger] = None,
) -> Dict:
    """
    Compact every closed hour that still holds loose snapshot files.

    This is the entry point the streamer calls after each completed snapshot.
    In the common case it is a cheap directory scan that finds nothing to do.

    Args:
        parquet_dir (Path): root of the Hive-partitioned Parquet tree
        staging_dir (Path): directory for in-flight writes
        date_filter (string): optional "YYYY-MM-DD" to restrict the walk
        dry_run (bool): report what would happen without touching anything
        logger (logging.Logger): optional logger

    Returns:
        Dict with keys: hours_compacted, files_merged, rows
    """
    logger = logger or logging.getLogger(LOGGER_NAME)
    summary = {"hours_compacted": 0, "files_merged": 0, "rows": 0}

    for partition in iter_hour_partitions(parquet_dir, date_filter=date_filter):
        result = compact_hour(partition, staging_dir=staging_dir, dry_run=dry_run, logger=logger)
        if result["status"] in ("compacted", "dry_run"):
            summary["hours_compacted"] += 1
            summary["files_merged"] += result["sources"]
            summary["rows"] += result["rows"]

    return summary


def main():
    """Standalone command line entry point."""
    parser = argparse.ArgumentParser(
        description="Compact periscope snapshot Parquet files into one file per closed hour."
    )
    parser.add_argument("--date", help="Restrict to one snapshot date, as YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="Report only, change nothing")
    parser.add_argument(
        "--data-dir",
        default=str(DATA_DIR),
        help=f"Root data directory (default: {DATA_DIR})",
    )
    args = parser.parse_args()

    logging.basicConfig(format="%(asctime)s|%(levelname)s|%(message)s", level=logging.INFO)
    logger = logging.getLogger(LOGGER_NAME)

    data_dir = Path(args.data_dir)
    summary = compact_closed_hours(
        parquet_dir=data_dir / "parquet",
        staging_dir=data_dir / "_staging",
        date_filter=args.date,
        dry_run=args.dry_run,
        logger=logger,
    )

    logger.info(
        f"Done: {summary['hours_compacted']} hours, "
        f"{summary['files_merged']} files merged, {summary['rows']} rows"
    )


if __name__ == "__main__":
    main()
