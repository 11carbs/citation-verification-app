# 安裝、使用與上線檢查

## 獨立啟動

使用 Python 3.12 及獨立虛擬環境，從專案根目錄執行。Windows PowerShell 指令如下。

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
.venv/Scripts/python -m pip check
.venv/Scripts/python -m streamlit run app.py --server.address 127.0.0.1
```

Linux 主機使用 `.venv/bin/python`。正式站以 `app.py` 為入口，保持 CORS 及 XSRF 保護。需能連線至 OpenRouter、書目查詢服務和公開來源，並能寫入私有的 output 與快取目錄。只需 requirements.txt，無須研究工具、向量服務或其他工作樹。

在主機秘密設定中配置 OPENROUTER_API_KEY，並設定 OPENALEX_API_KEY、S2_API_KEY 以改善來源查找。也可使用本機 .streamlit/secrets.toml。避免同時配置相異值。勿將憑證、輸入文件、下載檔、output、.cache 或驗收資料包提交到儲存庫。Streamlit Community Cloud 請依 [官方設定說明](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management) 操作。

## 課堂操作

1. 首頁上傳 PDF 或 DOCX，單檔最多 30 MB。確認可經 OpenRouter 將引用及來源傳送至兩個模型後，按「開始查核」。預設處理整篇，無法可靠配對者留待人工核對。多份書目僅處理第一份有效書目前的正文，請將其餘章節分檔。
2. 查核時保留分頁。同一工作階段達到請求上限時可繼續查核。新工作階段不會自動恢復先前批次。重啟、更換版本或重新上傳可能再次付費。
3. 切換「JEV 文獻查核」與「GPT 文獻查核」，篩選結果並展開共引文獻明細。兩者優先使用相同全文，全文不可用或超限時共用合格完整摘要。各自下載 CSV，保留待核對與未執行項目。一般 CSV 會節錄過長欄位。請在「進階操作」下載完整 JSON 以保留兩個模型的輸入、回應及雜湊。檔案可能含全文，請妥善保管。
4. 需要補件時，在「進階操作」選擇書目並上傳 PDF、DOCX 或 TXT，可逐筆累積多篇，再按「重新查核」。請保留明確篇名和 DOI 或可核對版本的 arXiv 編號；檔案沒有印編號時，改核對篇名與第一作者，結果會註明。未通過身分核對會改查公開來源。採用補件後兩模型共用更新後的來源。
5. 缺金鑰時檢查主機設定並重啟。模型回傳 U 表示資訊不足。失敗時請核對原因、請求識別碼與帳務再重試。掃描件、上標、圖表、特殊排版、缺少書目資訊的舊文獻及付費來源仍需人工確認。

## 管理者放行條件

- 正常啟動為真實模式。僅在獨立測試環境設 `CITATION_TEST_MODE=1` 才會顯示模擬與舊版開發選項。Document conversion、手動貼上（僅 IEEE 編號）與 JSON 重播僅供開發測試，舊實驗方法不代表正式雙模型流程。離線回歸另安裝 pytest，執行 `python -m pytest -ra`。Windows 暫存路徑過長時，指定尚不存在的短路徑作為 pytest 的 --basetemp，勿指向既有資料。
- 主機環境變數 `CITATION_REQUEST_LIMIT` 指定每次執行模型 HTTP 上限，預設 1500，含重試。開發模式填 0 仍有站台上限。這不限制全站每日費用，應另設供應商預算、使用者存取限制、併發與檔案配額。
- output 會保存結果、來源、SQLite 進度，關閉網頁不代表伺服器資料已刪除。正式主機請採用受控的暫存磁碟，設定保留期限及停止寫入後的清理工作，勿對外提供靜態下載。不得在查核中移除進度。關閉公共分享並以兩個獨立帳號驗證資料隔離、重啟行為及下載權限。
- 發布前先核對部署分支及版本、核准文件傳送及資料保存、執行配額與多使用者驗收。完成後才能開放他人使用。避免直接公開無存取管制的付費服務。
