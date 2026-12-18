# Azure AI Token 用量告警監控系統

一個輕量、支援容器化部署的 **Azure AI / Azure OpenAI Token 用量監控與告警系統**。透過 Azure Monitor Metrics REST API 自動掃描指定訂閱下所有 AI 帳號與各模型部署（`ModelDeploymentName`）的 Token 消耗量，支援多組自訂時間區間與門檻規則、獨立告警抑制冷卻機制、Telegram 多頻道/個人推播，以及完整的網頁檢查日誌明細。

---

## 核心功能特色

1. **環境變數管理員保護**：首頁登入驗證，透過環境變數 `ADMIN_USERNAME` 與 `ADMIN_PASSWORD` 設定管理員帳密。
2. **自動探索訂閱內所有 AI 帳號**：
   - 在網頁設定 Azure **租用戶 ID (`Tenant ID`)**、**應用程式 ID (`Client ID`)** 與 **密碼 (`Client Secret`)**。
   - 支援設定一個或多個 **訂閱 ID (`Subscription ID`)**，自動探索底下所有 `Microsoft.CognitiveServices/accounts` 資源，並可自訂每幾分鐘定時檢查一次。
3. **精準查詢各模型 Token 用量**：
   - 呼叫 Azure Monitor Metrics API (`2023-10-01`) 抓取 `ProcessedPromptTokens` 與 `GeneratedTokens`（含 `$filter=ModelDeploymentName eq '*'`），自動統計至訂閱、帳號與個別模型層級。
4. **彈性多條件告警規則**：
   - 可同時設定多條規則（例如：過去 24 小時超過 1,000 萬、過去 1 小時超過 100 萬、過去 15 分鐘超過 50 萬）。
   - 每條規則皆可自由選擇以 **「整個訂閱總和」**、**「單一 AI 帳號」** 或 **「單一模型部署」** 判斷門檻，告警訊息皆附完整訂閱 ID、AI 帳號與各模型用量明細。
5. **互不干擾的告警抑制機制**：
   - 每條規則可設定「N 分鐘內只通知一次」。
   - 抑制狀態依 **`規則 ID + 觸發目標`** 獨立紀錄：**A 規則進入抑制冷卻時，絕不會抑制 B 規則的通知**；同規則下甲帳號抑制也不會阻擋乙帳號告警，並支援後台一鍵手動解除抑制。
6. **Telegram 多目標推播（預留未來郵件擴充）**：
   - 勾選啟用 Telegram 告警後，可設定 Bot Token 與**多個接收對象**（頻道 ID、群組 ID 或個人 Chat ID），並內建「發送測試訊息」功能。
7. **完整檢查日誌查詢**：
   - 即使未超標（沒發送警告），每次排程或手動檢查的實際 Token 數據與模型細項都會保存在系統日誌中，隨時登入即可查閱。

---

## 快速部署方式

### 方式一：使用 GitHub 自動編譯後的容器映像檔 (`ghcr.io`)

將本專案推送至 GitHub（建議使用英文倉庫名稱，例如 `azure-ai-token-alert`）後，`.github/workflows/docker-publish.yml` 會自動執行測試並編譯 `linux/amd64` 與 `linux/arm64` 容器發布至 **GitHub Container Registry (`ghcr.io`)**：

```bash
docker run -d \
  --name azure-ai-alert \
  --restart unless-stopped \
  -p 8000:8000 \
  -e ADMIN_USERNAME=admin \
  -e ADMIN_PASSWORD=YourStrongPassword \
  -e TZ=Asia/Taipei \
  -v $(pwd)/data:/app/data \
  ghcr.io/impasser/azure-ai-alert:latest
```

### 方式二：使用 Docker Compose 本地編譯啟動

1. 複製環境變數範本並修改管理員帳號密碼：
   ```bash
   cp .env.example .env
   ```
2. 啟動容器：
   ```bash
   docker compose up -d --build
   ```
3. 打開瀏覽器造訪：`http://localhost:8000`

---

## Azure 權限設定小提醒

1. 至 **Microsoft Entra ID (Azure AD) -> 應用程式註冊 (App registrations)** 建立應用程式：
   - 記下 **應用程式 (用戶端) 識別碼 (`Client ID`)** 與 **目錄 (租用戶) 識別碼 (`Tenant ID`)**。
   - 在 **憑證及密碼 (Certificates & secrets)** 建立一組用戶端密碼，記下 **值 (`Value` / `Client Secret`)**。
2. 至您要監控的 **Azure 訂閱 -> 存取控制 (IAM) -> 新增角色指派**：
   - 指派 **`監控讀取者 (Monitoring Reader)`**（或 **`讀取者 (Reader)`**）角色給剛建立的應用程式。

---

頁尾標示：**Lucas YU製作**
