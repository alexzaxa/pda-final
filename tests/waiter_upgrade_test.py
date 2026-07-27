import importlib
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
tmp = tempfile.TemporaryDirectory()
os.environ.update({
    "PDA_DB_PATH": str(Path(tmp.name) / "waiter-upgrade.db"),
    "PDA_SECRET_PATH": str(Path(tmp.name) / "secret.key"),
    "PDA_BACKUP_DIR": str(Path(tmp.name) / "backups"),
    "PDA_CERT_DIR": str(Path(tmp.name) / "certs"),
    "PDA_DISABLE_SCHEDULER": "1",
})
import app as target
importlib.reload(target)


def login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def required_modifiers(product):
    return [group["options"][0]["id"] for group in product.get("modifier_groups", []) if group["required"]]


def run():
    with TestClient(target.app) as waiter, TestClient(target.app) as register:
        login(waiter, "waiter1", "1234")
        login(register, "register", "register123")
        bootstrap = waiter.get("/api/bootstrap").json()
        table = bootstrap["tables"][0]
        coffee = next(product for category in bootstrap["menu"] if category["slug"] == "coffee" for product in category["products"] if product["available"])

        favorite = waiter.post(f"/api/products/{coffee['id']}/favorite", json={"favorite": True})
        assert favorite.status_code == 200, favorite.text
        preferences = waiter.get("/api/bootstrap").json()["menu_preferences"]
        assert coffee["id"] in preferences["favorites"]

        opened = waiter.post(
            f"/api/tables/{table['id']}/open",
            json={"guest_count": 3, "request_id": "waiter-upgrade-open", "expected_version": table["version"]},
        )
        assert opened.status_code == 200, opened.text
        order_id = opened.json()["order_id"]
        invalid_seat = waiter.post(
            f"/api/orders/{order_id}/items",
            json={"product_id": coffee["id"], "quantity": 1, "notes": "", "modifier_option_ids": required_modifiers(coffee), "seat_number": 51, "client_token": "invalid-seat"},
        )
        assert invalid_seat.status_code == 422
        added = waiter.post(
            f"/api/orders/{order_id}/items",
            json={"product_id": coffee["id"], "quantity": 2, "notes": "first round", "modifier_option_ids": required_modifiers(coffee), "seat_number": 2, "client_token": "seat-two"},
        )
        assert added.status_code == 200, added.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        assert order["items"][0]["seat_number"] == 2
        submitted = waiter.post(
            f"/api/orders/{order_id}/submit",
            json={"request_id": "waiter-upgrade-submit", "expected_version": order["version"]},
        )
        assert submitted.status_code == 200, submitted.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        repeated = waiter.post(
            f"/api/orders/{order_id}/repeat-last-round",
            json={"request_id": "repeat-round", "expected_version": order["version"]},
        )
        assert repeated.status_code == 200 and repeated.json()["created_items"] == 1, repeated.text
        duplicate = waiter.post(
            f"/api/orders/{order_id}/repeat-last-round",
            json={"request_id": "repeat-round", "expected_version": order["version"]},
        )
        assert duplicate.status_code == 200 and duplicate.json()["created_items"] == 1
        order = waiter.get(f"/api/orders/{order_id}").json()
        assert len(order["items"]) == 2
        copied = order["items"][1]
        assert copied["status"] == "draft" and copied["seat_number"] == 2 and copied["quantity"] == 2
        assert [modifier["option_name"] for modifier in copied["modifiers"]] == [modifier["option_name"] for modifier in order["items"][0]["modifiers"]]
        assert coffee["id"] in waiter.get("/api/bootstrap").json()["menu_preferences"]["recent"]

        submitted = waiter.post(
            f"/api/orders/{order_id}/submit",
            json={"request_id": "repeat-submit", "expected_version": order["version"]},
        )
        assert submitted.status_code == 200, submitted.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        started = register.post(
            f"/api/register/orders/{order_id}/start-all",
            json={"request_id": "repeat-start", "expected_version": order["version"]},
        )
        assert started.status_code == 200, started.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        ready_item = order["items"][0]
        ready = register.post(
            f"/api/order-items/{ready_item['id']}/status",
            json={"status": "ready", "request_id": "seat-ready", "expected_version": ready_item["version"]},
        )
        assert ready.status_code == 200, ready.text
        table_state = next(item for item in waiter.get("/api/bootstrap").json()["tables"] if item["id"] == table["id"])
        assert table_state["ready_items"] == 1 and table_state["preparing_items"] == 1
        assert table_state["last_activity_at"]
        print({"ok": True, "seat": 2, "favorite": True, "recent": True, "repeated": 1, "ready_urgency": True})


if __name__ == "__main__":
    run()
