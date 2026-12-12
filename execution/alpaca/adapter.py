"""Alpaca broker adapter — US equities via Alpaca Markets REST API v2.

Implements the BrokerAdapter interface. Maps Alpaca's API responses into
our internal order state machine and position model.

Alpaca-specific behavior handled here:
  - client_order_id passed through to Alpaca for idempotency
  - order status mapping (new/filled/partially_filled/canceled/replaced/...)
  - position side derivation (qty > 0 = long, qty < 0 = short)
  - paper vs live URL selection
  - rate limit handling (429 → retry with backoff)
  - error code mapping to REJECTED/TIMEOUT/UNKNOWN
"""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import requests
import structlog

from execution.base import (
    BrokerAccount,
    BrokerAdapter,
    BrokerOpenOrder,
    BrokerOpenOrdersSnapshot,
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerPosition,
    QuoteEvidence,
)

if TYPE_CHECKING:
    from portfolio.accounting import AccountHistory

log = structlog.get_logger(__name__)

# Alpaca order status → our internal status string
ALPACA_STATUS_MAP: dict[str, str] = {
    "new": "ACKNOWLEDGED",
    "accepted": "ACKNOWLEDGED",
    "accepted_for_bidding": "ACKNOWLEDGED",
    "pending_new": "ACKNOWLEDGED",
    "replaced": "ACKNOWLEDGED",
    "partially_filled": "PARTIALLY_FILLED",
    "filled": "FILLED",
    "done_for_day": "ACKNOWLEDGED",
    "canceled": "CANCELLED",
    "cancelled": "CANCELLED",
    "pending_cancel": "CANCEL_REQUESTED",
    "pending_replace": "ACKNOWLEDGED",
    "rejected": "REJECTED",
    "stopped": "FILLED",
    "stopped_out": "CANCELLED",
    "calculated": "ACKNOWLEDGED",
    "expired": "EXPIRED",
}

# Our internal TIF → Alpaca TIF
TIF_MAP: dict[str, str] = {
    "day": "day",
    "gtc": "gtc",
    "ioc": "ioc",
    "fok": "fok",
    "opg": "opg",
    "cls": "cls",
}

# Our order type → Alpaca order type
ORDER_TYPE_MAP: dict[str, str] = {
    "market": "market",
    "limit": "limit",
    "stop": "stop",
    "stop_limit": "stop_limit",
}

DEFAULT_TIMEOUT = 30  # seconds
MAX_RETRIES = 3
RETRY_BACKOFF = 0.5  # seconds


class AlpacaAdapter(BrokerAdapter):
    """Alpaca Markets broker adapter for US equities.

    Args:
        api_key: Alpaca API key (from env var).
        api_secret: Alpaca API secret (from env var).
        base_url: Trading API base URL (paper or live).
        data_url: Market data API base URL.
    """

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = "https://paper-api.alpaca.markets",
        data_url: str = "https://data.alpaca.markets",
    ):
        if base_url.rstrip("/") not in {
            "https://paper-api.alpaca.markets",
            "https://api.alpaca.markets",
        }:
            raise ValueError("Alpaca trading URL must be an approved HTTPS origin")
        if data_url.rstrip("/") != "https://data.alpaca.markets":
            raise ValueError("Alpaca market-data URL must be https://data.alpaca.markets")
        self._api_key = api_key
        self._api_secret = api_secret
        self._base_url = base_url.rstrip("/")
        self._data_url = data_url.rstrip("/")
        self._connected = False
        self._session: requests.Session | None = None

    @property
    def name(self) -> str:
        return "alpaca"

    @property
    def is_connected(self) -> bool:
        return self._connected and self._session is not None

    def connect(self) -> None:
        """Initialize HTTP session and verify credentials."""
        self._session = requests.Session()
        self._session.headers.update(
            {
                "APCA-API-KEY-ID": self._api_key,
                "APCA-API-SECRET-KEY": self._api_secret,
                "Content-Type": "application/json",
            }
        )
        # Verify connection by fetching account
        try:
            resp = self._request("GET", "/v2/account")
            if resp.status_code == 200:
                self._parse_account(resp.json())
                self._connected = True
                log.info("alpaca_connected", base_url=self._base_url)
            else:
                log.error("alpaca_connect_failed", status=resp.status_code, body=resp.text)
                self._connected = False
        except Exception as e:
            log.error("alpaca_connect_error", error=str(e))
            self._connected = False

    def disconnect(self) -> None:
        if self._session:
            self._session.close()
            self._session = None
        self._connected = False

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """Make an HTTP request to the Alpaca API with retry logic."""
        url = f"{self._base_url}{path}"
        kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
        # requests preserves custom APCA headers on redirects, even across origins.
        kwargs["allow_redirects"] = False

        attempts = MAX_RETRIES if method == "GET" else 1
        for attempt in range(attempts):
            try:
                resp = self._session.request(method, url, **kwargs)
                # Retry on 429 (rate limit)
                if resp.status_code == 429 and attempt < attempts - 1:
                    wait = RETRY_BACKOFF * (2 ** attempt)
                    log.warning("alpaca_rate_limited", retry=attempt + 1, wait=wait)
                    time.sleep(wait)
                    continue
                return resp
            except requests.exceptions.Timeout:
                if attempt < attempts - 1:
                    wait = RETRY_BACKOFF * (2 ** attempt)
                    log.warning("alpaca_timeout", retry=attempt + 1, wait=wait)
                    time.sleep(wait)
                    continue
                raise
            except requests.exceptions.ConnectionError:
                if attempt < attempts - 1:
                    wait = RETRY_BACKOFF * (2 ** attempt)
                    log.warning("alpaca_connection_error", retry=attempt + 1, wait=wait)
                    time.sleep(wait)
                    continue
                raise
        # Should not reach here, but return last response
        return resp  # type: ignore[return-value]

    def submit_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
        """Submit an order to Alpaca."""
        if not self.is_connected:
            return BrokerOrderResponse(
                client_order_id=request.client_order_id,
                broker_order_id=None,
                status="REJECTED",
                rejection_reason="not_connected",
            )

        payload: dict[str, Any] = {
            "symbol": request.symbol,
            "qty": str(request.quantity),
            "side": request.side.value,
            "type": ORDER_TYPE_MAP.get(request.order_type.value, "market"),
            "time_in_force": TIF_MAP.get(request.time_in_force.value, "day"),
            "client_order_id": request.client_order_id,
        }

        if request.limit_price is not None:
            payload["limit_price"] = str(request.limit_price)
        if request.stop_price is not None:
            payload["stop_price"] = str(request.stop_price)

        try:
            resp = self._request("POST", "/v2/orders", json=payload)
        except Exception as e:
            log.error("alpaca_submit_error", error=str(e), symbol=request.symbol)
            return BrokerOrderResponse(
                client_order_id=request.client_order_id,
                broker_order_id=None,
                status="TIMEOUT",
                rejection_reason=str(e),
            )

        if resp.status_code in (200, 201):
            data = resp.json()
            return self._parse_order_response(data, request.client_order_id)
        else:
            error_body = resp.text
            log.warning(
                "alpaca_order_rejected",
                status=resp.status_code,
                body=error_body,
                symbol=request.symbol,
            )
            return BrokerOrderResponse(
                client_order_id=request.client_order_id,
                broker_order_id=None,
                status="REJECTED",
                rejection_reason=f"HTTP {resp.status_code}: {error_body}",
            )

    def cancel_order(self, client_order_id: str) -> bool:
        """Cancel an order by client_order_id.

        First looks up the order to get the broker's order_id,
        then cancels by that broker-assigned ID.
        """
        if not self.is_connected:
            return False

        try:
            # First get the order to find the broker's order ID
            status = self.get_order_status(client_order_id)
            if status is None or status.broker_order_id is None:
                log.warning("alpaca_cancel_not_found", client_order_id=client_order_id)
                return False
            if status.status == "CANCELLED":
                log.info("alpaca_cancel_already_cancelled", client_order_id=client_order_id)
                return True
            if status.status in {"FILLED", "REJECTED", "EXPIRED"}:
                log.warning(
                    "alpaca_cancel_terminal",
                    client_order_id=client_order_id,
                    status=status.status,
                )
                return False

            # Cancel by broker-assigned order ID
            resp = self._request("DELETE", f"/v2/orders/{status.broker_order_id}")
            if resp.status_code in (200, 204):
                log.info("alpaca_cancel_ok", client_order_id=client_order_id, broker_order_id=status.broker_order_id)
                return True
            else:
                log.warning("alpaca_cancel_failed", status=resp.status_code, body=resp.text)
                return False
        except Exception as e:
            log.error("alpaca_cancel_error", error=str(e), client_order_id=client_order_id)
            return False

    def get_order_status(self, client_order_id: str) -> BrokerOrderResponse | None:
        """Get order status by client_order_id."""
        if not self.is_connected:
            return None

        try:
            encoded_client_order_id = quote(client_order_id, safe="")
            resp = self._request(
                "GET", f"/v2/orders:by_client_order_id?client_order_id={encoded_client_order_id}"
            )
        except Exception as e:
            log.error("alpaca_status_error", error=str(e), client_order_id=client_order_id)
            return None

        if resp.status_code == 200:
            data = resp.json()
            return self._parse_order_response(data, client_order_id)
        elif resp.status_code == 404:
            return None  # order not found
        else:
            log.warning("alpaca_status_failed", status=resp.status_code)
            return None

    def _read_truth(self, resource: str, path: str, **kwargs: Any) -> Any:
        """Read broker truth without turning unavailable data into an empty account."""
        if not self.is_connected:
            raise RuntimeError(f"Alpaca {resource} unavailable: not connected")
        try:
            resp = self._request("GET", path, **kwargs)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            return resp.json()
        except Exception as exc:
            raise RuntimeError(f"Alpaca {resource} unavailable: {exc}") from exc

    def get_paper_history(self) -> AccountHistory:
        from execution.alpaca.history import paper_history

        if self._base_url != "https://paper-api.alpaca.markets":
            raise ValueError("account history requires the Alpaca paper origin")
        return paper_history(self._read_truth, self.get_account().account_id, datetime.now(UTC))

    def get_open_orders(self) -> list[BrokerOrderResponse]:
        """Fetch verified open orders; an incomplete or invalid snapshot raises."""
        data = self._read_truth("open orders", "/v2/orders", params={"status": "open", "limit": 100})
        try:
            if not isinstance(data, list):
                raise ValueError("expected a list")
            if len(data) >= 100:
                raise ValueError("open-order response reached the limit; completeness unavailable")
            orders = []
            identities = set()
            for item in data:
                client_id = self._required_text(item, "client_order_id")
                broker_id = self._required_text(item, "id")
                if client_id in identities:
                    raise ValueError("duplicate client_order_id")
                identities.add(client_id)
                status = self._required_text(item, "status")
                if status not in ALPACA_STATUS_MAP:
                    raise ValueError("unrecognized order status")
                quantity = self._finite_number(item, "qty")
                filled = self._finite_number(item, "filled_qty")
                if quantity <= 0 or not 0 <= filled <= quantity:
                    raise ValueError("invalid order quantities")
                price = item.get("filled_avg_price")
                if price is not None:
                    price = self._finite_number(item, "filled_avg_price")
                    if price <= 0:
                        raise ValueError("invalid filled_avg_price")
                if filled > 0 and price is None:
                    raise ValueError("missing filled_avg_price")
                orders.append(BrokerOrderResponse(
                    client_order_id=client_id,
                    broker_order_id=broker_id,
                    status=ALPACA_STATUS_MAP[status],
                    filled_qty=filled,
                    avg_fill_price=price,
                    remaining_qty=quantity - filled,
                    rejection_reason=item.get("reject_reason"),
                    timestamp=item.get("submitted_at"),
                ))
            return orders
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Alpaca open orders unavailable: malformed response: {exc}") from exc

    def get_open_orders_snapshot(self) -> BrokerOpenOrdersSnapshot:
        """Read a complete single-page open-order view; cap overflow is unknown."""
        data = self._read_truth("open orders", "/v2/orders", params={"status": "open", "limit": 100})
        observed_at = datetime.now(UTC)
        try:
            if not isinstance(data, list):
                raise ValueError("expected a list")
            if len(data) >= 100:
                raise ValueError("open-order response reached the limit; completeness unavailable")
            orders: list[BrokerOpenOrder] = []
            ids: set[str] = set()
            for item in data:
                client_id = self._required_text(item, "client_order_id")
                if client_id in ids:
                    raise ValueError("duplicate client_order_id")
                ids.add(client_id)
                status = self._required_text(item, "status")
                if status not in ALPACA_STATUS_MAP:
                    raise ValueError("unrecognized order status")
                symbol = self._required_text(item, "symbol")
                side = self._required_text(item, "side").lower()
                if side not in {"buy", "sell"}:
                    raise ValueError("invalid order side")
                quantity = self._finite_number(item, "qty")
                filled = self._finite_number(item, "filled_qty")
                if quantity <= 0 or not 0 <= filled <= quantity:
                    raise ValueError("invalid order quantities")
                limit_price = item.get("limit_price")
                if limit_price is not None:
                    limit_price = self._finite_number(item, "limit_price")
                    if limit_price <= 0:
                        raise ValueError("invalid limit_price")
                average = item.get("filled_avg_price")
                if average is not None:
                    average = self._finite_number(item, "filled_avg_price")
                    if average <= 0:
                        raise ValueError("invalid filled_avg_price")
                if filled > 0 and average is None:
                    raise ValueError("missing filled_avg_price")
                orders.append(BrokerOpenOrder(
                    client_order_id=client_id,
                    broker_order_id=self._required_text(item, "id"),
                    symbol=symbol,
                    side=side,
                    remaining_qty=quantity - filled,
                    limit_price=limit_price,
                    avg_fill_price=average,
                    status=ALPACA_STATUS_MAP[status],
                ))
            return BrokerOpenOrdersSnapshot(
                orders=tuple(order for order in orders if order.remaining_qty > 0),
                observed_at=observed_at,
                complete=True,
                source="alpaca.trading_api.open_orders",
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Alpaca open orders unavailable: malformed response: {exc}") from exc

    @staticmethod
    def _parse_provider_timestamp(value: Any) -> datetime | None:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(UTC)

    def get_quote(self, symbol: str) -> QuoteEvidence | None:
        """Get a quote with Alpaca's quote timestamp and local receive time."""
        if not self.is_connected or not self._session:
            return None
        try:
            response = self._session.get(
                f"{self._data_url}/v2/stocks/{symbol}/quotes/latest",
                timeout=DEFAULT_TIMEOUT,
                allow_redirects=False,
            )
            observed_at = datetime.now(UTC)
            if response.status_code != 200:
                return None
            data = response.json()
            quote = data.get("quote", data)
            bid = float(quote.get("bp", quote.get("bid_price", 0)))
            ask = float(quote.get("ap", quote.get("ask_price", 0)))
            price = (bid + ask) / 2.0 if bid > 0 and ask > 0 else max(bid, ask)
            return QuoteEvidence(
                symbol=symbol,
                price=price,
                provider_timestamp=self._parse_provider_timestamp(quote.get("t", quote.get("timestamp"))),
                observed_at=observed_at,
                source="alpaca.market_data.latest_quote",
            )
        except Exception as exc:
            log.warning("alpaca_quote_evidence_unavailable", symbol=symbol, error=str(exc))
            return None

    def get_positions(self) -> list[BrokerPosition]:
        """Fetch verified positions; unavailable or malformed truth raises."""
        data = self._read_truth("positions", "/v2/positions")
        try:
            if not isinstance(data, list):
                raise ValueError("expected a list")
            positions = [self._parse_position(item) for item in data]
            if len({position.symbol for position in positions}) != len(positions):
                raise ValueError("duplicate position symbol")
            return positions
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Alpaca positions unavailable: malformed response: {exc}") from exc

    def get_account(self) -> BrokerAccount:
        """Fetch verified account state; fabricated zero balances are never returned."""
        data = self._read_truth("account", "/v2/account")
        try:
            return self._parse_account(data)
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Alpaca account unavailable: malformed response: {exc}") from exc

    @staticmethod
    def _required_text(data: Any, field: str) -> str:
        if not isinstance(data, dict):
            raise ValueError("expected an object")
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"missing or invalid {field}")
        return value

    @staticmethod
    def _finite_number(data: dict[str, Any], field: str) -> float:
        value = data[field]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError(f"invalid {field}")
        try:
            number = float(value)
        except OverflowError as exc:
            raise ValueError(f"nonfinite {field}") from exc
        if not math.isfinite(number):
            raise ValueError(f"nonfinite {field}")
        return number

    def _parse_account(self, data: Any) -> BrokerAccount:
        account_id = self._required_text(data, "id")
        return BrokerAccount(
            account_id=account_id,
            cash=self._finite_number(data, "cash"),
            equity=self._finite_number(data, "equity"),
            buying_power=(
                self._finite_number(data, "buying_power")
                if data.get("buying_power") is not None else None
            ),
            currency=self._required_text(data, "currency"),
        )

    def get_price(self, symbol: str) -> float | None:
        """Get latest price for a symbol from Alpaca data API."""
        if not self.is_connected or not self._session:
            return None

        try:
            url = f"{self._data_url}/v2/stocks/{symbol}/quotes/latest"
            resp = self._session.get(url, timeout=DEFAULT_TIMEOUT, allow_redirects=False)
            if resp.status_code == 200:
                data = resp.json()
                quote = data.get("quote", data)  # handle both wrapped and unwrapped
                # Alpaca uses 'bp' (bid price) and 'ap' (ask price)
                bid = float(quote.get("bp", quote.get("bid_price", 0)))
                ask = float(quote.get("ap", quote.get("ask_price", 0)))
                if bid > 0 and ask > 0:
                    midpoint = (bid + ask) / 2
                    spread_pct = (ask - bid) / midpoint if midpoint > 0 else float("inf")
                    if spread_pct <= 0.20:
                        return midpoint
                    trade_price = self._get_latest_trade_price(symbol)
                    if trade_price is not None:
                        return trade_price
                    return midpoint

                trade_price = self._get_latest_trade_price(symbol)
                if trade_price is not None:
                    return trade_price
                if ask > 0:
                    return ask
                if bid > 0:
                    return bid
                return None
            else:
                log.warning("alpaca_price_failed", symbol=symbol, status=resp.status_code)
                return None
        except Exception as e:
            log.error("alpaca_price_error", symbol=symbol, error=str(e))
            return None

    def _get_latest_trade_price(self, symbol: str) -> float | None:
        if not self._session:
            return None
        try:
            url = f"{self._data_url}/v2/stocks/{symbol}/trades/latest"
            resp = self._session.get(url, timeout=DEFAULT_TIMEOUT, allow_redirects=False)
            if resp.status_code != 200:
                log.warning("alpaca_trade_price_failed", symbol=symbol, status=resp.status_code)
                return None
            data = resp.json()
            trade = data.get("trade", data)
            price = float(trade.get("p", trade.get("price", 0)))
            return price if price > 0 else None
        except Exception as e:
            log.error("alpaca_trade_price_error", symbol=symbol, error=str(e))
            return None

    def _parse_order_response(self, data: dict[str, Any], client_order_id: str) -> BrokerOrderResponse:
        """Parse Alpaca order JSON into BrokerOrderResponse."""
        if data.get("client_order_id") != client_order_id:
            raise ValueError("Alpaca returned another client order")
        alpaca_status = data.get("status", "new")
        internal_status = ALPACA_STATUS_MAP.get(alpaca_status, "UNKNOWN")

        filled_qty = float(data.get("filled_qty", 0))
        avg_fill_price = data.get("filled_avg_price")
        if avg_fill_price is not None:
            avg_fill_price = float(avg_fill_price)

        qty = float(data.get("qty", 0))
        remaining = qty - filled_qty

        return BrokerOrderResponse(
            client_order_id=client_order_id,
            broker_order_id=data.get("id"),
            status=internal_status,
            filled_qty=filled_qty,
            avg_fill_price=avg_fill_price,
            remaining_qty=remaining,
            rejection_reason=data.get("reject_reason"),
            timestamp=data.get("submitted_at"),
        )

    def _parse_position(self, data: dict[str, Any]) -> BrokerPosition:
        """Parse Alpaca position JSON into BrokerPosition."""
        symbol = self._required_text(data, "symbol")
        qty = self._finite_number(data, "qty")
        side = "long" if qty > 0 else ("short" if qty < 0 else "flat")
        avg_price = self._finite_number(data, "avg_entry_price")
        if avg_price < 0 or (qty != 0 and avg_price == 0):
            raise ValueError("invalid avg_entry_price")
        unrealized = (
            self._finite_number(data, "unrealized_pl")
            if data.get("unrealized_pl") is not None else None
        )
        market_val = (
            self._finite_number(data, "market_value")
            if data.get("market_value") is not None else None
        )

        return BrokerPosition(
            symbol=symbol,
            quantity=qty,
            avg_entry_price=avg_price,
            side=side,
            unrealized_pnl=unrealized,
            market_value=market_val,
        )
