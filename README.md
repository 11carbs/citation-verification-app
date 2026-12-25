# 學術引用查核系統

正式入口為 `app.py`。請依[安裝、使用與上線檢查](RELEASE.md)設定 Python 3.12、伺服器金鑰與請求上限。上傳 PDF 或 DOCX 後開始查核，完成後可切換模型、展開來源並下載各自的 CSV。

系統配對 IEEE 編號或 APA 作者年份引用，核對文獻身分與版本後，將原句、指定引用、篇名及同一份完整全文或完整摘要交給 JEV 1.14 與 GPT-4.1-mini。兩者使用相同的 V3 判斷標準，分別透過 Choice 與結構化 JSON 回傳支持、不支持或資訊不足。缺少合格來源或模型失敗會另列為無法查核。結果需由使用者複核。

公開服務前須另行設定存取管制、全站預算與資料清理。下方歷史文件中的篇名判斷、段落檢索與實驗設定不適用於正式入口。

<details>
<summary>歷史開發與研究紀錄（含已停用的流程，請勿依此設定正式站）</summary>

# Citation Verification Prototype

第三人的第二階段批次查核、Prompt 與人工評估方式見 [第二階段實驗操作](docs/stage-two-experiment.md)。

## 文件轉換與整篇論文查核

新增側欄「Document conversion」頁面，只接受 PDF、DOCX 論文上傳（單檔 30 MiB 以下）。兩種檔案都轉成系統內部的 Markdown，並可下載 Markdown 與文件結構 JSON；空檔、無文字的掃描 PDF 與損壞檔案會顯示錯誤。HTML、XML、MD、TXT 與舊版 DOC 均不接受上傳。
此頁已能從整篇內容找出獨立的參考文獻區，擷取正文中的數字型與作者年份型引用，並逐篇配對至 ref；結果可預覽及下載 JSON。找不到、重複或有歧義的 ref 會保留狀態，不任意選一篇。文件結構支援已涵蓋代表性寫法。此入口也可執行來源取得及方法 A／B 查核，掃描論文的 OCR 仍未支援。
已加入可辨識的數字上標、註腳／尾註與部分期刊變體；PDF、DOCX 的代表性結構測例與限制見[文件結構檢查](docs/format-structure-audit.md)。這些測例不代表所有引用樣式或真實論文版面已完成驗收。
同一句多來源會建立各自的配對並共用主張 ID；同一 ref 出現在不同主張時保留每一次配對。輸出同時記錄引用陳述及 ref 的原文位置，文字檔含區塊內行號，PDF 另含頁碼與區塊座標；無法安全解析的標記會列為 unparsed，供人工確認。
辨識到的獨立章節標題（例如 Background、Methods、Results）不併入引用陳述；PDF 的同一文字區塊若先有標題再有正文，原文行號仍指向正文。
新頁面可預覽配對，下載完整擷取結果 JSON、給第二人的 `citation-batch.v1` 交接 JSON，以及供人工核對的 CSV。交接 JSON 只把已配對項目放進待查詢清單；缺少 ref、歧義與無法解析的項目另列待核對，未引用的 ref 不送出。查核時使用同一份交接配對資料開始來源取得。
轉換後直接顯示引用配對結果；整篇 Markdown 不在畫面展開，可在頁面底部的「其他下載」取得。結果表保留原介面的方法 A／B 欄位，將原本誤稱為「證據層級」的欄名改為「支持分類（暫定）」；有實際分類時沿用綠／橙／紅顏色。尚未執行的配對保留空白分數及分類，並顯示進度狀態。參考文獻數是文末條目數；配對數是一個引用陳述對一篇來源的一筆關係，同一來源多次引用或一句引用多篇都會增加配對數。第二人交接 JSON 收在底部「其他下載」。
原首頁仍是第一階段的 IEEE 段落＋手貼 ref 介面；第二階段新流程在側欄頁面，不能把原首頁當成所有引用樣式已完成的證明。
與第二人的交接欄位提案及限制詳見 [文件交接契約](docs/document-handoff-v1.md)，尚待第二人確認。

本專案是「未獲來源支持的引用」查核系統之第一階段 Streamlit 原型。

- 公開網站：https://citation-verification-app-jygqm5a6pmbam39td59prx.streamlit.app/
- GitHub：https://github.com/11carbs/citation-verification-app

目前完成：

- 最小 Streamlit 輸入與結果頁。
- IEEE 單篇、多篇並列及連續範圍引用擷取。
- 同一句內有清楚的連接詞或分號，且兩個子句各自以引用結尾時，使用各自的子句送入 Jev。
- 引用編號與使用者貼上的 ref 配對。
- 自動跳過未被引用的 ref。
- 缺少 ref 時保留錯誤狀態，不中斷整批處理。
- 一個引用來源顯示一列的固定輸出表格。
- 方法 A 與方法 B 並排顯示支持分數、證據層級與判斷依據。
- 支持、不確定、不支持、無法查核的色彩標籤。
- UTF-8 CSV 匯出。
- 第一人的引用配對、第二人的 Semantic Scholar 與 OpenAlex 摘要查詢，以及第三人的 OpenRouter Jev 兩階段判斷已接入同一流程。
- 清楚標示的 mock 摘要與 Jev fixture，可在未串接 API 時測試網站。
- 空白輸入、無引用、缺少 ref 與重複引用的錯誤／警告處理。
- 可供三人共用的資料型別。
- 固定 mock data 與 CSV 匯出示範。
- 暫定支持分數門檻的邊界測試。

目前尚未完成：

- 使用正式金鑰進行三個外部服務的整組聯測，以及由第 1 人部署。

> 本機預設使用模擬摘要、方法 A 分數及方法 B 分類，可在無金鑰時測試配對、表格與 CSV。關閉模擬模式並按「開始比對」會執行 A、B 兩種方法。

## 本機啟動

PowerShell：

```powershell
Set-Location '<本機專案資料夾>'
.\.venv\Scripts\python.exe -m streamlit run app.py
```

也可以雙擊 `啟動網站.cmd`。若尚未建立虛擬環境，請用 Python 3.11 或以上執行 `python -m venv .venv`，再以 `.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt` 安裝依賴。

### 實際執行方法 A 與方法 B

從本專案的 `.streamlit/secrets.toml` 設定金鑰。部署後由第 1 人在 Streamlit 的 Secrets 設定同名欄位。

```toml
OPENROUTER_API_KEY = ""
S2_API_KEY = ""
OPENALEX_API_KEY = ""
```

將金鑰填入雙引號內，重啟網站，關閉「開發測試模式」，再用公開範例按「開始比對」。A、B 共用 OpenRouter Key。方法 A 的 Q1 保留篇名相關性判斷，Q2 使用已取得的完整全文或完整摘要。來源查詢有設定金鑰時會使用金鑰，缺少時仍可按資料庫的無金鑰額度嘗試。`.streamlit/secrets.toml` 已列入 `.gitignore`。

方法 B 在貼上與整篇查核皆使用 `openai/gpt-4.1-mini`。每筆只送出系統配對後的引用句和本機書目篇名，停用網路搜尋。模型回傳 0.10–0.99 的支持分數，網站依 0.40、0.70 分成不支持、不確定、支持，另列缺篇名、API 失敗和請求結果未確認等狀態。方法 B 不使用全文或摘要。

網站會把方法 B 查核識別碼保存在目前的網址。保留這個網址可在重新連線後沿用本機請求紀錄。相同配對與請求設定在調高筆數或切換整篇論文入口時可重用既有結果。費用統計分開計算本批次實際呼叫與重用筆數，逾時或中斷造成的未確認請求不會自動重送。先前匯出的結果 JSON 可由整篇論文頁核對後重播。

同一個網站程序的所有使用階段共用 Semantic Scholar 的請求間隔與冷卻時間。遇到 HTTP 429、查無、逾時或沒有可用摘要時，依書目識別碼使用適用的官方來源、Crossref、Europe PMC 或 OpenAlex 備援。冷卻時間依 `Retry-After`，缺少此標頭時採用八秒。CSV 的「摘要查詢紀錄」保留切換原因與摘要核對結果，「摘要 HTTP 請求紀錄」保留逐次狀態及可公開的回應欄位。全文與摘要皆無法使用時，方法 A 顯示「無法查核」及原因，該筆無 Q2 分數。備援、診斷和驗收方式見 [Semantic Scholar 限流與備援驗收](docs/semantic-scholar-429.md)。

同一網站工作階段再次比對同一筆書目時，會沿用先前由 Semantic Scholar 取得的摘要。OpenAlex 的備援結果只在當次使用，之後仍可向 Semantic Scholar 查詢。結果表和 CSV 都顯示實際使用的摘要來源。

## 測試

```powershell
.\.venv\Scripts\python.exe -m pytest
```

測試涵蓋 IEEE 配對、摘要查詢順序、Jev 回應驗證、分數與四級邊界（含無法查核）、Streamlit 入口及 CSV。Jev 測試以模擬 HTTP 回應執行。

## 方法 A 的正式流程

1. 上傳 PDF 或 DOCX 後，抽出引用句並配對文末書目。貼上入口也能使用既有的 IEEE 配對流程。每筆 Q2 都指定該次判斷的個別被引文獻。
2. 篇名相關性由既有 Q1 判斷。貼上入口沿用 Q1 停止規則，整篇論文入口沿用 Q1 不單獨淘汰的規則。
3. 取得並轉換被引來源，優先使用經核對的手動檔案或自動取得的全文，全文不可用時改查完整摘要。相同文獻沿用既有全文快取。
4. Q2 送出引用句、指定文獻編號、完整來源文字及正式 Prompt。OpenRouter 明確拒絕完整全文的長度時，改送一份完整摘要。兩者皆無法使用時列為「無法查核」；原因會區分來源未取得和模型輸入過長。
5. 顯示實際使用的「全文」或「摘要」、分類、分數和無法查核原因。完整文字與請求紀錄保留在本機結果和匯出。

Q2 沿用 `typesafe/jev-1.14` 和 OpenRouter Decisions API。官方公布的上下文窗口是 262,144 tokens，包含來源文字、引用句及 Prompt。正式流程依 Decisions API 的長度回應處理，不用既有 60,000 字元實驗門檻，也不切割全文。 [OpenRouter 模型規格](https://openrouter.ai/typesafe/jev-1.14)

歷史比較工具 `jev_lab_app.py` 和 `scripts/stage_two.py` 保留原實驗流程及紀錄相容性。正式頁面由 `app.py` 與整篇論文頁啟動，無 Embedding 或 Cohere 設定。

### 手動上傳被引文獻（第二人，主畫面「③ 手動上傳被引文獻」）

自動取不到全文的文獻（付費牆、掃描檔、查不到）可以自己上傳檔案，再指定它對應哪一條 ref。

- 有可用的上傳檔時，略過該筆的書目比對、下載全文及摘要查詢。查核會把轉換後的完整來源文字送往 OpenRouter，請僅提供可交由外部服務處理的文件。
- **上傳綁的是「哪一篇文獻」，不是只綁編號。** 畫面會把檔案對應到的那一條書目原文寫出來；那條書目換了內容（換一篇論文卻沒按「清除」）就拒用並出錯誤訊息。只綁編號的話，ref [1] 還在、內容已換成另一篇，系統會拿上一篇的全文去比對，判斷依據還寫「全文」，結果是假的「引用與來源不符」。
- **編號不在目前的參考文獻清單裡就拒用並出錯誤訊息**（打錯字、清單還沒貼）。
- 同一個 ref 編號被指定給兩個檔案時，**兩個都不用**並顯示錯誤。預設哪一個會贏都是猜的。撞號在「編號存不存在」之前判。
- **長度門檻手動上傳也要套**（`MIN_FULL_TEXT_CHARS`，1000 字）。使用者很容易把付費牆頁面存成 HTML 上傳，那種頁面轉出來只有幾十字；放行的話會被標成「拿到全文」，判斷端據此給出有自信的「不支持」，而且壓掉自動那條路本來抓得到的真全文。擋下來時回 `TOO_SHORT`，照常走自動流程。要放行短檔案就明寫 `fetch_upload(..., min_chars=0)`。
- **編碼壞掉的檔案當轉檔失敗，不是「一份很爛的全文」。** `_decode_upload()` 先認 BOM（Windows「另存為文字檔」預設 UTF-16），解不出來、含 NUL 位元組或替代字元超過 2% 就回 `CONVERT_FAILED`。長度門檻擋不住這一類——亂碼字數很多。
- **單筆壞掉不會炸掉整批。** `select_evidence` / `judge` 包在 per-pair 的 try/except 裡，記成這一筆的 `SUPPORT_ERROR`。另外 `find_evidence` 會先剔除來源文字裡的 NUL：切句器用 `\x00<編號>\x00` 當內部佔位符，來源自帶 NUL 會 `IndexError`。
- **共用快取鍵只在認得出是哪一篇時才去掉編號。** `[13] Ibid.` 與 `[14] Ibid.` 逐字相同卻是兩篇文獻，共用的話上傳會外漏給沒指定檔案的那一條 ref。
- 檔案轉不出內容時不是就此失敗，會照常走自動流程，失敗原因留在結果表的「摘要查詢紀錄」或「錯誤狀態」，不會看起來像使用者沒上傳。同一個壞檔只轉一次。
- 同一篇文獻被引用兩次（兩個編號、同一條書目）時只要上傳一次：快取鍵會去掉書目開頭的 `[n]`。
- 編號輸入框綁在檔案的 `file_id` 上，不是綁清單順序；移掉其中一個檔案不會讓其他檔案的編號往前錯一格。
- 按「清除」會連上傳的檔案一起清掉：清除代表要換一篇論文，而別篇論文的 ref [3] 是另一份文獻。
- 證據的來源與取得過程寫進「摘要查詢紀錄」（`source_note`，用接的不是覆蓋，退摘要那條路才看得到上傳失敗原因）。**不碰**「方法 A 摘要來源」與「摘要來源網址」：那兩欄在共用格式裡指的是摘要的來源，塞全文網址或檔名進去會讓欄位含義變掉。
- ⚠️ 已知未處理：手動上傳的列，「來源狀態」欄仍顯示「待查詢」。`SourceStatus` 沒有對應全文的值，而那是三人共用的資料格式，要改得先在組內討論。該列的「方法 A 判斷依據」會正確顯示「全文」。


### 被引文獻全文取得（第二人，`src/fulltext_sources.py`）

`FullTextFetcher.fetch(meta)` 依識別碼分三條路取開放存取全文並轉成 Markdown：arXiv ID 走 arXiv 官方 HTML 版（沒有才退 PDF）、PubMed Central 走 Europe PMC 的 JATS XML、其餘用 OpenAlex 的 `best_oa_location` 與 `locations`，**先試出版社頁面的 HTML，再試 PDF**（分工要求優先使用 HTML、XML；HTML 不經過版面還原，比從 PDF 轉準確。頁面只有書目時會被 `TOO_SHORT` 擋下，再往下試 PDF）。手動上傳走 `fetch_file(path)`（磁碟上的檔案）或 `fetch_upload(name, data)`（瀏覽器上傳，只有位元組沒有路徑），兩者走同一段轉檔程式，支援 `.md`、`.markdown`、`.txt`、`.xml`、`.nxml`、`.jats`、`.html`、`.htm`、`.pdf`，`source` 一律是 `manual_upload`。

回傳的 `FullTextResult` 帶 `source`（哪一條路）與 `converter`（哪個轉檔器），評估時要靠這兩欄分辨「判斷錯」和「證據沒拿到」。狀態分開記，不可混成一種失敗：

- `GOT_FULL_TEXT`：拿到全文
- `NO_OPEN_ACCESS`：查得到這篇，但沒有開放存取全文
- `FETCH_FAILED`：連線、限流或 HTTP 錯誤，**不代表沒有全文**
- `CONVERT_FAILED`：檔案拿到了但轉不出文字
- `NO_CONVERTER`：本機沒裝對應的轉檔工具，**不是文獻的問題**
- `NO_IDENTIFIER`：書目沒有 DOI、arXiv ID 也沒有篇名

轉檔器是選用相依，沒裝也不會讓程式壞掉：HTML 有裝 `trafilatura` 就用它，沒有就用內建的簡化解析；PDF 用 `PyMuPDF`（已在 `requirements.txt`，部署環境一定有）；`docling` 只在本機有裝時當退路處理沒有文字層的掃描檔，兩邊都失敗才回 `NO_CONVERTER`。JATS XML 由本模組自行解析，只用標準函式庫。兩者都不在 `requirements.txt`，要用請裝 `requirements-fulltext.txt`。實測同一篇 arXiv 論文，內建解析會把網頁橫幅（「arXiv is now an independent nonprofit」之類）混進正文，`trafilatura` 不會，建議裝。

只有篇名、沒有 DOI 或 arXiv ID 時，OpenAlex 的 `search` 是模糊比對，一定會回「最接近的」而不是「相符的」。本模組沿用 `reference_lookup` 的 `title_similarity` 與 `TITLE_MATCH` 門檻核對 `display_name`，不符就不採用，避免拿到別篇論文的全文——那會讓判斷出現假的「引用與來源不符」。兩條路（摘要、全文）的證據標準必須一致。

`FullTextCache` 會把轉好的 Markdown 存成檔案，**預設就是開的**（資料夾 `.cache/fulltext`，已列入 `.gitignore`），同一篇文獻重複出現在方法 A 的配對時可以沿用全文，重跑評估也不會重新下載。只快取成功的結果，因為限流是暫時的，存下來會讓下次永遠失敗；快取檔含原始鍵（`doi:`／`arxiv:`／`title:`），只有篇名時鍵會併上第一作者與年份，避免同名不同篇共用。要關掉就明寫 `cache=None`（單元測試用）。OpenAlex 免費金鑰每天 US$1＝10,000 credits，用 DOI 直查 0 credits、用篇名查每次 10 credits，一天只有 1,000 次。

目前這一層尚未接進 `pipeline.py`；把全文證據送進判斷流程是第三人的工作項目。

### 證據解析入口（第二人，`src/source_evidence.py`）

分工寫的是一句話：「自動搜尋並取得被引文獻的全文（找不到則取摘要）」。所以第二人交出去的是**一份證據**，不是兩個模組。`EvidenceResolver.resolve(pair)` 依現行架構第 3 點的順序回傳 `SourceEvidence`：

1. 開放存取全文 → `EvidenceBasis.FULL_TEXT`
2. 拿不到全文就查摘要 → `EvidenceBasis.ABSTRACT`
3. 兩邊都沒有 → `EvidenceBasis.UNAVAILABLE`，`unverifiable` 為真，由判斷端標「無法查核」、不給分數

```python
resolver = EvidenceResolver.from_keys(
    openalex_key=st.secrets.get("OPENALEX_API_KEY"),
    s2_key=st.secrets.get("S2_API_KEY"),
)
evidence = resolver.resolve(pair)   # 方法 A
evidence = resolver.resolve(pair)   # 方法 B 拿到同一份，不會再查一次
```

- **同一份書目只解析一次**，鍵是書目（DOI／arXiv ID／篇名＋第一作者＋年份），**不是 ref 編號**——不同論文的 `[1]` 是不同文獻，用編號當鍵會把別篇的全文拿來比對。方法 A 與方法 B 拿到的證據 `==` 相等。
- 失敗結果也會被記住（否則 A、B 會各查一次，證據就不同了）。限流或連線中斷後要重試，先呼叫 `clear()`；全文的磁碟快取本來就不存失敗結果。
- 正式接線請把 app 的共用物件傳進 `from_keys(http=..., scholar_cache=...)`，否則 Semantic Scholar 的 429 冷卻與已取得的摘要不會跨 rerun 共用。
- 拿到全文就**不會**再呼叫查摘要，省下 Semantic Scholar 的額度（有金鑰也只有 1 RPS）。
- `note` 同時寫出全文與摘要各自為什麼沒拿到，分開記：下載失敗、限流、沒有開放存取、缺轉檔工具、文獻查不到是五件不同的事，評估腳本要分得開。
- `resolve()` 不會拋例外；取全文或查摘要發生未預期錯誤時，回傳的 `note` 會寫出例外型別。
- 本模組不產生 `SupportBand.UNVERIFIABLE`（「無法查核」）這個展示標籤，它在 `fix/unverifiable-shared-evidence` 分支上。這裡只誠實回報有沒有證據。

## 已驗收案例

- 單篇 `[79]`
- 多篇 `[47], [107], [109], [110]`
- 連續範圍 `[3]-[6]`
- 跳過未引用的 ref
- 空白輸入、無引用、缺少 ref、重複引用
- 線上 CSV 下載、UTF-8 中文欄名及一個來源一列

## 資料與研究限制

- 第一階段限定人工貼上含 IEEE 引用編號的段落及完整 ref。
- 來源可查證狀態、證據層級與內容支持結果分開保存。
- 三級分數門檻是目前 prototype 的暫定工程設定，並非已驗證的研究分類。第四級「無法查核」不是分數門檻，是沒有證據。
- mock data 僅供介面與串接開發，不代表模型實際輸出。

</details>
