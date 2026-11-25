"""熔斷清倉相關的設定預設值與 Telegram 告警文案。"""
from src import config, telegram


def _capture(monkeypatch):
    sent = []
    monkeypatch.setattr(telegram, "_send",
                        lambda text, **k: sent.append((text, k)) or True)
    return sent


def test_confirm_reads_default_is_three():
    assert config.DRAWDOWN_CONFIRM_READS == 3


def test_alert_drawdown_says_flatten_starts(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_drawdown(1124.0, 1411.0, 0.2034)
    text, kw = sent[0]
    assert "開始自動清倉" in text
    assert "$1,411.00" in text and "$1,124.00" in text and "20.3%" in text
    assert kw.get("retries") == 2


def test_alert_drawdown_pending(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_drawdown_pending(790.0, 1000.0, 0.21, 2, 3)
    text, kw = sent[0]
    assert "2/3" in text
    assert "21.0%" in text
    assert "暫停" in text
    assert kw.get("retries") == 2
    assert kw.get("dedup_key") == "dd_pending:2"


def test_alert_flatten_incomplete_lists_residual(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_flatten_incomplete(
        4, {"xyz:NVDA": {"side": "long", "size": 2.57}}, 1, ["掛單:xyz"])
    text, kw = sent[0]
    assert "第 4 輪" in text
    assert "xyz:NVDA" in text and "long" in text and "2.57" in text
    assert "剩餘掛單：</b>1" in text
    assert "掛單:xyz" in text
    assert "手動平倉" in text
    assert kw.get("retries") == 2
    assert kw.get("dedup_key") == "flatten_incomplete:xyz:NVDA|1|掛單:xyz"


def test_alert_flatten_incomplete_with_nothing_readable(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_flatten_incomplete(1, {}, 0, ["部位:預設"])
    text, _ = sent[0]
    assert "剩餘部位：</b>無" in text
    assert "部位:預設" in text


def test_alert_flatten_done(monkeypatch):
    sent = _capture(monkeypatch)
    telegram.alert_flatten_done(3)
    text, kw = sent[0]
    assert "清倉完成" in text and "3 輪" in text
    assert kw.get("retries") == 2
