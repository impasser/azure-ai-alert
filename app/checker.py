import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app import config, database
from app.azure_client import AzureAPIError, AzureMetricsClient, window_to_iso_and_interval
from app.notifiers import build_telegram_alert_html, send_telegram_message

logger = logging.getLogger("azure_ai_alert")

JOB_ID = "azure_ai_metrics_check"
_scheduler: Optional[AsyncIOScheduler] = None
_check_lock = asyncio.Lock()


def _pick_metric_value(prompt_tokens: int, generated_tokens: int, metric_type: str) -> int:
    if metric_type == "prompt":
        return prompt_tokens
    if metric_type == "generated":
        return generated_tokens
    return prompt_tokens + generated_tokens


def _format_local_display(dt: datetime) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def _build_account_breakdown_item(
    acc_metrics: Dict[str, Any], sub_alias_map: Dict[str, str]
) -> Dict[str, Any]:
    sub_id = acc_metrics["subscription_id"]
    models_dict: Dict[str, Dict[str, int]] = acc_metrics.get("models", {})
    sorted_models = sorted(
        [
            {
                "model_name": m_name,
                "prompt_tokens": int(m_vals.get("prompt_tokens", 0)),
                "generated_tokens": int(m_vals.get("generated_tokens", 0)),
                "total_tokens": int(m_vals.get("total_tokens", 0)),
            }
            for m_name, m_vals in models_dict.items()
        ],
        key=lambda x: x["total_tokens"],
        reverse=True,
    )
    return {
        "subscription_id": sub_id,
        "subscription_alias": sub_alias_map.get(sub_id, ""),
        "resource_group": acc_metrics["resource_group"],
        "account_name": acc_metrics["account_name"],
        "prompt_tokens": int(acc_metrics.get("prompt_tokens", 0)),
        "generated_tokens": int(acc_metrics.get("generated_tokens", 0)),
        "total_tokens": int(acc_metrics.get("total_tokens", 0)),
        "unsupported_metrics": bool(acc_metrics.get("unsupported_metrics", False)),
        "models": sorted_models,
    }


async def run_alert_check(
    trigger_type: str = "scheduled",
    db_path: Optional[Path] = None,
    azure_client_override: Optional[AzureMetricsClient] = None,
    telegram_sender_override=None,
) -> Dict[str, Any]:
    if _check_lock.locked():
        return {"status": "busy", "message": "目前已有檢查任務正在執行中，請稍候再試"}

    async with _check_lock:
        run_id = database.create_check_run(trigger_type=trigger_type, db_path=db_path)
        settings = database.get_settings(mask_secrets=False, db_path=db_path)
        rules = database.list_rules(only_enabled=True, db_path=db_path)

        enabled_subs = [
            s
            for s in settings.get("subscriptions", [])
            if s.get("enabled", True) and str(s.get("id", "")).strip()
        ]
        sub_alias_map = {
            str(s["id"]).strip(): str(s.get("alias", "")).strip() for s in enabled_subs
        }

        if not settings.get("azure_tenant_id") or not settings.get("azure_client_id") or not settings.get("azure_client_secret"):
            msg = "尚未完成 Azure 應用程式憑證設定（Tenant ID / Client ID / Client Secret）"
            database.finish_check_run(run_id, "error", 0, 0, 0, 0, 0, msg, db_path=db_path)
            return {"run_id": run_id, "status": "error", "message": msg}

        if not enabled_subs:
            msg = "尚未設定任何啟用的 Azure 訂閱 ID"
            database.finish_check_run(run_id, "error", 0, 0, 0, 0, 0, msg, db_path=db_path)
            return {"run_id": run_id, "status": "error", "message": msg}

        if not rules:
            msg = "目前沒有啟用的告警規則"
            database.finish_check_run(run_id, "success", 0, 0, 0, 0, 0, msg, db_path=db_path)
            return {"run_id": run_id, "status": "success", "message": msg}

        az_client = azure_client_override or AzureMetricsClient(
            tenant_id=settings["azure_tenant_id"],
            client_id=settings["azure_client_id"],
            client_secret=settings["azure_client_secret"],
        )
        tg_sender = telegram_sender_override or send_telegram_message

        all_accounts: List[Dict[str, Any]] = []
        errors: List[str] = []

        # 1. Discover AI accounts across all configured subscriptions
        async with httpx.AsyncClient(timeout=30.0) as http_client:
            for sub in enabled_subs:
                sub_id = str(sub["id"]).strip()
                try:
                    sub_accounts = await az_client.list_cognitive_accounts(sub_id, client=http_client)
                    all_accounts.extend(sub_accounts)
                except Exception as exc:
                    logger.warning("Failed listing accounts for subscription %s: %s", sub_id, exc)
                    errors.append(str(exc))

            if all_accounts:
                database.save_discovered_accounts(all_accounts, db_path=db_path)

            if not all_accounts and errors:
                msg = "無法獲取 AI 帳號：" + "；".join(errors)
                database.finish_check_run(run_id, "error", 0, 0, 0, 0, 0, msg, db_path=db_path)
                return {"run_id": run_id, "status": "error", "message": msg}

            # 2. Collect unique metric time windows needed across enabled rules
            rule_windows: Dict[int, Tuple[str, str, str]] = {}
            unique_windows: Dict[str, str] = {}  # timespan_iso -> interval_iso
            for rule in rules:
                ts_iso, iv_iso, label = window_to_iso_and_interval(
                    int(rule["window_value"]), str(rule["window_unit"])
                )
                rule_windows[rule["id"]] = (ts_iso, iv_iso, label)
                unique_windows[ts_iso] = iv_iso

            # 3. Query metrics concurrently per (account, timespan_iso)
            sem = asyncio.Semaphore(5)
            # metrics_cache[(account_id, timespan_iso)] = parsed metrics dict
            metrics_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}

            async def _fetch_one(acc: Dict[str, Any], ts_iso: str, iv_iso: str):
                async with sem:
                    try:
                        res = await az_client.fetch_account_token_metrics(
                            subscription_id=acc["subscription_id"],
                            resource_group=acc["resource_group"],
                            account_name=acc["account_name"],
                            timespan_iso=ts_iso,
                            interval_iso=iv_iso,
                            client=http_client,
                        )
                        metrics_cache[(acc["account_id"], ts_iso)] = res
                    except Exception as exc:
                        logger.warning(
                            "Metrics query failed for %s (%s): %s", acc["account_name"], ts_iso, exc
                        )
                        errors.append(f"{acc['account_name']} ({ts_iso}): {exc}")

            tasks = [
                _fetch_one(acc, ts_iso, iv_iso)
                for acc in all_accounts
                for ts_iso, iv_iso in unique_windows.items()
            ]
            if tasks:
                await asyncio.gather(*tasks)

        # 4. Evaluate each rule independently
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.replace(microsecond=0).isoformat()
        now_display = _format_local_display(now_dt)

        rules_evaluated = 0
        alerts_triggered = 0
        alerts_sent = 0
        alerts_suppressed = 0

        for rule in rules:
            rules_evaluated += 1
            rule_id = int(rule["id"])
            rule_name = rule["name"]
            scope_level = rule.get("scope_level", "subscription")
            metric_type = rule.get("metric_type", "total")
            threshold = int(rule["threshold_tokens"])
            cooldown_minutes = int(rule.get("cooldown_minutes", 60))
            sub_filter = (rule.get("subscription_filter") or "*").strip()
            acc_filter = (rule.get("account_filter") or "*").strip()
            ts_iso, iv_iso, window_label = rule_windows[rule_id]

            matching_accounts = [
                acc
                for acc in all_accounts
                if (sub_filter in ("*", "") or acc["subscription_id"].lower() == sub_filter.lower())
                and (acc_filter in ("*", "") or acc["account_name"].lower() == acc_filter.lower())
            ]

            candidates: List[Dict[str, Any]] = []

            if not matching_accounts:
                database.insert_rule_check_log(
                    {
                        "run_id": run_id,
                        "checked_at": now_iso,
                        "rule_id": rule_id,
                        "rule_name": rule_name,
                        "scope_level": scope_level,
                        "window_iso": ts_iso,
                        "window_label": window_label,
                        "target_label": "無符合篩選條件的 AI 帳號",
                        "threshold_tokens": threshold,
                        "status": "ok",
                        "message": "訂閱下未找到符合篩選條件的 AI 帳號",
                        "details": {"breakdown": []},
                    },
                    db_path=db_path,
                )
                continue

            if scope_level == "subscription":
                by_sub: Dict[str, List[Dict[str, Any]]] = {}
                for acc in matching_accounts:
                    m = metrics_cache.get((acc["account_id"], ts_iso))
                    if m is not None:
                        by_sub.setdefault(acc["subscription_id"], []).append(m)

                for sub_id, sub_metrics_list in by_sub.items():
                    p_sum = sum(int(m["prompt_tokens"]) for m in sub_metrics_list)
                    g_sum = sum(int(m["generated_tokens"]) for m in sub_metrics_list)
                    t_sum = p_sum + g_sum
                    eval_val = _pick_metric_value(p_sum, g_sum, metric_type)
                    breakdown = sorted(
                        [_build_account_breakdown_item(m, sub_alias_map) for m in sub_metrics_list],
                        key=lambda x: x["total_tokens"],
                        reverse=True,
                    )
                    alias = sub_alias_map.get(sub_id, "")
                    target_label = f"訂閱 {alias} ({sub_id})" if alias else f"訂閱 {sub_id}"
                    candidates.append(
                        {
                            "target_key": f"sub:{sub_id}",
                            "target_label": target_label,
                            "subscription_id": sub_id,
                            "account_name": f"共 {len(sub_metrics_list)} 個 AI 帳號",
                            "model_name": "全部模型",
                            "prompt_tokens": p_sum,
                            "generated_tokens": g_sum,
                            "total_tokens": t_sum,
                            "evaluated_tokens": eval_val,
                            "breakdown": breakdown,
                        }
                    )

            elif scope_level == "account":
                for acc in matching_accounts:
                    m = metrics_cache.get((acc["account_id"], ts_iso))
                    if m is None:
                        continue
                    sub_id = acc["subscription_id"]
                    rg = acc["resource_group"]
                    acc_name = acc["account_name"]
                    p_sum = int(m["prompt_tokens"])
                    g_sum = int(m["generated_tokens"])
                    t_sum = p_sum + g_sum
                    eval_val = _pick_metric_value(p_sum, g_sum, metric_type)
                    breakdown = [_build_account_breakdown_item(m, sub_alias_map)]
                    candidates.append(
                        {
                            "target_key": f"acc:{sub_id}/{rg}/{acc_name}",
                            "target_label": f"帳號 {acc_name} ({sub_id[:8]}...)",
                            "subscription_id": sub_id,
                            "account_name": acc_name,
                            "model_name": "全部模型",
                            "prompt_tokens": p_sum,
                            "generated_tokens": g_sum,
                            "total_tokens": t_sum,
                            "evaluated_tokens": eval_val,
                            "breakdown": breakdown,
                        }
                    )

            else:  # scope_level == "model"
                for acc in matching_accounts:
                    m = metrics_cache.get((acc["account_id"], ts_iso))
                    if m is None:
                        continue
                    sub_id = acc["subscription_id"]
                    rg = acc["resource_group"]
                    acc_name = acc["account_name"]
                    models_map: Dict[str, Dict[str, int]] = m.get("models", {})
                    if not models_map:
                        candidates.append(
                            {
                                "target_key": f"mod:{sub_id}/{rg}/{acc_name}/_none_",
                                "target_label": f"{acc_name} (區間內無模型呼叫)",
                                "subscription_id": sub_id,
                                "account_name": acc_name,
                                "model_name": "(無流量)",
                                "prompt_tokens": 0,
                                "generated_tokens": 0,
                                "total_tokens": 0,
                                "evaluated_tokens": 0,
                                "breakdown": [_build_account_breakdown_item(m, sub_alias_map)],
                            }
                        )
                        continue

                    for model_name, m_vals in models_map.items():
                        p_val = int(m_vals.get("prompt_tokens", 0))
                        g_val = int(m_vals.get("generated_tokens", 0))
                        t_val = p_val + g_val
                        eval_val = _pick_metric_value(p_val, g_val, metric_type)
                        single_breakdown = [
                            {
                                "subscription_id": sub_id,
                                "subscription_alias": sub_alias_map.get(sub_id, ""),
                                "resource_group": rg,
                                "account_name": acc_name,
                                "prompt_tokens": p_val,
                                "generated_tokens": g_val,
                                "total_tokens": t_val,
                                "models": [
                                    {
                                        "model_name": model_name,
                                        "prompt_tokens": p_val,
                                        "generated_tokens": g_val,
                                        "total_tokens": t_val,
                                    }
                                ],
                            }
                        ]
                        candidates.append(
                            {
                                "target_key": f"mod:{sub_id}/{rg}/{acc_name}/{model_name}",
                                "target_label": f"{acc_name} / 模型 {model_name}",
                                "subscription_id": sub_id,
                                "account_name": acc_name,
                                "model_name": model_name,
                                "prompt_tokens": p_val,
                                "generated_tokens": g_val,
                                "total_tokens": t_val,
                                "evaluated_tokens": eval_val,
                                "breakdown": single_breakdown,
                            }
                        )

            # Evaluate each candidate against rule threshold & per-(rule, target) suppression
            for cand in candidates:
                eval_tokens = cand["evaluated_tokens"]
                # Key includes BOTH rule_id AND target_key:
                # Rule A suppression NEVER suppresses Rule B, and Target X never suppresses Target Y.
                suppression_key = f"rule:{rule_id}|{cand['target_key']}"

                if eval_tokens <= threshold:
                    database.insert_rule_check_log(
                        {
                            "run_id": run_id,
                            "checked_at": now_iso,
                            "rule_id": rule_id,
                            "rule_name": rule_name,
                            "scope_level": scope_level,
                            "window_iso": ts_iso,
                            "window_label": window_label,
                            "target_label": cand["target_label"],
                            "subscription_id": cand["subscription_id"],
                            "account_name": cand["account_name"],
                            "model_name": cand["model_name"],
                            "prompt_tokens": cand["prompt_tokens"],
                            "generated_tokens": cand["generated_tokens"],
                            "total_tokens": cand["total_tokens"],
                            "evaluated_tokens": eval_tokens,
                            "threshold_tokens": threshold,
                            "status": "ok",
                            "message": f"未超標 ({eval_tokens:,} <= {threshold:,})",
                            "details": {"breakdown": cand["breakdown"]},
                        },
                        db_path=db_path,
                    )
                    continue

                # Threshold exceeded!
                alerts_triggered += 1
                sup_state = database.check_is_suppressed(
                    suppression_key, now_dt=now_dt, db_path=db_path
                )
                if sup_state:
                    alerts_suppressed += 1
                    database.insert_rule_check_log(
                        {
                            "run_id": run_id,
                            "checked_at": now_iso,
                            "rule_id": rule_id,
                            "rule_name": rule_name,
                            "scope_level": scope_level,
                            "window_iso": ts_iso,
                            "window_label": window_label,
                            "target_label": cand["target_label"],
                            "subscription_id": cand["subscription_id"],
                            "account_name": cand["account_name"],
                            "model_name": cand["model_name"],
                            "prompt_tokens": cand["prompt_tokens"],
                            "generated_tokens": cand["generated_tokens"],
                            "total_tokens": cand["total_tokens"],
                            "evaluated_tokens": eval_tokens,
                            "threshold_tokens": threshold,
                            "status": "suppressed",
                            "message": f"已超標，處於抑制冷卻期（至 {sup_state['cooldown_until']}）",
                            "details": {
                                "breakdown": cand["breakdown"],
                                "suppression": sup_state,
                            },
                        },
                        db_path=db_path,
                    )
                    continue

                # Send notifications
                alert_payload = {
                    "rule_id": rule_id,
                    "rule_name": rule_name,
                    "scope_level": scope_level,
                    "metric_type": metric_type,
                    "window_iso": ts_iso,
                    "window_label": window_label,
                    "target_label": cand["target_label"],
                    "prompt_tokens": cand["prompt_tokens"],
                    "generated_tokens": cand["generated_tokens"],
                    "total_tokens": cand["total_tokens"],
                    "evaluated_tokens": eval_tokens,
                    "threshold_tokens": threshold,
                    "cooldown_minutes": cooldown_minutes,
                    "checked_at_display": now_display,
                    "breakdown": cand["breakdown"],
                }

                notify_results: Dict[str, Any] = {}
                if settings.get("telegram_enabled"):
                    html_msg = build_telegram_alert_html(alert_payload)
                    tg_res = await tg_sender(
                        bot_token=settings.get("telegram_bot_token", ""),
                        recipients=settings.get("telegram_recipients", []),
                        html_text=html_msg,
                    )
                    notify_results["telegram"] = tg_res
                    if tg_res.get("sent", 0) > 0:
                        alerts_sent += 1
                        database.record_suppression(
                            suppression_key=suppression_key,
                            rule_id=rule_id,
                            rule_name=rule_name,
                            target_key=cand["target_key"],
                            target_label=cand["target_label"],
                            cooldown_minutes=cooldown_minutes,
                            last_tokens=eval_tokens,
                            now_dt=now_dt,
                            db_path=db_path,
                        )
                        status_code = "alert_sent"
                        msg_text = (
                            f"已觸發告警並推播至 Telegram ({tg_res['sent']} 個目標成功"
                            + (f", {tg_res['failed']} 個失敗)" if tg_res.get("failed") else ")")
                        )
                    else:
                        status_code = "notify_failed"
                        err_summary = "; ".join(
                            r.get("error", "未知錯誤") for r in tg_res.get("results", []) if not r.get("ok")
                        )
                        msg_text = f"超標但 Telegram 發送失敗：{err_summary or '請檢查 Token 與 Chat ID'}"
                else:
                    # Triggered while no notification channel enabled yet -> record suppression & log
                    database.record_suppression(
                        suppression_key=suppression_key,
                        rule_id=rule_id,
                        rule_name=rule_name,
                        target_key=cand["target_key"],
                        target_label=cand["target_label"],
                        cooldown_minutes=cooldown_minutes,
                        last_tokens=eval_tokens,
                        now_dt=now_dt,
                        db_path=db_path,
                    )
                    status_code = "alert_sent"
                    msg_text = "已觸發告警並記錄於系統（目前未勾選啟用 Telegram 推播）"

                database.insert_rule_check_log(
                    {
                        "run_id": run_id,
                        "checked_at": now_iso,
                        "rule_id": rule_id,
                        "rule_name": rule_name,
                        "scope_level": scope_level,
                        "window_iso": ts_iso,
                        "window_label": window_label,
                        "target_label": cand["target_label"],
                        "subscription_id": cand["subscription_id"],
                        "account_name": cand["account_name"],
                        "model_name": cand["model_name"],
                        "prompt_tokens": cand["prompt_tokens"],
                        "generated_tokens": cand["generated_tokens"],
                        "total_tokens": cand["total_tokens"],
                        "evaluated_tokens": eval_tokens,
                        "threshold_tokens": threshold,
                        "status": status_code,
                        "message": msg_text,
                        "details": {
                            "breakdown": cand["breakdown"],
                            "notifications": notify_results,
                        },
                    },
                    db_path=db_path,
                )

        run_status = "partial_error" if errors else "success"
        summary_parts = [
            f"掃描 {len(all_accounts)} 個 AI 帳號",
            f"評估 {rules_evaluated} 條規則",
            f"觸發 {alerts_triggered} 項告警（發送 {alerts_sent}、抑制 {alerts_suppressed}）",
        ]
        if errors:
            summary_parts.append(f"部分錯誤 {len(errors)} 項")
        summary_msg = "，".join(summary_parts)

        database.finish_check_run(
            run_id=run_id,
            status=run_status,
            accounts_scanned=len(all_accounts),
            rules_evaluated=rules_evaluated,
            alerts_triggered=alerts_triggered,
            alerts_sent=alerts_sent,
            alerts_suppressed=alerts_suppressed,
            summary_message=summary_msg,
            db_path=db_path,
        )
        database.prune_old_logs(retention_days=config.LOG_RETENTION_DAYS, db_path=db_path)

        return {
            "run_id": run_id,
            "status": run_status,
            "accounts_scanned": len(all_accounts),
            "rules_evaluated": rules_evaluated,
            "alerts_triggered": alerts_triggered,
            "alerts_sent": alerts_sent,
            "alerts_suppressed": alerts_suppressed,
            "message": summary_msg,
            "errors": errors,
        }


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler()
        _scheduler.start()
    reschedule_job()


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None


def reschedule_job() -> None:
    global _scheduler
    if _scheduler is None:
        return
    settings = database.get_settings(mask_secrets=False)
    enabled = bool(settings.get("scheduler_enabled", True))
    interval_minutes = max(1, int(settings.get("check_interval_minutes", 5)))

    existing = _scheduler.get_job(JOB_ID)
    if not enabled:
        if existing:
            _scheduler.remove_job(JOB_ID)
        return

    _scheduler.add_job(
        run_alert_check,
        trigger=IntervalTrigger(minutes=interval_minutes),
        id=JOB_ID,
        kwargs={"trigger_type": "scheduled"},
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )


def get_scheduler_status() -> Dict[str, Any]:
    settings = database.get_settings(mask_secrets=False)
    enabled = bool(settings.get("scheduler_enabled", True))
    interval_minutes = max(1, int(settings.get("check_interval_minutes", 5)))
    next_run = None
    if _scheduler is not None:
        job = _scheduler.get_job(JOB_ID)
        if job and job.next_run_time:
            next_run = job.next_run_time.isoformat()
    return {
        "enabled": enabled,
        "interval_minutes": interval_minutes,
        "next_run_time": next_run,
        "is_checking": _check_lock.locked(),
    }
