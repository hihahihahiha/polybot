"""
Polymarket BTC 5-Minute Bot
Strategy: Buy underpriced tokens (< $0.15), sell limit at $0.30
- Always monitor active BTC 5m market
- Only enter when price < $0.15 AND momentum agrees AND > 60s remaining in market
- Immediately post a limit sell at $0.30 (> $0.25) after every buy
- Stop loss: $1.00 | Max loss: $1.00
"""

import os
import time
import requests
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

# ── Configuration ──────────────────────────────────────────────
BET_AMOUNT           = 1.00   # $ per bet
BUY_MAX_PRICE        = 0.15   # only buy if token price is below this
SELL_TARGET_PRICE    = 0.30   # limit sell price (satisfies exit > $0.25)
STOP_LOSS            = 1.00   # stop bot if total loss >= $1
PROFIT_TARGET        = 20.00  # stop bot if total gain >= $20
MOMENTUM_THRESHOLD   = 0.10   # minimum % BTC move to consider signal valid
MARKET_POLL_INTERVAL = 10     # seconds between market checks
MIN_SECONDS_TO_ENTER = 60     # don't enter if < 60s remaining in market
CLOB_HOST            = "https://clob.polymarket.com"
CHAIN_ID             = 137    # Polygon


# ── BTC Momentum Signal ────────────────────────────────────────
def get_btc_momentum():
    """
    Fetch last 4 x 1-minute BTC candles from Binance.
    Requires both 1m and 3m change to agree on direction.
    Returns (direction, strength) or (None, 0) for weak/mixed signals.
    """
    try:
        resp = requests.get(
            "https://api.binance.com/api/v3/klines",
            params={"symbol": "BTCUSDT", "interval": "1m", "limit": 4},
            timeout=5,
        )
        resp.raise_for_status()
        candles = resp.json()

        if len(candles) < 4:
            return None, 0

        closes    = [float(c[4]) for c in candles]
        change_1m = (closes[-1] - closes[-2]) / closes[-2] * 100
        change_3m = (closes[-1] - closes[-4]) / closes[-4] * 100

        if change_1m > 0 and change_3m > 0:
            return "UP",   (change_1m + change_3m) / 2
        elif change_1m < 0 and change_3m < 0:
            return "DOWN", abs((change_1m + change_3m) / 2)
        else:
            return None, 0  # mixed — skip

    except Exception as e:
        print(f"  [price] Error: {e}")
        return None, 0


# ── Market Discovery ───────────────────────────────────────────
GAMMA_HOST = "https://gamma-api.polymarket.com"

def find_btc_5m_market():
    """
    Find the current active BTC 5-minute up/down market on Polymarket.
    Slugs follow the pattern: btc-updown-5m-{unix_timestamp}
    where timestamp is the 300-second boundary of the market start.
    Returns a normalised market dict compatible with the rest of the bot.
    """
    try:
        now = int(time.time())
        # Try current and previous 300s slot in case we're right on a boundary
        for ts in (now // 300 * 300, now // 300 * 300 - 300):
            slug = f"btc-updown-5m-{ts}"
            resp = requests.get(
                f"{GAMMA_HOST}/events",
                params={"slug": slug},
                timeout=10,
            )
            resp.raise_for_status()
            events = resp.json()
            if not events:
                continue

            event   = events[0]
            markets = event.get("markets", [])
            if not markets:
                continue

            m = markets[0]
            if not event.get("active") or event.get("closed"):
                continue

            # Parse token IDs — stored as a JSON string in clobTokenIds
            import json as _json
            raw_ids  = m.get("clobTokenIds", "[]")
            token_ids = _json.loads(raw_ids) if isinstance(raw_ids, str) else raw_ids
            outcomes  = m.get("outcomes", ["Up", "Down"])
            tokens = [
                {"token_id": tid, "outcome": outcome, "price": price}
                for tid, outcome, price in zip(
                    token_ids,
                    outcomes,
                    _json.loads(m.get("outcomePrices", '["0.5","0.5"]'))
                    if isinstance(m.get("outcomePrices"), str)
                    else m.get("outcomePrices", ["0.5", "0.5"]),
                )
            ]

            return {
                "condition_id": m.get("conditionId"),
                "question":     m.get("question", ""),
                "end_date_iso": m.get("endDate"),
                "tokens":       tokens,
            }

        return None

    except Exception as e:
        print(f"  [market] Error: {e}")
        return None


# ── Market Time Remaining ──────────────────────────────────────
def get_seconds_remaining(market):
    """Return seconds until market closes, or None if unknown."""
    end_iso = market.get("end_date_iso") or market.get("end_date")
    if not end_iso:
        return None
    try:
        end_dt = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        return (end_dt - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return None


# ── Token Price Lookup ─────────────────────────────────────────
def get_token_for_direction(market, direction):
    """
    Return the token dict for the given direction (UP or DOWN).
    Refreshes its live best-ask price from the orderbook.
    """
    tokens = market.get("tokens", [])
    token  = next(
        (t for t in tokens if t.get("outcome", "").upper() == direction.upper()),
        None,
    )
    if not token:
        return None

    try:
        token_id = token["token_id"]
        resp = requests.get(
            f"{CLOB_HOST}/book",
            params={"token_id": token_id},
            timeout=5,
        )
        resp.raise_for_status()
        book = resp.json()
        asks = book.get("asks", [])
        if asks:
            best_ask = float(asks[0]["price"])
            token = dict(token)
            token["live_price"] = best_ask
        else:
            token["live_price"] = float(token.get("price", 1.0))
    except Exception:
        token["live_price"] = float(token.get("price", 1.0))

    return token


# ── Buy + Immediate Sell Limit ─────────────────────────────────
def buy_and_set_sell(client, market, direction, amount):
    """
    1. Buy `amount` USD of the direction token (only if price < BUY_MAX_PRICE).
    2. Immediately post a limit SELL at SELL_TARGET_PRICE for all shares bought.
    Returns True on success, False on failure or price too high.
    """
    try:
        from py_clob_client.clob_types import OrderArgs, Side

        token = get_token_for_direction(market, direction)
        if not token:
            print(f"  [order] No {direction} token found.")
            return False

        buy_price = token["live_price"]
        token_id  = token["token_id"]

        if buy_price >= BUY_MAX_PRICE:
            print(f"  [order] {direction} price ${buy_price:.3f} >= ${BUY_MAX_PRICE} threshold. Skipping.")
            return False

        shares = round(amount / buy_price, 4)
        print(f"  [order] Buying {shares} shares of {direction} @ ${buy_price:.3f} (cost: ~${amount:.2f})")

        buy_order = client.create_and_post_order(
            OrderArgs(token_id=token_id, price=buy_price, size=shares, side=Side.BUY)
        )
        if not buy_order:
            print("  [order] Buy order failed.")
            return False

        buy_id = buy_order.get("orderID") or buy_order.get("id") or "ok"
        print(f"  [order] Buy placed. ID: {buy_id}")

        print(f"  [order] Posting limit sell: {shares} shares @ ${SELL_TARGET_PRICE:.2f}...")
        sell_order = client.create_and_post_order(
            OrderArgs(token_id=token_id, price=SELL_TARGET_PRICE, size=shares, side=Side.SELL)
        )
        if sell_order:
            sell_id  = sell_order.get("orderID") or sell_order.get("id") or "ok"
            potential = round(shares * SELL_TARGET_PRICE, 2)
            profit    = round(potential - amount, 2)
            print(f"  [order] Sell limit posted. ID: {sell_id}")
            print(f"  [order] If sell hits → receive ${potential:.2f} | profit: +${profit:.2f}")
        else:
            print("  [order] WARNING: Sell limit failed. Monitor manually!")

        return True

    except Exception as e:
        print(f"  [order] Error: {e}")
        return False


# ── Balance Check ──────────────────────────────────────────────
def get_balance(client):
    try:
        from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
        result = client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        return float(result.get("balance", 0))
    except Exception as e:
        print(f"  [balance] Error: {e}")
        return None


# ── Main Bot ───────────────────────────────────────────────────
def run():
    from py_clob_client.client import ClobClient

    private_key = os.getenv("POLY_PRIVATE_KEY")

    if not private_key:
        print("ERROR: Missing POLY_PRIVATE_KEY in .env")
        return

    # L1 client — used only to derive API credentials
    l1_client = ClobClient(host=CLOB_HOST, chain_id=CHAIN_ID, key=private_key)
    print("Deriving API credentials from private key...")
    creds = l1_client.create_or_derive_api_creds()
    print(f"  API key: {creds.api_key}")

    client = ClobClient(
        host=CLOB_HOST,
        chain_id=CHAIN_ID,
        key=private_key,
        creds=creds,
    )

    starting_balance = get_balance(client)
    if starting_balance is None:
        print("ERROR: Could not fetch balance. Check your credentials.")
        return

    print("=" * 50)
    print("   Polymarket BTC 5m Bot")
    print("=" * 50)
    print(f"  Starting balance  : ${starting_balance:.2f}")
    print(f"  Bet size          : ${BET_AMOUNT:.2f} per market")
    print(f"  Buy threshold     : price < ${BUY_MAX_PRICE:.2f}")
    print(f"  Sell target       : price = ${SELL_TARGET_PRICE:.2f} (> $0.25)")
    print(f"  Stop loss         : -${STOP_LOSS:.2f}")
    print(f"  Max loss          : -${STOP_LOSS:.2f}")
    print(f"  Profit target     : +${PROFIT_TARGET:.2f}")
    print(f"  Min BTC signal    : {MOMENTUM_THRESHOLD}% momentum")
    print(f"  No-entry window   : last {MIN_SECONDS_TO_ENTER}s of each market")
    print("=" * 50)
    print()

    bets_placed   = 0
    bets_skipped  = 0
    pnl           = 0
    traded_ids    = set()   # condition_ids already acted on this session

    while True:
        try:
            now = datetime.now().strftime("%H:%M:%S")

            # ── Always fetch the live market ────────────────────
            market = find_btc_5m_market()
            if not market:
                print(f"[{now}] No active BTC 5m market found. Retrying in {MARKET_POLL_INTERVAL}s...")
                time.sleep(MARKET_POLL_INTERVAL)
                continue

            market_id   = market.get("condition_id")
            secs_left   = get_seconds_remaining(market)
            secs_label  = f"{secs_left:.0f}s" if secs_left is not None else "?s"

            # ── P&L check ────────────────────────────────────────
            current_balance = get_balance(client)
            if current_balance is not None:
                pnl = current_balance - starting_balance
                if pnl >= PROFIT_TARGET:
                    print(f"\n[{now}] TARGET REACHED. P&L: +${pnl:.2f}. Stopping.")
                    break
                if pnl <= -STOP_LOSS:
                    print(f"\n[{now}] STOP LOSS / MAX LOSS HIT. P&L: ${pnl:.2f}. Stopping.")
                    break

            pnl_str = f"${pnl:+.2f}"

            # ── Already traded this market cycle ─────────────────
            if market_id in traded_ids:
                print(f"[{now}] Market {market_id[:8]}… already traded. Waiting for new market. ({secs_label} left) | P&L: {pnl_str}", end="\r")
                time.sleep(MARKET_POLL_INTERVAL)
                continue

            # ── Last-minute guard ────────────────────────────────
            if secs_left is not None and secs_left < MIN_SECONDS_TO_ENTER:
                print(f"[{now}] Last {secs_left:.0f}s of market — no entry. P&L: {pnl_str}")
                time.sleep(MARKET_POLL_INTERVAL)
                continue

            # ── Momentum signal ──────────────────────────────────
            direction, strength = get_btc_momentum()

            if direction is None:
                print(f"[{now}] Mixed BTC signal — skipping. ({secs_label} left) | P&L: {pnl_str} | Skipped: {bets_skipped}")
                bets_skipped += 1
                traded_ids.add(market_id)

            elif strength < MOMENTUM_THRESHOLD:
                print(f"[{now}] Weak signal ({strength:.3f}%) — skipping. ({secs_label} left) | P&L: {pnl_str} | Skipped: {bets_skipped}")
                bets_skipped += 1
                traded_ids.add(market_id)

            else:
                # ── Check token price + bet ──────────────────────
                token = get_token_for_direction(market, direction)
                price = token["live_price"] if token else 1.0

                print(f"[{now}] Signal: {direction} ({strength:.3f}%) | Token: ${price:.3f} | {secs_label} left | P&L: {pnl_str}")

                if price < BUY_MAX_PRICE:
                    success = buy_and_set_sell(client, market, direction, BET_AMOUNT)
                    traded_ids.add(market_id)
                    if success:
                        bets_placed += 1
                        print(f"[{now}] Total bets placed: {bets_placed}")
                    else:
                        print(f"[{now}] Bet attempt failed.")
                else:
                    print(f"[{now}] Token too expensive (${price:.3f} >= ${BUY_MAX_PRICE}). Skipping.")
                    bets_skipped += 1
                    traded_ids.add(market_id)

            time.sleep(MARKET_POLL_INTERVAL)

        except KeyboardInterrupt:
            print("\n\nStopped by user.")
            break
        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Unexpected error: {e}")
            time.sleep(30)

    # ── Summary ────────────────────────────────────────────────
    final_balance = get_balance(client)
    final_pnl     = (final_balance - starting_balance) if final_balance else 0
    print("\n" + "=" * 50)
    print("  Final Summary")
    print("=" * 50)
    print(f"  Starting balance  : ${starting_balance:.2f}")
    print(f"  Final balance     : ${final_balance:.2f}" if final_balance else "  Final balance    : N/A")
    print(f"  Total P&L         : ${final_pnl:+.2f}")
    print(f"  Bets placed       : {bets_placed}")
    print(f"  Markets skipped   : {bets_skipped}")
    print("=" * 50)


if __name__ == "__main__":
    run()
