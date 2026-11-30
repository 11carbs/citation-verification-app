"""同時處理多筆引用配對，每條執行緒各用自己的取證連線。

為什麼需要：整篇論文的查核時間幾乎全部是在等——等 Crossref／arXiv 回書目、
等下載全文、等判斷模型回答。這些等待彼此無關，一筆一筆排隊等於把所有等待
相加。實測一篇 69 筆配對的論文，光是模型就要打 207 次請求（每筆 3 次：
關聯閘、jev、llm-direct），序列跑要十分鐘。

為什麼不是直接開一個 thread pool 丟 ``run_case``：

1. **請求紀錄會串位。** 取證層的 HTTP client 把每次請求附加在 ``attempts``
   串列上，``stage_two_evidence`` 再用「索引區間」把那一段歸給這一筆配對。
   多條執行緒共用同一個 client，審計欄位就會把別筆的請求寫成自己的。所以
   **每條執行緒配一個自己的 provider**（連線、節流、請求紀錄都各自獨立）。
2. **同一篇被引文獻只該取一次。** provider 的記憶體快取是 per-instance，
   所以把「同一篇被引文獻的所有配對」當成一組，整組交給同一條執行緒跑完，
   第二筆以後照舊是快取命中。
3. **各站的速率限制不可以因為並行而被突破。** Crossref、arXiv、Semantic
   Scholar 的間隔是模組層級的共用鎖（``reference_lookup`` 的
   ``ScholarRequestSchedule``），換成多執行緒後仍然生效；判斷模型那邊是
   ``OpenRouterTransport._reserve()`` 先登記送出時間再等，所以請求速率也
   維持原本的 ``min_interval``。並行省下來的是「等回應」的時間，不是靠提高
   請求速率。

進度回報只在主執行緒做：Streamlit 的元件不能從其他執行緒呼叫，所以工作執行緒
只把「做完一筆」丟進 queue，由主執行緒取出來更新進度條。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
import threading

from src.stage_two_models import BudgetExhausted
from src.stage_two_run import StageTwoRunner

# 上限刻意保守。再往上加，省下的時間有限（間隔還在），但同時在線的連線數與
# 被對方站台視為異常流量的風險都會升高。
MAX_WORKERS = 8
DEFAULT_WORKERS = 4


def group_by_reference(items):
    """把配對依被引文獻分組，組內與組間都保留原本的出現順序。"""
    groups: dict[str, list] = {}
    for item in items:
        # review_pairs 可能沒有確定的 ref_id，用 pair_id 讓它自己成一組。
        key = item.case.ref_id or f"pair:{item.case.pair_id}"
        groups.setdefault(key, []).append(item)
    return list(groups.values())


def run_cases_concurrently(items, variants, *, checkpoint, provider_factory, models,
                           retry_errors: bool = False, workers: int = DEFAULT_WORKERS,
                           progress=None) -> str:
    """跑完 ``items``，回傳暫停原因（沒有暫停就是空字串）。

    ``provider_factory`` 每條執行緒只會被呼叫一次。``items`` 的實際處理順序會
    依被引文獻重排，但結果是寫進 checkpoint 的，輸出順序由呼叫端決定，不受影響。
    """
    workers = max(1, min(int(workers), MAX_WORKERS))
    groups = group_by_reference(items)
    total = len(items)
    local = threading.local()
    stop = threading.Event()
    completed: Queue[int] = Queue()
    lock = threading.Lock()
    reasons: list[str] = []

    def halt(reason: str) -> None:
        stop.set()
        with lock:
            if reason and reason not in reasons:
                reasons.append(reason)

    def runner() -> StageTwoRunner:
        existing = getattr(local, "runner", None)
        if existing is None:
            existing = StageTwoRunner(checkpoint, provider_factory(), models,
                                      retry_api_errors=retry_errors)
            local.runner = existing
        return existing

    def work(group) -> None:
        own = runner()
        for item in group:
            if stop.is_set():
                return
            try:
                own.run_case(item, variants)
            except BudgetExhausted as error:
                halt(str(error))
                return
            completed.put(1)
            reason = getattr(models.transport, "pause_reason", "")
            if reason:
                halt(reason)
                return

    futures = []
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="review")
    try:
        futures = [pool.submit(work, group) for group in groups]
        done = 0
        while done < total:
            try:
                done += completed.get(timeout=0.25)
            except Empty:
                if all(future.done() for future in futures):
                    break
                continue
            if progress:
                progress(min(done, total), total)
    except KeyboardInterrupt:
        halt("收到中斷，已保留完成的資料")
    except BaseException:
        # Streamlit 取消這一次腳本執行時，丟進主執行緒的是它自己的
        # ``StopException``（繼承 BaseException），不是 KeyboardInterrupt。
        # 不先把 stop 掛起來的話，pool 結束前會一路等到整批跑完才放人——使用者
        # 按了重跑卻要等好幾分鐘。掛起來之後每條執行緒在下一筆就收手。
        stop.set()
        raise
    finally:
        # 不需要 cancel_futures：還沒開始的組一進來就先看 stop，立刻返回。
        pool.shutdown(wait=True)
    for future in futures:
        error = future.exception()
        if error is not None:
            raise error
    with lock:
        return reasons[0] if reasons else ""
