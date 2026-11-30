# 第三人第二階段查核與實驗

## 入口與分工

實驗入口為 `python -m scripts.stage_two`。輸入可使用團隊整篇上傳頁匯出的 `citation-batch.v1`，或版本化固定證據 `stage-two-evidence.v2`。舊版 v1 固定證據仍可在 `--simulate` 離線使用。同一個命令可讀多個檔案。首頁仍提供之前的 A、B，可用於重現既有基準。第二階段的結果由 CLI 輸出。

| 檔案 | 責任 |
| --- | --- |
| `src/stage_two_inputs.py` | 驗證交接 JSON，保留原句、主張及共引群組。以 `document_id + pair_id` 識別查核列，`ref_id` 為字串。 |
| `src/stage_two_evidence.py` | 重用書目解析、Crossref、全文下載、摘要查詢和段落檢索。只有舊摘要介面內部使用暫用整數。 |
| `src/stage_two_models.py` | 舊 Q1、三版 Q2、新版 LLM、OpenRouter 呼叫和使用量。 |
| `src/stage_two_run.py` | 固定證據、檢查點、續跑、CSV、JSON 及共用請求計數。 |
| `src/stage_two_evaluation.py` | 人工複核表、兩種金標、混淆矩陣和指標。 |
| `src/reference_lookup.py`、`src/source_evidence.py` | 增加可傳入已核對書目資料的摘要入口，修正摘要快取跨 ref 編號並拒絕錯配。 |

## 實際執行規則

先驗證新版配對。待核對項目保留原狀態與原因，只有成功配對才準備篇名。缺篇名時會嘗試 Crossref 或 arXiv 書目查詢，此階段只查 metadata。Q1 判「相關」或「不確定」後才取內容。Q1 判「不相關」依舊版規格輸出不支持，分數留白。方法 B 獨立執行。篇名仍缺失時記錄原因並留空結果。

確認 DOI、arXiv ID、篇名或證據來源互相矛盾時，案例記為 `identity_conflict`，已知衝突會暫停 A、B。只讀到原書目篇名和核對服務失敗有獨立狀態。沒有身分核對結果的內容可用於診斷，評估報表會註記其來源未核對。第二人的全文模組目前不一定回傳可獨立核對的原始文獻 ID，即使篇名核對通過，正式採樣仍需核對來源正文。

全文有候選段落便交給 Q2，弱相符也照樣送出並保留狀態。全文下載失敗、轉檔失敗或沒有候選段落時，嘗試摘要備援。仍無內容可用時，三個 Jev 版本共用一次原本的篇名 Q2，記為 `title_only`、`jev-title-fallback-v1`。程式本身的取證例外會保留為 `retrieval_error`。

| 版本 | 結果 |
| --- | --- |
| `jev-v1` | 原 Q2 的 `noul` 與截斷值，三級門檻維持 0.40、0.70。 |
| `jev-v2` | `choice` 四分類，保留原始選項、各項機率和信心。 |
| `jev-v3` | 同 V2 的分類及 `choice`，加上研究範圍、數值、方法、結果、因果、歸因和過度推論的檢查指示。全句用一次 Q2。 |
| `llm-direct` | GPT-4.1 Mini 為預設，只收到原始引用句與篇名，可使用模型已有知識。API 關閉 web 外掛並檢查是否回傳工具使用。 |

同筆 Jev 比較只取一次證據，三版收到同一份固定的 Q2 資料。內容模式下，篇名用途限定為辨識文獻。新 B 的輸入和證據來源有意與 A 不同；比較結果反映兩套方法的差異。V2、V3 的「不支持」表示證據證實有實質錯誤；V1 將支持分數低於門檻的結果分為不支持。原始語意及輸出欄位保留在結果中。共同三級報告將 `fully_supported` 映射為 `supported`、`unsupported` 映射為 `unsupported`、另外兩項映射為 `uncertain`。

完整英文 Prompt、題型、選項及輸出 schema 可用 `python -m scripts.stage_two prompts` 取得。每次執行也會保存一份 `prompts.json`。真實執行使用設定的模型 ID，另保存服務實際回傳的模型及請求 ID。

## 批次操作

在新工作目錄內使用已安裝專案依賴的 Python 執行。

```powershell
python -m scripts.stage_two run --input paper-a.json paper-b.json --output output/pilot --seed 413 --sample-documents 2 --sample-pairs-per-document 3 --simulate
python -m scripts.stage_two annotation-template --results output/pilot/results.json --output output/pilot/annotation.csv
python -m scripts.stage_two evaluate --results output/pilot/results.json --gold output/pilot/annotation.csv --output output/pilot/eval
```

- `--simulate` 只供接線驗收。用正式輸入時會解析本機書目，避免網路查詢。若輸入含固定證據，則用固定證據測試全部題型。模擬結果與成本均有標籤。
- 真實執行使用環境變數 `OPENROUTER_API_KEY`，真實取證可另外設定 `S2_API_KEY`、`OPENALEX_API_KEY`。把 `--simulate` 移除並加 `--max-requests 5` 可執行最多五次模型 HTTP 請求，含重試。OpenRouter 輸出只寫入金鑰以外的稽核欄位。全文若只能取得 PDF，請另外安裝現有的 `requirements-fulltext.txt`。
- `--sample-documents` 從輸入的文件集合抽樣，`--sample-pairs-per-document` 可選擇再抽配對列。預設樣本取所有可讀的輸入。固定輸入、seed、抽樣設定即可得到同一批文件與配對，順序與檔案傳入順序無關。約十篇正式語料的範圍及引用抽樣單位由團隊另外決定。
- 同一輸出目錄可續跑相容的實驗。manifest 核對程式指紋、依賴、抽樣、模型、Prompt、輸入、證據版本及執行設定。SQLite 在每個步驟完成後落盤，Q1、證據和已完成版本均重用。已記錄的模型 API 錯誤可用 `--retry-api-errors` 重試，歷次 API 記錄仍保留。認證或額度失敗、重試後的 429 和請求預算上限會暫停。若程序在收到服務回答、寫下檢查點前被強制關閉，該筆可能需要再送一次。
- 暫時取證失敗不進成功快取。已落盤的取證狀態跟著本次實驗凍結。要補抓請使用新輸出目錄並保留舊報告，重新產出快照與三版共同輸入。全文成功快取可用 `--fulltext-cache` 指向跨批資料夾。第二階段使用獨立命名空間，只有身分和版本都符合的資料才適用跨批持久快取。
- 正式重播 v2 固定證據前須獨立複核來源及版本，再以 `--trusted-evidence-sha256` 指定可信的檔案指紋。程式另檢查篇名及識別碼、逐筆書目綁定和證據指紋。由同一份未知來源檔案直接重算雜湊只能做完整性檢查。

## 檔案和標註

`results.json` 有每筆原始交接、取得狀態、Q1、證據快照和實際模型輸入。Q2 的 `model_result.input.evidence` 是當次真正送出的全文片段、摘要或篇名。候選位置以目前可取得的章節和原文記錄，與第一人交回的「引用句位置」分開。`results.csv` 可檢查兩種分數、各版本原始分類、來源與各階段狀態。`evidence.json` 可作為其他實驗的固定輸入，包含已取得證據的配對和待核對資料。Q1 已停止或尚未取證的列仍保存在 `results.json`。

標註範例使用同一 `document_id`、`pair_id`、`ref_id` 與原始引用。假設一筆引用宣稱某方法用了特定比例的資料：

| target | evidence_id | human_label | label_basis | human_evidence／位置 | reviewed |
| --- | --- | --- | --- | --- | --- |
| `full_source` | 空白 | `fully_supported` | 全文方法段明載同一比例 | 標註者填入原文和位置 | 人工複核後填 `yes` |
| `model_evidence` | 由模板填入 | `insufficient_evidence` | 模型看到的段落只提到方法，沒有比例 | 依固定輸入檢查 | 人工複核後填 `yes` |
| `full_source` | 空白 | `unverifiable` | 人工查證無法完成 | 填 `unverifiable_reason` | 完成複核後填 `yes` |

這是格式示例。標註者只收到無預測欄的模板與來源。填寫標註者及判斷依據，盲標及仲裁完成再設定 reviewed。保留模板產生的識別與指紋欄位。換來源版本須重新核對金標，換證據片段只影響證據金標。錯配或重複的標註列寫到評估報告的 `rejected_gold`。方法 B 納入全文金標比較，它的輸入為篇名與主張，因此證據版矩陣只統計 Jev。

報告提供各法獨立分母，以及所有比較方法都有有效輸出的共同子集。分類矩陣以人工標籤為列、預測為欄，輸出 Accuracy、每類 Precision／Recall／F1、Macro-F1 與樣本數，另列無法查核、篇名備援、待核對、API 錯誤及其他未納入分母的筆數。`correct_per_reviewed_usable_gold` 另顯示每個有可用人工答案的案例中，有多少得到正確結果。Q1 提早停止可在逐筆結果篩出。篇名備援預設獨立統計，可在全文金標比較另開 `--include-title-only`。

API 成本採服務回傳 `usage.cost`。缺少帳單欄位時保留空值，共用 Q1 與篇名備援只計費一次。資料取得、Q1、模型判斷及執行工作階段均有時間或請求紀錄。數百、數千篇的實際吞吐率仍需用正式資料驗證。長批次可先依固定抽樣方案分批執行。單一批次的 JSON 匯出和評估會在記憶體彙整樣本。

## 團隊整合待確認

- 目前書目核對利用現有 Crossref、arXiv 與本機資料。已知識別碼與文獻來源的獨立核對狀態需由第二人的正式介面延續，現行 `parsed_metadata` 標示僅從書目取得。
- 手動上傳被引全文要由上游綁定對應的 `ref_id`，目前第三人可讀取團隊提供的固定證據檔。段落級頁碼以取證介面實際提供的資料為準。
- 團隊需要確認整篇頁面的執行方式、共用回傳格式和正式語料。功能分支的 CLI 可以直接消費第一人產生的交接 JSON。

## 獨立效率量測

共用模式的整批牆鐘時間及費用只計實際執行一次。各方法歸屬數值包含對應的書目、Q1、取證及模型花費，標記為推算。真正獨立比較需每法在不同輸出目錄以 `--execution-mode independent --variants <方法>` 執行一次，然後把各次 results.json 交給 `compare-efficiency --results <各次結果> --output <比較JSON>`。可加 `--cache-profile cold` 停用跨批磁碟快取，或用 `--cache-profile warm --fulltext-cache <資料夾>` 讀明確預熱的快取。兩者均保留同一執行內的安全重用紀錄。報告另列實際命中、續跑、服務重試及等待、使用固定證據的筆數，以及不同獨立 Jev 執行間的證據差異。此工具的離線模擬時間只供核對統計。

## 707b671 的歷史驗收

- 本機回歸測試為 611 項通過、3 項依既有條件跳過。新增測試涵蓋 Q1 停止、三版共用證據、弱相符、全文檢索失敗退摘要、篇名備援、跨文件 ID、摘要快取、模型重試、續跑及標註 CSV／矩陣輸出。
- 離線處理 ResNet 與 Healey／Cliffe 的公開 PDF。用固定 seed 各抽三筆，共輸出 24 筆方法紀錄，續跑沒有新增呼叫。其中三筆無法只靠本機解析得到篇名，共留下十二筆缺篇名結果。另用公開 DOI 與 arXiv ID 實測書目補查，兩筆都回傳篇名。
- 用 BERT 的一小段公開摘要驗證 OpenRouter 實際格式。一次 Q1、三次 Jev Q2、一次 LLM，共五次 HTTP 請求。V1 回傳 0.99，V2、V3 回傳 `fully_supported`，LLM 回傳 `supported`。OpenRouter 回報合計 US$0.000195746。此案例供串接驗收，研究用人工金標與正式準確率仍待建立。 [BERT 官方摘要](https://aclanthology.org/N19-1423/)
