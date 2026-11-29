# 十篇 PDF 引用抽取檢查（2026-11-29）

輸入資料：`C:\Users\user\Desktop\研究方法\測試論文\測試論文` 的十篇 PDF。執行 `scripts/audit_real_papers.py`，每篇經 PDF 文字轉換、正文／文獻解析、引用配對與第二人交接格式驗證。

| PDF | 解析出 ref | 候選配對 | 可交接 | 待人工核對 |
| --- | ---: | ---: | ---: | ---: |
| 2024.acl-long.172.pdf | 94 | 74 | 69 | 5 |
| 2024.emnlp-main.463.pdf | 61 | 131 | 131 | 0 |
| 2025.naacl-long.23.pdf | 41 | 58 | 56 | 2 |
| journal.pone.0299976.pdf | 71 | 140 | 140 | 0 |
| journal.pone.0311493.pdf | 71 | 89 | 89 | 0 |
| journal.pone.0322104.pdf | 35 | 51 | 49 | 2 |
| journal.pone.0330694.pdf | 78 | 106 | 102 | 4 |
| kim24d.pdf | 52 | 63 | 53 | 10 |
| regol25a.pdf | 65 | 46 | 30 | 16 |
| yang24ae.pdf | 85 | 74 | 62 | 12 |

「可交接」僅表示引用標記找到單一 ref 且交接資料通過結構檢查，**不表示引用句、書目切分或內容支持已由人工證實**。「待人工核對」是解析未配對／歧義等狀態，不等於錯誤率。不同論文的參考文獻數和配對數本來可能不同：同一 ref 可被引用多次；一句也可引用多篇。

本輪修正：

- 排除 PLOS 首頁的 `Citation:` 等出版資訊，避免把卷期號當成文內引用。
- 在作者年份文獻清單的論文中，避免將表格／圖中的 `[1]` 示例當成數字型引用；排除獨立公式號碼 `(1)`、`(2)`。
- 偵測 PDF 表格的幾何範圍並排除其文字區塊，避免把不同表格列合成一個主張；保留排除提示。無框線或辨識不到的表格仍可能漏掉。
- 修正同頁相鄰文字區塊與明確語法連續的跨頁續句拼接及原文位置，並改善雙欄參考文獻的起點判斷、附錄邊界與頁碼排除。`2024.acl-long.172.pdf` 的 `F1 and ROUGE-L (Lin, 2004) are` 已接回下一頁的 `two popular N-gram based metrics...`。
- 修正長作者清單中含名字縮寫時只抓到名字、以及書目同時含 `2020b` 與會議年份 `2020` 時取錯年份。`2024.emnlp-main.463.pdf` 的 `pair_0043`（Brown）、`pair_0044`（Touvron）與 `pair_0057`（Zhang）現均配到各自 ref；該篇待人工核對從 2 筆降至 0 筆。

仍需人工確認的例子：`regol25a.pdf` 仍有 16 筆待核對，`yang24ae.pdf` 有 12 筆。只有符合明確語法和版面條件的跨頁續句會自動接回；其他斷句與無框線表格可能仍需人工查看。不能以本次十篇跑完推論所有 PDF 版面皆正確。

檢查命令：

```powershell
.\.venv\Scripts\python.exe scripts\audit_real_papers.py 'C:\Users\user\Desktop\研究方法\測試論文\測試論文'
.\.venv\Scripts\python.exe -m pytest -q tests/test_whole_paper.py tests/test_document_conversion.py tests/test_handoff_bundle.py
```
