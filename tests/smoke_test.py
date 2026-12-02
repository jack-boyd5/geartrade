"""
End-to-end smoke test against a running GearTrade server.

    python tests/smoke_test.py                 # tests http://localhost:8000
    python tests/smoke_test.py https://your-app.example.com

Creates throwaway accounts (random names), so it is safe to run against a
live server, but it does leave those test accounts and listings behind.
"""
import asyncio
import io
import json
import secrets
import sys

import httpx
import websockets

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
API = BASE + "/api"
passed = 0


def check(cond, label, extra=""):
    global passed
    if not cond:
        print(f"FAIL  {label} {extra}")
        sys.exit(1)
    passed += 1
    print(f"ok    {label}")


def signup(c, name, **kw):
    r = c.post(f"{API}/auth/signup", json={
        "username": name, "email": f"{name}@example.com", "password": "testpass123", "accept_terms": True, **kw})
    check(r.status_code == 200, f"signup {name}", r.text)
    return r.json()


def auth(tok):
    return {"Authorization": f"Bearer {tok}"}


async def main():
    tag = secrets.token_hex(3)
    with httpx.Client(timeout=20) as c:
        check(c.get(f"{API}/health").json()["status"] == "ok", "health")
        check("<title>GearTrade</title>" in c.get(BASE + "/").text, "main page served")
        check("Dealer Dashboard" in c.get(BASE + "/dealer").text, "dealer page served")

        # validation
        r = c.post(f"{API}/auth/signup", json={"username": "<b>x</b>", "email": "a@example.com", "password": "testpass123", "accept_terms": True})
        check(r.status_code == 422, "rejects HTML in username")
        r = c.post(f"{API}/auth/signup", json={"username": f"short{tag}", "email": "b@example.com", "password": "123", "accept_terms": True})
        check(r.status_code == 422, "rejects short password")

        a = signup(c, f"alice_{tag}", location="Columbus, OH", latitude=39.96, longitude=-83.0)
        b = signup(c, f"bob_{tag}", location="Cincinnati, OH", latitude=39.10, longitude=-84.51)
        buyer = signup(c, f"buyer_{tag}")
        dealer = signup(c, f"dealer_{tag}", account_type="dealer")
        r = c.post(f"{API}/auth/signup", json={"username": f"alice_{tag}", "email": "x@example.com", "password": "testpass123", "accept_terms": True})
        check(r.status_code == 400, "duplicate username refused")

        r = c.post(f"{API}/auth/login", json={"username": f"alice_{tag}", "password": "testpass123"})
        check(r.status_code == 200 and r.json()["token"], "login")
        check(c.post(f"{API}/auth/login", json={"username": f"alice_{tag}", "password": "nope"}).status_code == 401, "bad password refused")
        A, B, BUY, D = (auth(x["token"]) for x in (a, b, buyer, dealer))
        check(c.get(f"{API}/auth/me", headers=D).json()["account_type"] == "dealer", "dealer account type saved")

        car = {"make": "Honda", "model": "Civic Si", "year": 2019, "price": 21000, "mileage": 30000,
               "condition": "Good", "listing_type": "both", "description": "Clean <script>alert(1)</script>", "emoji": "🚗"}
        a_car = c.post(f"{API}/cars", json=car, headers=A).json()["car_id"]
        b_car = c.post(f"{API}/cars", json={**car, "make": "Mazda", "model": "MX-5"}, headers=B).json()["car_id"]
        check(a_car and b_car, "create cars")
        check(c.post(f"{API}/cars", json={**car, "listing_type": "lease"}, headers=A).status_code == 422, "bad listing_type refused")

        # photo upload at the path the page uses
        png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                            "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
        r = c.post(f"{API}/cars/{a_car}/photo", headers=A,
                   files={"file": ("car.png", io.BytesIO(png), "image/png")}, data={"is_primary": "true"})
        check(r.status_code == 200, "photo upload", r.text)
        photo = r.json()["photo_path"]
        check(c.get(BASE + photo).status_code == 200, "uploaded photo is served")
        r = c.post(f"{API}/cars/{a_car}/photo", headers=A, files={"file": ("x.exe", b"MZ", "application/octet-stream")})
        check(r.status_code == 400, "non-image upload refused")
        r = c.post(f"{API}/cars/{a_car}/photo", headers=B, files={"file": ("car.png", io.BytesIO(png), "image/png")})
        check(r.status_code == 403, "can't upload to someone else's car")

        deck = c.get(f"{API}/cars/marketplace", headers=B).json()["cars"]
        mine = [x for x in deck if x["id"] == a_car]
        check(mine and mine[0]["photos"] == [photo], "marketplace shows car with photo")
        check(mine[0]["distance_miles"] is not None and mine[0]["distance_miles"] < 150, "distance computed")
        check("owner_latitude" not in mine[0] and "owner_longitude" not in mine[0], "owner coordinates not exposed")
        check(all(x["owner_id"] != b["user_id"] for x in deck), "own cars not in deck")
        near = c.get(f"{API}/cars/marketplace?max_distance=50", headers=B).json()["cars"]
        check(all(x["id"] != a_car for x in near), "distance filter excludes far car")

        # trade: needs mutual likes
        r = c.post(f"{API}/swipe", json={"car_id": a_car, "action": "like", "intent": "trade"}, headers=B).json()
        check(r["match"] is False, "one-sided trade like -> no match yet")
        check(c.post(f"{API}/messages", json={"receiver_id": a["user_id"], "content": "hi"}, headers=B).status_code == 403,
              "can't message before matching")
        r = c.post(f"{API}/swipe", json={"car_id": b_car, "action": "like", "intent": "trade"}, headers=A).json()
        check(r["match"] is True and r["matched_user"] == f"bob_{tag}", "mutual trade like -> match")
        m = c.get(f"{API}/matches", headers=A).json()["matches"]
        check(len(m) == 1 and m[0]["their_car"] == "Mazda MX-5" and m[0]["my_intent"] == "trade", "match listed with intents")

        # buy: buyer with no car connects immediately
        r = c.post(f"{API}/swipe", json={"car_id": a_car, "action": "like", "intent": "buy"}, headers=BUY).json()
        check(r["match"] is True, "buy-intent like -> connected with seller")
        seller_view = [x for x in c.get(f"{API}/matches", headers=A).json()["matches"] if x["matched_user_id"] == buyer["user_id"]]
        check(seller_view and seller_view[0]["their_car"] == "Wants your Honda Civic Si", "seller sees buyer lead", str(seller_view))
        check(c.get(f"{API}/matches", headers=BUY).json()["matches"][0]["their_car"] == "Honda Civic Si", "buyer sees the car")

        # nope
        c.post(f"{API}/swipe", json={"car_id": b_car, "action": "nope"}, headers=BUY)
        check(all(x["id"] != b_car for x in c.get(f"{API}/cars/marketplace", headers=BUY).json()["cars"]), "noped car hidden")
        check(any(x["id"] == b_car for x in c.get(f"{API}/cars/marketplace?include_rejected=true", headers=BUY).json()["cars"]),
              "noped car visible with include_rejected")
        check(c.post(f"{API}/swipe", json={"car_id": a_car, "action": "like"}, headers=A).status_code == 400, "can't swipe own car")

        # messages over HTTP
        check(c.post(f"{API}/messages", json={"receiver_id": b["user_id"], "content": "Trade?"}, headers=A).status_code == 200, "send message")
        msgs = c.get(f"{API}/messages/{a['user_id']}", headers=B).json()["messages"]
        check(msgs and msgs[-1]["content"] == "Trade?", "receive message")
        check(c.get(f"{API}/messages/unread/count", headers=B).json()["unread_count"] >= 1, "unread count")

        # live chat over WebSocket
        ws_base = BASE.replace("https://", "wss://").replace("http://", "ws://")
        async with websockets.connect(f"{ws_base}/ws/chat/{a['token']}") as wa, \
                   websockets.connect(f"{ws_base}/ws/chat/{b['token']}") as wb:
            await wa.send(json.dumps({"type": "message", "receiver_id": b["user_id"], "content": "live hello"}))
            got_sent = json.loads(await asyncio.wait_for(wa.recv(), 5))
            got = json.loads(await asyncio.wait_for(wb.recv(), 5))
            check(got_sent["type"] == "sent" and got["content"] == "live hello", "websocket chat delivers in real time")
            await wa.send(json.dumps({"type": "message", "receiver_id": dealer["user_id"], "content": "spam"}))
            err = json.loads(await asyncio.wait_for(wa.recv(), 5))
            check(err["type"] == "error", "websocket refuses unmatched recipient")
        try:
            async with websockets.connect(f"{ws_base}/ws/chat/badtoken") as wx:
                await asyncio.wait_for(wx.recv(), 5)
            check(False, "bad websocket token refused")
        except Exception:
            check(True, "bad websocket token refused")

        # garage / edit / delete / profile / stats
        check(len(c.get(f"{API}/cars/my-garage", headers=A).json()["cars"]) == 1, "my garage")
        check(c.put(f"{API}/cars/{a_car}", json={"price": 19500}, headers=A).status_code == 200, "edit car")
        check(c.put(f"{API}/cars/{a_car}", json={"price": 1}, headers=B).status_code == 403, "can't edit others' car")
        prof = c.get(f"{API}/users/alice_{tag}", headers=B).json()
        check(prof["cars"][0]["price"] == 19500, "public profile")
        check(c.put(f"{API}/auth/me", json={"bio": "Civic fan"}, headers=A).status_code == 200, "update profile")
        s = c.get(f"{API}/stats", headers=A).json()
        check(s["matches"] == 2 and s["likes_received"] == 2, "stats", str(s))
        check(c.delete(f"{API}/cars/{b_car}", headers=B).status_code == 200, "delete car")
        # ---- store-required safety features ----
        for page in ("privacy", "terms", "support", "admin"):
            check(c.get(f"{BASE}/{page}").status_code == 200, f"/{page} page served")
        r = c.post(f"{API}/auth/signup", json={"username": f"noterms_{tag}", "email": f"nt{tag}@example.com", "password": "testpass123"})
        check(r.status_code == 400, "signup requires accepting terms")
        r = c.post(f"{API}/messages", json={"receiver_id": b["user_id"], "content": "you are a piece of shit"}, headers=A)
        check(r.status_code == 400, "profanity filter blocks message")
        check(c.post(f"{API}/messages", json={"receiver_id": b["user_id"], "content": "This thing is a badass build, hell yeah"}, headers=A).status_code == 200,
              "mild car slang allowed")
        check(c.post(f"{API}/cars", json={**car, "description": "fuck this car"}, headers=A).status_code == 400, "profanity filter blocks listing")
        check(c.post(f"{API}/support", json={"email": "help@example.com", "message": "How do I list a car?"}).status_code == 200, "support form")
        # report
        msg_id = c.get(f"{API}/messages/{a['user_id']}", headers=B).json()["messages"][-1]["id"]
        rr = c.post(f"{API}/reports", json={"target_type": "message", "target_id": msg_id, "reason": "Harassment or threats"}, headers=B)
        check(rr.status_code == 200, "report a message")
        check(c.post(f"{API}/reports", json={"target_type": "car", "target_id": a_car, "reason": "Scam or fake listing"}, headers=B).status_code == 200, "report a listing")
        check(c.post(f"{API}/reports", json={"target_type": "user", "target_id": a["user_id"], "reason": "Spam"}, headers=B).status_code == 200, "report a user")
        check(c.post(f"{API}/reports", json={"target_type": "car", "target_id": b_car, "reason": "Spam"}, headers=B).status_code in (400, 404), "can't report own content")
        # block (buyer blocks alice)
        check(c.post(f"{API}/blocks", json={"user_id": a["user_id"]}, headers=BUY).status_code == 200, "block user")
        check(all(m["matched_user_id"] != a["user_id"] for m in c.get(f"{API}/matches", headers=BUY).json()["matches"]), "blocked user's deal hidden")
        check(all(m["matched_user_id"] != buyer["user_id"] for m in c.get(f"{API}/matches", headers=A).json()["matches"]), "deal hidden for the blocked side too")
        check(c.post(f"{API}/messages", json={"receiver_id": buyer["user_id"], "content": "hello?"}, headers=A).status_code == 403, "blocked user can't message")
        check(all(x["owner_id"] != a["user_id"] for x in c.get(f"{API}/cars/marketplace?include_rejected=true", headers=BUY).json()["cars"]), "blocked user's cars hidden")
        check(any(x["id"] == a["user_id"] for x in c.get(f"{API}/blocks", headers=BUY).json()["blocked"]), "blocked list")
        check(c.delete(f"{API}/blocks/{a['user_id']}", headers=BUY).status_code == 200, "unblock")
        check(any(m["matched_user_id"] == a["user_id"] for m in c.get(f"{API}/matches", headers=BUY).json()["matches"]), "deal back after unblock")
        # admin (only when the server lists smoke_admin in ADMIN_USERNAMES)
        check(c.get(f"{API}/admin/reports", headers=B).status_code == 403, "non-admin can't see reports")
        adm = c.post(f"{API}/auth/login", json={"username": "smoke_admin", "password": "testpass123"})
        if adm.status_code != 200:
            adm = c.post(f"{API}/auth/signup", json={"username": "smoke_admin", "email": "smoke_admin@example.com", "password": "testpass123", "accept_terms": True})
        ADM = auth(adm.json()["token"])
        if c.get(f"{API}/auth/me", headers=ADM).json().get("is_admin"):
            reps = c.get(f"{API}/admin/reports", headers=ADM).json()["reports"]
            mine = [x for x in reps if x["reported_user_id"] == a["user_id"]]
            check(len(mine) == 3 and any(x["target_type"] == "message" and "badass" in x["content"] for x in mine), "admin sees reports with content")
            rid = next(x["id"] for x in mine if x["target_type"] == "message")
            check(c.post(f"{API}/admin/reports/{rid}/resolve", json={"action": "delete_message"}, headers=ADM).status_code == 200, "admin deletes message")
            check(all(m["id"] != msg_id for m in c.get(f"{API}/messages/{a['user_id']}", headers=B).json()["messages"]), "deleted message gone")
            check(any(x["email"] == "help@example.com" for x in c.get(f"{API}/admin/support", headers=ADM).json()["requests"]), "admin sees support request")
            rid = next(x["id"] for x in mine if x["target_type"] == "user")
            check(c.post(f"{API}/admin/reports/{rid}/resolve", json={"action": "suspend_user"}, headers=ADM).status_code == 200, "admin suspends user")
            check(c.get(f"{API}/auth/me", headers=A).status_code == 401, "suspended user signed out")
            check(c.post(f"{API}/auth/login", json={"username": f"alice_{tag}", "password": "testpass123"}).status_code == 403, "suspended user can't log in")
            check(all(x["owner_id"] != a["user_id"] for x in c.get(f"{API}/cars/marketplace?include_rejected=true", headers=BUY).json()["cars"]), "suspended user's cars hidden")
            check(len(c.get(f"{API}/admin/reports", headers=ADM).json()["reports"]) == len(reps) - 3, "resolving closes related reports")
        else:
            print("skip  admin checks (smoke_admin is not in ADMIN_USERNAMES on this server)")
        # account deletion (bob)
        check(c.request("DELETE", f"{API}/auth/me", json={"password": "wrong"}, headers=B).status_code == 401, "delete needs correct password")
        check(c.request("DELETE", f"{API}/auth/me", json={"password": "testpass123"}, headers=B).status_code == 200, "delete account")
        check(c.post(f"{API}/auth/login", json={"username": f"bob_{tag}", "password": "testpass123"}).status_code == 401, "deleted account can't log in")
        check(c.get(f"{API}/users/bob_{tag}", headers=BUY).status_code == 404, "deleted profile gone")

        check(c.post(f"{API}/auth/logout", headers=BUY).status_code == 200, "logout")
        check(c.get(f"{API}/auth/me", headers=BUY).status_code == 401, "token invalid after logout")

    print(f"\nAll {passed} checks passed against {BASE}")


asyncio.run(main())
