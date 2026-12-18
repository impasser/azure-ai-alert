from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import auth, checker, config, database
from app.azure_client import AzureAPIError, AzureMetricsClient
from app.notifiers import send_telegram_message

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    checker.start_scheduler()
    yield
    checker.stop_scheduler()


app = FastAPI(
    title="Azure AI Token 告警監控系統",
    version="1.0.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------- Pydantic Schemas ----------
class LoginRequest(BaseModel):
    username: str
    password: str


class SubscriptionItem(BaseModel):
    id: str
    alias: str = ""
    enabled: bool = True


class TelegramRecipientItem(BaseModel):
    chat_id: str
    label: str = ""
    enabled: bool = True


class SettingsUpdateRequest(BaseModel):
    azure_tenant_id: str = ""
    azure_client_id: str = ""
    azure_client_secret: str = ""
    subscriptions: List[SubscriptionItem] = Field(default_factory=list)
    check_interval_minutes: int = Field(default=5, ge=1, le=1440)
    scheduler_enabled: bool = True
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_recipients: List[TelegramRecipientItem] = Field(default_factory=list)
    email_enabled: bool = False


class RulePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    enabled: bool = True
    window_value: int = Field(..., ge=1, le=3650)
    window_unit: Literal["minutes", "hours", "days"]
    threshold_tokens: int = Field(..., ge=1)
    metric_type: Literal["total", "prompt", "generated"] = "total"
    scope_level: Literal["subscription", "account", "model"] = "subscription"
    subscription_filter: str = "*"
    account_filter: str = "*"
    cooldown_minutes: int = Field(default=60, ge=0, le=10080)


class AzureTestRequest(BaseModel):
    azure_tenant_id: Optional[str] = None
    azure_client_id: Optional[str] = None
    azure_client_secret: Optional[str] = None
    subscriptions: Optional[List[SubscriptionItem]] = None


class TelegramTestRequest(BaseModel):
    telegram_bot_token: Optional[str] = None
    telegram_recipients: Optional[List[TelegramRecipientItem]] = None


# ---------- Public Routes ----------
@app.get("/", include_in_schema=False)
async def index_page():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
async def health_check():
    return {"status": "ok"}


@app.post("/api/auth/login")
async def login(payload: LoginRequest, response: Response):
    if not auth.verify_credentials(payload.username.strip(), payload.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="管理員帳號或密碼錯誤",
        )
    token = auth.create_session_token(payload.username.strip())
    response.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        max_age=config.SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
    )
    return {"ok": True, "username": payload.username.strip()}


@app.post("/api/auth/logout")
async def logout(response: Response):
    response.delete_cookie(key=auth.COOKIE_NAME)
    return {"ok": True}


@app.get("/api/auth/me")
async def auth_me(username: str = Depends(auth.require_admin)):
    return {"authenticated": True, "username": username}


# ---------- Protected Admin API Routes ----------
@app.get("/api/overview")
async def get_overview(_: str = Depends(auth.require_admin)):
    settings = database.get_settings(mask_secrets=True)
    rules = database.list_rules()
    accounts = database.list_discovered_accounts()
    runs = database.list_check_runs(limit=10)
    suppressions = database.list_active_suppressions()
    sched = checker.get_scheduler_status()
    return {
        "scheduler": sched,
        "configured_azure": bool(
            settings.get("azure_tenant_id")
            and settings.get("azure_client_id")
            and settings.get("has_azure_client_secret")
        ),
        "subscriptions_count": len([s for s in settings.get("subscriptions", []) if s.get("enabled", True)]),
        "accounts_count": len(accounts),
        "rules_total": len(rules),
        "rules_enabled": len([r for r in rules if r["enabled"]]),
        "telegram_enabled": bool(settings.get("telegram_enabled")),
        "active_suppressions": suppressions,
        "recent_runs": runs,
    }


@app.get("/api/settings")
async def api_get_settings(_: str = Depends(auth.require_admin)):
    return database.get_settings(mask_secrets=True)


@app.put("/api/settings")
async def api_update_settings(payload: SettingsUpdateRequest, _: str = Depends(auth.require_admin)):
    updated = database.update_settings(payload.model_dump())
    checker.reschedule_job()
    return updated


@app.post("/api/azure/discover")
async def api_azure_discover(payload: AzureTestRequest, _: str = Depends(auth.require_admin)):
    """
    Test Azure OAuth credentials, optionally list accessible subscriptions,
    and discover all AI accounts under configured subscriptions.
    """
    stored = database.get_settings(mask_secrets=False)
    tenant_id = (payload.azure_tenant_id if payload.azure_tenant_id is not None else stored["azure_tenant_id"]).strip()
    client_id = (payload.azure_client_id if payload.azure_client_id is not None else stored["azure_client_id"]).strip()
    secret_in = payload.azure_client_secret
    if secret_in is None or secret_in == database.SECRET_MASK:
        client_secret = stored["azure_client_secret"]
    else:
        client_secret = secret_in.strip()

    az = AzureMetricsClient(tenant_id=tenant_id, client_id=client_id, client_secret=client_secret)
    try:
        accessible_subs = await az.list_accessible_subscriptions()
    except AzureAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    subs_to_scan: List[str] = []
    if payload.subscriptions is not None:
        subs_to_scan = [s.id.strip() for s in payload.subscriptions if s.enabled and s.id.strip()]
    else:
        subs_to_scan = [
            str(s["id"]).strip()
            for s in stored.get("subscriptions", [])
            if s.get("enabled", True) and str(s.get("id", "")).strip()
        ]

    discovered: List[Dict[str, Any]] = []
    scan_errors: List[str] = []
    for sub_id in subs_to_scan:
        try:
            accs = await az.list_cognitive_accounts(sub_id)
            discovered.extend(accs)
        except Exception as exc:
            scan_errors.append(str(exc))

    if discovered:
        database.save_discovered_accounts(discovered)

    return {
        "ok": True,
        "accessible_subscriptions": accessible_subs,
        "discovered_accounts": discovered,
        "scan_errors": scan_errors,
    }


@app.get("/api/accounts")
async def api_list_accounts(_: str = Depends(auth.require_admin)):
    return {"items": database.list_discovered_accounts()}


@app.post("/api/telegram/test")
async def api_test_telegram(payload: TelegramTestRequest, _: str = Depends(auth.require_admin)):
    stored = database.get_settings(mask_secrets=False)
    token_in = payload.telegram_bot_token
    if token_in is None or token_in == database.SECRET_MASK:
        bot_token = stored.get("telegram_bot_token", "")
    else:
        bot_token = token_in.strip()

    if payload.telegram_recipients is not None:
        recipients = [r.model_dump() for r in payload.telegram_recipients]
    else:
        recipients = stored.get("telegram_recipients", [])

    test_html = (
        "✅ <b>Azure AI 告警系統 — Telegram 連線測試成功！</b>\n\n"
        "您已成功設定 Telegram 告警通知渠道。\n"
        "當 Azure AI 模型 Token 用量超過您設定的規則門檻時，系統將自動推播詳細明細至此處。"
    )
    res = await send_telegram_message(bot_token=bot_token, recipients=recipients, html_text=test_html)
    if res["sent"] == 0:
        err_msg = "; ".join(r.get("error", "發送失敗") for r in res.get("results", []))
        raise HTTPException(status_code=400, detail=f"Telegram 測試發送失敗：{err_msg}")
    return res


@app.get("/api/rules")
async def api_list_rules(_: str = Depends(auth.require_admin)):
    return {"items": database.list_rules()}


@app.post("/api/rules")
async def api_create_rule(payload: RulePayload, _: str = Depends(auth.require_admin)):
    return database.create_rule(payload.model_dump())


@app.put("/api/rules/{rule_id}")
async def api_update_rule(rule_id: int, payload: RulePayload, _: str = Depends(auth.require_admin)):
    updated = database.update_rule(rule_id, payload.model_dump())
    if not updated:
        raise HTTPException(status_code=404, detail="找不到該告警規則")
    return updated


@app.delete("/api/rules/{rule_id}")
async def api_delete_rule(rule_id: int, _: str = Depends(auth.require_admin)):
    deleted = database.delete_rule(rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="找不到該告警規則")
    return {"ok": True}


@app.post("/api/check/run")
async def api_trigger_check(_: str = Depends(auth.require_admin)):
    result = await checker.run_alert_check(trigger_type="manual")
    return result


@app.get("/api/logs")
async def api_list_logs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status_filter: str = Query(default="all"),
    rule_id: Optional[int] = Query(default=None),
    run_id: Optional[int] = Query(default=None),
    _: str = Depends(auth.require_admin),
):
    return database.list_rule_check_logs(
        limit=limit,
        offset=offset,
        status_filter=status_filter,
        rule_id=rule_id,
        run_id=run_id,
    )


@app.get("/api/runs")
async def api_list_runs(
    limit: int = Query(default=30, ge=1, le=100),
    _: str = Depends(auth.require_admin),
):
    return {"items": database.list_check_runs(limit=limit)}


@app.get("/api/suppressions")
async def api_list_suppressions(_: str = Depends(auth.require_admin)):
    return {"items": database.list_active_suppressions()}


@app.delete("/api/suppressions")
async def api_clear_suppression(
    key: Optional[str] = Query(default=None),
    _: str = Depends(auth.require_admin),
):
    cleared = database.clear_suppression(suppression_key=key)
    return {"ok": True, "cleared": cleared}
