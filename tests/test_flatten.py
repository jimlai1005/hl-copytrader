"""熔斷清倉：撤單 → 平倉 → 讀回驗證；沒清空就重試到清空。"""
import pytest

from src import flatten


class Book:
    """假帳戶：掛單、部位，以及可注入的讀取失敗。"""

    def __init__(self, orders=None, positions=None):
        self.orders = list(orders or [])
        self.positions = dict(positions or {})
        self.stuck = set()              # 平不掉的幣
        self.order_failed_dexs = set()  # 掛單查詢失敗的 dex
        self.state_failed_dexs = set()  # 部位查詢失敗的 dex（不拋例外的那種）
        self.state_raises = False       # 預設 dex 部位查詢拋例外
        self.dex_list = ["xyz", "flx"]  # perpDexs 回傳的命名 dex
        self.dex_list_raises = False    # perpDexs 查詢拋例外
        self.seen_dexs = []             # 每次讀取收到的 dexs 參數

    def list_dexs(self, api_url):
        if self.dex_list_raises:
            raise RuntimeError("perpDexs down")
        return list(self.dex_list)

    def get_orders(self, api_url, address, dexs=None):
        self.seen_dexs.append(list(dexs) if dexs is not None else None)
        return list(self.orders), set(self.order_failed_dexs)

    def get_state(self, api_url, address, dexs=None):
        self.seen_dexs.append(list(dexs) if dexs is not None else None)
        if self.state_raises:
            raise RuntimeError("default dex down")
        return {"account_value": 0.0, "positions": dict(self.positions),
                "failed_dexs": set(self.state_failed_dexs)}


class FakeTrader:
    def __init__(self, book, raise_on=None):
        self.book = book
        self.calls = []
        self.raise_on = raise_on

    def cancel_one(self, coin, oid):
        self.calls.append(("cancel", coin, oid))
        self.book.orders = [o for o in self.book.orders if o["oid"] != oid]
        return True

    def close_position(self, coin, is_buy, size, unrealized_pnl=0.0,
                       my_address="", api_url=""):
        self.calls.append(("close", coin, is_buy, size))
        if coin == self.raise_on:
            raise RuntimeError("boom")
        if coin not in self.book.stuck:
            self.book.positions.pop(coin, None)
        return {"status": "ok"}


@pytest.fixture
def wired(monkeypatch):
    def _wire(book):
        monkeypatch.setattr(flatten, "get_trader_open_orders", book.get_orders)
        monkeypatch.setattr(flatten, "get_my_state", book.get_state)
        monkeypatch.setattr(flatten, "list_perp_dexs", book.list_dexs)
    return _wire


@pytest.fixture
def tg_rec(monkeypatch):
    rec = {"alert_flatten_incomplete": [], "alert_flatten_done": [], "alert_error": []}
    for name in rec:
        monkeypatch.setattr(flatten.tg, name,
                            (lambda n: (lambda *a, **k: rec[n].append((a, k))))(name))
    return rec


def _book():
    return Book(
        orders=[{"coin": "HYPE", "oid": 1}, {"coin": "xyz:NVDA", "oid": 2}],
        positions={
            "HYPE": {"side": "long", "size": 15.42, "unrealized_pnl": -3.0},
            "xyz:NVDA": {"side": "short", "size": 2.57, "unrealized_pnl": 1.0},
        },
    )


def _no_sleep(_sec):
    return None


def test_cancels_all_then_closes_all_and_confirms_flat(wired, tg_rec):
    book = _book()
    wired(book)
    t = FakeTrader(book)
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=_no_sleep)
    kinds = [c[0] for c in t.calls]
    assert kinds == ["cancel", "cancel", "close", "close"]   # 先撤完再平
    assert ("close", "HYPE", True, 15.42) in t.calls         # 多單 → is_buy=True
    assert ("close", "xyz:NVDA", False, 2.57) in t.calls     # 空單 → is_buy=False
    assert res.flat is True
    assert res.cancelled == 2 and res.close_attempts == 2
    assert res.remaining_positions == {} and res.remaining_orders == 0
    assert res.read_failed == []


def test_stuck_position_is_not_flat(wired, tg_rec):
    book = _book()
    book.stuck = {"xyz:NVDA"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert list(res.remaining_positions) == ["xyz:NVDA"]


def test_order_read_failure_is_not_flat_even_when_nothing_seen(wired, tg_rec):
    book = Book()
    book.order_failed_dexs = {"xyz"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert res.read_failed == ["掛單:xyz"]


def test_state_read_exception_is_not_flat_and_does_not_raise(wired, tg_rec):
    book = Book()
    book.state_raises = True
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert res.read_failed == ["部位:預設"]


def test_state_failed_dex_is_not_flat(wired, tg_rec):
    book = Book()
    book.state_failed_dexs = {"xyz"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert res.read_failed == ["部位:xyz"]


def test_one_close_exception_does_not_block_the_others(wired, tg_rec):
    book = _book()
    wired(book)
    t = FakeTrader(book, raise_on="HYPE")
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=_no_sleep)
    assert ("close", "xyz:NVDA", False, 2.57) in t.calls
    assert list(res.remaining_positions) == ["HYPE"]
    assert res.flat is False
    assert len(tg_rec["alert_error"]) == 1


def test_already_flat_account_makes_no_writes_and_skips_settle(wired, tg_rec):
    book = Book()
    wired(book)
    t = FakeTrader(book)
    slept = []
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=slept.append)
    assert t.calls == [] and slept == []
    assert res.flat is True


def test_until_flat_retries_every_60s_until_flat(wired, tg_rec):
    book = _book()
    book.stuck = {"xyz:NVDA"}
    wired(book)
    t = FakeTrader(book)
    slept = []

    def sleep_fn(sec):
        slept.append(sec)
        if slept.count(60.0) == 2:      # 第二次重試等待後市場開了
            book.stuck = set()

    rounds = flatten.flatten_until_flat(t, "api", "0xme", sleep_fn=sleep_fn)
    assert rounds == 3
    assert slept.count(60.0) == 2
    assert len(tg_rec["alert_flatten_incomplete"]) == 2
    args, _ = tg_rec["alert_flatten_incomplete"][0]
    assert args[0] == 1 and list(args[1]) == ["xyz:NVDA"]
    assert tg_rec["alert_flatten_done"] == [((3,), {})]


def test_until_flat_survives_a_round_that_raises(wired, tg_rec, monkeypatch):
    book = Book()
    wired(book)
    real = flatten.flatten_account
    n = {"calls": 0}

    def flaky(*a, **k):
        n["calls"] += 1
        if n["calls"] == 1:
            raise RuntimeError("unexpected")
        return real(*a, **k)

    monkeypatch.setattr(flatten, "flatten_account", flaky)
    rounds = flatten.flatten_until_flat(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert rounds == 2
    assert len(tg_rec["alert_error"]) == 1
    assert tg_rec["alert_flatten_done"] == [((2,), {})]


def test_reads_every_listed_dex(wired, tg_rec):
    book = Book()
    book.dex_list = ["xyz", "flx", "io"]
    wired(book)
    flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert book.seen_dexs                                      # 有讀過
    assert all(sorted(d) == ["flx", "io", "xyz"] for d in book.seen_dexs)


def test_dex_list_failure_is_not_flat_and_falls_back(wired, tg_rec, monkeypatch):
    monkeypatch.setattr(flatten, "EXTRA_DEXS", [])             # 隔離 EXTRA_DEXS，測到 | {"xyz"}
    book = Book()
    book.dex_list_raises = True
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert "dex清單" in res.read_failed
    assert all(sorted(d) == ["xyz"] for d in book.seen_dexs)   # 退回至少含 xyz


def test_read_scope_is_never_narrower_than_extra_dexs_and_xyz(wired, tg_rec, monkeypatch):
    """perpDexs 回了有效但不含 xyz 的清單時，讀回仍涵蓋 xyz 與 EXTRA_DEXS。"""
    monkeypatch.setattr(flatten, "EXTRA_DEXS", ["abcd"])
    book = Book()
    book.dex_list = ["flx"]
    wired(book)
    flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert all(sorted(d) == ["abcd", "flx", "xyz"] for d in book.seen_dexs)


def test_position_in_non_default_dex_is_closed(wired, tg_rec):
    book = Book(positions={"flx:FOO": {"side": "short", "size": 3.0, "unrealized_pnl": 0.0}})
    wired(book)
    t = FakeTrader(book)
    res = flatten.flatten_account(t, "api", "0xme", sleep_fn=_no_sleep)
    assert ("close", "flx:FOO", False, 3.0) in t.calls
    assert res.flat is True


def test_stuck_position_in_foreign_dex_keeps_not_flat(wired, tg_rec):
    book = Book(positions={"flx:FOO": {"side": "long", "size": 1.0, "unrealized_pnl": 0.0}})
    book.stuck = {"flx:FOO"}
    wired(book)
    res = flatten.flatten_account(FakeTrader(book), "api", "0xme", sleep_fn=_no_sleep)
    assert res.flat is False
    assert list(res.remaining_positions) == ["flx:FOO"]
