"""Test du contrat Inventory cote Order (orderId stable, nouvelles tentatives, annulation, compensation).

Il lance un FAUX Inventory + Catalog (dans ce script) qui respecte TEAM-CONTRACT.md,
puis appelle l'application Order avec STANDALONE=0. Rien n'est envoye a un vrai service.

Utilisation dans Docker Compose (base PostgreSQL deja demarree) :
    docker compose -f compose.lab8.yaml exec orders-service python test_inventory.py
Le jeton est fabrique avec JWT_SECRET deja present dans le conteneur.
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import jwt

# ---------- Faux Inventory + faux Catalog ----------
STOCK = {17: 10, 18: 1}
HOLDS = {}      # orderId -> {productId: quantity}, "released" = True/False
CALLS = []      # (chemin, corps JSON) de chaque appel recu
FAIL_NEXT_RESERVE = [0]


def _valid(body):
    if set(body) != {"orderId", "items"} or not isinstance(body["orderId"], str) or not body["orderId"].strip():
        return False
    for it in body["items"]:
        if set(it) != {"productId", "quantity"}:
            return False
        if not (isinstance(it["productId"], int) and isinstance(it["quantity"], int)):
            return False
    return True


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/products/"):
            pid = int(self.path.rsplit("/", 1)[1])
            return self._send(200, {"name": f"Produit {pid}", "price": 5.0})
        self._send(404, {"code": "NOT_FOUND", "message": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        CALLS.append((self.path, body))
        if not _valid(body):
            return self._send(400, {"code": "INVALID_REQUEST", "message": "invalid body"})
        basket = {}
        for it in body["items"]:
            basket[it["productId"]] = basket.get(it["productId"], 0) + it["quantity"]
        oid = body["orderId"].strip()
        if self.path == "/api/inventory/reserve":
            if FAIL_NEXT_RESERVE[0] > 0:
                FAIL_NEXT_RESERVE[0] -= 1
                return self._send(503, {"code": "RESERVATION_RETRY", "message": "try again"})
            hold = HOLDS.get(oid)
            if hold:
                if hold["basket"] == basket and not hold["released"]:
                    return self._send(200, {"success": True})
                return self._send(409, {"code": "RESERVATION_CONFLICT", "message": "basket changed"})
            if any(p not in STOCK for p in basket):
                return self._send(404, {"code": "PRODUCT_NOT_FOUND", "message": "unknown product"})
            if any(STOCK[p] < q for p, q in basket.items()):
                return self._send(409, {"code": "INSUFFICIENT_STOCK", "message": "Insufficient stock."})
            for p, q in basket.items():
                STOCK[p] -= q
            HOLDS[oid] = {"basket": basket, "released": False}
            return self._send(200, {"success": True})
        if self.path == "/api/inventory/release":
            hold = HOLDS.get(oid)
            if not hold:
                return self._send(404, {"code": "RESERVATION_NOT_FOUND", "message": "no hold"})
            if not hold["released"]:
                for p, q in hold["basket"].items():
                    STOCK[p] += q
                hold["released"] = True
            return self._send(200, {"success": True})
        self._send(404, {"code": "NOT_FOUND", "message": "not found"})


server = HTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=server.serve_forever, daemon=True).start()
FAKE = f"http://127.0.0.1:{server.server_port}"

# ---------- Application Order en mode integration ----------
os.environ["STANDALONE"] = "0"
os.environ["USE_GRPC"] = "0"
os.environ["INVENTORY_URL"] = FAKE
os.environ["CATALOG_URL"] = FAKE
os.environ["INVENTORY_BACKOFF"] = "0.01"
SECRET = os.environ.get("JWT_SECRET")
if not SECRET:
    sys.exit("JWT_SECRET n'est pas defini.")

import psycopg2  # noqa: E402

import app as order_app  # noqa: E402

order_app.get_shipment_status = lambda order_id: "PREPARING"   # pas de vrai Shipping ici
client = order_app.app.test_client()


def tok(user="client-inventory-test"):
    now = int(time.time())
    return {"Authorization": "Bearer " + jwt.encode(
        {"sub": user, "role": "CUSTOMER", "iat": now - 60, "exp": now + 600}, SECRET, algorithm="HS256")}


def new_order(items):
    return client.post("/api/orders", headers=tok(), json={
        "customer": {"name": "Test", "address": "1 rue", "city": "Casa"}, "items": items})


results = []


def check(name, ok):
    results.append(ok)
    print(("OK  " if ok else "ECHEC"), name)


# 1) creation : orderId cree AVANT la reservation, identique a celui de la commande
r = new_order([{"productId": 17, "quantity": 2}])
oid = r.get_json().get("id") if r.status_code == 201 else None
reserves = [c for c in CALLS if c[0].endswith("/reserve")]
check("1. creation 201 et reservation envoyee", r.status_code == 201 and len(reserves) == 1)
check("2. le orderId envoye a Inventory = id de la commande", bool(oid) and reserves[0][1]["orderId"] == oid)
check("3. corps propre : productId et quantity entiers, aucun champ en trop",
      reserves[0][1]["items"] == [{"productId": 17, "quantity": 2}])
check("4. stock reserve chez Inventory (10 -> 8)", STOCK[17] == 8)

# 2) panne passagere : meme orderId a chaque tentative, une seule commande
CALLS.clear()
FAIL_NEXT_RESERVE[0] = 2
r = new_order([{"productId": 17, "quantity": 1}])
ids = {c[1]["orderId"] for c in CALLS if c[0].endswith("/reserve")}
check("5. panne passagere : 3 tentatives, un seul orderId, commande creee",
      r.status_code == 201 and len(CALLS) == 3 and len(ids) == 1 and ids == {r.get_json()["id"]})
oid2 = r.get_json()["id"]

# 3) stock insuffisant : 409 et aucune commande creee
before = client.get("/api/orders?userId=client-inventory-test", headers=tok()).get_json()
r = new_order([{"productId": 18, "quantity": 5}])
after = client.get("/api/orders?userId=client-inventory-test", headers=tok()).get_json()
check("6. stock insuffisant : 409 et aucune commande creee", r.status_code == 409 and len(before) == len(after))

# 4) annulation : release avec le meme orderId, stock rendu
CALLS.clear()
stock_before = STOCK[17]
r = client.post(f"/api/orders/{oid}/cancel", headers=tok())
rel = [c for c in CALLS if c[0].endswith("/release")]
check("7. annulation 200, release avec le meme orderId",
      r.status_code == 200 and r.get_json()["status"] == "CANCELLED" and rel and rel[0][1]["orderId"] == oid)
check("8. stock rendu (+2)", STOCK[17] == stock_before + 2)

# 5) rien de reserve pour cet orderId (404) : l'annulation continue
HOLDS.pop(oid2, None)
r = client.post(f"/api/orders/{oid2}/cancel", headers=tok())
check("9. release 404 (rien de reserve) : annulation quand meme 200", r.status_code == 200)

# 6) compensation : la base echoue apres la reservation -> release avec le meme orderId
CALLS.clear()
real_get_db = order_app.get_db


def broken_db():
    raise psycopg2.Error("base indisponible (test)")


order_app.get_db = broken_db
try:
    r = new_order([{"productId": 17, "quantity": 1}])
finally:
    order_app.get_db = real_get_db
res = [c for c in CALLS if c[0].endswith("/reserve")]
rel = [c for c in CALLS if c[0].endswith("/release")]
check("10. compensation : 500, puis release avec le meme orderId",
      r.status_code == 500 and res and rel and res[0][1]["orderId"] == rel[0][1]["orderId"])

ok = sum(results)
print(f"\n{ok}/{len(results)} tests reussis")
sys.exit(0 if ok == len(results) else 1)
