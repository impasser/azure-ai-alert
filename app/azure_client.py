import asyncio
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

AZURE_SUPPORTED_INTERVALS = {
    "PT1M",
    "PT5M",
    "PT15M",
    "PT30M",
    "PT1H",
    "PT6H",
    "PT12H",
    "P1D",
}

RESOURCE_GROUP_RE = re.compile(r"/resourceGroups/([^/]+)/", re.IGNORECASE)


def window_to_iso_and_interval(value: int, unit: str) -> Tuple[str, str, str]:
    """
    Convert (value, unit) into (timespan_iso, interval_iso, human_label)
    matching Azure Monitor Metrics API 2023-10-01 conventions.
    """
    value = max(1, int(value))
    unit = unit.lower().strip()

    if unit == "days":
        timespan = f"P{value}D"
        label = f"過去 {value} 天"
        interval = "P1D"
        return timespan, interval, label

    if unit == "hours":
        label = f"過去 {value} 小時"
        if value == 24:
            return "P1D", "P1D", "過去 24 小時"
        if value % 24 == 0:
            days = value // 24
            return f"P{days}D", "P1D", label
        timespan = f"PT{value}H"
        if timespan in AZURE_SUPPORTED_INTERVALS:
            return timespan, timespan, label
        if value % 12 == 0:
            return timespan, "PT12H", label
        if value % 6 == 0:
            return timespan, "PT6H", label
        return timespan, "PT1H", label

    # Default: minutes
    label = f"過去 {value} 分鐘"
    if value == 60:
        return "PT1H", "PT1H", "過去 60 分鐘"
    if value == 1440:
        return "P1D", "P1D", "過去 1440 分鐘"
    timespan = f"PT{value}M"
    if timespan in AZURE_SUPPORTED_INTERVALS:
        return timespan, timespan, label
    if value % 60 == 0:
        return f"PT{value // 60}H", "PT1H", label
    if value % 30 == 0:
        return timespan, "PT30M", label
    if value % 15 == 0:
        return timespan, "PT15M", label
    if value % 5 == 0:
        return timespan, "PT5M", label
    return timespan, "PT1M", label


class AzureAPIError(Exception):
    pass


class AzureMetricsClient:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str, timeout: float = 30.0):
        self.tenant_id = tenant_id.strip()
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.timeout = timeout
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    def validate_config(self) -> None:
        if not self.tenant_id or not self.client_id or not self.client_secret:
            raise AzureAPIError("尚未完整設定 Azure 租用戶 ID (Tenant ID)、應用程式 ID (Client ID) 或密碼 (Client Secret)")

    async def get_access_token(self, client: Optional[httpx.AsyncClient] = None) -> str:
        self.validate_config()
        async with self._token_lock:
            now = time.time()
            if self._access_token and now < (self._token_expires_at - 60):
                return self._access_token

            token_url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"
            payload = {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": "https://management.azure.com/.default",
            }
            owns_client = client is None
            http = client or httpx.AsyncClient(timeout=self.timeout)
            try:
                resp = await http.post(token_url, data=payload)
                if resp.status_code != 200:
                    detail = resp.text
                    try:
                        err_json = resp.json()
                        detail = err_json.get("error_description") or err_json.get("error") or detail
                    except Exception:
                        pass
                    raise AzureAPIError(f"Azure OAuth 驗證失敗 (HTTP {resp.status_code}): {detail}")
                body = resp.json()
                self._access_token = body["access_token"]
                self._token_expires_at = now + int(body.get("expires_in", 3599))
                return self._access_token
            finally:
                if owns_client:
                    await http.aclose()

    async def list_accessible_subscriptions(self) -> List[Dict[str, str]]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            token = await self.get_access_token(client)
            headers = {"Authorization": f"Bearer {token}"}
            url: Optional[str] = "https://management.azure.com/subscriptions?api-version=2022-12-01"
            subs: List[Dict[str, str]] = []
            while url:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    raise AzureAPIError(f"查詢訂閱列表失敗 (HTTP {resp.status_code}): {resp.text}")
                data = resp.json()
                for item in data.get("value", []):
                    subs.append(
                        {
                            "subscription_id": item.get("subscriptionId", ""),
                            "display_name": item.get("displayName", ""),
                            "state": item.get("state", ""),
                        }
                    )
                url = data.get("nextLink")
            return subs

    async def list_cognitive_accounts(
        self, subscription_id: str, client: Optional[httpx.AsyncClient] = None
    ) -> List[Dict[str, Any]]:
        sub_id = subscription_id.strip()
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout)
        try:
            token = await self.get_access_token(http)
            headers = {"Authorization": f"Bearer {token}"}
            url: Optional[str] = (
                f"https://management.azure.com/subscriptions/{sub_id}"
                f"/providers/Microsoft.CognitiveServices/accounts?api-version=2023-05-01"
            )
            accounts: List[Dict[str, Any]] = []
            while url:
                resp = await http.get(url, headers=headers)
                if resp.status_code != 200:
                    detail = resp.text
                    try:
                        detail = resp.json().get("error", {}).get("message", detail)
                    except Exception:
                        pass
                    raise AzureAPIError(f"訂閱 {sub_id} 獲取 AI 帳號失敗 (HTTP {resp.status_code}): {detail}")
                body = resp.json()
                for item in body.get("value", []):
                    res_id = item.get("id", "")
                    rg_match = RESOURCE_GROUP_RE.search(res_id)
                    rg_name = rg_match.group(1) if rg_match else ""
                    acc_name = item.get("name", "")
                    if rg_name and acc_name:
                        accounts.append(
                            {
                                "account_id": res_id,
                                "subscription_id": sub_id,
                                "resource_group": rg_name,
                                "account_name": acc_name,
                                "kind": item.get("kind", ""),
                                "location": item.get("location", ""),
                            }
                        )
                url = body.get("nextLink")
            return accounts
        finally:
            if owns_client:
                await http.aclose()

    async def fetch_account_token_metrics(
        self,
        subscription_id: str,
        resource_group: str,
        account_name: str,
        timespan_iso: str,
        interval_iso: str,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """
        Calls Azure Monitor Metrics REST API:
        subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.CognitiveServices/accounts/{acc}/providers/microsoft.insights/metrics
        ?api-version=2023-10-01&metricnames=ProcessedPromptTokens,GeneratedTokens&timespan={timespan}&interval={interval}&aggregation=Total&$filter=ModelDeploymentName eq '*'
        """
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout)
        try:
            token = await self.get_access_token(http)
            headers = {"Authorization": f"Bearer {token}"}
            base_url = (
                f"https://management.azure.com/subscriptions/{subscription_id}"
                f"/resourceGroups/{resource_group}"
                f"/providers/Microsoft.CognitiveServices/accounts/{account_name}"
                f"/providers/microsoft.insights/metrics"
            )
            params = {
                "api-version": "2023-10-01",
                "metricnames": "ProcessedPromptTokens,GeneratedTokens",
                "timespan": timespan_iso,
                "interval": interval_iso,
                "aggregation": "Total",
                "$filter": "ModelDeploymentName eq '*'",
            }
            resp = await http.get(base_url, params=params, headers=headers)
            if resp.status_code == 400:
                text_lower = resp.text.lower()
                if "metric" in text_lower and ("not found" in text_lower or "failed to find metric" in text_lower):
                    # Non-LLM Cognitive Services account (e.g. Speech / Vision) without Token metrics
                    return {
                        "subscription_id": subscription_id,
                        "resource_group": resource_group,
                        "account_name": account_name,
                        "prompt_tokens": 0,
                        "generated_tokens": 0,
                        "total_tokens": 0,
                        "models": {},
                        "unsupported_metrics": True,
                    }
            if resp.status_code != 200:
                detail = resp.text
                try:
                    detail = resp.json().get("error", {}).get("message", detail)
                except Exception:
                    pass
                raise AzureAPIError(
                    f"查詢帳號 {account_name} 用量失敗 (HTTP {resp.status_code}): {detail}"
                )

            payload = resp.json()
            return parse_azure_metrics_response(
                payload=payload,
                subscription_id=subscription_id,
                resource_group=resource_group,
                account_name=account_name,
            )
        finally:
            if owns_client:
                await http.aclose()


def parse_azure_metrics_response(
    payload: Dict[str, Any],
    subscription_id: str,
    resource_group: str,
    account_name: str,
) -> Dict[str, Any]:
    models: Dict[str, Dict[str, int]] = {}
    account_prompt = 0
    account_generated = 0

    for metric_obj in payload.get("value", []):
        metric_name = (metric_obj.get("name", {}) or {}).get("value", "")
        for ts in metric_obj.get("timeseries", []) or []:
            model_name = "未指定模型"
            for mv in ts.get("metadatavalues", []) or []:
                mv_key = ((mv.get("name") or {}).get("value") or "").lower()
                if mv_key == "modeldeploymentname" and mv.get("value"):
                    model_name = str(mv["value"])
                    break

            series_sum = 0
            for dp in ts.get("data", []) or []:
                val = dp.get("total")
                if val is not None:
                    series_sum += int(round(float(val)))

            if series_sum == 0 and model_name not in models:
                # Still record models that exist in timeseries even with 0 if present, or skip pure 0 noise
                models.setdefault(
                    model_name, {"prompt_tokens": 0, "generated_tokens": 0, "total_tokens": 0}
                )

            entry = models.setdefault(
                model_name, {"prompt_tokens": 0, "generated_tokens": 0, "total_tokens": 0}
            )
            if metric_name == "ProcessedPromptTokens":
                entry["prompt_tokens"] += series_sum
                account_prompt += series_sum
            elif metric_name == "GeneratedTokens":
                entry["generated_tokens"] += series_sum
                account_generated += series_sum

    for m_data in models.values():
        m_data["total_tokens"] = m_data["prompt_tokens"] + m_data["generated_tokens"]

    return {
        "subscription_id": subscription_id,
        "resource_group": resource_group,
        "account_name": account_name,
        "prompt_tokens": account_prompt,
        "generated_tokens": account_generated,
        "total_tokens": account_prompt + account_generated,
        "models": models,
        "unsupported_metrics": False,
    }
