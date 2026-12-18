import html
from typing import Any, Dict, List

import httpx


def format_token_human(tokens: int) -> str:
    if tokens >= 100_000_000:
        return f"{tokens:,} ({tokens / 100_000_000:.2f} 億)"
    if tokens >= 10_000:
        return f"{tokens:,} ({tokens / 10_000:.1f} 萬)"
    return f"{tokens:,}"


def build_telegram_alert_html(alert: Dict[str, Any]) -> str:
    """
    Build rich HTML Telegram alert showing subscription, account, and model breakdown.
    """
    scope_map = {
        "subscription": "整個訂閱總和",
        "account": "單一 AI 帳號",
        "model": "單一模型部署",
    }
    metric_map = {
        "total": "總計 Tokens (Prompt + Generated)",
        "prompt": "輸入 Prompt Tokens",
        "generated": "輸出 Generated Tokens",
    }
    scope_text = scope_map.get(alert.get("scope_level", ""), alert.get("scope_level", ""))
    metric_text = metric_map.get(alert.get("metric_type", "total"), "總計 Tokens")

    lines: List[str] = [
        "🚨 <b>Azure AI Token 用量超標告警</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"📌 <b>規則名稱：</b>{html.escape(str(alert['rule_name']))}",
        f"⏱ <b>統計區間：</b>{html.escape(str(alert['window_label']))} (<code>{html.escape(str(alert['window_iso']))}</code>)",
        f"🎯 <b>評估範圍：</b>{html.escape(scope_text)} — <code>{html.escape(str(alert['target_label']))}</code>",
        f"📊 <b>監控指標：</b>{html.escape(metric_text)}",
        f"🔥 <b>當前用量：</b><b>{format_token_human(int(alert['evaluated_tokens']))}</b>",
        f"⚠️ <b>告警門檻：</b>{format_token_human(int(alert['threshold_tokens']))}",
        f"🧾 <b>Token 組成：</b>Prompt <code>{int(alert['prompt_tokens']):,}</code> / Generated <code>{int(alert['generated_tokens']):,}</code>",
        "",
        "📂 <b>訂閱 / 帳號 / 模型明細：</b>",
    ]

    breakdown: List[Dict[str, Any]] = alert.get("breakdown", [])
    shown = 0
    for acc in breakdown:
        sub_id = acc.get("subscription_id", "")
        sub_alias = acc.get("subscription_alias", "")
        sub_display = f"{sub_alias} ({sub_id})" if sub_alias else sub_id
        acc_name = acc.get("account_name", "")
        rg_name = acc.get("resource_group", "")
        acc_total = int(acc.get("total_tokens", 0))
        models: List[Dict[str, Any]] = acc.get("models", [])

        if acc_total == 0 and len(breakdown) > 3:
            continue

        lines.append(
            f"• <b>訂閱：</b><code>{html.escape(sub_display)}</code>\n"
            f"  <b>AI 帳號：</b><code>{html.escape(acc_name)}</code> (RG: <code>{html.escape(rg_name)}</code>) — 共 <b>{acc_total:,}</b>"
        )
        if models:
            for m in models[:12]:
                m_name = m.get("model_name", "unknown")
                m_prompt = int(m.get("prompt_tokens", 0))
                m_gen = int(m.get("generated_tokens", 0))
                m_tot = int(m.get("total_tokens", 0))
                lines.append(
                    f"    └ 模型 <code>{html.escape(m_name)}</code>: <b>{m_tot:,}</b> "
                    f"(P: {m_prompt:,} / G: {m_gen:,})"
                )
            if len(models) > 12:
                lines.append(f"    └ ...及其他 {len(models) - 12} 個模型")
        else:
            lines.append("    └ (無模型細項)")

        shown += 1
        if len("\n".join(lines)) > 3400:
            lines.append("<i>...明細過長已省略，請登入告警系統查看完整日誌</i>")
            break

    if shown == 0:
        lines.append("• (區間內各帳號用量明細請見系統日誌)")

    cooldown = int(alert.get("cooldown_minutes", 0))
    lines.append("")
    if cooldown > 0:
        lines.append(f"🔕 <i>抑制機制：此規則針對同一目標在 {cooldown} 分鐘內不會重複通知（不影響其他規則或目標）。</i>")
    lines.append(f"🕒 檢查時間：{html.escape(str(alert.get('checked_at_display', '')))}")

    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3950] + "\n<i>...(已截斷)</i>"
    return text


async def send_telegram_message(
    bot_token: str,
    recipients: List[Dict[str, Any]],
    html_text: str,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    """
    Send HTML message to multiple Telegram chat IDs / channel IDs independently.
    Returns { "sent": int, "failed": int, "results": [...] }.
    """
    token = bot_token.strip()
    if not token:
        return {"sent": 0, "failed": len(recipients), "results": [{"error": "未設定 Telegram Bot Token"}]}

    enabled_targets = [
        r for r in recipients if r.get("enabled", True) and str(r.get("chat_id", "")).strip()
    ]
    if not enabled_targets:
        return {"sent": 0, "failed": 0, "results": [{"error": "未設定任何啟用的接收頻道或個人 Chat ID"}]}

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    sent = 0
    failed = 0
    results = []

    async with httpx.AsyncClient(timeout=timeout) as client:
        for target in enabled_targets:
            chat_id = str(target["chat_id"]).strip()
            label = target.get("label", "")
            try:
                resp = await client.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": html_text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
                if resp.status_code == 200 and resp.json().get("ok"):
                    sent += 1
                    results.append({"chat_id": chat_id, "label": label, "ok": True})
                else:
                    failed += 1
                    desc = resp.text
                    try:
                        desc = resp.json().get("description", desc)
                    except Exception:
                        pass
                    results.append({"chat_id": chat_id, "label": label, "ok": False, "error": desc})
            except Exception as exc:
                failed += 1
                results.append({"chat_id": chat_id, "label": label, "ok": False, "error": str(exc)})

    return {"sent": sent, "failed": failed, "results": results}
