import http.client
import json
import os
import random
import string
import threading
import time
import urllib.parse

from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__)
HERE = os.path.dirname(os.path.abspath(__file__))

ROOM_TTL = 6 * 3600
LOBBY_TIMEOUT = 10
MAX_PLAYERS = 8
KEEPER_GUESSES = 6
REACTIONS = ("😂", "🔥", "😱", "👏", "🤔", "💀")

KV_URL = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
KV_TOKEN = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")

rooms = {}                 # local fallback when Redis env vars are not set
lock = threading.Lock()    # stops two requests changing a room at the same moment


# ---------- storage ----------

_kv_local = threading.local()
_kv_parsed = urllib.parse.urlparse(KV_URL) if KV_URL else None


def _kv(*cmd):
    body = json.dumps(cmd).encode()
    headers = {
        "Authorization": f"Bearer {KV_TOKEN}",
        "Content-Type": "application/json",
        "Connection": "keep-alive",
    }
    path = _kv_parsed.path or "/"
    for attempt in range(2):
        now = time.time()
        conn = getattr(_kv_local, "conn", None)
        last_ts = getattr(_kv_local, "ts", 0)
        if conn is not None and now - last_ts > 4.0:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
        if conn is None:
            cls = http.client.HTTPSConnection if _kv_parsed.scheme == "https" else http.client.HTTPConnection
            conn = cls(_kv_parsed.netloc, timeout=2.5)
            _kv_local.conn = conn
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            _kv_local.ts = time.time()
            if resp.will_close:
                conn.close()
                _kv_local.conn = None
            if resp.status >= 400 or not raw:
                raise RuntimeError(f"KV HTTP {resp.status}")
            data = json.loads(raw.decode())
            break
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            _kv_local.conn = None
            _kv_local.ts = 0
            if attempt == 1:
                raise
    if "error" in data:
        raise RuntimeError(data["error"])
    return data.get("result")


def _key(code):
    return f"room:{(code or '').upper().strip()}"


def find_room(code):
    code = (code or "").upper().strip()
    if not code:
        return None
    if KV_URL and KV_TOKEN:
        raw = _kv("GET", _key(code))
        return json.loads(raw) if raw else None
    return rooms.get(code)


def find_numrush_room(code):
    r = find_room(code)
    return None if (r and r.get("game") == "stock_wars") else r


def save_room(room, ttl=ROOM_TTL):
    if KV_URL and KV_TOKEN:
        _kv("SET", _key(room["code"]), json.dumps(room), "EX", ttl)
    else:
        rooms[room["code"]] = room


def delete_room(code):
    code = (code or "").upper().strip()
    if not code:
        return
    if KV_URL and KV_TOKEN:
        _kv("DEL", _key(code))
    else:
        rooms.pop(code, None)


def create_room(build_room):
    if KV_URL and KV_TOKEN:
        for _ in range(20):
            code = "".join(random.choices(string.ascii_uppercase, k=4))
            room = build_room(code)
            if _kv("SET", _key(code), json.dumps(room), "EX", ROOM_TTL, "NX") == "OK":
                return room
        raise RuntimeError("Could not allocate a room code.")
    now = time.time()
    for c in [c for c, r in rooms.items() if now - r["updated"] > ROOM_TTL]:
        del rooms[c]
    while True:
        code = "".join(random.choices(string.ascii_uppercase, k=4))
        if code not in rooms:
            room = build_room(code)
            rooms[code] = room
            return room


# ---------- helpers ----------

def fail(message, status=400):
    return jsonify(error=message), status


def valid_number(value, high):
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= high


def player_by_id(room, pid):
    return next((p for p in room["players"] if p["id"] == pid), None)


def player_index(room=None):
    me = request.args.get("me", type=int)
    if me is None:
        me = (request.get_json(silent=True) or {}).get("me")
    if not isinstance(me, int) or isinstance(me, bool) or me < 0:
        return None
    if room is not None and player_by_id(room, me) is None:
        return None
    return me


def calc_heat(guess_val, secret_val, high):
    diff = abs(guess_val - secret_val)
    ratio = diff / max(1, high - 1)
    if diff <= 2 or ratio <= 0.02:
        return "🔥🔥 Burning"
    if ratio <= 0.06:
        return "🔥 Hot"
    if ratio <= 0.15:
        return "🌤️ Warm"
    if ratio <= 0.30:
        return "❄️ Cool"
    return "🧊 Cold"


def guesses_used(room, pid):
    return sum(1 for g in room["log"] if g["p"] == pid)


def start_round(room):
    room["keeperStep"] = 0
    start_step(room)


def start_step(room):
    pids = [p["id"] for p in room["players"]]
    n = len(pids)
    starter_idx = (room["round"] - 1) % n
    starter = pids[starter_idx]
    room["log"] = []
    room["secret"] = None
    room["secrets"] = [None, None]
    room["hits"] = [False, False]
    room["final"] = False
    room["starter"] = starter
    for p in room["players"]:
        p["ddArmed"] = False
    if room["mode"] == "race":
        room["keeper"] = None
        room["secret"] = random.randint(1, room["max"])
        room["turn"] = starter
        room["phase"] = "playing"
        room["turnDeadline"] = time.time() + room["timerSec"] if room["timerSec"] > 0 else None
    elif room["mode"] == "duel":
        room["keeper"] = None
        room["turn"] = starter
        room["phase"] = "setting"
        room["turnDeadline"] = None
    else:
        k_idx = (starter_idx + room.get("keeperStep", 0)) % n
        keeper = pids[k_idx]
        room["keeper"] = keeper
        room["turn"] = pids[(k_idx + 1) % n]
        room["phase"] = "setting"
        room["turnDeadline"] = None


def finish_round(room, winner, deltas):
    room["turnDeadline"] = None
    for p in room["players"]:
        p["ddArmed"] = False
    secret_label = (
        f"{room['secrets'][0]} / {room['secrets'][1]}"
        if room["mode"] == "duel"
        else room["secret"]
    )
    entry = {
        "round": room["round"],
        "winner": winner,
        "secret": secret_label,
        "deltas": [{"p": pid, "delta": d} for pid, d in deltas.items() if d != 0],
    }
    if room["mode"] == "keeper":
        entry["keeper"] = room["keeper"]
        entry["step"] = room.get("keeperStep", 0) + 1
    room["roundHistory"].append(entry)

    if room["mode"] == "keeper" and room.get("keeperStep", 0) + 1 < len(room["players"]):
        room["phase"] = "step_end"
    elif room["round"] >= room["roundsTotal"]:
        room["phase"] = "ended"
        top = max(p["score"] for p in room["players"])
        for p in room["players"]:
            if p["score"] == top:
                p["trophies"] += 1
    else:
        room["phase"] = "round_end"


def apply_dd_penalties(room, winner, deltas):
    for p in room["players"]:
        if p["id"] != winner and p["ddArmed"]:
            p["score"] -= 1
            deltas[p["id"]] = deltas.get(p["id"], 0) - 1


def advance_turn_after_miss(room, now=None):
    now = now or time.time()
    pids = [p["id"] for p in room["players"]]
    n = len(pids)
    if room["mode"] == "race":
        idx = pids.index(room["turn"]) if room["turn"] in pids else -1
        room["turn"] = pids[(idx + 1) % n]
        room["turnDeadline"] = now + room["timerSec"] if room["timerSec"] > 0 else None
        return

    if room["mode"] == "duel":
        starter = room.get("starter", pids[0])
        cur = room["turn"]
        other = next((pid for pid in pids if pid != cur), cur)
        if cur != starter and room.get("final"):
            pts = max(1, 6 - guesses_used(room, starter))
            sp = player_by_id(room, starter)
            if sp and sp["ddArmed"]:
                pts *= 2
            deltas = {starter: pts}
            if sp:
                sp["score"] += pts
            apply_dd_penalties(room, starter, deltas)
            finish_round(room, starter, deltas)
            return
        room["turn"] = other
        room["turnDeadline"] = now + room["timerSec"] if room["timerSec"] > 0 else None
        return

    keeper = room["keeper"]
    eligible = [
        pid for pid in pids
        if pid != keeper and guesses_used(room, pid) < KEEPER_GUESSES
    ]
    if not eligible:
        deltas = {keeper: 2}
        kp = player_by_id(room, keeper)
        if kp:
            kp["score"] += 2
        apply_dd_penalties(room, keeper, deltas)
        finish_round(room, keeper, deltas)
        return

    idx = pids.index(room["turn"]) if room["turn"] in pids else 0
    for step in range(1, n + 1):
        cand = pids[(idx + step) % n]
        if cand in eligible:
            room["turn"] = cand
            break
    room["turnDeadline"] = now + room["timerSec"] if room["timerSec"] > 0 else None


def apply_guess(room, me, n):
    pids = [p["id"] for p in room["players"]]
    idx = pids.index(me)
    target = room["secrets"][idx] if room["mode"] == "duel" else room["secret"]
    guess_num = guesses_used(room, me) + 1
    if n == target:
        room["log"].append({"p": me, "n": n, "res": "hit", "heat": None})
        if room["mode"] == "duel":
            room["hits"][idx] = True
            starter = room.get("starter", pids[0])
            s_idx = pids.index(starter)
            other = next((pid for pid in pids if pid != starter), starter)
            if me == starter:
                room["final"] = True
                room["turn"] = other
                room["turnDeadline"] = time.time() + room["timerSec"] if room["timerSec"] > 0 else None
            elif room["hits"][s_idx]:
                deltas = {}
                for pid in pids:
                    pts = max(1, 6 - guesses_used(room, pid))
                    pl = player_by_id(room, pid)
                    if pl["ddArmed"]:
                        pts *= 2
                    pl["score"] += pts
                    deltas[pid] = pts
                finish_round(room, -1, deltas)
            else:
                pts = max(1, 6 - guess_num)
                pl = player_by_id(room, me)
                if pl["ddArmed"]:
                    pts *= 2
                deltas = {me: pts}
                pl["score"] += pts
                apply_dd_penalties(room, me, deltas)
                finish_round(room, me, deltas)
        else:
            pts = max(1, 6 - guess_num)
            pl = player_by_id(room, me)
            if pl["ddArmed"]:
                pts *= 2
            deltas = {me: pts}
            pl["score"] += pts
            apply_dd_penalties(room, me, deltas)
            finish_round(room, me, deltas)
    else:
        res = "higher" if n < target else "lower"
        heat = calc_heat(n, target, room["max"]) if room["hotCold"] else None
        room["log"].append({"p": me, "n": n, "res": res, "heat": heat})
        advance_turn_after_miss(room)


def bot_pick_guess(room):
    rel = [g for g in room["log"] if g["p"] == 1] if room["mode"] == "duel" else room["log"]
    lo, hi = 1, room["max"]
    for g in rel:
        if g["res"] == "higher":
            lo = max(lo, g["n"] + 1)
        elif g["res"] == "lower":
            hi = min(hi, g["n"] - 1)
    mid = (lo + hi) // 2
    span = max(0, (hi - lo) // 6)
    return max(lo, min(hi, mid + random.randint(-span, span)))


def run_bot(room):
    if not room.get("vsBot"):
        return
    for _ in range(12):
        if room["phase"] == "setting":
            if room["mode"] == "duel" and room["secrets"][0] is None:
                room["secrets"][0] = random.randint(1, room["max"])
                if room["secrets"][1] is not None:
                    room["phase"] = "playing"
                    room["turn"] = room.get("starter", 0)
                    room["turnDeadline"] = time.time() + room["timerSec"] if room["timerSec"] > 0 else None
                    continue
            elif room["mode"] == "keeper" and room["keeper"] == 1 and room["secret"] is None:
                room["secret"] = random.randint(1, room["max"])
                room["phase"] = "playing"
                room["turn"] = 0
                room["turnDeadline"] = time.time() + room["timerSec"] if room["timerSec"] > 0 else None
                continue
            break
        elif room["phase"] == "playing" and room["turn"] == 1:
            apply_guess(room, 1, bot_pick_guess(room))
        else:
            break


def advance_if_timed_out(room):
    if room["phase"] != "playing" or room["timerSec"] <= 0 or not room.get("turnDeadline"):
        return False
    now = time.time()
    changed = False
    while room["phase"] == "playing" and room.get("turnDeadline") and now >= room["turnDeadline"]:
        changed = True
        deadline = room["turnDeadline"]
        room["log"].append({"p": room["turn"], "n": None, "res": "timeout", "heat": None})
        advance_turn_after_miss(room, now=deadline)
    if changed:
        room["updated"] = now
    return changed


def view(room, me):
    now = time.time()
    show_secret = room["phase"] in ("step_end", "round_end", "ended") or (
        room["mode"] == "keeper" and me == room["keeper"] and room["phase"] == "playing"
    )
    recent_reactions = [r for r in room.get("reactions", []) if now - r["ts"] <= 5.0]
    recent_notices = [n for n in room.get("notices", []) if now - n["ts"] <= 6.0]
    duel_secrets = room.get("secrets", [None, None])
    pids = [p["id"] for p in room["players"]]
    d_idx = pids.index(me) if room["mode"] == "duel" and me in pids and len(pids) == 2 else None
    return {
        "code": room["code"],
        "mode": room["mode"],
        "max": room["max"],
        "roundsTotal": room["roundsTotal"],
        "round": room["round"],
        "keeperStep": room.get("keeperStep", 0),
        "stepsTotal": len(room["players"]) if room["mode"] == "keeper" else 1,
        "timerSec": room["timerSec"],
        "hotCold": room["hotCold"],
        "phase": room["phase"],
        "players": room["players"],
        "keeper": room["keeper"],
        "turn": room["turn"],
        "turnLeft": max(0.0, room["turnDeadline"] - now) if room.get("turnDeadline") else None,
        "log": room["log"],
        "roundHistory": room["roundHistory"],
        "reactions": recent_reactions,
        "notices": recent_notices,
        "vsBot": room.get("vsBot", False),
        "secret": room["secret"] if show_secret else None,
        "youSet": duel_secrets[1 - d_idx] is not None if d_idx is not None else False,
        "oppSet": duel_secrets[d_idx] is not None if d_idx is not None else False,
        "final": room.get("final", False),
        "duelSecrets": duel_secrets if room["mode"] == "duel" and room["phase"] in ("round_end", "ended") else None,
    }


# ---------- routes ----------

@app.after_request
def no_cache(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.get("/")
def home():
    return send_from_directory(HERE, "index.html")


@app.get("/stock-wars")
def stock_wars_page():
    return send_from_directory(HERE, "stock_wars.html")


from stock_wars import SW_BLUEPRINT, init_stock_wars
init_stock_wars(find_room, save_room, create_room, delete_room, lock, fail, LOBBY_TIMEOUT)
app.register_blueprint(SW_BLUEPRINT)


@app.post("/api/create")
def create():
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    high = data.get("max")
    rounds = data.get("rounds", 5)
    timer = data.get("timer", 0)
    hot_cold = bool(data.get("hotCold", True))
    if mode not in ("race", "keeper", "duel") or not valid_number(high, 9999) or high < 2:
        return fail("Choose a mode and a highest number between 2 and 9999.")
    if rounds not in (3, 5, 8, 10):
        return fail("Choose 3, 5, 8, or 10 rounds.")
    if timer not in (0, 20, 30, 60):
        return fail("Choose a valid turn timer.")

    vs_bot = bool(data.get("vsBot", False))
    name = (data.get("name") or "Player 1").strip()[:14] or "Player 1"
    with lock:
        def build(code):
            players = [{
                "id": 0, "name": name, "score": 0, "trophies": 0,
                "ddUsed": False, "ddArmed": False, "lastSeen": time.time(), "ready": True,
            }]
            if vs_bot:
                players.append({
                    "id": 1, "name": "Spider-Bot", "score": 0, "trophies": 0,
                    "ddUsed": False, "ddArmed": False, "lastSeen": time.time(), "bot": True,
                })
            r = {
                "code": code,
                "mode": mode,
                "max": high,
                "roundsTotal": rounds,
                "timerSec": timer,
                "hotCold": hot_cold,
                "vsBot": vs_bot,
                "phase": "lobby",
                "players": players,
                "nextPid": 2 if vs_bot else 1,
                "round": 0,
                "keeper": None,
                "turn": 0,
                "turnDeadline": None,
                "secret": None,
                "log": [],
                "roundHistory": [],
                "reactions": [],
                "updated": time.time(),
            }
            if vs_bot:
                r["round"] = 1
                start_round(r)
                run_bot(r)
            return r
        room = create_room(build)
    return jsonify(code=room["code"], me=0)


@app.post("/api/join")
def join():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        if not room:
            return fail("We couldn’t find a game with that code.", 404)
        if room["phase"] != "lobby":
            return fail("This game has already started.")
        now = time.time()
        room["players"] = [
            p for p in room["players"]
            if p["id"] == 0 or now - p.get("lastSeen", room["updated"]) <= LOBBY_TIMEOUT
        ]
        cap = 2 if room["mode"] == "duel" else MAX_PLAYERS
        if len(room["players"]) >= cap:
            return fail("Duel mode is for 2 players only." if room["mode"] == "duel" else "This game is full.")
        pid = room.get("nextPid", len(room["players"]))
        room["nextPid"] = pid + 1
        name = (data.get("name") or f"Player {len(room['players']) + 1}").strip()[:14] or f"Player {len(room['players']) + 1}"
        room["players"].append({
            "id": pid, "name": name, "score": 0, "trophies": 0,
            "ddUsed": False, "ddArmed": False, "lastSeen": now, "ready": False,
        })
        room["updated"] = now
        save_room(room)
        return jsonify(code=room["code"], me=pid)


@app.post("/api/ready")
def toggle_ready():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        if room["phase"] != "lobby":
            return fail("Game already started.")
        p = player_by_id(room, me)
        p["ready"] = not p.get("ready", False)
        p["lastSeen"] = time.time()
        room["updated"] = time.time()
        save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.post("/api/start")
def start_game():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        if me != 0:
            return fail("Only the host can start the game.")
        if room["phase"] != "lobby":
            return fail("Game already started.")
        if len(room["players"]) < 2:
            return fail("Need at least 2 players to start.")
        if not all(p.get("ready", True) for p in room["players"]):
            return fail("Wait until all players are ready.")
        room["round"] = 1
        room["roundHistory"] = []
        for p in room["players"]:
            p["score"] = 0
            p["ddUsed"] = False
            p["ddArmed"] = False
        start_round(room)
        room["updated"] = time.time()
        save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.get("/api/state")
def state():
    with lock:
        room = find_numrush_room(request.args.get("code"))
        if not room:
            return fail("Game not found.", 404)
        if room.get("closedReason"):
            return fail(room["closedReason"], 404)
        me = player_index(room)
        if me is None:
            return fail("Missing player.")
        dirty = False
        if room["phase"] == "lobby":
            now = time.time()
            p = player_by_id(room, me)
            if p and now - p.get("lastSeen", 0) >= 6:
                p["lastSeen"] = now
                dirty = True
            before = len(room["players"])
            stale = [
                pl for pl in room["players"]
                if pl["id"] != 0 and now - pl.get("lastSeen", room["updated"]) > LOBBY_TIMEOUT
            ]
            if stale:
                room["players"] = [pl for pl in room["players"] if pl not in stale]
                recent_n = [n for n in room.get("notices", []) if now - n["ts"] <= 6.0]
                for pl in stale:
                    recent_n.append({"id": f"{now:.3f}-{pl['id']}-left", "text": f"{pl['name']} left the game", "ts": now})
                room["notices"] = recent_n[-8:]
                dirty = True
        if advance_if_timed_out(room):
            dirty = True
        if dirty:
            save_room(room)
        return jsonify(view(room, me))


@app.post("/api/set")
def set_secret():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        if room["phase"] != "setting" or room["mode"] not in ("keeper", "duel"):
            return fail("You can’t choose a number right now.")
        if not valid_number(data.get("number"), room["max"]):
            return fail(f"Enter a whole number from 1 to {room['max']}.")
        if room["mode"] == "duel":
            pids = [p["id"] for p in room["players"]]
            idx = pids.index(me)
            if room["secrets"][1 - idx] is not None:
                return fail("You already chose your number.")
            room["secrets"][1 - idx] = data["number"]
            if all(s is not None for s in room["secrets"]):
                room["phase"] = "playing"
                room["turn"] = room.get("starter", pids[0])
                room["turnDeadline"] = time.time() + room["timerSec"] if room["timerSec"] > 0 else None
        else:
            if me != room["keeper"]:
                return fail("Only the keeper chooses the number.")
            room["secret"] = data["number"]
            room["phase"] = "playing"
            pids = [p["id"] for p in room["players"]]
            k_idx = pids.index(room["keeper"]) if room["keeper"] in pids else 0
            room["turn"] = pids[(k_idx + 1) % len(pids)]
            room["turnDeadline"] = time.time() + room["timerSec"] if room["timerSec"] > 0 else None
        run_bot(room)
        room["updated"] = time.time()
        save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.post("/api/doubledown")
def doubledown():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        if advance_if_timed_out(room):
            save_room(room)
        if room["mode"] == "duel":
            return fail("Double Down is not available in Duel mode.")
        if room["phase"] != "playing" or room["turn"] != me:
            return fail("You can only arm Double Down on your turn.")
        p = player_by_id(room, me)
        other_dd = next((pl for pl in room["players"] if pl["ddArmed"]), None)
        if other_dd is not None:
            return fail(f"{other_dd['name']} already armed Double Down this round.")
        if p["ddUsed"] or p["ddArmed"]:
            return fail("You already used Double Down this game.")
        p["ddUsed"] = True
        p["ddArmed"] = True
        room["updated"] = time.time()
        save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.post("/api/guess")
def guess():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        if advance_if_timed_out(room):
            save_room(room)
        if room["phase"] != "playing" or room["turn"] != me:
            return fail("It isn’t your turn.")
        n = data.get("number")
        if not valid_number(n, room["max"]):
            return fail(f"Enter a whole number from 1 to {room['max']}.")

        apply_guess(room, me, n)
        run_bot(room)
        room["updated"] = time.time()
        save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.post("/api/next")
def next_round():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        if room["phase"] == "step_end":
            if me != room["keeper"] and not (room.get("vsBot") and me == 0):
                return fail("Only the current keeper can pass the turn.")
            room["keeperStep"] = room.get("keeperStep", 0) + 1
            start_step(room)
            run_bot(room)
            room["updated"] = time.time()
            save_room(room)
        elif room["phase"] == "round_end":
            if me != 0:
                return fail("Only the host can start the next round.")
            room["round"] += 1
            start_round(room)
            run_bot(room)
            room["updated"] = time.time()
            save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.post("/api/rematch")
def rematch():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        if me != 0:
            return fail("Only the host can start a new game.")
        if room["phase"] == "ended":
            room["round"] = 1
            room["roundHistory"] = []
            for p in room["players"]:
                p["score"] = 0
                p["ddUsed"] = False
                p["ddArmed"] = False
            start_round(room)
            run_bot(room)
            room["updated"] = time.time()
            save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.post("/api/react")
def react():
    data = request.get_json(silent=True) or {}
    emoji = data.get("emoji")
    if emoji not in REACTIONS:
        return fail("Unknown reaction.")
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return fail("Game not found.", 404)
        now = time.time()
        recent = [r for r in room.get("reactions", []) if now - r["ts"] <= 6.0]
        recent.append({
            "id": f"{now:.3f}-{me}-{random.randint(100, 999)}",
            "p": me,
            "emoji": emoji,
            "ts": now,
        })
        room["reactions"] = recent[-12:]
        room["updated"] = now
        save_room(room)
        return jsonify(ok=True, state=view(room, me))


@app.post("/api/leave")
def leave_room():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_numrush_room(data.get("code"))
        me = player_index(room)
        if not room or me is None:
            return jsonify(ok=True)
        leaving = player_by_id(room, me)
        if len(room["players"]) <= 1:
            delete_room(room["code"])
            return jsonify(ok=True)
        if (room["phase"] == "lobby" and me == 0) or (room["phase"] != "lobby" and len(room["players"]) <= 2):
            who = leaving["name"] if leaving else "A player"
            role = " (Host)" if room["phase"] == "lobby" and me == 0 else ""
            room["closedReason"] = f"{who}{role} left the game."
            room["updated"] = time.time()
            save_room(room, ttl=60)
            return jsonify(ok=True)
        if room["phase"] == "playing" and room["turn"] == me:
            advance_turn_after_miss(room)
        room["players"] = [p for p in room["players"] if p["id"] != me]
        now = time.time()
        recent_n = [n for n in room.get("notices", []) if now - n["ts"] <= 6.0]
        if leaving:
            recent_n.append({"id": f"{now:.3f}-{me}-left", "text": f"{leaving['name']} left the game", "ts": now})
        room["notices"] = recent_n[-8:]
        if room["mode"] == "keeper" and room["keeper"] == me and room["phase"] in ("setting", "playing", "step_end"):
            if room.get("keeperStep", 0) >= len(room["players"]):
                room["keeperStep"] = 0
            start_step(room)
        room["updated"] = now
        save_room(room)
        return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
