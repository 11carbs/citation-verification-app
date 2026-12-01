# 獨立 Q2 三分類候選版本

基底為 GitHub main `40709f7`（包含 PR #27）；工作分支 `experiment/q2-accuracy-choice-candidate-20261201`。原整合工作目錄與實驗輸出保留，另於 `backups/before-q2-candidate-20261201/repository.bundle` 保存 Git 歷史。本次僅新增候選相關檔案，既有程式與 Prompt 不變，未推送 GitHub。

## 版本與分類

- 比較基準：`jev-v1`，保留原版 Q2 問題、回應解析、評分與既有篇名備援。
- 候選 ID：`jev-q2-accuracy-choice-candidate-v1`。
- 候選 Prompt：`prompts/q2_accuracy_choice_candidate_v1.json`，採用本次使用者提供的 JSON，type 為 choice。
- 候選直接回傳 `accurate`、`minor_error`、`major_error`，native_label 與 label 原樣保留，分類機率另欄保存。沒有分數、分數夾限或門檻轉換，也不將 minor_error 改寫成 uncertain。
- 原本的 jev-v2、jev-v3 仍在既有程式中；此獨立入口只比較原版 jev-v1 與新候選，沒有覆蓋任何舊版本。

## 保持固定的部分

Q1 直接繼承原 `StageTwoModels.q1`；模型固定 `typesafe/jev-1.14`，沒有候選專用模型或模型覆寫參數。方法 B 程式、Prompt、輸入與畫面完全不動，此候選比較入口不執行方法 B。

原有 `StageTwoRunner._run_jev` 與 `_evidence` 直接繼承，Q1 判斷與取證方式維持原樣。兩版本使用同一筆 Q1、相同證據、相同引用句、篇名、evidence_type 與 evidence，僅 Q2 問題不同。切句沿用 main 的 `_from_batch`，包含切句前後驗證；未修改切句規則。

若 Q1 判定 unrelated，照原流程停止；候選紀錄為 q1_stopped，沒有候選 Q2 分類。若原取證流程只能取得篇名，原版仍照舊走篇名備援；候選紀錄為 title_only、label=null，不執行三分類 Q2。這些狀態不能當成 candidate major_error，也不能當成成功完成的三分類結果。正式候選 Q2 僅使用原流程交回的全文或摘要。

## 模型輸入與人工資料隔離

實驗入口只接受原始 PDF，從 PDF 自動轉檔、擷取與切句。沒有 JSONL／人工句子／人工證據／標籤的輸入選項。候選送出的 state 只有 claim、evidence_type、evidence、verified_source_title，與原版內容型 Q2 相同。

禁止將 CNCV normalized_claim、gold_evidence、labels、解釋或任何人工標準答案代入；未讀取這些欄位。CNCV 的原始 citing PDF 可當作文件輸入，但人工答案只能在模型輸出完成後由獨立評估程序讀取。

## 獨立入口

以下在本候選工作目錄使用既有 Python 環境執行，不需更動網站或舊 CLI。

```powershell
..\citation-verification-stage-two\.venv\Scripts\python.exe -m scripts.q2_candidate prompts
..\citation-verification-stage-two\.venv\Scripts\python.exe -m pytest tests/test_q2_candidate.py -q
```

離線 PDF 接線測試（預設每篇僅一筆；不連外、不產生準確率）：

```powershell
..\citation-verification-stage-two\.venv\Scripts\python.exe -m scripts.q2_candidate run --pdf PATH_TO_ORIGINAL_PAPER.pdf --output ..\output\q2-offline-example
```

離線模式沿用舊 CLI 的 OfflineProvider，沒有實際來源文本，因此不會產生候選 Q2 分類。單元測試另用明確標記的合成來源與合成 API 回覆，覆蓋三個分類的實際送出／解析與記錄流程；它們不是正式模型實驗。

真實模式需明確加 `--live --max-requests N`，使用環境變數 OPENROUTER_API_KEY；每篇上限由 --limit 指定，預設 1。此功能已實作，但本次沒有執行真實模型請求或大量實驗。--fulltext-cache 選項與原 CLI 同樣傳入既有 StageTwoFullTextCache；檢索服務、回退、快取規則均未更改。

## API 與實驗紀錄

每個輸出目錄含：

- results.json、results.csv：原版／候選各自的狀態、原生分類、機率、信心、證據、API 使用量與費用紀錄。
- prompts.json：原版 Q1／Q2 及獨立候選的完整 Prompt。
- checkpoint.sqlite3：逐階段狀態與完整 API audit，支援同版本續跑。Prompt、來源 PDF、抽樣、模型與程式版本指紋不同時拒絕重用舊紀錄。
- api-exchanges.jsonl：append-only 的完整邏輯 API JSON 請求／回應；真實模式另含每次 HTTP 嘗試的原始請求與回應位元組（Base64）、狀態碼、時間、重試與錯誤，包括 HTTP 429／錯誤回應本文。Authorization、Cookie 等憑證不寫入紀錄。
- input-pdf-handoffs.json：原始 PDF 擷取的交接內容，保留原句與切句位置核對依據；source PDF SHA-256 保存在 manifest。

新 API audit transport 沿用原請求預算、重試與速率等待策略，另加逐次 wire 記錄；不替換舊 transport。模型回應遵守原先 2 MiB 大小限制；超限時明確記為 truncated、拒絕解析成分類，不能聲稱該筆回應完整。連線中斷且未取得回應時保留未知狀態，不補造回應或自動重送結果不明的計費請求。

原版與候選採相同 logging 設定；日誌寫入耗時會進入此入口的執行時間，未來效率報告應揭露。沒有實際執行前，不填入預測準確率、改善幅度或費用數字。舊 stage_two_evaluation 的 common labels 與新三分類任務不同，請依 native_label 另訂評估，不能套舊 uncertain 對照或分數門檻。

## 本次實作驗收

- 候選專屬測試 21 項通過。
- 最終完整 pytest：995 passed、3 skipped、0 failed，103.67 秒；另有 1 個既有中斷模擬測試的 warning。三筆跳過為原測資未指定 claim_must_contain。
- 完整測試禁止外部網路連線，付費模型 API 呼叫為 0。沒有執行真實模型判斷或大量實驗。
- 相對基底 main，既有追蹤檔案零修改；新增內容僅為此候選 Prompt、兩個獨立模組、CLI、測試與本說明。
- `output/q2-choice-candidate-20261201/` 保留完整測試 log、JUnit、網路封鎖紀錄與驗收 JSON；`synthetic-smoke/` 是合成輸入與合成回應的完整紀錄，manifest 明確標示 simulated／synthetic_only，沒有計算準確率，不可當成實測模型結果。
