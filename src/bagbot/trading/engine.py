"""Execution layer with dry-run (paper trading) support.

Dry-run is the default everywhere in bagbot: orders are simulated locally
and no signed request ever leaves the process unless live mode is enabled.

Paper orders can be persisted to a JSON file (``paper_store``) so that
separate CLI invocations (``bagbot buy`` -> ``bagbot orders`` ->
``bagbot cancel``) see the same simulated book. All paper-order access is
guarded by a lock because the dashboard serves requests from many threads.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from bagbot.kraken.client import KrakenClient
from bagbot.kraken.models import OrderResult

DEFAULT_PAPER_STORE = ".bagbot.paper_orders.json"


@dataclass
class PaperOrder:
    txid: str
    pair: str
    side: str
    order_type: str
    volume: float
    price: float | None
    status: str = "open"  # open | canceled


def normalize_live_orders(result: dict) -> dict:
    """Flatten Kraken ``OpenOrders`` output into the dashboard/CLI order shape.

    Kraken returns ``{"open": {txid: {"descr": {"pair", "type", "ordertype",
    "price"}, "vol", "status", ...}}}``. Paper orders use a flat
    ``{txid: {"pair", "type", "ordertype", "vol", "price", "status"}}`` shape;
    live orders are converted to the same shape so every consumer can treat
    them identically.
    """
    orders = result.get("open", result) if isinstance(result, dict) else {}
    flat: dict = {}
    for txid, order in (orders or {}).items():
        if not isinstance(order, dict):
            continue
        descr = order.get("descr") or {}
        price = descr.get("price")
        flat[txid] = {
            "pair": descr.get("pair", order.get("pair")),
            "type": descr.get("type", order.get("type")),
            "ordertype": descr.get("ordertype", order.get("ordertype")),
            "vol": order.get("vol"),
            "price": None if price in (None, "", "0", "0.0") else price,
            "status": order.get("status", "open"),
        }
    return flat


class TradingEngine:
    """Places/cancels orders through a client, or simulates them in dry-run."""

    def __init__(
        self,
        client: KrakenClient,
        dry_run: bool = True,
        paper_store: str | Path | None = None,
    ) -> None:
        self.client = client
        self.dry_run = dry_run
        self.paper_store = Path(paper_store) if paper_store else None
        self._lock = threading.Lock()
        self._paper_orders: dict[str, PaperOrder] = {}
        self._next_id = 1
        self._load_paper()

    # ------------------------------------------------------------------
    # Paper-order persistence
    # ------------------------------------------------------------------
    def _load_paper(self) -> None:
        if self.paper_store is None or not self.paper_store.exists():
            return
        try:
            raw = json.loads(self.paper_store.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for item in raw.get("orders", []) if isinstance(raw, dict) else []:
            try:
                order = PaperOrder(**item)
            except TypeError:
                continue
            self._paper_orders[order.txid] = order
        self._next_id = max(int(raw.get("next_id", 1)), len(self._paper_orders) + 1)

    def _save_paper(self) -> None:
        if self.paper_store is None:
            return
        payload = {
            "next_id": self._next_id,
            "orders": [asdict(o) for o in self._paper_orders.values()],
        }
        tmp = self.paper_store.with_suffix(self.paper_store.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.paper_store)

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------
    @staticmethod
    def _validate(pair: str, side: str, order_type: str, volume: float, price: float | None) -> None:
        if not pair:
            raise ValueError("pair must not be empty")
        if side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        if order_type not in ("market", "limit"):
            raise ValueError("order_type must be 'market' or 'limit'")
        if volume <= 0:
            raise ValueError("volume must be positive")
        if order_type == "limit":
            if price is None:
                raise ValueError("limit orders require a price")
            if price <= 0:
                raise ValueError("price must be positive")

    def place_order(
        self,
        pair: str,
        side: str,
        volume: float,
        order_type: str = "market",
        price: float | None = None,
    ) -> OrderResult:
        side = side.lower()
        order_type = order_type.lower()
        self._validate(pair, side, order_type, volume, price)

        if self.dry_run:
            with self._lock:
                txid = f"DRYRUN-{self._next_id:06d}"
                self._next_id += 1
                self._paper_orders[txid] = PaperOrder(
                    txid=txid, pair=pair, side=side, order_type=order_type,
                    volume=volume, price=price,
                )
                self._save_paper()
            descr = f"{side} {volume} {pair} @ {order_type}"
            if price is not None:
                descr += f" {price}"
            return OrderResult(txid=txid, description=f"[dry-run] {descr}", dry_run=True)

        return self.client.add_order(pair, side, order_type, volume, price)

    def cancel_order(self, txid: str) -> bool:
        if self.dry_run:
            with self._lock:
                order = self._paper_orders.get(txid)
                if order is None or order.status != "open":
                    return False
                order.status = "canceled"
                self._save_paper()
                return True
        return self.client.cancel_order(txid)

    def balance(self) -> dict:
        return self.client.balance()

    def open_orders(self) -> dict:
        if self.dry_run:
            with self._lock:
                return {
                    txid: {
                        "pair": o.pair,
                        "type": o.side,
                        "ordertype": o.order_type,
                        "vol": str(o.volume),
                        "price": None if o.price is None else str(o.price),
                        "status": o.status,
                    }
                    for txid, o in self._paper_orders.items()
                    if o.status == "open"
                }
        return normalize_live_orders(self.client.open_orders())
