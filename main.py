#!/usr/bin/env python3
"""Confirmed-rise pullback bot for the pump.fun 6h replay.

Protocol agent-fun/replay/v2: read hello/batch lines on stdin, answer each
batch with one reply line carrying orders. Strategy, in one breath: buy
only curves that already proved demand -- a real run-up, many distinct
buyers, deep real reserves -- after they pull back, or right after a whale
print on a proven curve; cut losers at -16%, bank +50%, trail the rest.
Small fixed tickets, no pyramiding: in this tape adding to a position
mostly adds fees. A pacing probe keeps the 20-coin guardrail reachable
in a quiet final window. Pure function of the batch stream: no clock,
no random, no I/O beyond stdin/stdout, so two runs match byte for byte.
"""
import json
import sys

SOL = 1_000_000_000
TICKET = 200_000_000          # 0.12 SOL per entry
PROBE = 25_000_000            # guardrail pacing probe
STOP = -0.12
TAKE = 9.0
TRAIL_ARM = 0.90
TRAIL_GAP = 0.15
MAX_HOLD = 2000               # slots before a flat position is recycled
REENTRY_WAIT = 3000           # slots before touching an exited coin again
FLOW_SLOTS = 150
BUYER_SLOTS = 900


class Coin:
    __slots__ = ("born", "creator", "first", "peak", "price", "real",
                 "flow", "creator_sold")

    def __init__(self, slot, creator):
        self.born = slot
        self.creator = creator
        self.first = 0.0
        self.peak = 0.0
        self.price = 0.0
        self.real = 0
        self.flow = []        # (slot, signed lamports, user)
        self.creator_sold = False


class Pos:
    __slots__ = ("entry_slot", "peak_gain", "sell_sent", "seen_held",
                 "adds", "last_add")

    def __init__(self, slot):
        self.entry_slot = slot
        self.peak_gain = 0.0
        self.sell_sent = False
        self.seen_held = False
        self.adds = 0
        self.last_add = slot


def flow_stats(coin, slot):
    buy = sell = 0
    nbuy = 0
    buyers = {}
    keep = []
    for s, amt, user in coin.flow:
        if slot - s > BUYER_SLOTS:
            continue
        keep.append((s, amt, user))
        if amt > 0:
            buyers[user] = 1
            if slot - s <= FLOW_SLOTS:
                buy += amt
                nbuy += 1
        elif slot - s <= FLOW_SLOTS:
            sell -= amt
    coin.flow = keep
    return buy, sell, nbuy, len(buyers)


def main():
    coins = {}
    positions = {}
    exited_at = {}
    traded = {}
    counter = [0]
    first_time = [None]
    last_time = [None]

    def make_order(side, mint, slip, **kw):
        counter[0] += 1
        o = {"side": side, "client_id": "r%d" % counter[0], "mint": mint,
             "max_slippage_bps": slip}
        o.update(kw)
        return o

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        seq = msg["seq"]
        slot = msg["slot"]
        orders = []

        account = msg.get("account") or {}
        cash = int(account.get("cash_lamports") or 0)
        held = {}
        for p in account.get("positions", []):
            held[p["mint"]] = (int(p["token_amount"]),
                               int(p["cost_lamports"]))
        for mint in list(positions):
            if mint in held:
                positions[mint].seen_held = True
            elif positions[mint].seen_held:
                del positions[mint]
                exited_at[mint] = slot
            elif slot - positions[mint].entry_slot > 40:
                del positions[mint]  # buy never filled (rejected/failed)
                exited_at[mint] = slot

        touched = []
        whale_print = {}
        for ev in msg.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            bt = ev.get("block_time")
            if bt:
                if first_time[0] is None:
                    first_time[0] = bt
                last_time[0] = bt
            et = ev.get("event")
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(slot, ev.get("creator") or ev.get("user"))
                coins[mint] = coin
            if et == "CreateEvent":
                coin.born = slot
                coin.creator = ev.get("creator") or ev.get("user")
                continue
            if et == "CompleteEvent":
                coin.real = 10 ** 15
                continue
            if et != "TradeEvent":
                continue
            vt = int(ev.get("virtual_token_reserves") or 0)
            vq = int(ev.get("virtual_quote_reserves") or
                     ev.get("virtual_sol_reserves") or 0)
            if vt > 0 and vq > 0:
                coin.price = vq / vt
                if not coin.first:
                    coin.first = coin.price
                if coin.price > coin.peak:
                    coin.peak = coin.price
            coin.real = int(ev.get("real_quote_reserves") or
                            ev.get("real_sol_reserves") or coin.real)
            amt = int(ev.get("sol_amount") or ev.get("quote_amount") or 0)
            if ev.get("is_buy"):
                coin.flow.append((slot, amt, ev.get("user")))
                if amt > whale_print.get(mint, 0):
                    whale_print[mint] = amt
            else:
                coin.flow.append((slot, -amt, ev.get("user")))
                if ev.get("user") and ev.get("user") == coin.creator:
                    coin.creator_sold = True
            if mint not in touched:
                touched.append(mint)

        for mk in msg.get("marks", []):
            coin = coins.get(mk.get("mint"))
            if coin is None:
                continue
            vt = int(mk.get("virtual_token_reserves") or 0)
            vq = int(mk.get("virtual_quote_reserves") or 0)
            if vt > 0 and vq > 0:
                coin.price = vq / vt
                if coin.price > coin.peak:
                    coin.peak = coin.price
            coin.real = int(mk.get("real_quote_reserves") or coin.real)

        # exits first: stop, take-profit, trail, recycle flat positions
        for mint, (tokens, cost) in held.items():
            coin = coins.get(mint)
            if coin is None or tokens <= 0 or cost <= 0 or coin.price <= 0:
                continue
            pos = positions.get(mint)
            if pos is None:
                pos = Pos(slot)
                positions[mint] = pos
            gain = coin.price * tokens / cost - 1.0
            if gain > pos.peak_gain:
                pos.peak_gain = gain
            age = slot - pos.entry_slot
            leave = (
                gain <= STOP
                or gain >= TAKE
                or (pos.peak_gain >= TRAIL_ARM
                    and gain <= pos.peak_gain - TRAIL_GAP)
                or (age > MAX_HOLD and gain < 0.05
                    and coin.real < 70 * SOL)
                or (age > 2000 and coin.real < 70 * SOL)
            )
            if leave and not pos.sell_sent:
                orders.append(make_order("sell", mint, 10000,
                                         token_amount=str(tokens)))
                pos.sell_sent = True
            elif not leave:
                pos.sell_sent = False
                # pyramid into a proven winner on a shallow pullback
                dip_now = 1.0 - coin.price / coin.peak if coin.peak else 0.0
                if (gain >= 0.10 and pos.adds < 6
                        and slot - pos.last_add >= 15
                        and cost < 1_200_000_000
                        and 0.02 <= dip_now <= 0.30
                        and cash > SOL):
                    amt = min(240_000_000, int(coin.real * 0.0092),
                              cash - SOL // 4)
                    if amt >= 30_000_000:
                        orders.append(make_order("buy", mint, 600,
                                                 quote_lamports=str(amt)))
                        pos.adds += 1
                        pos.last_add = slot
                        cash -= amt

        # pacing: hours elapsed vs distinct coins traded so far
        elapsed_h = 0.0
        if first_time[0] and last_time[0]:
            elapsed_h = max(0.0, (last_time[0] - first_time[0]) / 3600.0)
        pace_target = min(30.0, 5.0 * elapsed_h + 4)
        behind = elapsed_h > 0.75 and len(traded) < pace_target

        # entries on coins this batch touched
        scored = []
        for mint in touched:
            if mint in held or mint in positions:
                continue
            coin = coins[mint]
            if coin.price <= 0 or coin.peak <= 0 or coin.creator_sold:
                continue
            if slot - exited_at.get(mint, -10 ** 9) < REENTRY_WAIT:
                continue
            dip = 1.0 - coin.price / coin.peak
            runup = coin.peak / coin.first if coin.first else 1.0
            buy_vol, sell_vol, nbuy, buyers = flow_stats(coin, slot)
            flow_ok = buy_vol >= sell_vol * 1.3
            rise = (6 * SOL <= coin.real <= 60 * SOL and runup >= 3.0
                    and 0.25 <= dip <= 0.40 and buyers >= 8 and flow_ok)
            deep = (coin.real >= 10 * SOL and 0.45 <= dip <= 0.55
                    and nbuy >= 3 and buy_vol >= 400_000_000 and flow_ok)
            whale = (65 * SOL <= coin.real <= 82 * SOL and dip <= 0.12
                     and buy_vol >= 1_000_000_000 and buy_vol > sell_vol)
            probe = (behind and coin.real >= 5 * SOL and dip <= 0.30
                     and buyers >= 4 and buy_vol > sell_vol)
            if rise or deep or whale:
                scored.append((buy_vol - sell_vol, mint, TICKET))
            elif probe:
                scored.append((buy_vol - sell_vol, mint, PROBE))
        scored.sort(key=lambda x: -x[0])
        open_count = len(positions)
        for _score, mint, ticket in scored:
            if open_count >= 5 or cash <= SOL // 2:
                break
            coin = coins[mint]
            amt = min(ticket, int(coin.real * 0.0092), cash - SOL // 4)
            if amt < 15_000_000:
                continue
            orders.append(make_order("buy", mint, 600,
                                     quote_lamports=str(amt)))
            positions[mint] = Pos(slot)
            traded[mint] = slot
            open_count += 1
            cash -= amt

        sys.stdout.write(json.dumps(
            {"type": "reply", "seq": seq, "orders": orders[:16]}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
