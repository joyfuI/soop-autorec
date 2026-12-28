from __future__ import annotations

from typing import Any

from app.config import Settings
from app.db import connect
from app.models.recording import ACTIVE_RECORDING_STATUSES
from app.utils.time import now_utc

CHANNEL_COLUMNS = (
    "id, user_id, display_name, enabled, skip_subscription_plus, output_template, "
    "stream_password, preferred_quality, last_status, last_broad_no, "
    "last_probe_at, last_error, offline_streak, updated_at"
)

_UNSET = object()


def _row_to_channel_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "display_name": row["display_name"],
        "enabled": bool(row["enabled"]),
        "skip_subscription_plus": bool(row["skip_subscription_plus"]),
        "output_template": row["output_template"],
        "stream_password": row["stream_password"],
        "preferred_quality": row["preferred_quality"],
        "last_status": row["last_status"],
        "last_broad_no": row["last_broad_no"],
        "last_probe_at": row["last_probe_at"],
        "last_error": row["last_error"],
        "offline_streak": row["offline_streak"],
        "updated_at": row["updated_at"],
    }


def list_channels(settings: Settings) -> list[dict[str, Any]]:
    with connect(settings) as conn:
        rows = conn.execute(f"SELECT {CHANNEL_COLUMNS} FROM channels ORDER BY id ASC").fetchall()

    return [_row_to_channel_dict(row) for row in rows]


def get_channel(settings: Settings, channel_id: int) -> dict[str, Any] | None:
    with connect(settings) as conn:
        row = conn.execute(
            f"SELECT {CHANNEL_COLUMNS} FROM channels WHERE id = ?",
            (channel_id,),
        ).fetchone()

    if row is None:
        return None
    return _row_to_channel_dict(row)


def create_channel(
    settings: Settings,
    *,
    user_id: str,
    display_name: str | None,
    enabled: bool,
    skip_subscription_plus: bool,
    output_template: str | None,
    stream_password: str | None,
    preferred_quality: str,
) -> dict[str, Any]:
    timestamp = now_utc().isoformat()

    with connect(settings) as conn:
        cursor = conn.execute(
            """
            INSERT INTO channels (
              user_id, display_name, enabled, skip_subscription_plus, output_template,
              stream_password, preferred_quality, last_status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'offline', ?)
            """,
            (
                user_id,
                display_name,
                1 if enabled else 0,
                1 if skip_subscription_plus else 0,
                output_template,
                stream_password,
                preferred_quality,
                timestamp,
            ),
        )
        conn.commit()
        channel_id = int(cursor.lastrowid)

    created = get_channel(settings, channel_id)
    if created is None:
        raise RuntimeError("Failed to load created channel")
    return created


def update_channel(
    settings: Settings,
    channel_id: int,
    *,
    display_name: str | None,
    enabled: bool,
    skip_subscription_plus: bool,
    output_template: str | None,
    stream_password: str | None,
    preferred_quality: str,
) -> dict[str, Any] | None:
    timestamp = now_utc().isoformat()

    with connect(settings) as conn:
        cursor = conn.execute(
            """
            UPDATE channels
            SET
              display_name = ?,
              enabled = ?,
              skip_subscription_plus = ?,
              output_template = ?,
              stream_password = ?,
              preferred_quality = ?,
              updated_at = ?
            WHERE id = ?
            """,
            (
                display_name,
                1 if enabled else 0,
                1 if skip_subscription_plus else 0,
                output_template,
                stream_password,
                preferred_quality,
                timestamp,
                channel_id,
            ),
        )
        conn.commit()

    if cursor.rowcount == 0:
        return None
    return get_channel(settings, channel_id)


def delete_channel(settings: Settings, channel_id: int) -> bool:
    with connect(settings) as conn:
        conn.execute("BEGIN IMMEDIATE")
        placeholders = ", ".join("?" for _ in ACTIVE_RECORDING_STATUSES)
        active = conn.execute(
            f"SELECT 1 FROM recordings WHERE channel_id = ? AND status IN ({placeholders}) LIMIT 1",
            (channel_id, *ACTIVE_RECORDING_STATUSES),
        ).fetchone()
        if active is not None:
            raise ValueError("진행 중인 녹화 또는 remux가 있어 채널을 삭제할 수 없습니다.")
        cursor = conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        conn.commit()

    return cursor.rowcount > 0


def update_probe_state(
    settings: Settings,
    channel_id: int,
    *,
    last_status: str,
    last_broad_no: int | None,
    last_probe_at: str,
    last_error: str | None | object = _UNSET,
    offline_streak: int,
) -> None:
    timestamp = now_utc().isoformat()
    set_parts = [
        "last_status = ?",
        "last_broad_no = ?",
        "last_probe_at = ?",
    ]
    values: list[Any] = [last_status, last_broad_no, last_probe_at]

    if last_error is not _UNSET:
        set_parts.append("last_error = ?")
        values.append(last_error)

    set_parts.extend(["offline_streak = ?", "updated_at = ?"])
    values.extend([offline_streak, timestamp, channel_id])

    with connect(settings) as conn:
        conn.execute(
            f"UPDATE channels SET {', '.join(set_parts)} WHERE id = ?",
            values,
        )
        conn.commit()


def update_last_error(
    settings: Settings,
    channel_id: int,
    *,
    last_error: str | None,
) -> None:
    timestamp = now_utc().isoformat()
    with connect(settings) as conn:
        conn.execute(
            """
            UPDATE channels
            SET
              last_error = ?,
              updated_at = ?
            WHERE id = ?
            """,
            (last_error, timestamp, channel_id),
        )
        conn.commit()


def update_status_if_current_broadcast(
    settings: Settings,
    channel_id: int,
    *,
    broad_no: int,
    recording_id: int,
    last_status: str,
    last_error: str | None | object = _UNSET,
) -> bool:
    timestamp = now_utc().isoformat()
    set_parts = ["last_status = ?", "updated_at = ?"]
    values: list[Any] = [last_status, timestamp]

    if last_error is not _UNSET:
        set_parts.append("last_error = ?")
        values.append(last_error)

    values.extend([channel_id, broad_no, recording_id, last_status, last_status, recording_id])

    with connect(settings) as conn:
        cursor = conn.execute(
            f"""
            UPDATE channels
            SET {", ".join(set_parts)}
            WHERE id = ?
              AND last_broad_no = ?
              AND NOT (last_status = 'offline' AND offline_streak > 0)
              AND EXISTS (
                SELECT 1 FROM recordings
                WHERE id = ? AND channel_id = channels.id
                  AND (? NOT IN ('recording', 'starting', 'standby_no_stream', 'standby_drm')
                       OR status = ?)
              )
              AND NOT EXISTS (
                SELECT 1 FROM recordings WHERE channel_id = channels.id AND id > ?
              )
            """,
            values,
        )
        conn.commit()

    return cursor.rowcount > 0


def mark_recording_error_if_current_broadcast(
    settings: Settings,
    channel_id: int,
    *,
    broad_no: int,
    recording_id: int,
    last_error: str,
) -> bool:
    timestamp = now_utc().isoformat()
    with connect(settings) as conn:
        cursor = conn.execute(
            """
            UPDATE channels
            SET
              last_status = 'error',
              last_error = ?,
              updated_at = ?
            WHERE id = ?
              AND last_broad_no = ?
              AND NOT EXISTS (
                SELECT 1 FROM recordings
                WHERE channel_id = channels.id AND id > ?
              )
              AND last_status IN (
                'recording',
                'stopping',
                'remuxing',
                'standby_no_stream',
                'standby_drm',
                'error'
              )
            """,
            (last_error, timestamp, channel_id, broad_no, recording_id),
        )
        conn.commit()

    return cursor.rowcount > 0
