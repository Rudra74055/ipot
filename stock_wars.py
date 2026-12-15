import copy
import random
import secrets
import time

from flask import Blueprint, jsonify, request

SW_BLUEPRINT = Blueprint("stock_wars", __name__, url_prefix="/api/sw")

# Will be wired from app.py on registration
_deps = {}


def init_stock_wars(find_room, save_room, create_room, delete_room, lock, fail, lobby_timeout):
    _deps.update(
        find_room=find_room,
        save_room=save_room,
        create_room=create_room,
        delete_room=delete_room,
        lock=lock,
        fail=fail,
        lobby_timeout=lobby_timeout,
    )


# ---------- configurable game constants ----------

DEFAULT_COMPANIES = {
    "A": {
        "id": "A",
        "name": "TechNova",
        "icon": "💻",
        "sector": "AI & Cloud",
        "info": "Enterprise cloud infrastructure and neural compute chips.",
    },
    "B": {
        "id": "B",
        "name": "MediCore",
        "icon": "🧬",
        "sector": "Biotech",
        "info": "Precision diagnostics and next-gen gene therapy.",
    },
    "C": {
        "id": "C",
        "name": "GreenVolt",
        "icon": "⚡",
        "sector": "Clean Energy",
        "info": "Utility-scale battery storage and solar microgrids.",
    },
    "D": {
        "id": "D",
        "name": "AutoMax",
        "icon": "🚘",
        "sector": "EV & Mobility",
        "info": "Autonomous electric fleet and smart transit systems.",
    },
}

CLUE_POOL = {
    "A": {
        "pos": [
            "Hyperscale server rack orders for neural compute clusters are surging across enterprise buyers.",
            "Cloud data-center contracts are quietly beating quarterly forecasts.",
        ],
        "neg": [
            "Chip fabrication delays are slowing next-gen cloud server rollouts.",
            "Enterprise software license renewals are facing steep pricing pushback.",
        ],
    },
    "B": {
        "pos": [
            "Phase-III clinical biomarkers are trending strongly ahead of regulatory review.",
            "Hospital diagnostic labs are expanding long-term molecular testing deals.",
        ],
        "neg": [
            "Specialized lab reagent shortages may squeeze therapy manufacturing margins.",
            "Regulatory safety questions are delaying a key clinical approval timeline.",
        ],
    },
    "C": {
        "pos": [
            "Grid-scale battery storage subsidies are accelerating national utility orders.",
            "Solar microgrid installations hit record quarterly capacity.",
        ],
        "neg": [
            "Raw lithium cell tariffs are raising costs for clean-power hardware makers.",
            "Grid interconnection backlogs are delaying renewable project payouts.",
        ],
    },
    "D": {
        "pos": [
            "Autonomous urban transit permits are opening major commercial fleet routes.",
            "Next-generation EV drivetrain efficiency beat industry benchmarks.",
        ],
        "neg": [
            "Sensor calibration recalls could slow electric fleet showroom deliveries.",
            "Charging network bottlenecks are weighing on commercial EV adoption.",
        ],
    },
}

DEFAULT_CONFIG = {
    "startingCash": 10000,
    "ipoPrice": 100,
    "ipoAllocation": 100,
    "powerPct": 0.15,
    "demandMaxPct": 0.12,
    "roundMaxMovePct": 0.35,
    "minPrice": 1,
}

STARTING_CASH = 10000
MAX_PLAYERS = 8


# ---------- helpers ----------

def _fail(msg, status=400):
    return _deps["fail"](msg, status)


def _find(code):
    room = _deps["find_room"](code)
    if room and room.get("game") != "stock_wars":
        return None
    return room


def _player(room, pid):
    return next((p for p in room["players"] if p["id"] == pid), None)


def _auth_player(room):
    pid = request.args.get("me", type=int)
    tok = request.args.get("token")
    if pid is None or tok is None:
        data = request.get_json(silent=True) or {}
        if pid is None:
            pid = data.get("me")
        if tok is None:
            tok = data.get("token")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return None
    p = _player(room, pid)
    if not p or p.get("token") != tok:
        return None
    return p


def _net_worth(room, p):
    val = 0
    for cid, h in p["holdings"].items():
        comp = room["companies"].get(cid)
        if comp and comp["listed"]:
            val += h["shares"] * comp["price"]
    return p["cash"] + val


def _portfolio_value(room, p):
    val = 0
    for cid, h in p["holdings"].items():
        comp = room["companies"].get(cid)
        if comp and comp["listed"]:
            val += h["shares"] * comp["price"]
    return val


def _leaderboard(room):
    rows = []
    for p in room["players"]:
        pv = _portfolio_value(room, p)
        nw = p["cash"] + pv
        total_shares = sum(h["shares"] for h in p["holdings"].values())
        rows.append({
            "id": p["id"],
            "name": p["name"],
            "cash": p["cash"],
            "shares": total_shares,
            "portfolioValue": pv,
            "netWorth": nw,
            "pnl": nw - room["config"]["startingCash"],
            "connected": p.get("connected", True),
        })
    rows.sort(key=lambda r: (-r["netWorth"], -r["cash"], r["id"]))
    rank = 1
    for i, r in enumerate(rows):
        if i > 0 and r["netWorth"] < rows[i - 1]["netWorth"]:
            rank = i + 1
        r["rank"] = rank
    return rows


def _assign_private_clues(room):
    listed_or_upcoming = [cid for cid, c in room["companies"].items() if c["listed"] or cid in ("A", "B", "C")]
    if room["companies"]["D"]["listed"]:
        listed_or_upcoming = ["A", "B", "C", "D"]
    for p in room["players"]:
        cid = random.choice(listed_or_upcoming)
        polarity = random.choice(["pos", "neg"])
        text = random.choice(CLUE_POOL[cid][polarity])
        p["clues"].append({
            "round": room["round"],
            "text": text,
            "polarity": polarity,
            "_target": cid,  # stripped in view(); used only for subtle bias if desired
        })


def _pick_market_event(room):
    listed = [cid for cid, c in room["companies"].items() if c["listed"]]
    if not listed:
        return {"type": "steady", "label": "Market Steady", "detail": "Pre-market consolidation.", "deltasPct": {}}
    last_type = room.get("lastEventType")
    choices = [
        ("bullish", 18),
        ("bearish", 16),
        ("company_pos", 22),
        ("company_neg", 20),
        ("sector_growth", 14),
        ("crisis", 5 if last_type != "crisis" else 1),
        ("steady", 5),
    ]
    total_w = sum(w for _, w in choices)
    pick = random.uniform(0, total_w)
    upto = 0
    ev_type = "steady"
    for k, w in choices:
        upto += w
        if pick <= upto:
            ev_type = k
            break
    room["lastEventType"] = ev_type

    if ev_type == "bullish":
        pct = round(random.uniform(0.06, 0.12), 3)
        return {
            "type": ev_type,
            "label": "Bullish Market Rally",
            "detail": f"Broad investor optimism lifts all listed stocks (+{int(pct*100)}%).",
            "deltasPct": {cid: pct for cid in listed},
        }
    if ev_type == "bearish":
        pct = -round(random.uniform(0.06, 0.12), 3)
        return {
            "type": ev_type,
            "label": "Bearish Market Pullback",
            "detail": f"Macro caution weighs on all listed stocks ({int(pct*100)}%).",
            "deltasPct": {cid: pct for cid in listed},
        }
    cid = random.choice(listed)
    cname = room["companies"][cid]["name"]
    sector = room["companies"][cid]["sector"]
    if ev_type == "company_pos":
        pct = round(random.uniform(0.10, 0.18), 3)
        return {
            "type": ev_type,
            "label": f"{cname} Positive News",
            "detail": f"{cname} announced strong quarterly contract wins (+{int(pct*100)}%).",
            "deltasPct": {cid: pct},
        }
    if ev_type == "company_neg":
        pct = -round(random.uniform(0.10, 0.17), 3)
        return {
            "type": ev_type,
            "label": f"{cname} Negative News",
            "detail": f"{cname} missed key delivery targets ({int(pct*100)}%).",
            "deltasPct": {cid: pct},
        }
    if ev_type == "sector_growth":
        pct = round(random.uniform(0.08, 0.15), 3)
        return {
            "type": ev_type,
            "label": f"{sector} Sector Growth",
            "detail": f"Policy tailwinds boosted {sector} ({cname} +{int(pct*100)}%).",
            "deltasPct": {cid: pct},
        }
    if ev_type == "crisis":
        pct = -round(random.uniform(0.15, 0.22), 3)
        return {
            "type": ev_type,
            "label": f"{cname} Crisis",
            "detail": f"Unexpected operational setback hit {cname} ({int(pct*100)}%).",
            "deltasPct": {cid: pct},
        }
    pct = round(random.uniform(-0.02, 0.03), 3)
    return {
        "type": "steady",
        "label": "Calm Trading Session",
        "detail": "Balanced institutional flows kept prices steady.",
        "deltasPct": {c: pct for c in listed},
    }


def _set_deadline(room, seconds):
    room["phaseDeadline"] = time.time() + seconds if seconds and seconds > 0 else None


def _start_guessing(room, sub_phase_kind):
    # sub_phase_kind: "ipo" or "controller"
    room["phase"] = "guess"
    room["guessKind"] = sub_phase_kind
    room["secretNumber"] = random.randint(1, 100)
    room["guesses"] = {}
    room["eligibleGuessers"] = [p["id"] for p in room["players"]]
    room["tiedPlayers"] = []
    _set_deadline(room, room["timerSec"])


def _begin_round(room):
    r = room["round"]
    room["roundOrders"] = {}
    room["orderSeq"] = 0
    room["marketOpen"] = None
    room["controllerId"] = None
    room["ipoCompany"] = None
    room["ipoWinnerId"] = None
    room["pendingBull"] = None
    room["pendingBear"] = None
    room["bullEligible"] = []
    room["bearEligible"] = []
    room["powerDeclined"] = []
    room["roundAnnouncement"] = None

    if r in (1, 2, 3):
        cid = ("A", "B", "C")[r - 1]
        room["ipoCompany"] = cid
        room["companies"][cid]["listed"] = True
        if r == 1:
            _assign_private_clues(room)
        _start_guessing(room, "ipo")
        return

    if r == 6:
        lb = _leaderboard(room)
        room["companyDDecider"] = lb[0]["id"]
        room["phase"] = "company_d_decision"
        _set_deadline(room, room["timerSec"])
        return

    if r == 7 and room.get("companyDApproved"):
        room["ipoCompany"] = "D"
        room["companies"]["D"]["listed"] = True
        _start_guessing(room, "ipo")
        return

    # Refresh clues periodically in open-market rounds
    if r in (4, 8, 12, 16):
        _assign_private_clues(room)

    # Check Bull/Bear power eligibility before Round 4..9
    if 4 <= r <= 9 and (not room["bullUsed"] or not room["bearUsed"]):
        lb = _leaderboard(room)
        top_nw = lb[0]["netWorth"]
        low_nw = lb[-1]["netWorth"]
        if not room["bullUsed"]:
            room["bullEligible"] = [row["id"] for row in lb if row["netWorth"] == top_nw]
        if not room["bearUsed"]:
            room["bearEligible"] = [row["id"] for row in lb if row["netWorth"] == low_nw]
        if room["bullEligible"] or room["bearEligible"]:
            room["phase"] = "powers"
            _set_deadline(room, min(room["timerSec"], 30) if room["timerSec"] else 0)
            return

    _start_guessing(room, "controller")


def _resolve_guesses(room):
    guesses = room["guesses"]
    eligible = room["eligibleGuessers"]
    if not guesses:
        # Nobody submitted before timer expired -> pick random eligible player
        winner = random.choice(eligible)
        _on_guess_winner(room, winner)
        return

    target = room["secretNumber"]
    scored = [(int(pid), abs(g - target)) for pid, g in guesses.items()]
    min_dist = min(d for _, d in scored)
    tied = [pid for pid, d in scored if d == min_dist]
    if len(tied) > 1:
        room["phase"] = "tiebreak"
        room["tiedPlayers"] = tied
        room["eligibleGuessers"] = tied
        room["secretNumber"] = random.randint(1, 100)
        room["guesses"] = {}
        _set_deadline(room, room["timerSec"])
        return
    _on_guess_winner(room, tied[0])


def _on_guess_winner(room, winner_id):
    if room["guessKind"] == "ipo":
        room["ipoWinnerId"] = winner_id
        room["phase"] = "ipo_buy"
        _set_deadline(room, room["timerSec"])
    else:
        room["controllerId"] = winner_id
        room["phase"] = "controller"
        _set_deadline(room, room["timerSec"])


def _execute_all_orders(room):
    """Execute simultaneous buy/sell orders safely on the server."""
    orders_map = room.get("roundOrders", {})
    # 1) Process all SELL orders first so sold shares return to market supply and cash increases
    bought_counts = {cid: 0 for cid in room["companies"]}
    sold_counts = {cid: 0 for cid in room["companies"]}
    executed_log = []

    for pid_str, entry in orders_map.items():
        pid = int(pid_str)
        p = _player(room, pid)
        if not p:
            continue
        for cid, qty in entry["orders"].items():
            if qty >= 0:
                continue
            comp = room["companies"].get(cid)
            if not comp or not comp["listed"]:
                continue
            h = p["holdings"].get(cid)
            if not h or h["shares"] <= 0:
                continue
            sell_qty = min(abs(qty), h["shares"])
            if sell_qty <= 0:
                continue
            proceeds = sell_qty * comp["price"]
            avg_cost = h["totalCost"] / h["shares"]
            h["shares"] -= sell_qty
            h["totalCost"] = max(0.0, h["totalCost"] - avg_cost * sell_qty)
            if h["shares"] == 0:
                del p["holdings"][cid]
            p["cash"] += proceeds
            comp["availableShares"] += sell_qty
            sold_counts[cid] += sell_qty
            executed_log.append(f"{p['name']} sold {sell_qty} {comp['name']} @ ₹{comp['price']}")

    # 2) Process BUY orders in submission sequence order (preventing oversupply / overspend)
    sorted_entries = sorted(orders_map.items(), key=lambda kv: kv[1].get("seq", 0))
    for pid_str, entry in sorted_entries:
        pid = int(pid_str)
        p = _player(room, pid)
        if not p:
            continue
        for cid, qty in entry["orders"].items():
            if qty <= 0:
                continue
            comp = room["companies"].get(cid)
            if not comp or not comp["listed"] or comp["availableShares"] <= 0:
                continue
            affordable = p["cash"] // comp["price"]
            buy_qty = min(qty, comp["availableShares"], affordable)
            if buy_qty <= 0:
                continue
            cost = buy_qty * comp["price"]
            p["cash"] -= cost
            comp["availableShares"] -= buy_qty
            h = p["holdings"].setdefault(cid, {"shares": 0, "totalCost": 0.0})
            h["shares"] += buy_qty
            h["totalCost"] += cost
            bought_counts[cid] += buy_qty
            executed_log.append(f"{p['name']} bought {buy_qty} {comp['name']} @ ₹{comp['price']}")

    return bought_counts, sold_counts, executed_log


def _finish_round(room, extra_note=None, bought_counts=None, sold_counts=None, executed_log=None):
    bought_counts = bought_counts or {cid: 0 for cid in room["companies"]}
    sold_counts = sold_counts or {cid: 0 for cid in room["companies"]}
    executed_log = executed_log or []
    cfg = room["config"]

    # Skip market events during IPOs (Rounds 1-3, and Round 7 if D IPO), OR apply light market event only in market rounds?
    # Apply computer market event + Bull/Bear + player demand in open-market rounds (and Round 6 after decision)
    is_ipo_round = room["round"] in (1, 2, 3) or (room["round"] == 7 and room.get("companyDApproved"))
    event = None if is_ipo_round else _pick_market_event(room)

    bull_by = room.get("pendingBull")
    bear_by = room.get("pendingBear")
    power_pct = 0.0
    if bull_by is not None:
        power_pct += cfg["powerPct"]
    if bear_by is not None:
        power_pct -= cfg["powerPct"]

    price_changes = []
    for cid in ("A", "B", "C", "D"):
        comp = room["companies"][cid]
        if not comp["listed"]:
            continue
        prev_p = comp["price"]
        ev_pct = event["deltasPct"].get(cid, 0.0) if event else 0.0
        net_demand = bought_counts.get(cid, 0) - sold_counts.get(cid, 0)
        denom = max(10.0, comp["totalShares"] * 0.25)
        dem_pct = max(-cfg["demandMaxPct"], min(cfg["demandMaxPct"], (net_demand / denom) * 0.08))

        ev_delta = round(prev_p * ev_pct)
        pw_delta = round(prev_p * power_pct)
        dem_delta = round(prev_p * dem_pct)
        total_delta = ev_delta + pw_delta + dem_delta
        max_move = max(5, round(prev_p * cfg["roundMaxMovePct"]))
        total_delta = max(-max_move, min(max_move, total_delta))
        new_p = max(cfg["minPrice"], prev_p + total_delta)

        comp["prevPrice"] = prev_p
        comp["price"] = new_p
        comp["history"].append(new_p)

        reasons = []
        if ev_delta != 0 and event:
            reasons.append(f"{event['label']} ({'+' if ev_delta > 0 else ''}₹{ev_delta})")
        if pw_delta != 0:
            reasons.append(f"Bull/Bear Power ({'+' if pw_delta > 0 else ''}₹{pw_delta})")
        elif bull_by is not None and bear_by is not None:
            reasons.append("Bull (+15%) & Bear (-15%) offset (₹0)")
        if dem_delta != 0:
            reasons.append(f"Player Demand net {net_demand:+d} ({'+' if dem_delta > 0 else ''}₹{dem_delta})")
        if not reasons:
            reasons.append("No price change")

        price_changes.append({
            "id": cid,
            "name": comp["name"],
            "icon": comp["icon"],
            "prevPrice": prev_p,
            "newPrice": new_p,
            "delta": new_p - prev_p,
            "reasons": reasons,
        })

    bull_name = _player(room, bull_by)["name"] if bull_by is not None and _player(room, bull_by) else None
    bear_name = _player(room, bear_by)["name"] if bear_by is not None and _player(room, bear_by) else None

    summary = {
        "round": room["round"],
        "secretNumber": room.get("secretNumber"),
        "guesses": {str(k): v for k, v in room.get("guesses", {}).items()},
        "ipoCompany": room.get("ipoCompany"),
        "ipoWinnerId": room.get("ipoWinnerId"),
        "controllerId": room.get("controllerId"),
        "marketOpen": room.get("marketOpen"),
        "event": event,
        "bullRevealed": bull_name,
        "bearRevealed": bear_name,
        "executedOrders": executed_log,
        "priceChanges": price_changes,
        "note": extra_note,
    }
    room["lastSummary"] = summary
    room["historyLog"].append(summary)

    if room["round"] >= room["roundsTotal"]:
        room["phase"] = "ended"
        _set_deadline(room, 0)
    else:
        room["phase"] = "round_result"
        room["roundAck"] = []
        _set_deadline(room, 0)


BOT_NAMES = ("Prowler-Bot", "Ghost-Bot", "Viper-Bot")


def _bot_build_orders(room, bot):
    """Build valid, clue-aware simultaneous buy/sell orders for a bot."""
    orders = {}
    cash = bot["cash"]
    clue_bias = {}
    for cl in bot.get("clues", [])[-2:]:
        t = cl.get("_target")
        if t:
            clue_bias[t] = 1 if cl.get("polarity") == "pos" else -1
    listed = [c for c in room["companies"].values() if c["listed"]]
    random.shuffle(listed)
    for comp in listed:
        cid = comp["id"]
        owned = bot["holdings"].get(cid, {}).get("shares", 0)
        bias = clue_bias.get(cid, 0)
        if owned > 0 and (bias < 0 or (comp["price"] > comp["prevPrice"] * 1.12 and random.random() < 0.45)):
            sell_q = max(1, min(owned, owned // 2 or 1))
            orders[cid] = -sell_q
            cash += sell_q * comp["price"]
        elif comp["availableShares"] > 0 and cash >= comp["price"]:
            want_prob = 0.78 if bias > 0 else (0.35 if bias < 0 else 0.55)
            if random.random() < want_prob:
                max_q = min(comp["availableShares"], cash // comp["price"], 10 if bias > 0 else 6)
                if max_q >= 1:
                    buy_q = random.randint(1, max_q)
                    orders[cid] = buy_q
                    cash -= buy_q * comp["price"]
    return orders


def _run_bots(room):
    if not room.get("vsBot"):
        return
    bots = {p["id"]: p for p in room["players"] if p.get("bot")}
    if not bots:
        return
    for _ in range(16):
        ph = room["phase"]
        if ph == "powers":
            changed = False
            for bid in list(room.get("bullEligible", [])):
                if bid in bots and not room["bullUsed"] and bid not in room["powerDeclined"]:
                    changed = True
                    if room["round"] >= 6 and random.random() < 0.4:
                        room["bullUsed"] = True
                        room["pendingBull"] = bid
                        room["bullEligible"] = []
                    else:
                        room["powerDeclined"].append(bid)
            for bid in list(room.get("bearEligible", [])):
                if bid in bots and not room["bearUsed"] and bid not in room["powerDeclined"]:
                    changed = True
                    if room["round"] >= 5 and random.random() < 0.45:
                        room["bearUsed"] = True
                        room["pendingBear"] = bid
                        room["bearEligible"] = []
                    else:
                        room["powerDeclined"].append(bid)
            bull_pending = bool(room.get("bullEligible")) and not room["bullUsed"] and any(
                eid not in room["powerDeclined"] for eid in room["bullEligible"]
            )
            bear_pending = bool(room.get("bearEligible")) and not room["bearUsed"] and any(
                eid not in room["powerDeclined"] for eid in room["bearEligible"]
            )
            if not bull_pending and not bear_pending:
                _start_guessing(room, "controller")
                continue
            if not changed:
                break
        elif ph in ("guess", "tiebreak"):
            submitted = False
            for bid in room["eligibleGuessers"]:
                if bid in bots and str(bid) not in room["guesses"]:
                    room["guesses"][str(bid)] = random.randint(1, 100)
                    submitted = True
            if len(room["guesses"]) >= len(room["eligibleGuessers"]):
                _resolve_guesses(room)
                continue
            if not submitted:
                break
        elif ph == "ipo_buy":
            wid = room.get("ipoWinnerId")
            if wid in bots:
                bot = bots[wid]
                cid = room["ipoCompany"]
                comp = room["companies"][cid]
                max_b = min(comp["availableShares"], bot["cash"] // comp["price"])
                qty = random.randint(min(5, max_b), min(25, max_b)) if max_b > 0 else 0
                if qty > 0:
                    cost = qty * comp["price"]
                    bot["cash"] -= cost
                    comp["availableShares"] -= qty
                    h = bot["holdings"].setdefault(cid, {"shares": 0, "totalCost": 0.0})
                    h["shares"] += qty
                    h["totalCost"] += cost
                note = f"{bot['name']} won the {comp['name']} IPO and bought {qty} shares @ ₹{comp['price']}. Remaining {comp['availableShares']} shares are now open to the market."
                _finish_round(room, extra_note=note, executed_log=[f"{bot['name']} bought {qty} {comp['name']} IPO shares @ ₹{comp['price']}"] if qty else [])
            break
        elif ph == "controller":
            cid = room.get("controllerId")
            if cid in bots:
                bot = bots[cid]
                if random.random() < 0.8:
                    room["marketOpen"] = True
                    room["roundAnnouncement"] = f"Market Controller {bot['name']} OPENED the market!"
                    room["phase"] = "trading"
                    _set_deadline(room, room["timerSec"])
                    continue
                else:
                    room["marketOpen"] = False
                    room["roundAnnouncement"] = f"Market Controller {bot['name']} CLOSED the market!"
                    _finish_round(room, extra_note=f"{bot['name']} closed the market — trading skipped this round.")
            break
        elif ph == "trading":
            submitted = False
            for bid, bot in bots.items():
                if str(bid) not in room["roundOrders"]:
                    room["orderSeq"] += 1
                    room["roundOrders"][str(bid)] = {"orders": _bot_build_orders(room, bot), "seq": room["orderSeq"]}
                    submitted = True
            if len(room["roundOrders"]) >= len(room["players"]):
                bought, sold, elog = _execute_all_orders(room)
                _finish_round(room, bought_counts=bought, sold_counts=sold, executed_log=elog)
            if not submitted:
                break
        elif ph == "company_d_decision":
            did = room.get("companyDDecider")
            if did in bots:
                bot = bots[did]
                approved = random.random() < 0.72
                room["companyDApproved"] = approved
                cname = room["companies"]["D"]["name"]
                note = (
                    f"{bot['name']} APPROVED the {cname} (Company D) IPO! Round 7 will auction {cname}."
                    if approved
                    else f"{bot['name']} REJECTED the {cname} (Company D) IPO. {cname} will not be listed."
                )
                _finish_round(room, extra_note=note)
            break
        else:
            break


def _advance_if_timed_out(room):
    deadline = room.get("phaseDeadline")
    if not deadline or time.time() < deadline:
        return False
    phase = room["phase"]
    if phase in ("guess", "tiebreak"):
        _resolve_guesses(room)
    elif phase == "powers":
        _start_guessing(room, "controller")
    elif phase == "ipo_buy":
        cid = room["ipoCompany"]
        comp = room["companies"][cid]
        winner = _player(room, room["ipoWinnerId"])
        wname = winner["name"] if winner else "Winner"
        _finish_round(room, extra_note=f"{wname} timed out — 0 {comp['name']} IPO shares bought; {comp['availableShares']} released to market.")
    elif phase == "controller":
        room["marketOpen"] = True
        room["roundAnnouncement"] = "Controller timed out — Market defaulted to OPEN."
        room["phase"] = "trading"
        _set_deadline(room, room["timerSec"])
    elif phase == "trading":
        bought, sold, elog = _execute_all_orders(room)
        _finish_round(room, bought_counts=bought, sold_counts=sold, executed_log=elog)
    elif phase == "company_d_decision":
        room["companyDApproved"] = False
        _finish_round(room, extra_note="Company D IPO decision timed out — AutoMax (D) was REJECTED.")
    else:
        return False
    _run_bots(room)
    room["updated"] = time.time()
    return True


def _view(room, me_p):
    now = time.time()
    me = me_p["id"]
    phase = room["phase"]
    reveal_guesses = phase in ("ipo_buy", "controller", "trading", "round_result", "ended")
    companies_view = []
    for cid in ("A", "B", "C", "D"):
        c = room["companies"][cid]
        companies_view.append({
            "id": c["id"],
            "name": c["name"],
            "icon": c["icon"],
            "sector": c["sector"],
            "info": c["info"],
            "listed": c["listed"],
            "price": c["price"],
            "prevPrice": c["prevPrice"],
            "delta": c["price"] - c["prevPrice"],
            "totalShares": c["totalShares"],
            "availableShares": c["availableShares"],
            "heldShares": c["totalShares"] - c["availableShares"],
            "history": c["history"],
        })

    # Build private portfolio breakdown for current player
    my_portfolio = []
    for cid, h in me_p["holdings"].items():
        c = room["companies"][cid]
        avg_p = round(h["totalCost"] / h["shares"], 2) if h["shares"] > 0 else 0
        mv = h["shares"] * c["price"]
        pnl = round(mv - h["totalCost"], 2)
        my_portfolio.append({
            "id": cid,
            "name": c["name"],
            "icon": c["icon"],
            "shares": h["shares"],
            "avgPrice": avg_p,
            "price": c["price"],
            "marketValue": mv,
            "pnl": pnl,
        })

    # Private Bull/Bear prompt ONLY for eligible players during 'powers' phase
    my_power_prompt = None
    if phase == "powers" and me not in room.get("powerDeclined", []):
        if me in room.get("bullEligible", []) and not room["bullUsed"]:
            my_power_prompt = "bull"
        elif me in room.get("bearEligible", []) and not room["bearUsed"]:
            my_power_prompt = "bear"

    players_public = [
        {
            "id": p["id"],
            "name": p["name"],
            "ready": p.get("ready", False),
            "connected": p.get("connected", True),
            "isHost": p["id"] == 0,
            "bot": p.get("bot", False),
        }
        for p in room["players"]
    ]

    return {
        "code": room["code"],
        "vsBot": room.get("vsBot", False),
        "phase": phase,
        "round": room["round"],
        "roundsTotal": room["roundsTotal"],
        "timerSec": room["timerSec"],
        "timeLeft": max(0.0, room["phaseDeadline"] - now) if room.get("phaseDeadline") else None,
        "players": players_public,
        "me": {
            "id": me,
            "name": me_p["name"],
            "cash": me_p["cash"],
            "portfolioValue": _portfolio_value(room, me_p),
            "netWorth": _net_worth(room, me_p),
            "holdings": me_p["holdings"],
            "portfolio": my_portfolio,
            "clues": [{"round": cl["round"], "text": cl["text"], "polarity": cl["polarity"]} for cl in me_p.get("clues", [])],
            "hasGuessed": str(me) in room.get("guesses", {}),
            "myGuess": room.get("guesses", {}).get(str(me)),
            "hasOrdered": str(me) in room.get("roundOrders", {}),
            "powerPrompt": my_power_prompt,
        },
        "companies": companies_view,
        "leaderboard": _leaderboard(room),
        "guessKind": room.get("guessKind"),
        "eligibleGuessers": room.get("eligibleGuessers", []),
        "tiedPlayers": room.get("tiedPlayers", []),
        "guessedIds": [int(k) for k in room.get("guesses", {}).keys()],
        "revealedGuesses": ({str(k): v for k, v in room.get("guesses", {}).items()} if reveal_guesses else None),
        "secretNumber": room.get("secretNumber") if reveal_guesses else None,
        "ipoCompany": room.get("ipoCompany"),
        "ipoWinnerId": room.get("ipoWinnerId"),
        "controllerId": room.get("controllerId"),
        "marketOpen": room.get("marketOpen"),
        "roundAnnouncement": room.get("roundAnnouncement"),
        "orderedIds": [int(k) for k in room.get("roundOrders", {}).keys()],
        "companyDDecider": room.get("companyDDecider"),
        "companyDApproved": room.get("companyDApproved"),
        "bullUsed": room.get("bullUsed", False),
        "bearUsed": room.get("bearUsed", False),
        "lastSummary": room.get("lastSummary"),
        "historyLog": room.get("historyLog", []) if phase in ("round_result", "ended") else [],
    }


# ---------- routes ----------

@SW_BLUEPRINT.post("/create")
def sw_create():
    data = request.get_json(silent=True) or {}
    rounds = data.get("rounds", 12)
    timer = data.get("timer", 45)
    alloc = data.get("allocation", 100)
    custom_names = data.get("companyNames") or {}
    if not isinstance(rounds, int) or isinstance(rounds, bool) or not (10 <= rounds <= 20):
        return _fail("Choose between 10 and 20 rounds.")
    if timer not in (0, 30, 45, 60, 90):
        return _fail("Choose a valid timer.")
    if not isinstance(alloc, int) or isinstance(alloc, bool) or not (20 <= alloc <= 1000):
        return _fail("IPO share allocation must be between 20 and 1000.")

    vs_bot = bool(data.get("vsBot", False))
    bot_count = data.get("botCount", 1) if vs_bot else 0
    if vs_bot and bot_count not in (1, 3):
        bot_count = 1
    name = (data.get("name") or "Host").strip()[:16] or "Host"
    token = secrets.token_urlsafe(12)
    companies = {}
    for cid, base in DEFAULT_COMPANIES.items():
        cname = (custom_names.get(cid) or base["name"]).strip()[:18] or base["name"]
        companies[cid] = {
            "id": cid,
            "name": cname,
            "icon": base["icon"],
            "sector": base["sector"],
            "info": base["info"],
            "listed": False,
            "price": DEFAULT_CONFIG["ipoPrice"],
            "prevPrice": DEFAULT_CONFIG["ipoPrice"],
            "totalShares": alloc,
            "availableShares": alloc,
            "history": [DEFAULT_CONFIG["ipoPrice"]],
        }

    with _deps["lock"]:
        def build(code):
            now = time.time()
            players = [{
                "id": 0,
                "name": name,
                "token": token,
                "ready": True,
                "connected": True,
                "lastSeen": now,
                "cash": DEFAULT_CONFIG["startingCash"],
                "holdings": {},
                "clues": [],
            }]
            for bi in range(bot_count):
                players.append({
                    "id": bi + 1,
                    "name": BOT_NAMES[bi],
                    "token": f"bot-{bi + 1}",
                    "ready": True,
                    "connected": True,
                    "lastSeen": now,
                    "bot": True,
                    "cash": DEFAULT_CONFIG["startingCash"],
                    "holdings": {},
                    "clues": [],
                })
            r = {
                "game": "stock_wars",
                "code": code,
                "vsBot": vs_bot,
                "phase": "lobby",
                "round": 0,
                "roundsTotal": rounds,
                "timerSec": timer,
                "config": copy.deepcopy(DEFAULT_CONFIG),
                "companies": companies,
                "players": players,
                "nextPid": 1 + bot_count,
                "bullUsed": False,
                "bearUsed": False,
                "pendingBull": None,
                "pendingBear": None,
                "bullEligible": [],
                "bearEligible": [],
                "powerDeclined": [],
                "companyDApproved": None,
                "companyDDecider": None,
                "guesses": {},
                "roundOrders": {},
                "orderSeq": 0,
                "historyLog": [],
                "lastSummary": None,
                "updated": now,
            }
            if vs_bot:
                r["round"] = 1
                _begin_round(r)
                _run_bots(r)
            return r
        room = _deps["create_room"](build)
    return jsonify(code=room["code"], me=0, token=token)


@SW_BLUEPRINT.post("/join")
def sw_join():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").upper().strip()
    name = (data.get("name") or "").strip()[:16]
    reconnect_tok = data.get("token")
    with _deps["lock"]:
        room = _find(code)
        if not room:
            return _fail("Stock Wars room not found.", 404)
        # Reconnect check by token
        if reconnect_tok:
            existing = next((p for p in room["players"] if p["token"] == reconnect_tok), None)
            if existing:
                existing["connected"] = True
                existing["lastSeen"] = time.time()
                _deps["save_room"](room)
                return jsonify(code=room["code"], me=existing["id"], token=existing["token"])
        if room["phase"] != "lobby":
            return _fail("This game has already started. Only existing players can reconnect.")
        now = time.time()
        # Prune stale disconnected lobby players (except host)
        room["players"] = [
            p for p in room["players"]
            if p["id"] == 0 or now - p.get("lastSeen", room["updated"]) <= _deps["lobby_timeout"]
        ]
        if len(room["players"]) >= MAX_PLAYERS:
            return _fail("Room is full (max 8 players).")
        if not name:
            name = f"Player {len(room['players']) + 1}"
        if any(p["name"].lower() == name.lower() for p in room["players"]):
            return _fail("That display name is already taken in this room.")
        pid = room["nextPid"]
        room["nextPid"] += 1
        token = secrets.token_urlsafe(12)
        room["players"].append({
            "id": pid,
            "name": name,
            "token": token,
            "ready": False,
            "connected": True,
            "lastSeen": now,
            "cash": room["config"]["startingCash"],
            "holdings": {},
            "clues": [],
        })
        room["updated"] = now
        _deps["save_room"](room)
        return jsonify(code=room["code"], me=pid, token=token)


@SW_BLUEPRINT.post("/ready")
def sw_ready():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if room["phase"] != "lobby":
            return _fail("Game already started.")
        p["ready"] = not p.get("ready", False)
        p["lastSeen"] = time.time()
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/start")
def sw_start():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p or p["id"] != 0:
            return _fail("Only the host can start the game.", 403)
        if room["phase"] != "lobby":
            return _fail("Game already started.")
        if len(room["players"]) < 2:
            return _fail("Need at least 2 players to start.")
        if not all(pl.get("ready", True) for pl in room["players"]):
            return _fail("All players must be ready before starting.")
        room["round"] = 1
        _begin_round(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.get("/state")
def sw_state():
    with _deps["lock"]:
        room = _find(request.args.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        if room.get("closedReason"):
            return _fail(room["closedReason"], 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        now = time.time()
        dirty = False
        if not p.get("connected", True):
            p["connected"] = True
            dirty = True
        hb_interval = 6 if room["phase"] == "lobby" else 10
        if now - p.get("lastSeen", 0) >= hb_interval:
            p["lastSeen"] = now
            dirty = True
        if room["phase"] == "lobby":
            before = len(room["players"])
            room["players"] = [
                pl for pl in room["players"]
                if pl["id"] == 0 or now - pl.get("lastSeen", room["updated"]) <= _deps["lobby_timeout"]
            ]
            if len(room["players"]) != before:
                dirty = True
        else:
            # Mark disconnected if silent >20s during active game (never remove mid-game so they can reconnect)
            for pl in room["players"]:
                was = pl.get("connected", True)
                curr = (now - pl.get("lastSeen", now)) <= 20
                if was != curr:
                    pl["connected"] = curr
                    dirty = True
        if _advance_if_timed_out(room):
            dirty = True
        if dirty:
            _deps["save_room"](room)
        return jsonify(_view(room, p))


@SW_BLUEPRINT.post("/power")
def sw_power():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if room["phase"] != "powers":
            return _fail("No power decision active.")
        if room["round"] > 9:
            return _fail("Bull/Bear powers cannot be activated after Round 9.")
        choice = data.get("choice")  # "execute" or "save"
        power = data.get("power")    # "bull" or "bear"
        if choice not in ("execute", "save"):
            return _fail("Invalid power choice.")
        pid = p["id"]
        if power == "bull":
            if pid not in room.get("bullEligible", []) or room["bullUsed"]:
                return _fail("You are not eligible for Bull Market.")
            if choice == "execute":
                room["bullUsed"] = True
                room["pendingBull"] = pid
                room["bullEligible"] = []
            else:
                room["powerDeclined"].append(pid)
        elif power == "bear":
            if pid not in room.get("bearEligible", []) or room["bearUsed"]:
                return _fail("You are not eligible for Bear Market.")
            if choice == "execute":
                room["bearUsed"] = True
                room["pendingBear"] = pid
                room["bearEligible"] = []
            else:
                room["powerDeclined"].append(pid)
        else:
            return _fail("Invalid power type.")

        # Advance once all eligible players have either executed or saved
        bull_pending = bool(room.get("bullEligible")) and not room["bullUsed"] and any(
            eid not in room["powerDeclined"] for eid in room["bullEligible"]
        )
        bear_pending = bool(room.get("bearEligible")) and not room["bearUsed"] and any(
            eid not in room["powerDeclined"] for eid in room["bearEligible"]
        )
        if not bull_pending and not bear_pending:
            _start_guessing(room, "controller")
        _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/guess")
def sw_guess():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if _advance_if_timed_out(room):
            _deps["save_room"](room)
        if room["phase"] not in ("guess", "tiebreak"):
            return _fail("Not accepting guesses right now.")
        pid = p["id"]
        if pid not in room["eligibleGuessers"]:
            return _fail("You are not in this guessing round.")
        if str(pid) in room["guesses"]:
            return _fail("You already submitted your guess.")
        n = data.get("number")
        if not isinstance(n, int) or isinstance(n, bool) or not (1 <= n <= 100):
            return _fail("Enter a whole number between 1 and 100.")
        room["guesses"][str(pid)] = n
        if len(room["guesses"]) >= len(room["eligibleGuessers"]):
            _resolve_guesses(room)
        _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/ipo_buy")
def sw_ipo_buy():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if room["phase"] != "ipo_buy":
            return _fail("IPO purchase window is not active.")
        if p["id"] != room.get("ipoWinnerId"):
            return _fail("Only the IPO winner can purchase shares right now.")
        qty = data.get("shares")
        cid = room["ipoCompany"]
        comp = room["companies"][cid]
        if not isinstance(qty, int) or isinstance(qty, bool) or qty < 0:
            return _fail("Enter a valid non-negative share count.")
        if qty > comp["availableShares"]:
            return _fail(f"Only {comp['availableShares']} IPO shares available.")
        cost = qty * comp["price"]
        if cost > p["cash"]:
            return _fail("You do not have enough cash for that purchase.")
        if qty > 0:
            p["cash"] -= cost
            comp["availableShares"] -= qty
            h = p["holdings"].setdefault(cid, {"shares": 0, "totalCost": 0.0})
            h["shares"] += qty
            h["totalCost"] += cost
        note = f"{p['name']} won the {comp['name']} IPO and bought {qty} shares @ ₹{comp['price']}. Remaining {comp['availableShares']} shares are now open to the market."
        _finish_round(room, extra_note=note, executed_log=[f"{p['name']} bought {qty} {comp['name']} IPO shares @ ₹{comp['price']}"] if qty else [])
        _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/controller")
def sw_controller():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if room["phase"] != "controller":
            return _fail("Market controller decision is not active.")
        if p["id"] != room.get("controllerId"):
            return _fail("Only the Market Controller can decide.")
        decision = data.get("decision")
        if decision not in ("open", "close"):
            return _fail("Choose OPEN or CLOSE market.")
        if decision == "open":
            room["marketOpen"] = True
            room["roundAnnouncement"] = f"Market Controller {p['name']} OPENED the market!"
            room["phase"] = "trading"
            _set_deadline(room, room["timerSec"])
        else:
            room["marketOpen"] = False
            room["roundAnnouncement"] = f"Market Controller {p['name']} CLOSED the market!"
            _finish_round(room, extra_note=f"{p['name']} closed the market — trading skipped this round.")
        _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/order")
def sw_order():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if _advance_if_timed_out(room):
            _deps["save_room"](room)
        if room["phase"] != "trading":
            return _fail("Market is not open for trading.")
        pid_key = str(p["id"])
        if pid_key in room["roundOrders"]:
            return _fail("You already submitted your orders for this trading window.")

        raw_orders = data.get("orders") or {}
        if not isinstance(raw_orders, dict):
            return _fail("Invalid orders payload.")

        clean_orders = {}
        sell_proceeds = 0
        buy_cost = 0
        for cid, qty in raw_orders.items():
            comp = room["companies"].get(cid)
            if not comp or not comp["listed"]:
                return _fail(f"Company {cid} is not listed.")
            if not isinstance(qty, int) or isinstance(qty, bool):
                return _fail("Share quantities must be whole numbers.")
            if qty == 0:
                continue
            if qty < 0:
                owned = p["holdings"].get(cid, {}).get("shares", 0)
                if abs(qty) > owned:
                    return _fail(f"Cannot sell {abs(qty)} {comp['name']} shares (you own {owned}).")
                sell_proceeds += abs(qty) * comp["price"]
            else:
                if qty > comp["availableShares"]:
                    return _fail(f"Cannot buy {qty} {comp['name']} shares (only {comp['availableShares']} available).")
                buy_cost += qty * comp["price"]
            clean_orders[cid] = qty

        if buy_cost > p["cash"] + sell_proceeds:
            return _fail("Total buy cost exceeds your available cash plus sell proceeds.")

        room["orderSeq"] += 1
        room["roundOrders"][pid_key] = {"orders": clean_orders, "seq": room["orderSeq"]}

        if len(room["roundOrders"]) >= len(room["players"]):
            bought, sold, elog = _execute_all_orders(room)
            _finish_round(room, bought_counts=bought, sold_counts=sold, executed_log=elog)

        _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/company_d")
def sw_company_d():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if room["phase"] != "company_d_decision":
            return _fail("Company D decision is not active.")
        if p["id"] != room.get("companyDDecider"):
            return _fail("Only the top-ranked player can decide on Company D.")
        decision = data.get("decision")
        if decision not in ("approve", "reject"):
            return _fail("Choose APPROVE or REJECT.")
        approved = decision == "approve"
        room["companyDApproved"] = approved
        cname = room["companies"]["D"]["name"]
        note = (
            f"{p['name']} APPROVED the {cname} (Company D) IPO! Round 7 will auction {cname}."
            if approved
            else f"{p['name']} REJECTED the {cname} (Company D) IPO. {cname} will not be listed."
        )
        _finish_round(room, extra_note=note)
        _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/next")
def sw_next():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p:
            return _fail("Unauthorized player.", 403)
        if p["id"] != 0:
            return _fail("Only the host can start the next round.")
        if room["phase"] != "round_result":
            return _fail("Round has not finished yet.")
        room["round"] += 1
        _begin_round(room)
        _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/rematch")
def sw_rematch():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return _fail("Room not found.", 404)
        p = _auth_player(room)
        if not p or p["id"] != 0:
            return _fail("Only the host can restart.")
        if room["phase"] != "ended":
            return _fail("Game has not ended yet.")
        for pl in room["players"]:
            pl["cash"] = room["config"]["startingCash"]
            pl["holdings"] = {}
            pl["clues"] = []
            pl["ready"] = pl["id"] == 0
        for c in room["companies"].values():
            c["listed"] = False
            c["price"] = room["config"]["ipoPrice"]
            c["prevPrice"] = room["config"]["ipoPrice"]
            c["availableShares"] = c["totalShares"]
            c["history"] = [room["config"]["ipoPrice"]]
        room["phase"] = "lobby"
        room["round"] = 0
        room["bullUsed"] = False
        room["bearUsed"] = False
        room["pendingBull"] = None
        room["pendingBear"] = None
        room["companyDApproved"] = None
        room["companyDDecider"] = None
        room["historyLog"] = []
        room["lastSummary"] = None
        if room.get("vsBot"):
            room["round"] = 1
            _begin_round(room)
            _run_bots(room)
        room["updated"] = time.time()
        _deps["save_room"](room)
        return jsonify(ok=True, state=_view(room, p))


@SW_BLUEPRINT.post("/leave")
def sw_leave():
    with _deps["lock"]:
        data = request.get_json(silent=True) or {}
        room = _find(data.get("code"))
        if not room:
            return jsonify(ok=True)
        p = _auth_player(room)
        if not p:
            return jsonify(ok=True)
        if room["phase"] == "lobby":
            if p["id"] == 0 and len(room["players"]) > 1:
                room["closedReason"] = f"{p['name']} (Host) closed the lobby."
                _deps["save_room"](room, ttl=60)
            elif len(room["players"]) <= 1:
                _deps["delete_room"](room["code"])
            else:
                room["players"] = [pl for pl in room["players"] if pl["id"] != p["id"]]
                room["updated"] = time.time()
                _deps["save_room"](room)
        else:
            p["connected"] = False
            room["updated"] = time.time()
            _deps["save_room"](room)
        return jsonify(ok=True)
