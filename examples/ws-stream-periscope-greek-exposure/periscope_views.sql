-- Periscope greek exposure views.
--
-- Globs below are relative to DuckDB's working directory, so launch the
-- DuckDB CLI from this example directory:
--
--     cd examples/ws-stream-periscope-greek-exposure
--     duckdb
--     D .read periscope_views.sql
--
-- `snapshot_date`, `ticker` and `hour` are NOT stored inside the Parquet
-- files. They come from the directory names, which is why every read below
-- passes `hive_partitioning = true`.

-- Everything on disk, both un-compacted snapshot files and compacted hour
-- files. Fast, but it can double count during the sub-second window in which
-- compaction has written hour.parquet and not yet deleted its sources. Only
-- use this directly for queries already pinned to a single snapshot_ms.
CREATE OR REPLACE VIEW periscope_raw AS
SELECT * FROM read_parquet('data/parquet/**/*.parquet', hive_partitioning = true);

-- The default entry point. Correct by default: it absorbs both the compaction
-- overlap window and duplicate snapshots replayed after a reconnect.
CREATE OR REPLACE VIEW periscope_greeks AS
SELECT * FROM periscope_raw
QUALIFY row_number() OVER (
  PARTITION BY ticker, snapshot_ms, expiry, strike
  ORDER BY inserted_at DESC
) = 1;

-- Current state per ticker. Filters to the newest date first so DuckDB prunes
-- to one day's partitions instead of scanning all history.
CREATE OR REPLACE VIEW periscope_latest AS
SELECT * FROM periscope_raw
WHERE snapshot_date = (SELECT max(snapshot_date) FROM periscope_raw)
QUALIFY row_number() OVER (
  PARTITION BY ticker, expiry, strike
  ORDER BY snapshot_ms DESC, inserted_at DESC
) = 1;
