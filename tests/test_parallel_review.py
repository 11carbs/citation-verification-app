"""同時處理多筆配對：每筆只跑一次、同一篇被引文獻不跨執行緒、限流與額度不變。"""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import sys
import threading
import time

import pytest

from src.parallel_review import (
    DEFAULT_WORKERS, MAX_WORKERS, group_by_reference, run_cases_concurrently,
)
from src.stage_two_inputs import CitationCase, InputCase
from src.stage_two_models import BudgetExhausted, OpenRouterTransport


def case(pair_id, ref_id, *, match_status="matched"):
    return InputCase(CitationCase(
        document_id="doc", pair_id=pair_id, ref_id=ref_id, claim_id=f"claim_{pair_id}",
        citation_group_id=f"claim_{pair_id}", claim_text="主張", citation_marker="(A, 2024)",
        ref_raw="A. (2024). 篇名.", match_status=match_status,
    ))


class RecordingCheckpoint:
    """只記下跑過哪些 pair，以及是哪條執行緒跑的。"""

    simulated = True

    def __init__(self):
        self.ran = []
        self.threads = {}
        self.lock = threading.Lock()

    def note(self, item, delay=0.0):
        if delay:
            time.sleep(delay)
        with self.lock:
            self.ran.append(item.case.pair_id)
            self.threads[item.case.pair_id] = threading.current_thread().name


class FakeRunner:
    """站在 StageTwoRunner 的位置，只記錄並視需要睡一下模擬等待外部回應。"""

    def __init__(self, checkpoint, provider, models, *, retry_api_errors=False):
        self.checkpoint = checkpoint
        self.provider = provider
        self.models = models

    def run_case(self, item, variants):
        self.checkpoint.note(item, delay=self.provider.delay)
        self.provider.handled.append(item.case.pair_id)


class FakeProvider:
    def __init__(self, delay=0.0):
        self.delay = delay
        self.handled = []


class FakeTransport:
    def __init__(self, pause_after=None):
        self.pause_after = pause_after
        self.calls = 0
        self.lock = threading.Lock()

    @property
    def pause_reason(self):
        return ""


@pytest.fixture
def fake_runner(monkeypatch):
    monkeypatch.setattr("src.parallel_review.StageTwoRunner", FakeRunner)


def models_with(transport):
    class Models:
        pass

    models = Models()
    models.transport = transport
    return models


# --------------------------------------------------------------------------
# 分組
# --------------------------------------------------------------------------

def test_cases_of_one_reference_stay_in_one_group_in_order():
    items = [case("p1", "r1"), case("p2", "r2"), case("p3", "r1"), case("p4", "r2")]
    assert [[item.case.pair_id for item in group] for group in group_by_reference(items)] == [
        ["p1", "p3"], ["p2", "p4"],
    ]


def test_a_pair_without_a_reference_id_becomes_its_own_group():
    items = [case("p1", ""), case("p2", ""), case("p3", "r1")]
    groups = group_by_reference(items)
    assert [[item.case.pair_id for item in group] for group in groups] == [["p1"], ["p2"], ["p3"]]


# --------------------------------------------------------------------------
# 每筆只跑一次，同一篇被引文獻不跨執行緒
# --------------------------------------------------------------------------

def test_every_case_runs_exactly_once(fake_runner):
    checkpoint = RecordingCheckpoint()
    items = [case(f"p{index}", f"r{index % 5}") for index in range(20)]
    reason = run_cases_concurrently(
        items, ("jev-v1",), checkpoint=checkpoint, provider_factory=FakeProvider,
        models=models_with(FakeTransport()), workers=4,
    )
    assert reason == ""
    assert sorted(checkpoint.ran) == sorted(item.case.pair_id for item in items)


def test_the_same_reference_is_always_handled_by_one_thread(fake_runner):
    """同一篇被引文獻的書目與全文只該取一次，而那份快取是 provider 自己的。"""
    checkpoint = RecordingCheckpoint()
    items = [case(f"p{index}", f"r{index % 3}") for index in range(12)]
    run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint,
                           provider_factory=lambda: FakeProvider(delay=0.01),
                           models=models_with(FakeTransport()), workers=4)
    for ref in ("r0", "r1", "r2"):
        pairs = [item.case.pair_id for item in items if item.case.ref_id == ref]
        assert len({checkpoint.threads[pair] for pair in pairs}) == 1, ref


def test_each_thread_builds_its_own_provider(fake_runner):
    """共用一個 provider 會讓 HTTP 請求紀錄在審計欄位上互相串位。"""
    built = []
    checkpoint = RecordingCheckpoint()

    def factory():
        provider = FakeProvider(delay=0.02)
        built.append(provider)
        return provider

    items = [case(f"p{index}", f"r{index}") for index in range(12)]
    run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint, provider_factory=factory,
                           models=models_with(FakeTransport()), workers=4)
    assert 1 < len(built) <= 4
    # 每個 provider 只被一條執行緒用過，所以處理過的筆數加起來剛好是全部。
    assert sum(len(provider.handled) for provider in built) == len(items)


def test_one_worker_keeps_the_original_order(fake_runner):
    checkpoint = RecordingCheckpoint()
    items = [case(f"p{index}", f"r{index}") for index in range(6)]
    run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint, provider_factory=FakeProvider,
                           models=models_with(FakeTransport()), workers=1)
    assert checkpoint.ran == [item.case.pair_id for item in items]


# --------------------------------------------------------------------------
# 真的有重疊（這是整個改動唯一的目的）
# --------------------------------------------------------------------------

def test_waiting_overlaps_instead_of_adding_up(fake_runner):
    items = [case(f"p{index}", f"r{index}") for index in range(8)]

    def elapsed(workers):
        start = time.monotonic()
        run_cases_concurrently(items, ("jev-v1",), checkpoint=RecordingCheckpoint(),
                               provider_factory=lambda: FakeProvider(delay=0.15),
                               models=models_with(FakeTransport()), workers=workers)
        return time.monotonic() - start

    one, four = elapsed(1), elapsed(4)
    assert one > 8 * 0.15 * 0.9
    assert four < one / 2


# --------------------------------------------------------------------------
# 暫停與中斷
# --------------------------------------------------------------------------

def test_a_pause_from_the_transport_stops_the_run_and_is_returned(fake_runner):
    class Pausing(FakeTransport):
        @property
        def pause_reason(self):
            return "OpenRouter HTTP 402，批次已暫停。"

    checkpoint = RecordingCheckpoint()
    items = [case(f"p{index}", f"r{index}") for index in range(20)]
    reason = run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint,
                                    provider_factory=FakeProvider,
                                    models=models_with(Pausing()), workers=2)
    assert reason == "OpenRouter HTTP 402，批次已暫停。"
    assert 0 < len(checkpoint.ran) < len(items)


def test_an_exhausted_budget_stops_the_run_and_keeps_finished_work(monkeypatch):
    class Exhausting:
        def __init__(self, checkpoint, provider, models, *, retry_api_errors=False):
            self.checkpoint = checkpoint

        def run_case(self, item, variants):
            if len(self.checkpoint.ran) >= 3:
                raise BudgetExhausted("本次 OpenRouter 請求上限已達，進度已保存。")
            self.checkpoint.note(item)

    monkeypatch.setattr("src.parallel_review.StageTwoRunner", Exhausting)
    checkpoint = RecordingCheckpoint()
    items = [case(f"p{index}", f"r{index}") for index in range(20)]
    reason = run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint,
                                    provider_factory=FakeProvider,
                                    models=models_with(FakeTransport()), workers=1)
    assert reason == "本次 OpenRouter 請求上限已達，進度已保存。"
    assert len(checkpoint.ran) == 3


def test_an_unexpected_error_in_a_worker_is_raised_to_the_caller(monkeypatch):
    class Broken:
        def __init__(self, checkpoint, provider, models, *, retry_api_errors=False):
            pass

        def run_case(self, item, variants):
            raise RuntimeError("壞了")

    monkeypatch.setattr("src.parallel_review.StageTwoRunner", Broken)
    with pytest.raises(RuntimeError):
        run_cases_concurrently([case("p1", "r1")], ("jev-v1",), checkpoint=RecordingCheckpoint(),
                               provider_factory=FakeProvider,
                               models=models_with(FakeTransport()), workers=2)


# --------------------------------------------------------------------------
# 進度回報只能在主執行緒做（Streamlit 的元件不能跨執行緒呼叫）
# --------------------------------------------------------------------------

def test_progress_is_reported_only_from_the_calling_thread(fake_runner):
    caller = threading.current_thread().name
    seen = []
    items = [case(f"p{index}", f"r{index}") for index in range(10)]
    run_cases_concurrently(items, ("jev-v1",), checkpoint=RecordingCheckpoint(),
                           provider_factory=lambda: FakeProvider(delay=0.01),
                           models=models_with(FakeTransport()), workers=4,
                           progress=lambda done, total: seen.append(
                               (threading.current_thread().name, done, total)))
    assert seen, "完全沒有回報進度"
    assert {name for name, _, _ in seen} == {caller}
    assert [done for _, done, _ in seen] == sorted(done for _, done, _ in seen)
    assert seen[-1][1] == len(items) and seen[-1][2] == len(items)


def test_worker_count_is_clamped(fake_runner):
    checkpoint = RecordingCheckpoint()
    items = [case(f"p{index}", f"r{index}") for index in range(3)]
    for workers in (0, -5, MAX_WORKERS + 50):
        checkpoint.ran.clear()
        run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint,
                               provider_factory=FakeProvider,
                               models=models_with(FakeTransport()), workers=workers)
        assert sorted(checkpoint.ran) == ["p0", "p1", "p2"]
    assert 1 <= DEFAULT_WORKERS <= MAX_WORKERS


# --------------------------------------------------------------------------
# 判斷模型的節流與額度在多執行緒下仍然成立
# --------------------------------------------------------------------------

def test_the_request_cap_is_exact_under_concurrency(monkeypatch):
    """額度是真實模式唯一的費用煞車。多條執行緒同時扣，不可以扣過頭。

    扣額度沒有上鎖的話，兩條執行緒會同時看到「還剩 1 次」而各扣一次，剩餘量
    變成 -1；而判斷條件是 ``== 0``，一旦變成負數就再也擋不住，額度形同失效。
    刻意把 switch interval 調到極小、並提高競爭程度，讓這種交錯一定會發生。
    """
    sent = []
    lock = threading.Lock()

    def urlopen(request, timeout=None):
        with lock:
            sent.append(time.monotonic())
        raise OSError("不實際送出")

    monkeypatch.setattr("src.stage_two_models.urlopen", urlopen)
    transport = OpenRouterTransport("key", max_requests=40, min_interval=0, retries=0)
    refused = []

    def call(_):
        try:
            transport("https://example.invalid", {"model": "m"})
        except BudgetExhausted:
            with lock:
                refused.append(1)

    original = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(call, range(400)))
    finally:
        sys.setswitchinterval(original)
    assert len(sent) == 40, f"額度 40 卻送出 {len(sent)} 次"
    assert len(refused) == 360


def test_the_budget_bookkeeping_happens_while_the_lock_is_held(monkeypatch):
    """「檢查額度 → 算間隔 → 扣額度」必須在同一把鎖內完成。

    上面那條併發測試只在「剩餘量剛好歸零」的那一瞬間才有機會抓到交錯，一次
    執行只有一個這種瞬間，所以它抓不穩。這條改成直接驗不變量：查看間隔時鎖
    一定是被持有的。沒有這條，把鎖拿掉也不會有任何測試變紅。
    """
    import src.stage_two_models as models_module

    transport = OpenRouterTransport("key", max_requests=5, min_interval=0.1)
    locked_during = []
    real_time = models_module.time

    class Watching:
        def __getattr__(self, name):
            return getattr(real_time, name)

        def monotonic(self):
            locked_during.append(transport._lock.locked())
            return real_time.monotonic()

    monkeypatch.setattr(models_module, "time", Watching())
    assert transport._reserve() is not None
    assert locked_during and all(locked_during), "算間隔與扣額度時沒有持有鎖，並行會把額度扣過頭"


def test_the_request_interval_still_applies_across_threads(monkeypatch):
    sent = []
    lock = threading.Lock()

    def urlopen(request, timeout=None):
        with lock:
            sent.append(time.monotonic())
        raise OSError("不實際送出")

    monkeypatch.setattr("src.stage_two_models.urlopen", urlopen)
    transport = OpenRouterTransport("key", min_interval=0.1, retries=0)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: transport("https://example.invalid", {"model": "m"}), range(6)))
    sent.sort()
    gaps = [later - earlier for earlier, later in zip(sent, sent[1:])]
    assert all(gap > 0.08 for gap in gaps), gaps


# --------------------------------------------------------------------------
# 進度檔在多執行緒下不可以掉紀錄或丟例外
# --------------------------------------------------------------------------

def test_the_checkpoint_takes_writes_from_several_threads(tmp_path):
    """sqlite 連線預設只讓建立它的執行緒用，而且同一條連線上的交易不可以交錯。"""
    from src.stage_two_run import Checkpoint

    checkpoint = Checkpoint(tmp_path, {"simulated": True})
    try:
        def write(index):
            key = ("doc", f"p{index}")
            checkpoint.write(key, "jev-v1", {"case": {"pair_id": f"p{index}"}, "status": "completed"})
            return checkpoint.read(key, "jev-v1")

        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(write, range(120)))
        assert all(row is not None for row in rows)
        assert checkpoint.saved_steps() == 120
        assert all(checkpoint.read(("doc", f"p{index}"), "jev-v1")["status"] == "completed"
                   for index in range(120))
    finally:
        checkpoint.close()


def test_the_checkpoint_records_api_calls_once_per_trace_across_threads(tmp_path):
    from src.stage_two_run import Checkpoint

    checkpoint = Checkpoint(tmp_path, {"simulated": True})
    try:
        def write(index):
            checkpoint.write(("doc", f"p{index}"), "q1", {
                "status": "completed", "api": {"trace_id": f"t{index}", "model": "m"},
            })

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write, range(60)))
        traces = [call["trace_id"] for call in checkpoint.calls()]
        assert sorted(traces) == sorted(f"t{index}" for index in range(60))
    finally:
        checkpoint.close()


def test_cancelling_the_page_run_stops_without_waiting_for_the_whole_batch(monkeypatch):
    """Streamlit 取消腳本執行時丟的是它自己的 StopException（BaseException），
    不是 KeyboardInterrupt。沒有攔下來的話，pool 會一路等到整批跑完才放人。"""

    class ScriptStopped(BaseException):
        """站在 streamlit.runtime.scriptrunner_utils.exceptions.StopException 的位置。"""

    checkpoint = RecordingCheckpoint()
    # 四篇被引文獻各 10 筆配對、剛好四條執行緒：取消的時候每一組都已經開始，
    # 所以只有「叫執行緒收手」救得了，丟掉未開始的組救不了。
    items = [case(f"p{ref}_{index}", f"r{ref}") for ref in range(4) for index in range(10)]

    def progress(done, total):
        if done >= 2:
            raise ScriptStopped

    monkeypatch.setattr("src.parallel_review.StageTwoRunner", FakeRunner)
    start = time.monotonic()
    with pytest.raises(ScriptStopped):
        run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint,
                               provider_factory=lambda: FakeProvider(delay=0.05),
                               models=models_with(FakeTransport()), workers=4,
                               progress=progress)
    elapsed = time.monotonic() - start
    assert len(checkpoint.ran) < len(items) / 2, (
        f"取消之後還是跑了 {len(checkpoint.ran)}／{len(items)} 筆")
    assert elapsed < 10 * 0.05, f"等了 {elapsed:.2f}s 才放人"


def test_an_unexpected_error_stops_the_other_threads_at_once(monkeypatch):
    """非預算類的例外代表接下來每一筆都會失敗（進度檔寫不進去、磁碟滿）。

    不叫其他執行緒收手的話，主迴圈要等所有 future 結束才離開，它們會把整批
    跑完——OpenRouter 的錢照花，而進度寫不進 checkpoint。改動前的序列迴圈
    只會損失一筆。
    """
    checkpoint = RecordingCheckpoint()

    class Failing(FakeRunner):
        def run_case(self, item, variants):
            if item.case.pair_id == "p0_0":
                raise sqlite3.OperationalError("database or disk is full")
            super().run_case(item, variants)

    monkeypatch.setattr("src.parallel_review.StageTwoRunner", Failing)
    # 四組各 25 筆、四條執行緒：壞掉的那組第一筆就炸，其他三組還有 75 筆。
    items = [case(f"p{ref}_{index}", f"r{ref}") for ref in range(4) for index in range(25)]
    with pytest.raises(sqlite3.OperationalError):
        run_cases_concurrently(items, ("jev-v1",), checkpoint=checkpoint,
                               provider_factory=lambda: FakeProvider(delay=0.01),
                               models=models_with(FakeTransport()), workers=4)
    assert len(checkpoint.ran) < 12, (
        f"例外之後其他執行緒還跑了 {len(checkpoint.ran)} 筆，錢照花但進度寫不進去")
