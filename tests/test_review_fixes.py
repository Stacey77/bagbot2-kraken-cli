"""Regression tests for the PR #1 review findings."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import httpx
import pytest
from typer.testing import CliRunner

from bagbot.cli import app
from bagbot.config import load_settings, parse_bool
from bagbot.gui.server import DashboardData, allowed_hosts_for, make_handler
from bagbot.kraken.client import KrakenClient, KrakenError
from bagbot.kraken.models import OrderResult
from bagbot.kraken.ws import subscription_error
from bagbot.solana.adapter import SolanaAdapter, SolanaError
from bagbot.trading.engine import TradingEngine, normalize_live_orders

runner = CliRunner()


# --- config: mistyped booleans must not disable dry-run -------------------
def test_parse_bool_rejects_typos():
    with pytest.raises(ValueError):
        parse_bool("treu", True)
    assert parse_bool("off", True) is False
    assert parse_bool("  ", True) is True
    assert parse_bool(None, True) is True


def test_load_settings_names_bad_variable():
    with pytest.raises(ValueError, match="BAGBOT_DRY_RUN"):
        load_settings(env_file=None, environ={"BAGBOT_DRY_RUN": "treu"})


def test_cli_refuses_bad_dry_run_value(monkeypatch, tmp_path):
    monkeypatch.setenv("BAGBOT_DRY_RUN", "treu")
    result = runner.invoke(app, ["--env-file", "nonexistent.env",
                                 "--paper-store", str(tmp_path / "p.json"),
                                 "--live", "buy", "XBTUSD", "0.01"])
    assert result.exit_code == 2
    assert "invalid configuration" in result.output


# --- engine: paper orders persist and are thread-safe ---------------------
def test_paper_orders_persist_between_engines(tmp_path):
    store = tmp_path / "paper.json"
    first = TradingEngine(client=None, dry_run=True, paper_store=store)
    txid = first.place_order("XBTUSD", "buy", 0.5).txid
    second = TradingEngine(client=None, dry_run=True, paper_store=store)
    assert txid in second.open_orders()
    assert second.cancel_order(txid) is True
    third = TradingEngine(client=None, dry_run=True, paper_store=store)
    assert third.open_orders() == {}
    # IDs keep counting up instead of reusing a canceled order's id
    assert third.place_order("XBTUSD", "buy", 1.0).txid == "DRYRUN-000002"


def test_cli_buy_orders_cancel_sequence(monkeypatch, tmp_path):
    for var in ("KRAKEN_API_KEY", "KRAKEN_API_SECRET", "BAGBOT_DRY_RUN"):
        monkeypatch.delenv(var, raising=False)
    base = ["--env-file", "nonexistent.env", "--paper-store", str(tmp_path / "p.json")]
    assert runner.invoke(app, base + ["buy", "XBTUSD", "0.01"]).exit_code == 0
    listed = runner.invoke(app, base + ["orders"])
    assert "DRYRUN-000001" in listed.output
    assert runner.invoke(app, base + ["cancel", "DRYRUN-000001"]).exit_code == 0


def test_concurrent_paper_orders_get_unique_ids():
    engine = TradingEngine(client=None, dry_run=True)
    ids: list[str] = []
    lock = threading.Lock()

    def worker():
        for _ in range(50):
            txid = engine.place_order("XBTUSD", "buy", 0.1).txid
            with lock:
                ids.append(txid)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ids) == len(set(ids)) == 400
    assert len(engine.open_orders()) == 400


# --- engine: live orders are normalized for display -----------------------
def test_normalize_live_orders_flattens_descr():
    raw = {"open": {"OABC-1": {
        "status": "open", "vol": "0.25",
        "descr": {"pair": "XBTUSD", "type": "sell", "ordertype": "limit", "price": "70000.0"},
    }}}
    assert normalize_live_orders(raw) == {"OABC-1": {
        "pair": "XBTUSD", "type": "sell", "ordertype": "limit",
        "vol": "0.25", "price": "70000.0", "status": "open",
    }}


# --- client: nonces and network errors ------------------------------------
def test_nonces_strictly_increase_across_threads():
    client = KrakenClient()
    nonces: list[int] = []

    def worker():
        for _ in range(200):
            with client._private_lock:
                nonces.append(int(client._nonce()))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(nonces)) == len(nonces)
    assert nonces == sorted(nonces)


def test_network_errors_become_kraken_errors():
    def boom(request):
        raise httpx.ConnectError("offline", request=request)

    client = KrakenClient(http_client=httpx.Client(transport=httpx.MockTransport(boom)))
    with pytest.raises(KrakenError, match="network error"):
        client.ticker("XBTUSD")


def test_http_status_errors_become_kraken_errors():
    client = KrakenClient(http_client=httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(502, text="bad gateway"))))
    with pytest.raises(KrakenError, match="HTTP 502"):
        client.ticker("XBTUSD")


# --- websocket: rejected subscriptions surface ----------------------------
def test_subscription_error_detected():
    msg = {"method": "subscribe", "success": False, "error": "Currency pair not supported"}
    assert "not supported" in subscription_error(msg)
    assert subscription_error({"method": "subscribe", "success": True}) is None
    assert subscription_error({"channel": "heartbeat"}) is None


# --- solana: missing extra gives a helpful error --------------------------
def test_transfer_without_solders_raises_solana_error(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("solders"):
            raise ImportError("no solders")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(SolanaError, match="solders"):
        SolanaAdapter(keypair_path="kp.json").transfer("11111111111111111111111111111111", 1)


# --- backtest: bad options produce errors, not tracebacks ------------------
@pytest.mark.parametrize("args", [["--fast", "30", "--slow", "10"], ["--cash", "0"]])
def test_backtest_invalid_options(args, monkeypatch, tmp_path):
    monkeypatch.delenv("BAGBOT_DRY_RUN", raising=False)
    result = runner.invoke(app, ["--env-file", "nonexistent.env", "backtest", "XBTUSD", *args])
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


# --- dashboard: live confirmation, token, host checks ---------------------
class _Ticker:
    pair, last, bid, ask, volume_24h = "XXBTZUSD", 50000.0, 49999.0, 50001.0, 1.0


class _Client:
    api_key = "k"

    def ticker(self, pair):
        return _Ticker()

    def balance(self):
        return {"ZUSD": "1000"}


class _LiveEngine:
    dry_run = False
    client = _Client()

    def __init__(self):
        self.placed = []

    def open_orders(self):
        return {}

    def balance(self):
        return self.client.balance()

    def place_order(self, pair, side, volume, order_type, price=None):
        self.placed.append((pair, side, volume))
        return OrderResult(txid="REAL-1", description="live")


def test_live_dashboard_order_requires_confirmation():
    engine = _LiveEngine()
    data = DashboardData(engine, alert_rules=[])
    refused = data.place_order("buy", "XBTUSD", 0.1)
    assert refused.get("confirm_required") is True and engine.placed == []
    ok = data.place_order("buy", "XBTUSD", 0.1, confirmed=True)
    assert ok["txid"] == "REAL-1" and engine.placed == [("XBTUSD", "buy", 0.1)]


@pytest.fixture
def live_server():
    engine = _LiveEngine()
    data = DashboardData(engine, default_pair="ETHUSD", alert_rules=[])
    server = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = server.server_address[1]
    server.RequestHandlerClass = make_handler(data, allowed_hosts_for("127.0.0.1", port))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield data, engine, port
    server.shutdown()
    server.server_close()


def _request(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    return resp.status, payload


def test_api_rejects_requests_without_token(live_server):
    data, engine, port = live_server
    status, _ = _request(port, "GET", "/api/portfolio")
    assert status == 403
    status, _ = _request(port, "POST", "/api/order",
                         {"Content-Type": "application/json"},
                         json.dumps({"side": "buy", "volume": 1, "confirm": True}))
    assert status == 403 and engine.placed == []


def test_api_rejects_foreign_host_even_with_token(live_server):
    data, _, port = live_server
    status, _ = _request(port, "GET", "/api/portfolio",
                         {"Host": "evil.example:8080", "X-Bagbot-Token": data.token})
    assert status == 403


def test_api_accepts_token_and_requires_json(live_server):
    data, engine, port = live_server
    hdr = {"X-Bagbot-Token": data.token}
    status, body = _request(port, "GET", "/api/portfolio", hdr)
    assert status == 200 and json.loads(body)["balances"] == {"ZUSD": "1000"}
    status, _ = _request(port, "POST", "/api/order", {**hdr, "Content-Type": "text/plain"},
                         json.dumps({"side": "buy", "volume": 1, "confirm": True}))
    assert status == 415 and engine.placed == []


def test_index_injects_token_and_pair(live_server):
    data, _, port = live_server
    status, body = _request(port, "GET", "/")
    html = body.decode()
    assert status == 200
    assert data.token in html
    assert 'DEFAULT_PAIR = "ETHUSD"' in html
    assert "__BAGBOT_" not in html
