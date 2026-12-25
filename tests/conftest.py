import pytest

from src.fulltext_sources import DownloadSchedule
from src.mock_adapters import MockJevAdapter, MockReferenceLookupAdapter
from src.mock_data import MOCK_CLAIM, MOCK_REFERENCES
from src.pairing import build_citation_pairs
from src.pipeline import run_method_a_pipeline


@pytest.fixture
def paired_mock_rows():
    pairs = build_citation_pairs(MOCK_CLAIM, MOCK_REFERENCES)
    return run_method_a_pipeline(
        pairs,
        MockReferenceLookupAdapter(),
        MockJevAdapter(),
    )



@pytest.fixture(autouse=True)
def fresh_download_schedule(monkeypatch):
    """每個測試用自己的下載排程。

    ``DOWNLOAD_SCHEDULE`` 是模組層級的，因為速率限制是站台的限制不是物件的
    限制（見 ``src/fulltext_sources.py`` 的 ``DownloadSchedule``）。代價是狀態
    會跨測試外洩：某個測試讓某個主機進入 429 冷卻，之後所有碰到同一個主機的
    測試都會收到「上一筆收到 HTTP 429，暫緩下載」而不是它自己預期的結果。
    """

    monkeypatch.setattr("src.fulltext_sources.DOWNLOAD_SCHEDULE", DownloadSchedule())


@pytest.fixture(autouse=True)
def offline_ui(monkeypatch):
    # Existing UI fixtures deliberately run simulated adapters.
    monkeypatch.setenv("CITATION_TEST_MODE", "1")
