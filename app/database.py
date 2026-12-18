import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import config

SECRET_MASK = "••••••••••••"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "azure_tenant_id": "",
    "azure_client_id": "",
    "azure_client_secret": "",
    "subscriptions": [],
    "check_interval_minutes": 5,
    "scheduler_enabled": True,
    "telegram_enabled": False,
    "telegram_bot_token": "",
    "telegram_recipients": [],
    "email_enabled": False,
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def get_conn(db_path: Optional[Path] = None):
    target = db_path or config.DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None) -> None:
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS discovered_accounts (
                account_id TEXT PRIMARY KEY,
                subscription_id TEXT NOT NULL,
                resource_group TEXT NOT NULL,
                account_name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alert_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                window_value INTEGER NOT NULL,
                window_unit TEXT NOT NULL,
                threshold_tokens INTEGER NOT NULL,
                metric_type TEXT NOT NULL DEFAULT 'total',
                scope_level TEXT NOT NULL DEFAULT 'subscription',
                subscription_filter TEXT NOT NULL DEFAULT '*',
                account_filter TEXT NOT NULL DEFAULT '*',
                cooldown_minutes INTEGER NOT NULL DEFAULT 60,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS suppression_state (
                suppression_key TEXT PRIMARY KEY,
                rule_id INTEGER NOT NULL,
                rule_name TEXT NOT NULL,
                target_key TEXT NOT NULL,
                target_label TEXT NOT NULL,
                last_notified_at TEXT NOT NULL,
                cooldown_until TEXT NOT NULL,
                last_tokens INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS check_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_type TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                accounts_scanned INTEGER NOT NULL DEFAULT 0,
                rules_evaluated INTEGER NOT NULL DEFAULT 0,
                alerts_triggered INTEGER NOT NULL DEFAULT 0,
                alerts_sent INTEGER NOT NULL DEFAULT 0,
                alerts_suppressed INTEGER NOT NULL DEFAULT 0,
                summary_message TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS rule_check_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                checked_at TEXT NOT NULL,
                rule_id INTEGER NOT NULL,
                rule_name TEXT NOT NULL,
                scope_level TEXT NOT NULL,
                window_iso TEXT NOT NULL,
                window_label TEXT NOT NULL,
                target_label TEXT NOT NULL,
                subscription_id TEXT NOT NULL DEFAULT '',
                account_name TEXT NOT NULL DEFAULT '',
                model_name TEXT NOT NULL DEFAULT '',
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                generated_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                evaluated_tokens INTEGER NOT NULL DEFAULT 0,
                threshold_tokens INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                message TEXT NOT NULL DEFAULT '',
                details_json TEXT NOT NULL DEFAULT '{}',
                FOREIGN KEY(run_id) REFERENCES check_runs(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_rule_logs_checked_at ON rule_check_logs(checked_at DESC);
            CREATE INDEX IF NOT EXISTS idx_rule_logs_status ON rule_check_logs(status);
            CREATE INDEX IF NOT EXISTS idx_rule_logs_run_id ON rule_check_logs(run_id);
            """
        )

        now = utc_now_iso()
        for k, default_val in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                (k, json.dumps(default_val, ensure_ascii=False), now),
            )

        # Seed default example rules only once (track via _seeded_default_rules setting)
        seeded_row = conn.execute("SELECT value_json FROM settings WHERE key = '_seeded_default_rules'").fetchone()
        if not seeded_row:
            default_rules = [
                ("過去 24 小時總用量超過 1,000 萬", 1, 24, "hours", 10_000_000, "total", "subscription", "*", "*", 120),
                ("過去 1 小時總用量超過 100 萬", 1, 1, "hours", 1_000_000, "total", "subscription", "*", "*", 30),
                ("過去 15 分鐘總用量超過 50 萬", 1, 15, "minutes", 500_000, "total", "subscription", "*", "*", 15),
            ]
            for r in default_rules:
                conn.execute(
                    """
                    INSERT INTO alert_rules (
                        name, enabled, window_value, window_unit, threshold_tokens,
                        metric_type, scope_level, subscription_filter, account_filter,
                        cooldown_minutes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (*r, now, now),
                )
            conn.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES ('_seeded_default_rules', 'true', ?)",
                (now,),
            )


def get_settings(mask_secrets: bool = False, db_path: Optional[Path] = None) -> Dict[str, Any]:
    result = dict(DEFAULT_SETTINGS)
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        for row in rows:
            k = row["key"]
            if k.startswith("_"):
                continue
            try:
                result[k] = json.loads(row["value_json"])
            except Exception:
                pass
    if mask_secrets:
        result["has_azure_client_secret"] = bool(result.get("azure_client_secret"))
        result["has_telegram_bot_token"] = bool(result.get("telegram_bot_token"))
        result["azure_client_secret"] = SECRET_MASK if result.get("azure_client_secret") else ""
        result["telegram_bot_token"] = SECRET_MASK if result.get("telegram_bot_token") else ""
    return result


def update_settings(updates: Dict[str, Any], db_path: Optional[Path] = None) -> Dict[str, Any]:
    current = get_settings(mask_secrets=False, db_path=db_path)
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        for k, v in updates.items():
            if k not in DEFAULT_SETTINGS:
                continue
            if k in ("azure_client_secret", "telegram_bot_token"):
                if v == SECRET_MASK:
                    v = current.get(k, "")
            conn.execute(
                """
                INSERT INTO settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (k, json.dumps(v, ensure_ascii=False), now),
            )
    return get_settings(mask_secrets=True, db_path=db_path)


def save_discovered_accounts(accounts: List[Dict[str, Any]], db_path: Optional[Path] = None) -> None:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        for acc in accounts:
            conn.execute(
                """
                INSERT INTO discovered_accounts (
                    account_id, subscription_id, resource_group, account_name, kind, location, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    subscription_id = excluded.subscription_id,
                    resource_group = excluded.resource_group,
                    account_name = excluded.account_name,
                    kind = excluded.kind,
                    location = excluded.location,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    acc["account_id"],
                    acc["subscription_id"],
                    acc["resource_group"],
                    acc["account_name"],
                    acc.get("kind", ""),
                    acc.get("location", ""),
                    now,
                ),
            )


def list_discovered_accounts(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM discovered_accounts ORDER BY subscription_id, account_name"
        ).fetchall()
        return [dict(r) for r in rows]


def list_rules(only_enabled: bool = False, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        if only_enabled:
            rows = conn.execute("SELECT * FROM alert_rules WHERE enabled = 1 ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM alert_rules ORDER BY id ASC").fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            items.append(d)
        return items


def create_rule(data: Dict[str, Any], db_path: Optional[Path] = None) -> Dict[str, Any]:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO alert_rules (
                name, enabled, window_value, window_unit, threshold_tokens,
                metric_type, scope_level, subscription_filter, account_filter,
                cooldown_minutes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["name"].strip(),
                1 if data.get("enabled", True) else 0,
                int(data["window_value"]),
                data["window_unit"],
                int(data["threshold_tokens"]),
                data.get("metric_type", "total"),
                data.get("scope_level", "subscription"),
                (data.get("subscription_filter") or "*").strip(),
                (data.get("account_filter") or "*").strip(),
                int(data.get("cooldown_minutes", 60)),
                now,
                now,
            ),
        )
        rule_id = cur.lastrowid
        row = conn.execute("SELECT * FROM alert_rules WHERE id = ?", (rule_id,)).fetchone()
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        return d


def update_rule(rule_id: int, data: Dict[str, Any], db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        existing = conn.execute("SELECT * FROM alert_rules WHERE id = ?", (rule_id,)).fetchone()
        if not existing:
            return None
        conn.execute(
            """
            UPDATE alert_rules SET
                name = ?,
                enabled = ?,
                window_value = ?,
                window_unit = ?,
                threshold_tokens = ?,
                metric_type = ?,
                scope_level = ?,
                subscription_filter = ?,
                account_filter = ?,
                cooldown_minutes = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                data.get("name", existing["name"]).strip(),
                1 if data.get("enabled", bool(existing["enabled"])) else 0,
                int(data.get("window_value", existing["window_value"])),
                data.get("window_unit", existing["window_unit"]),
                int(data.get("threshold_tokens", existing["threshold_tokens"])),
                data.get("metric_type", existing["metric_type"]),
                data.get("scope_level", existing["scope_level"]),
                (data.get("subscription_filter", existing["subscription_filter"]) or "*").strip(),
                (data.get("account_filter", existing["account_filter"]) or "*").strip(),
                int(data.get("cooldown_minutes", existing["cooldown_minutes"])),
                now,
                rule_id,
            ),
        )
        row = conn.execute("SELECT * FROM alert_rules WHERE id = ?", (rule_id,)).fetchone()
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        return d


def delete_rule(rule_id: int, db_path: Optional[Path] = None) -> bool:
    with get_conn(db_path) as conn:
        conn.execute("DELETE FROM suppression_state WHERE rule_id = ?", (rule_id,))
        cur = conn.execute("DELETE FROM alert_rules WHERE id = ?", (rule_id,))
        return cur.rowcount > 0


def check_is_suppressed(
    suppression_key: str, now_dt: Optional[datetime] = None, db_path: Optional[Path] = None
) -> Optional[Dict[str, Any]]:
    now = now_dt or datetime.now(timezone.utc)
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM suppression_state WHERE suppression_key = ?", (suppression_key,)
        ).fetchone()
        if not row:
            return None
        cooldown_until = datetime.fromisoformat(row["cooldown_until"])
        if cooldown_until.tzinfo is None:
            cooldown_until = cooldown_until.replace(tzinfo=timezone.utc)
        if now < cooldown_until:
            return dict(row)
        return None


def record_suppression(
    suppression_key: str,
    rule_id: int,
    rule_name: str,
    target_key: str,
    target_label: str,
    cooldown_minutes: int,
    last_tokens: int,
    now_dt: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> None:
    if cooldown_minutes <= 0:
        return
    now = (now_dt or datetime.now(timezone.utc)).replace(microsecond=0)
    until = now + timedelta(minutes=cooldown_minutes)
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO suppression_state (
                suppression_key, rule_id, rule_name, target_key, target_label,
                last_notified_at, cooldown_until, last_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(suppression_key) DO UPDATE SET
                rule_name = excluded.rule_name,
                target_label = excluded.target_label,
                last_notified_at = excluded.last_notified_at,
                cooldown_until = excluded.cooldown_until,
                last_tokens = excluded.last_tokens
            """,
            (
                suppression_key,
                rule_id,
                rule_name,
                target_key,
                target_label,
                now.isoformat(),
                until.isoformat(),
                last_tokens,
            ),
        )


def list_active_suppressions(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    now_iso = utc_now_iso()
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM suppression_state WHERE cooldown_until > ? ORDER BY cooldown_until ASC",
            (now_iso,),
        ).fetchall()
        return [dict(r) for r in rows]


def clear_suppression(suppression_key: Optional[str] = None, db_path: Optional[Path] = None) -> int:
    with get_conn(db_path) as conn:
        if suppression_key:
            cur = conn.execute("DELETE FROM suppression_state WHERE suppression_key = ?", (suppression_key,))
        else:
            cur = conn.execute("DELETE FROM suppression_state")
        return cur.rowcount


def create_check_run(trigger_type: str, db_path: Optional[Path] = None) -> int:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO check_runs (trigger_type, started_at, status, summary_message)
            VALUES (?, ?, 'running', '檢查進行中...')
            """,
            (trigger_type, now),
        )
        return int(cur.lastrowid)


def finish_check_run(
    run_id: int,
    status: str,
    accounts_scanned: int,
    rules_evaluated: int,
    alerts_triggered: int,
    alerts_sent: int,
    alerts_suppressed: int,
    summary_message: str,
    db_path: Optional[Path] = None,
) -> None:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            UPDATE check_runs SET
                finished_at = ?,
                status = ?,
                accounts_scanned = ?,
                rules_evaluated = ?,
                alerts_triggered = ?,
                alerts_sent = ?,
                alerts_suppressed = ?,
                summary_message = ?
            WHERE id = ?
            """,
            (
                now,
                status,
                accounts_scanned,
                rules_evaluated,
                alerts_triggered,
                alerts_sent,
                alerts_suppressed,
                summary_message,
                run_id,
            ),
        )


def insert_rule_check_log(entry: Dict[str, Any], db_path: Optional[Path] = None) -> int:
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO rule_check_logs (
                run_id, checked_at, rule_id, rule_name, scope_level, window_iso,
                window_label, target_label, subscription_id, account_name, model_name,
                prompt_tokens, generated_tokens, total_tokens, evaluated_tokens,
                threshold_tokens, status, message, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry["run_id"],
                entry.get("checked_at") or utc_now_iso(),
                entry["rule_id"],
                entry["rule_name"],
                entry["scope_level"],
                entry["window_iso"],
                entry["window_label"],
                entry["target_label"],
                entry.get("subscription_id", ""),
                entry.get("account_name", ""),
                entry.get("model_name", ""),
                int(entry.get("prompt_tokens", 0)),
                int(entry.get("generated_tokens", 0)),
                int(entry.get("total_tokens", 0)),
                int(entry.get("evaluated_tokens", 0)),
                int(entry.get("threshold_tokens", 0)),
                entry["status"],
                entry.get("message", ""),
                json.dumps(entry.get("details", {}), ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)


def list_check_runs(limit: int = 30, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM check_runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def list_rule_check_logs(
    limit: int = 100,
    offset: int = 0,
    status_filter: Optional[str] = None,
    rule_id: Optional[int] = None,
    run_id: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    clauses = []
    params: List[Any] = []
    if status_filter and status_filter != "all":
        if status_filter == "triggered":
            clauses.append("status IN ('alert_sent', 'suppressed', 'notify_failed')")
        else:
            clauses.append("status = ?")
            params.append(status_filter)
    if rule_id is not None:
        clauses.append("rule_id = ?")
        params.append(rule_id)
    if run_id is not None:
        clauses.append("run_id = ?")
        params.append(run_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_conn(db_path) as conn:
        total_row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM rule_check_logs {where_sql}", params
        ).fetchone()
        rows = conn.execute(
            f"SELECT * FROM rule_check_logs {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d.pop("details_json", "{}"))
            except Exception:
                d["details"] = {}
            items.append(d)
        return {"total": int(total_row["cnt"]), "items": items}


def prune_old_logs(retention_days: int = 30, db_path: Optional[Path] = None) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).replace(microsecond=0).isoformat()
    with get_conn(db_path) as conn:
        conn.execute("DELETE FROM check_runs WHERE started_at < ?", (cutoff,))
        conn.execute("DELETE FROM rule_check_logs WHERE checked_at < ?", (cutoff,))
        conn.execute("DELETE FROM suppression_state WHERE cooldown_until < ?", (utc_now_iso(),))
