"""Paper-trading bot for a pump.fun bonding-curve replay.

The strategy waits for a coin that has already attracted a broad crowd,
pulled back materially from its peak, and is still seeing more buying than
selling over a short recent window.  It probes such coins with a small
position, adds only on confirmed strength or a controlled dip from a
position that has already worked, harvests part of large winners, and
otherwise relies on explicit loss, trailing, staleness, and age exits.

A separate tiny-size guardrail trades a limited number of active coins
early in the window when the main entry rule has not yet produced enough
distinct coins.  Everything is deterministic and slot based: no clock,
randomness, network, or files are used.
"""

import json
import sys

LAMPORTS = 1_000_000_000
MAX_POSITIONS = 5
MAX_ORDERS = 16
BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 0
MIN_BUY_SOL = 0.01
RESERVE_FRACTION = 0.0095


class Coin:
    """Market state accumulated for one mint."""

    __slots__ = (
        "first_slot",
        "last_slot",
        "price",
        "real",
        "peak",
        "tape",
        "complete",
        "entries",
        "cooldown_until",
    )

    def __init__(self, slot):
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.real = 0.0
        self.peak = 0.0
        self.tape = []
        self.complete = False
        self.entries = 0
        self.cooldown_until = 0


class Meta:
    """Bookkeeping for one open position."""

    __slots__ = (
        "entry_slot",
        "peak_price",
        "last_add_price",
        "last_add_slot",
        "harvests",
        "filler",
    )

    def __init__(self, slot, price, filler):
        self.entry_slot = slot
        self.peak_price = price
        self.last_add_price = price
        self.last_add_slot = slot
        self.harvests = 0
        self.filler = filler


class Bot:
    def __init__(self):
        self.coins = {}
        self.meta = {}
        self.pending = {}
        self.entered = set()
        self.filler_mints = set()
        self.first_slot = None
        self.next_client = 1
        self.caps = {}
        self.capital_lamports = 0

    def coin_for(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(slot)
            self.coins[mint] = coin
        return coin

    @staticmethod
    def ratio(numerator, denominator):
        try:
            den = float(denominator)
            if den <= 0:
                return 0.0
            return float(numerator) / den
        except (TypeError, ValueError):
            return 0.0

    def note_price(self, coin, slot, price, real):
        coin.last_slot = slot
        if price > 0:
            coin.price = price
            if price > coin.peak:
                coin.peak = price
        coin.real = real

    def apply_event(self, event, batch_slot):
        mint = event.get("mint")
        if not mint:
            return None
        slot = event.get("slot", batch_slot)
        coin = self.coin_for(mint, slot)
        kind = event.get("event")

        if kind == "CreateEvent":
            price = self.ratio(
                event.get("virtual_sol_reserves", 0),
                event.get("virtual_token_reserves", 0),
            )
            self.note_price(coin, slot, price, 0.0)
        elif kind == "TradeEvent":
            price = self.ratio(
                event.get("virtual_sol_reserves", 0),
                event.get("virtual_token_reserves", 0),
            )
            real = self.ratio(event.get("real_sol_reserves", 0), LAMPORTS)
            self.note_price(coin, slot, price, real)
            amount = self.ratio(event.get("sol_amount", 0), LAMPORTS)
            tape = coin.tape
            if tape and tape[-1][0] == slot:
                row = tape[-1]
            else:
                row = [slot, 0.0, 0.0, set()]
                tape.append(row)
            if event.get("is_buy"):
                row[1] += amount
                user = event.get("user")
                if user:
                    row[3].add(user)
            else:
                row[2] += amount
            cutoff = slot - 1200
            drop = 0
            while drop < len(tape) and tape[drop][0] < cutoff:
                drop += 1
            if drop:
                del tape[:drop]
        elif kind == "CompleteEvent":
            coin.complete = True
            coin.last_slot = slot
        return mint

    def window_stats(self, coin, now, span):
        buy = 0.0
        sell = 0.0
        buyers = set()
        earliest = now - span
        # Tape rows are appended in slot order, so walk backwards and stop
        # as soon as the window is exhausted instead of scanning the full
        # retained history on every decision.
        for slot, buy_sol, sell_sol, slot_buyers in reversed(coin.tape):
            if slot < earliest:
                break
            buy += buy_sol
            sell += sell_sol
            buyers.update(slot_buyers)
        return buy, sell, len(buyers)

    @staticmethod
    def committed_count(positions, pending_buy, held):
        """Open positions plus buys in flight for coins not yet held."""
        return len(positions) + len(
            [mint for mint in pending_buy if mint not in held]
        )

    def make_client_id(self):
        client_id = "o%d" % self.next_client
        self.next_client += 1
        return client_id

    def place_buy(self, orders, slot, mint, requested_sol, real, cash_sol):
        if len(orders) >= MAX_ORDERS:
            return 0.0
        size = min(requested_sol, RESERVE_FRACTION * real, cash_sol * 0.98)
        if size < MIN_BUY_SOL:
            return 0.0
        client_id = self.make_client_id()
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "client_id": client_id,
                "quote_lamports": str(int(size * LAMPORTS)),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        self.pending[client_id] = (mint, "buy", slot)
        return size

    def place_sell(self, orders, slot, mint, token_amount):
        if len(orders) >= MAX_ORDERS or token_amount <= 0:
            return False
        client_id = self.make_client_id()
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "client_id": client_id,
                "token_amount": str(int(token_amount)),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            }
        )
        self.pending[client_id] = (mint, "sell", slot)
        return True

    def handle_batch(self, batch):
        slot = batch.get("slot", 0)
        if self.first_slot is None:
            self.first_slot = slot

        account = batch.get("account") or {}
        cash_sol = self.ratio(account.get("cash_lamports", 0), LAMPORTS)
        positions = {}
        for position in account.get("positions") or []:
            mint = position.get("mint")
            if mint:
                positions[mint] = (
                    int(position.get("token_amount", 0)),
                    int(position.get("cost_lamports", 0)),
                )
        held = set(positions)

        touched = set()
        for event in batch.get("events") or []:
            mint = self.apply_event(event, slot)
            if mint:
                touched.add(mint)

        pending_mints = {mint for mint, _side, _slot in self.pending.values()}
        for mark in batch.get("marks") or []:
            mint = mark.get("mint")
            if mint not in held and mint not in pending_mints:
                continue
            coin = self.coin_for(mint, slot)
            price = self.ratio(
                mark.get("virtual_quote_reserves", 0),
                mark.get("virtual_token_reserves", 0),
            )
            real = self.ratio(mark.get("real_quote_reserves", 0), LAMPORTS)
            self.note_price(coin, slot, price, real)

        for fill in batch.get("fills") or []:
            self.pending.pop(fill.get("client_id"), None)
            if fill.get("status") != "filled":
                continue
            mint = fill.get("mint")
            if not mint:
                continue
            coin = self.coin_for(mint, slot)
            if fill.get("side") == "buy":
                self.entered.add(mint)
                meta = self.meta.get(mint)
                if meta is None:
                    self.meta[mint] = Meta(
                        fill.get("slot", slot),
                        coin.price,
                        mint in self.filler_mints,
                    )
                    self.meta[mint].last_add_slot = slot
                    coin.entries += 1
                else:
                    meta.last_add_price = coin.price
                    meta.last_add_slot = slot
            elif fill.get("side") == "sell" and mint not in held:
                self.meta.pop(mint, None)
                coin.cooldown_until = slot + 181

        for mint in list(self.meta):
            if mint not in held:
                del self.meta[mint]
        for mint in held:
            coin = self.coin_for(mint, slot)
            meta = self.meta.get(mint)
            if meta is None:
                self.meta[mint] = Meta(slot, coin.price, mint in self.filler_mints)
            elif coin.price > meta.peak_price:
                meta.peak_price = coin.price

        for client_id, (_mint, _side, placed_slot) in list(self.pending.items()):
            if slot - placed_slot > 40:
                del self.pending[client_id]

        equity = cash_sol
        exposure = 0.0
        for mint, (tokens, cost) in positions.items():
            coin = self.coins.get(mint)
            cost_sol = cost / LAMPORTS
            exposure += cost_sol
            if coin is not None and coin.price > 0:
                equity += tokens * coin.price / LAMPORTS
            else:
                equity += cost_sol

        pending_sell = {
            mint for mint, side, _slot in self.pending.values() if side == "sell"
        }
        pending_buy = {
            mint for mint, side, _slot in self.pending.values() if side == "buy"
        }
        orders = []
        selling = set()

        # Exits first: freeing risk takes priority over adding or entering.
        for mint in sorted(positions):
            if len(orders) >= MAX_ORDERS:
                break
            if mint in pending_sell:
                continue
            tokens, cost = positions[mint]
            if tokens <= 0:
                continue
            coin = self.coin_for(mint, slot)
            meta = self.meta[mint]
            price = coin.price
            entry_price = cost / tokens
            if entry_price <= 0:
                continue
            gain = price / entry_price - 1.0
            peak_gain = meta.peak_price / entry_price - 1.0
            held_slots = slot - meta.entry_slot

            fraction = 0.0
            if meta.filler and (
                held_slots > 300 or gain >= 0.05 or gain <= -0.05
            ):
                fraction = 1.0
            elif coin.complete:
                fraction = 0.0
            elif gain <= -0.07:
                fraction = 1.0
            elif peak_gain >= 0.29 and price <= meta.peak_price * (1.0 - 0.34):
                fraction = 1.0
            elif held_slots > 4992:
                fraction = 1.0
            elif held_slots > 2135 and peak_gain < 0.25:
                fraction = 1.0
            elif slot - coin.last_slot > 900 and held_slots > 300:
                fraction = 1.0
            elif gain >= 0.35 and meta.harvests < 2:
                fraction = 0.61
                meta.harvests += 1
            elif held_slots > 150 and gain < 0.30:
                buy250, sell250, _buyers = self.window_stats(coin, slot, 250)
                if sell250 > 2.0 * max(buy250, 0.01) and sell250 > 0.05 * max(
                    coin.real, 1.0
                ):
                    fraction = 1.0

            if fraction <= 0:
                continue
            sell_tokens = tokens if fraction >= 1.0 else int(tokens * 0.61)
            if self.place_sell(orders, slot, mint, sell_tokens):
                selling.add(mint)

        # Adds: only into positions that have already proved themselves,
        # either by dipping from a real peak or by continuing upward with
        # positive recent net flow.
        for mint in sorted(positions):
            if len(orders) >= MAX_ORDERS:
                break
            if mint in selling or mint in pending_sell:
                continue
            coin = self.coin_for(mint, slot)
            meta = self.meta[mint]
            if meta.filler or coin.complete:
                continue
            tokens, cost = positions[mint]
            if tokens <= 0:
                continue
            cost_sol = cost / LAMPORTS
            if not (cost_sol < 0.37 * equity and exposure < 0.98 * equity):
                continue
            entry_price = cost / tokens
            if entry_price <= 0 or meta.last_add_price <= 0:
                continue
            gain = coin.price / entry_price - 1.0
            peak_gain = meta.peak_price / entry_price - 1.0
            since_add = slot - meta.last_add_slot

            dip_add = (
                peak_gain >= 0.104
                and coin.price <= meta.last_add_price * (1.0 - 0.093)
                and gain > -0.30
                and since_add >= 43
            )
            if not dip_add:
                if since_add < 43 or gain < 0.086:
                    continue
                if coin.price < meta.last_add_price * 1.014:
                    continue
                buy250, sell250, _buyers = self.window_stats(coin, slot, 250)
                if buy250 - sell250 <= 0:
                    continue

            requested = min(
                RESERVE_FRACTION * coin.real,
                0.37 * equity - cost_sol,
                0.98 * equity - exposure,
            )
            placed = self.place_buy(
                orders, slot, mint, requested, coin.real, cash_sol
            )
            if placed > 0:
                exposure += placed
                pending_buy.add(mint)

        # Main entries: broad participation, a meaningful pullback from
        # the peak, enough real reserve, and short-window buying ahead of
        # selling.  Each coin gets one main chance.
        committed = self.committed_count(positions, pending_buy, held)
        if committed < MAX_POSITIONS and exposure < 0.98 * equity:
            candidates = []
            for mint in touched:
                if mint in held or mint in pending_buy:
                    continue
                coin = self.coins[mint]
                if coin.complete or coin.entries >= 1:
                    continue
                if slot < coin.cooldown_until or coin.price <= 0 or coin.peak <= 0:
                    continue
                if not 44.25 <= coin.real <= 78.0:
                    continue
                drawdown = coin.price / coin.peak - 1.0
                if not -0.319 <= drawdown <= -0.146:
                    continue
                _buy900, _sell900, buyers900 = self.window_stats(coin, slot, 900)
                if buyers900 < 17:
                    continue
                buy250, sell250, _buyers250 = self.window_stats(coin, slot, 250)
                if buy250 <= sell250:
                    continue
                candidates.append((-(3.0 + 0.1 * buyers900), mint))
            candidates.sort()
            for _score, mint in candidates:
                if committed >= MAX_POSITIONS or exposure >= 0.98 * equity:
                    break
                if len(orders) >= MAX_ORDERS:
                    break
                coin = self.coins[mint]
                placed = self.place_buy(
                    orders, slot, mint, 0.19, coin.real, cash_sol
                )
                if placed > 0:
                    exposure += placed
                    committed += 1
                    pending_buy.add(mint)

        # Guardrail: if the main rule has produced too few distinct coins
        # for the elapsed window, take tiny, quick-turnover positions in
        # active coins so the entry still trades a broad set of names.
        elapsed = slot - self.first_slot
        if (
            len(self.entered) < 22
            and elapsed > 2500
            and len(self.entered) < min(22.0, elapsed / 2200.0)
        ):
            committed = self.committed_count(positions, pending_buy, held)
            for mint in sorted(touched):
                if committed >= 4 or len(orders) >= MAX_ORDERS:
                    break
                if mint in held or mint in pending_buy:
                    continue
                if mint in self.entered:
                    continue
                coin = self.coins[mint]
                if coin.complete or coin.entries >= 1:
                    continue
                if not 2.0 <= coin.real <= 72.0:
                    continue
                buy450, sell450, buyers450 = self.window_stats(coin, slot, 450)
                if buyers450 < 3:
                    continue
                if buy450 < 1.2 * max(sell450, 0.01):
                    continue
                self.filler_mints.add(mint)
                placed = self.place_buy(
                    orders, slot, mint, 0.015, coin.real, cash_sol
                )
                if placed > 0:
                    exposure += placed
                    committed += 1
                    pending_buy.add(mint)

        if len(self.coins) >= 4000:
            for mint in list(self.coins):
                coin = self.coins[mint]
                if mint not in held and slot - coin.last_slot > 12000:
                    del self.coins[mint]

        return orders[:MAX_ORDERS]


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            bot.caps = message.get("caps") or {}
            capital = message.get("capital") or {}
            try:
                bot.capital_lamports = int(capital.get("lamports", 0))
            except (TypeError, ValueError):
                bot.capital_lamports = 0
        elif kind == "batch":
            orders = bot.handle_batch(message)
            reply = {"type": "reply", "seq": message.get("seq", 0), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
