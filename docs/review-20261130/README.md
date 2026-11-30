# 11/30 三人整合版與驗收紀錄

本次整合第一人 `d5ecc239`、第二人 main `63bd1b9`（含 #12、#14）及尚未合併的 #15 `222bf5f0`、第三人 #13 `5c79cf20`。此為新的整合 PR，保留原有 PR，未直接合併 main 或部署。

## 完成的程式修正

- 保留內建 HTML 轉換器的清單與表格邊界，讓目錄頁與摘要頁判別能正常運作。
- 沿用既有明確摘要欄位解析，避免 ACL 重複書目匯出文字被誤認為全文。
- 辨識典藏紀錄頁及重導；明確訂閱預覽即使含長篇 References 也不算全文，有摘要則保留摘要。
- 摘要備援不再被先前失敗結果蓋掉；第三人橋接接收 `ABSTRACT_PAGE_ONLY` 並核對來源識別碼。
- 全文快取 schema 升至 4，第三人的原子寫入同步記錄 schema，舊判定失效。
- 加入 Citation-Integrity、ReferenceErrorDetection 匯入，原生金標與模型輸入分離，保留官方資料切分，不自動使用人工標註的證據句。
- 保留第三人的三版 Jev、LLM、批次續跑、身分衝突防護、雙金標、網站與 CSV／JSON 串接。

Q1、三種 Jev Prompt、評分門檻、LLM 比較方法與舊版 A／B 均未改動。本次發布沒有修改已完成的產品程式，也沒有重跑測試或實驗。

## 已有回歸測試

11/30 最終離線回歸：**822 passed、3 skipped、0 failed，43.53 秒**。三筆跳過是舊測資沒有指定 `claim_must_contain`。完整輸出見 [regression-release.log](regression-release.log)。

執行環境為 Windows、Python 3.12.1；套件版本見 [requirements-frozen.txt](requirements-frozen.txt)。原執行指令：

```text
python -B -X utf8 -m pytest -o addopts= -vv -ra -p no:cacheprovider
```

真實模型測試前的版本為 819 passed、3 skipped；其後追加長訂閱預覽防護，最終為上述 822 項。**50 筆實測沒有冒稱為最後防護修正後重新付費執行**。兩個版本的程式指紋與驗證範圍見 [release-validation.json](release-validation.json)，Prompt 未變更證據見 [prompt-equivalence.json](prompt-equivalence.json)。

## 十篇 PDF 與 50 筆真實流程測試

原有十篇 PDF 共解析 627 筆書目、827 筆引用配對。固定種子 `20261129`，每篇五筆、共 50 筆功能驗收；不依結果替換題目。配對數量不等於正確率，這 50 筆也不是任意抽取的正式資料集測試集。

| 流程結果 | 筆數 |
| --- | ---: |
| 全文證據進入 Q2 | 10 |
| 摘要證據進入 Q2 | 18 |
| 僅篇名備援 | 3 |
| 缺少可用篇名 | 17 |
| 依既定 Q1 規則停止 | 2 |

取得內容的 28 筆中，24 筆有系統文獻身分核對標記，4 筆仍為 `source_unchecked`，不能冒稱已核對。

| 方法 | 內容判斷完成 | 僅篇名 | Q1 停止 | 缺篇名 |
| --- | ---: | ---: | ---: | ---: |
| Jev V1 | 28 | 3 | 2 | 17 |
| Jev V2 | 28 | 3 | 2 | 17 |
| Jev V3 | 28 | 3 | 2 | 17 |
| LLM B | 33（只使用原句及篇名） | — | — | 17 |

共保存 **200 列方法紀錄**，不代表 200 次成功內容查核。本輪 153 次實際模型 HTTP 請求均正常回應，API 回報 US$0.007562996，批次耗時 1,895.765 秒；含先前保留的中斷技術批次，共 172 次、**US$0.008430188**。費用與額度扣款已核對一致，沒有隱藏中斷費用。

- [results.csv](results.csv)：200 列完整方法結果、原句、證據、原始分數與分類。
- [results.json](results.json)：模型輸入、原生機率、來源及階段紀錄。
- [case-summary.csv](case-summary.csv)：50 筆資料取得與 V1 結果摘要。
- [experiment-summary.json](experiment-summary.json)：方法分布、階段時間、成本與取證比例。共享階段推算值不等同各方法獨立冷啟動實測。
- [fallback-429-audit.json](fallback-429-audit.json)：Semantic Scholar 15 次 429 中，12 筆取得 Crossref／OpenAlex 摘要、3 筆仍僅篇名；另外 3 次為 arXiv API 429。
- [five-real-recheck.json](five-real-recheck.json)：五筆舊假全文均改列摘要，其中一筆身分仍待核對；只測取證，未重呼叫模型。

## 尚未完成的正式評估與問題

- Citation-Integrity 已匯入 3,063 筆，官方 train／dev／test 為 2,141／316／606；ReferenceErrorDetection 為 250 筆，無官方切分。
- 兩者的原始標籤與目前判斷語意不能直接等同，尤其部分支持、小錯誤、間接引用、禮節錯誤及缺證據。因此正式資料集的模型呼叫為 **0**，混淆矩陣、Accuracy、Precision、Recall、Macro-F1 **未計算**，沒有捏造標準答案或以功能測試充當準確率。見 [formal-experiment-status.json](formal-experiment-status.json)。
- 17 筆缺篇名分別為 Crossref 低於既有門檻 15 筆、作者不符 1 筆、逾時 1 筆。這不等於文獻不存在；沒有為通過測試而降低身分核對門檻。
- PLOS `0311493` 的 `pair_0089` 跨頁句仍截為 `papers [71].`；PLOS `0322104` 的 `ref_n_20` 有 `10 .1080` DOI 斷行。這兩筆不在固定 50 筆樣本內，不能因此宣稱全部 827 筆正確。
- 本機未裝 docling，部分 PDF 型被引全文會記錄缺轉檔器，再走 HTML／XML／摘要備援。

## 公開副本與隱私

本資料夾是原始驗收紀錄的公開副本：移除本機使用者路徑、API request ID、trace ID 與回應標頭；保留科學輸入、分類、分數、耗時、成本及來源網址。原始檔仍在本機，沒有回寫修改。未包含 API Key、Secrets、Token、帳號資料、原始論文 PDF、全文 Markdown、虛擬環境或快取。

資料來源：[Citation-Integrity](https://github.com/ScienceNLP-Lab/Citation-Integrity)、[ReferenceErrorDetection](https://github.com/tianmai-zhang/ReferenceErrorDetection)。資料集檢查結果見 `datasets/`；不將取得率或配對完成率當準確率。
