"""Measure a disposable benchmark database after replay with the runtime's own decoder."""
import json
import os
import sys

from langgraph.checkpoint.postgres import PostgresSaver
import psycopg
from psycopg.rows import dict_row

from enterpriseops_incident.incident_runtime import incident_graph


def measure(conn, threads):
    graph = incident_graph(None, None, None, PostgresSaver(conn))
    # Each versioned blob is counted once, even if many snapshots reference it.
    # Physical relation size also includes free space and indexes, excluded here.
    storage = conn.execute("""
        SELECT thread_id, sum(bytes) AS bytes FROM (
          SELECT thread_id, pg_column_size(c) AS bytes FROM checkpoints c
          UNION ALL SELECT thread_id, pg_column_size(b) FROM checkpoint_blobs b
          UNION ALL SELECT thread_id, pg_column_size(w) FROM checkpoint_writes w
        ) AS records GROUP BY thread_id""").fetchall()
    totals = {row["thread_id"]: row["bytes"] for row in storage}
    if set(threads) != set(totals) or len(set(threads)) != len(threads):
        raise ValueError("Expected one checkpoint thread per case.")
    for thread in threads:
        config = {"configurable": {"thread_id": thread}}
        sizes = [len(json.dumps(snapshot.values, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False).encode())
                 for snapshot in graph.get_state_history(config)]
        yield {"terminal_bytes": sizes[0], "peak_bytes": max(sizes),
               "snapshots": len(sizes), "checkpoint_bytes": totals[thread]}


if __name__ == "__main__":
    with psycopg.connect(os.environ["ENTERPRISEOPS_INCIDENT_CHECKPOINT_DSN"], autocommit=True,
                         prepare_threshold=0, row_factory=dict_row) as conn:
        conn.read_only = True
        json.dump(list(measure(conn, json.load(sys.stdin))), sys.stdout)
