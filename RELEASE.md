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

1. 首頁上傳 PDF 或 DOCX，單檔最多 30 MB。先檢查書目及引用配對數。無法核對的引用不送模型。多份書目僅處理第一份有效書目前的正文，請將其餘章節分檔。掃描件、上標、圖表及複雜排版需人工核對。手動貼上只支援 IEEE 方括號編號。
2. 確認文件可傳給外部服務後按開始。首次建議保留少量筆數。進階頁 Document conversion 可先檢查轉檔並選擇方法。A 和 B 的結果分別下載 CSV，待人工核對與未執行另列。試算表可能無法完整顯示超長文字，保留 JSON。
3. 需要補傳時先選書目，再上傳一篇 PDF、DOCX 或 TXT。請保留明確篇名和 DOI 或可核對版本的 arXiv 編號。主頁補件會設定整篇批次。按開始後查看方法 A 的手動上傳紀錄。未採用時會改查公開來源。批次、工作階段、版本都相同時可沿用未補傳文獻已完成的整組結果。更換檔案或批次可能產生新費用。
4. 請保留分頁直至完成。同一會話到達請求上限可再按開始。JSON 只能核對與重播，不能當作恢復付款狀態的憑證。限 64 MiB，僅載入可信檔案，內容比對不驗證簽章。新會話不自動恢復先前批次。重新啟動、切換版本或重新上傳可能再次付費。
5. 缺金鑰時檢查網站執行環境並重啟。缺來源或版本無法核對可補全文。模型回傳 U 表示資訊不足。API 錯誤應先核對服務帳務與請求識別碼，避免不明結果重送。

## 管理者放行條件

- 正常啟動為真實模式。僅在獨立測試環境設 `CITATION_TEST_MODE=1` 才會顯示模擬與舊版開發選項。離線回歸另安裝 pytest，執行 `python -m pytest -ra`。Windows 暫存路徑過長時，指定尚不存在的短路徑作為 pytest 的 --basetemp，勿指向既有資料。
- 主機環境變數 `CITATION_REQUEST_LIMIT` 指定每次執行模型 HTTP 上限，預設 1500，含重試。網頁填 0 仍有站台上限。這不限制全站每日費用，應另設供應商預算、使用者存取限制、併發與檔案配額。
- output 會保存結果、來源、SQLite 進度，關閉網頁不代表伺服器資料已刪除。正式主機請採用受控的暫存磁碟，設定保留期限及停止寫入後的清理工作，勿對外提供靜態下載。不得在查核中移除進度。關閉公共分享並以兩個獨立帳號驗證資料隔離、重啟行為及下載權限。
- 發布前先核對部署分支及版本、核准文件傳送及資料保存、執行配額與多使用者驗收。完成後才能開放他人使用。避免直接公開無存取管制的付費服務。
