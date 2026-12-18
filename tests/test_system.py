from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app import auth, checker, config, database
from app.azure_client import parse_azure_metrics_response, window_to_iso_and_interval
from app.main import app


def test_window_to_iso_and_interval():
    assert window_to_iso_and_interval(24, "hours") == ("P1D", "P1D", "過去 24 小時")
    assert window_to_iso_and_interval(1, "days") == ("P1D", "P1D", "過去 1 天")
    assert window_to_iso_and_interval(30, "minutes") == ("PT30M", "PT30M", "過去 30 分鐘")
    assert window_to_iso_and_interval(15, "minutes") == ("PT15M", "PT15M", "過去 15 分鐘")
    assert window_to_iso_and_interval(1, "hours") == ("PT1H", "PT1H", "過去 1 小時")
    # Custom non-standard interval safely maps to valid Azure Monitor time grain
    assert window_to_iso_and_interval(2, "hours") == ("PT2H", "PT1H", "過去 2 小時")
    assert window_to_iso_and_interval(45, "minutes") == ("PT45M", "PT15M", "過去 45 分鐘")


def test_parse_azure_metrics_response():
    sample_payload = {
        "value": [
            {
                "name": {"value": "ProcessedPromptTokens"},
                "timeseries": [
                    {
                        "metadatavalues": [
                            {"name": {"value": "modeldeploymentname"}, "value": "gpt-4o"}
                        ],
                        "data": [{"timeStamp": "2026-12-18T00:00:00Z", "total": 8000000.0}],
                    },
                    {
                        "metadatavalues": [
                            {"name": {"value": "modeldeploymentname"}, "value": "gpt-4o-mini"}
                        ],
                        "data": [{"timeStamp": "2026-12-18T00:00:00Z", "total": 1500000.0}],
                    },
                ],
            },
            {
                "name": {"value": "GeneratedTokens"},
                "timeseries": [
                    {
                        "metadatavalues": [
                            {"name": {"value": "modeldeploymentname"}, "value": "gpt-4o"}
                        ],
                        "data": [{"timeStamp": "2026-12-18T00:00:00Z", "total": 2000000.0}],
                    },
                    {
                        "metadatavalues": [
                            {"name": {"value": "modeldeploymentname"}, "value": "gpt-4o-mini"}
                        ],
                        "data": [{"timeStamp": "2026-12-18T00:00:00Z", "total": 500000.0}],
                    },
                ],
            },
        ]
    }
    parsed = parse_azure_metrics_response(
        payload=sample_payload,
        subscription_id="e11e1d7f-32cb-4d16-a474-13a0b661cc4c",
        resource_group="weblinkdemo",
        account_name="weblinkdemo2027",
    )
    assert parsed["prompt_tokens"] == 9_500_000
    assert parsed["generated_tokens"] == 2_500_000
    assert parsed["total_tokens"] == 12_000_000
    assert parsed["models"]["gpt-4o"]["total_tokens"] == 10_000_000
    assert parsed["models"]["gpt-4o-mini"]["total_tokens"] == 2_000_000


class FakeAzureClient:
    def __init__(self, metrics_by_window: Dict[str, Dict[str, Any]]):
        self.metrics_by_window = metrics_by_window

    async def list_cognitive_accounts(self, subscription_id: str, client=None) -> List[Dict[str, Any]]:
        return [
            {
                "account_id": f"/subscriptions/{subscription_id}/resourceGroups/weblinkdemo/providers/Microsoft.CognitiveServices/accounts/weblinkdemo2027",
                "subscription_id": subscription_id,
                "resource_group": "weblinkdemo",
                "account_name": "weblinkdemo2027",
                "kind": "AIServices",
                "location": "eastus",
            }
        ]

    async def fetch_account_token_metrics(
        self,
        subscription_id: str,
        resource_group: str,
        account_name: str,
        timespan_iso: str,
        interval_iso: str,
        client=None,
    ) -> Dict[str, Any]:
        data = self.metrics_by_window[timespan_iso]
        return {
            "subscription_id": subscription_id,
            "resource_group": resource_group,
            "account_name": account_name,
            **data,
        }


@pytest.mark.asyncio
async def test_alert_check_and_independent_suppression(tmp_path: Path):
    db_file = tmp_path / "test_alerts.db"
    database.init_db(db_path=db_file)

    sub_id = "e11e1d7f-32cb-4d16-a474-13a0b661cc4c"
    database.update_settings(
        {
            "azure_tenant_id": "tenant-123",
            "azure_client_id": "client-123",
            "azure_client_secret": "secret-123",
            "subscriptions": [{"id": sub_id, "alias": "DemoSub", "enabled": True}],
            "telegram_enabled": True,
            "telegram_bot_token": "999999:TESTTOKEN",
            "telegram_recipients": [
                {"chat_id": "-100987654321", "label": "告警頻道", "enabled": True},
                {"chat_id": "12345678", "label": "個人通知", "enabled": True},
            ],
        },
        db_path=db_file,
    )

    # Clear default rules and add Rule A (P1D > 10M) & Rule B (PT15M > 500k)
    for r in database.list_rules(db_path=db_file):
        database.delete_rule(r["id"], db_path=db_file)

    rule_a = database.create_rule(
        {
            "name": "Rule A - 過去24小時超過1000萬",
            "enabled": True,
            "window_value": 24,
            "window_unit": "hours",
            "threshold_tokens": 10_000_000,
            "scope_level": "subscription",
            "cooldown_minutes": 60,
        },
        db_path=db_file,
    )
    rule_b = database.create_rule(
        {
            "name": "Rule B - 過去15分鐘超過50萬",
            "enabled": True,
            "window_value": 15,
            "window_unit": "minutes",
            "threshold_tokens": 500_000,
            "scope_level": "subscription",
            "cooldown_minutes": 15,
        },
        db_path=db_file,
    )

    sent_messages: List[str] = []

    async def fake_tg_sender(bot_token: str, recipients: List[Dict[str, Any]], html_text: str):
        sent_messages.append(html_text)
        return {"sent": len(recipients), "failed": 0, "results": [{"ok": True}]}

    # First check: Rule A exceeds (12M > 10M), Rule B is normal (100k <= 500k)
    fake_az_1 = FakeAzureClient(
        {
            "P1D": {
                "prompt_tokens": 9_000_000,
                "generated_tokens": 3_000_000,
                "total_tokens": 12_000_000,
                "models": {
                    "gpt-4o": {
                        "prompt_tokens": 9_000_000,
                        "generated_tokens": 3_000_000,
                        "total_tokens": 12_000_000,
                    }
                },
            },
            "PT15M": {
                "prompt_tokens": 80_000,
                "generated_tokens": 20_000,
                "total_tokens": 100_000,
                "models": {
                    "gpt-4o": {
                        "prompt_tokens": 80_000,
                        "generated_tokens": 20_000,
                        "total_tokens": 100_000,
                    }
                },
            },
        }
    )

    res1 = await checker.run_alert_check(
        trigger_type="manual",
        db_path=db_file,
        azure_client_override=fake_az_1,
        telegram_sender_override=fake_tg_sender,
    )
    assert res1["alerts_triggered"] == 1
    assert res1["alerts_sent"] == 1
    assert res1["alerts_suppressed"] == 0
    assert len(sent_messages) == 1
    assert sub_id in sent_messages[0]
    assert "weblinkdemo2027" in sent_messages[0]
    assert "gpt-4o" in sent_messages[0]

    # Verify BOTH ok and alert_sent logs are stored so admin can inspect even non-alert checks
    logs_after_1 = database.list_rule_check_logs(db_path=db_file)
    assert logs_after_1["total"] == 2

    # Second check immediately after: Rule A still exceeds (should be suppressed!),
    # AND Rule B now exceeds (800k > 500k) -> Rule B MUST NOT be suppressed by Rule A!
    fake_az_2 = FakeAzureClient(
        {
            "P1D": {
                "prompt_tokens": 9_500_000,
                "generated_tokens": 3_000_000,
                "total_tokens": 12_500_000,
                "models": {
                    "gpt-4o": {
                        "prompt_tokens": 9_500_000,
                        "generated_tokens": 3_000_000,
                        "total_tokens": 12_500_000,
                    }
                },
            },
            "PT15M": {
                "prompt_tokens": 600_000,
                "generated_tokens": 200_000,
                "total_tokens": 800_000,
                "models": {
                    "gpt-4o": {
                        "prompt_tokens": 600_000,
                        "generated_tokens": 200_000,
                        "total_tokens": 800_000,
                    }
                },
            },
        }
    )

    res2 = await checker.run_alert_check(
        trigger_type="manual",
        db_path=db_file,
        azure_client_override=fake_az_2,
        telegram_sender_override=fake_tg_sender,
    )
    assert res2["alerts_triggered"] == 2
    assert res2["alerts_suppressed"] == 1  # Rule A suppressed
    assert res2["alerts_sent"] == 1  # Rule B notified!
    assert len(sent_messages) == 2
    assert rule_b["name"] in sent_messages[1]


def test_web_ui_and_api_auth(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "api_test.db")
    monkeypatch.setattr(config, "ADMIN_USERNAME", "lucas_admin")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "super_secret_pw")

    with TestClient(app) as client:
        # Homepage renders with Lucas YU製作 footer
        home = client.get("/")
        assert home.status_code == 200
        assert "Lucas YU製作" in home.text

        # Health endpoint is public
        assert client.get("/api/health").json() == {"status": "ok"}

        # Protected route requires login
        assert client.get("/api/settings").status_code == 401

        # Wrong password rejected
        bad = client.post("/api/auth/login", json={"username": "lucas_admin", "password": "wrong"})
        assert bad.status_code == 401

        # Valid login sets session cookie
        ok = client.post(
            "/api/auth/login", json={"username": "lucas_admin", "password": "super_secret_pw"}
        )
        assert ok.status_code == 200

        # Save settings and verify secret masking preservation
        put_res = client.put(
            "/api/settings",
            json={
                "azure_tenant_id": "t-1",
                "azure_client_id": "c-1",
                "azure_client_secret": "real-secret",
                "subscriptions": [{"id": "sub-1", "alias": "Prod", "enabled": True}],
                "check_interval_minutes": 10,
                "scheduler_enabled": True,
                "telegram_enabled": True,
                "telegram_bot_token": "tg-secret-token",
                "telegram_recipients": [{"chat_id": "111", "label": "Me", "enabled": True}],
                "email_enabled": False,
            },
        )
        assert put_res.status_code == 200
        body = put_res.json()
        assert body["azure_client_secret"] == database.SECRET_MASK
        assert body["telegram_bot_token"] == database.SECRET_MASK

        # Re-saving with masked secret preserves real secret in DB
        client.put(
            "/api/settings",
            json={
                "azure_tenant_id": "t-1",
                "azure_client_id": "c-1",
                "azure_client_secret": database.SECRET_MASK,
                "subscriptions": [{"id": "sub-1", "alias": "Prod", "enabled": True}],
                "check_interval_minutes": 15,
                "scheduler_enabled": True,
                "telegram_enabled": True,
                "telegram_bot_token": database.SECRET_MASK,
                "telegram_recipients": [{"chat_id": "111", "label": "Me", "enabled": True}],
                "email_enabled": False,
            },
        )
        raw_stored = database.get_settings(mask_secrets=False)
        assert raw_stored["azure_client_secret"] == "real-secret"
        assert raw_stored["telegram_bot_token"] == "tg-secret-token"
