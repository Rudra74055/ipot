import os
import random
import string
import threading
import time

from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__)
HERE = os.path.dirname(os.path.abspath(__file__))

rooms = {}                 # all running games, keyed by room code
lock = threading.Lock()    # stops two requests changing a room at the same moment


# ---------- helpers ----------

def fail(message, status=400):
    return jsonify(error=message), status


def find_room(code):
    return rooms.get((code or "").upper().strip())


def new_code():
    while True:
        code = "".join(random.choices(string.ascii_uppercase, k=4))
        if code not in rooms:
            return code


def start_round(room):
    """Reset a room for a fresh round (used at the start and for rematches)."""
    room.update(log=[], hits=[False, False], final=False, winner=None,
                turn=0, secrets=[None, None], secret=None)
    if room["mode"] == "same":
        room["secret"] = random.randint(1, room["max"])
        room["phase"] = "playing"
    else:
        room["phase"] = "setting"   # each player picks a number for the other


def valid_number(value, high):
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= high


def view(room, me):
    """What this player is allowed to see. Secret numbers stay hidden until the end."""
    ended = room["phase"] == "ended"
    return {
        "code": room["code"], "mode": room["mode"], "max": room["max"],
        "names": room["names"], "phase": room["phase"], "turn": room["turn"],
        "log": room["log"], "final": room["final"], "winner": room["winner"],
        "youSet": room["secrets"][1 - me] is not None,
        "oppSet": room["secrets"][me] is not None,
        "reveal": {"secret": room["secret"], "secrets": room["secrets"]} if ended else None,
    }


def player_index():
    me = request.args.get("me", type=int)
    if me is None:
        me = (request.get_json(silent=True) or {}).get("me")
    return me if me in (0, 1) else None


# ---------- routes ----------

@app.get("/")
def home():
    return send_from_directory(HERE, "index.html")


@app.post("/api/create")
def create():
    data = request.get_json(silent=True) or {}
    mode, high = data.get("mode"), data.get("max")
    if mode not in ("same", "duel") or not valid_number(high, 100000) or high < 2:
        return fail("Choose a mode and a highest number between 2 and 100000.")
    with lock:
        now = time.time()
        for code in [c for c, r in rooms.items() if now - r["updated"] > 6 * 3600]:
            del rooms[code]          # tidy up old games
        code = new_code()
        rooms[code] = {"code": code, "mode": mode, "max": high, "phase": "waiting",
                       "names": [(data.get("name") or "Player 1")[:14], None],
                       "log": [], "hits": [False, False], "final": False, "winner": None,
                       "turn": 0, "secrets": [None, None], "secret": None, "updated": now}
    return jsonify(code=code, me=0)


@app.post("/api/join")
def join():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_room(data.get("code"))
        if not room:
            return fail("We couldn’t find a game with that code.", 404)
        if room["names"][1] is not None:
            return fail("That game already has two players.")
        room["names"][1] = (data.get("name") or "Player 2")[:14]
        start_round(room)
        room["updated"] = time.time()
        return jsonify(code=room["code"], me=1)


@app.get("/api/state")
def state():
    room, me = find_room(request.args.get("code")), player_index()
    if not room:
        return fail("Game not found.", 404)
    if me is None:
        return fail("Missing player.")
    return jsonify(view(room, me))


@app.post("/api/set")
def set_secret():
    data = request.get_json(silent=True) or {}
    with lock:
        room, me = find_room(data.get("code")), player_index()
        if not room or me is None:
            return fail("Game not found.", 404)
        if room["mode"] != "duel" or room["phase"] != "setting":
            return fail("You can’t choose a number right now.")
        if not valid_number(data.get("number"), room["max"]):
            return fail(f"Enter a whole number from 1 to {room['max']}.")
        if room["secrets"][1 - me] is not None:
            return fail("You already chose your number.")
        room["secrets"][1 - me] = data["number"]
        if all(s is not None for s in room["secrets"]):
            room["phase"] = "playing"
        room["updated"] = time.time()
        return jsonify(ok=True)


@app.post("/api/guess")
def guess():
    data = request.get_json(silent=True) or {}
    with lock:
        room, me = find_room(data.get("code")), player_index()
        if not room or me is None:
            return fail("Game not found.", 404)
        if room["phase"] != "playing" or room["turn"] != me:
            return fail("It isn’t your turn.")
        n = data.get("number")
        if not valid_number(n, room["max"]):
            return fail(f"Enter a whole number from 1 to {room['max']}.")

        target = room["secret"] if room["mode"] == "same" else room["secrets"][me]
        result = "hit" if n == target else ("higher" if n < target else "lower")
        room["log"].append({"p": me, "n": n, "res": result})

        if room["mode"] == "same":
            if result == "hit":
                room["winner"], room["phase"] = me, "ended"
            else:
                room["turn"] = 1 - me
        else:
            if result == "hit":
                room["hits"][me] = True
            if me == 0:
                room["final"] = room["hits"][0]   # player 2 gets one last turn
                room["turn"] = 1
            elif room["hits"][1]:
                room["winner"] = -1 if room["hits"][0] else 1
                room["phase"] = "ended"
            elif room["final"]:
                room["winner"], room["phase"] = 0, "ended"
            else:
                room["turn"] = 0
        room["updated"] = time.time()
        return jsonify(ok=True)


@app.post("/api/rematch")
def rematch():
    data = request.get_json(silent=True) or {}
    with lock:
        room = find_room(data.get("code"))
        if not room:
            return fail("Game not found.", 404)
        if room["phase"] == "ended":
            start_round(room)
            room["updated"] = time.time()
        return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
