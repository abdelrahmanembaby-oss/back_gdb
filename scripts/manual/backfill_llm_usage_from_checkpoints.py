import argparse
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from dotenv import load_dotenv
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.constants.llm_pricing import calculate_cost


load_dotenv()

CALL_TYPE = "agent"
BATCH_SIZE = 100

CHECKPOINT_QUERY = """
select
    c.thread_id,
    c.checkpoint_id,
    c.checkpoint,
    c.metadata,
    c.checkpoint->'channel_versions'->>'messages' as message_version,
    w.blob as delta_blob,
    b.blob as full_blob
from checkpoints c
join checkpoint_writes w
  on c.thread_id = w.thread_id
 and c.checkpoint_ns = w.checkpoint_ns
 and c.checkpoint_id = w.checkpoint_id
 and w.channel = 'messages'
join checkpoint_blobs b
  on b.thread_id = c.thread_id
 and b.checkpoint_ns = c.checkpoint_ns
 and b.channel = 'messages'
 and b.version = c.checkpoint->'channel_versions'->>'messages'
order by c.checkpoint_id
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill llm_usage_logs from historical LangGraph checkpoint tables."
    )
    parser.add_argument(
        "--db-url",
        default=os.getenv("POSTGRES_URL", ""),
        help="Postgres connection string. Defaults to POSTGRES_URL from env.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Insert rows. Without this flag, the script runs in dry-run mode.",
    )
    parser.add_argument(
        "--before",
        default=None,
        help="Only backfill checkpoints before this ISO timestamp. Defaults to the first llm_usage_logs created_at.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max number of candidate checkpoint rows to inspect.",
    )
    return parser.parse_args()


def _as_message_list(obj: Any) -> list[Any]:
    return obj if isinstance(obj, list) else [obj]


def _latest_human_preview(messages: list[Any]) -> str | None:
    for msg in reversed(messages):
        if getattr(msg, "type", "") == "human":
            return str(getattr(msg, "content", ""))[:500]
    return None


def _ai_messages(messages: list[Any]) -> list[Any]:
    return [msg for msg in messages if msg.__class__.__name__ == "AIMessage"]


def _checkpoint_ts(checkpoint: dict[str, Any]) -> datetime | None:
    ts = checkpoint.get("ts")
    return datetime.fromisoformat(ts) if ts else None


def _resolve_provider(model: str, response_metadata: dict[str, Any]) -> str:
    provider = response_metadata.get("model_provider")
    if provider:
        return provider
    if ":" in model:
        return model.split(":", 1)[0]
    return "unknown"


def _load_existing_keys(cur: psycopg.Cursor) -> set[tuple[str, str, datetime, str, int, int, int]]:
    cur.execute(
        """
        select
            session_id::text,
            call_type,
            created_at,
            model,
            input_tokens,
            output_tokens,
            cached_tokens
        from llm_usage_logs
        where call_type = %s
        """,
        (CALL_TYPE,),
    )
    return set(cur.fetchall())


def _load_valid_ids(cur: psycopg.Cursor, table_name: str) -> set[str]:
    cur.execute(f"select id::text from {table_name}")
    return {row[0] for row in cur.fetchall()}


def _insert_batch(cur: psycopg.Cursor, conn: psycopg.Connection, inserts: list[tuple[Any, ...]]) -> int:
    if not inserts:
        return 0

    cur.executemany(
        """
        insert into llm_usage_logs (
            id,
            user_id,
            session_id,
            model,
            provider,
            routing_category,
            call_type,
            input_tokens,
            output_tokens,
            cached_tokens,
            total_tokens,
            cost_usd,
            prompt_preview,
            created_at,
            updated_at
        ) values (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        """,
        inserts,
    )
    conn.commit()
    return len(inserts)


def main() -> None:
    args = parse_args()
    if not args.db_url:
        raise SystemExit("Missing --db-url and POSTGRES_URL is not set.")

    serde = JsonPlusSerializer(allowed_json_modules=True)

    with psycopg.connect(args.db_url) as conn:
        with conn.cursor() as cur:
            if args.before:
                before_ts = datetime.fromisoformat(args.before)
            else:
                cur.execute("select min(created_at) from llm_usage_logs")
                before_ts = cur.fetchone()[0]

            existing_keys = _load_existing_keys(cur)
            staged_keys: set[tuple[str, str, datetime, str, int, int, int]] = set()
            valid_session_ids = _load_valid_ids(cur, "session")
            valid_user_ids = _load_valid_ids(cur, "\"user\"")

            query = CHECKPOINT_QUERY
            if args.limit:
                query += f" limit {int(args.limit)}"
            cur.execute(query)
            rows = cur.fetchall()

            inserts: list[tuple[Any, ...]] = []
            inspected = 0
            skipped_non_ai = 0
            skipped_missing_ids = 0
            skipped_missing_users = 0
            skipped_missing_sessions = 0
            skipped_newer = 0
            skipped_existing = 0
            failed_rows = 0
            inserted_count = 0

            for thread_id, checkpoint_id, checkpoint, metadata, _, delta_blob, full_blob in rows:
                inspected += 1

                try:
                    created_at = _checkpoint_ts(checkpoint)
                    if before_ts and created_at and created_at >= before_ts:
                        skipped_newer += 1
                        continue
                    if created_at is None:
                        skipped_newer += 1
                        continue

                    delta_messages = _as_message_list(serde.loads_typed(("msgpack", bytes(delta_blob))))
                    ai_messages = _ai_messages(delta_messages)
                    if not ai_messages:
                        skipped_non_ai += 1
                        continue
                    last = ai_messages[-1]

                    user_id = metadata.get("user_id")
                    session_id = metadata.get("session_id")
                    if not user_id or not session_id:
                        skipped_missing_ids += 1
                        continue

                    user_id = str(user_id)
                    session_id = str(session_id)

                    if user_id not in valid_user_ids:
                        skipped_missing_users += 1
                        continue

                    if session_id not in valid_session_ids:
                        skipped_missing_sessions += 1
                        continue

                    additional_kwargs = getattr(last, "additional_kwargs", {}) or {}
                    response_metadata = getattr(last, "response_metadata", {}) or {}
                    model = additional_kwargs.get("selected_model") or response_metadata.get("model_name") or "unknown"
                    provider = _resolve_provider(model, response_metadata)
                    routing_category = additional_kwargs.get("routing_category")
                    input_tokens = 0
                    output_tokens = 0
                    cached_tokens = 0

                    for msg in ai_messages:
                        usage = getattr(msg, "usage_metadata", {}) or {}
                        input_tokens += int(usage.get("input_tokens", 0) or 0)
                        output_tokens += int(usage.get("output_tokens", 0) or 0)
                        cached_tokens += int((usage.get("input_token_details") or {}).get("cache_read", 0) or 0)
                    total_tokens = input_tokens + output_tokens

                    existing_key = (
                        session_id,
                        CALL_TYPE,
                        created_at,
                        model,
                        input_tokens,
                        output_tokens,
                        cached_tokens,
                    )
                    if existing_key in existing_keys or existing_key in staged_keys:
                        skipped_existing += 1
                        continue

                    full_messages = _as_message_list(serde.loads_typed(("msgpack", bytes(full_blob))))
                    prompt_preview = _latest_human_preview(full_messages)
                    cost_usd = calculate_cost(
                        model=model,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cached_tokens=cached_tokens,
                    )

                    inserts.append(
                        (
                            str(uuid4()),
                            user_id,
                            session_id,
                            model,
                            provider,
                            routing_category,
                            CALL_TYPE,
                            input_tokens,
                            output_tokens,
                            cached_tokens,
                            total_tokens,
                            cost_usd,
                            prompt_preview,
                            created_at,
                            created_at,
                        )
                    )
                    staged_keys.add(existing_key)

                    if args.apply and len(inserts) >= BATCH_SIZE:
                        inserted_count += _insert_batch(cur, conn, inserts)
                        inserts.clear()
                except Exception as exc:
                    failed_rows += 1
                    print(
                        f"Failed row thread_id={thread_id} checkpoint_id={checkpoint_id}: "
                        f"{exc.__class__.__name__}: {exc}"
                    )
                    continue

            print(f"Inspected checkpoint rows: {inspected}")
            print(f"Candidate inserts: {len(inserts)}")
            print(f"Skipped newer/current rows: {skipped_newer}")
            print(f"Skipped non-AI rows: {skipped_non_ai}")
            print(f"Skipped missing IDs: {skipped_missing_ids}")
            print(f"Skipped missing users: {skipped_missing_users}")
            print(f"Skipped missing sessions: {skipped_missing_sessions}")
            print(f"Skipped already present: {skipped_existing}")
            print(f"Failed rows: {failed_rows}")
            print(f"Backfill mode: {'APPLY' if args.apply else 'DRY RUN'}")
            if before_ts:
                print(f"Before cutoff: {before_ts.isoformat()}")

            if not args.apply or not inserts:
                if inserts:
                    sample = inserts[0]
                    print("Sample row:")
                    print(
                        {
                            "user_id": sample[1],
                            "session_id": sample[2],
                            "model": sample[3],
                            "provider": sample[4],
                            "routing_category": sample[5],
                            "call_type": sample[6],
                            "input_tokens": sample[7],
                            "output_tokens": sample[8],
                            "cached_tokens": sample[9],
                            "total_tokens": sample[10],
                            "cost_usd": sample[11],
                            "prompt_preview": sample[12],
                            "created_at": sample[13].isoformat(),
                        }
                    )
                return

            inserted_count += _insert_batch(cur, conn, inserts)
            print(f"Inserted {inserted_count} rows into llm_usage_logs.")


if __name__ == "__main__":
    main()
