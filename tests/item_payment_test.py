import importlib
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
tmp = tempfile.TemporaryDirectory()
os.environ["PDA_DB_PATH"] = str(Path(tmp.name) / "payments.db")
os.environ["PDA_SECRET_PATH"] = str(Path(tmp.name) / "secret.key")
os.environ["PDA_BACKUP_DIR"] = str(Path(tmp.name) / "backups")
os.environ["PDA_CERT_DIR"] = str(Path(tmp.name) / "certs")
os.environ["PDA_DISABLE_SCHEDULER"] = "1"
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
        products = [product for category in bootstrap["menu"] for product in category["products"] if product["available"]][:3]
        assert len(products) == 3
        opened = waiter.post(f"/api/tables/{table['id']}/open", json={"guest_count": 3, "request_id": "open-items", "expected_version": table["version"]})
        assert opened.status_code == 200, opened.text
        order_id = opened.json()["order_id"]
        quantities = [2, 1, 1]
        for index, (product, quantity) in enumerate(zip(products, quantities), 1):
            added = waiter.post(f"/api/orders/{order_id}/items", json={"product_id": product["id"], "quantity": quantity, "notes": "", "modifier_option_ids": required_modifiers(product), "client_token": f"pay-item-{index}"})
            assert added.status_code == 200, added.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        submitted = waiter.post(f"/api/orders/{order_id}/submit", json={"request_id": "submit-items", "expected_version": order["version"]})
        assert submitted.status_code == 200, submitted.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        started = register.post(f"/api/register/orders/{order_id}/start-all", json={"request_id": "start-all-items", "expected_version": order["version"]})
        assert started.status_code == 200, started.text
        assert started.json()["started_items"] == 3
        order = waiter.get(f"/api/orders/{order_id}").json()
        assert all(item["status"] == "preparing" for item in order["items"])
        coffee, burger, beer = order["items"]

        first = waiter.post(f"/api/orders/{order_id}/item-payments", json={
            "method": "cash",
            "items": [{"order_item_id": coffee["id"], "quantity": 1}, {"order_item_id": burger["id"], "quantity": 1}],
            "amount_tendered_cents": coffee["unit_price_cents"] + burger["unit_price_cents"] + 500,
            "request_id": "item-payment-1",
            "expected_version": order["version"],
        })
        assert first.status_code == 200, first.text
        assert first.json()["closed"] is False
        receipt = waiter.get(first.json()["receipt_url"])
        assert receipt.status_code == 200
        assert coffee["product_name"] in receipt.text and burger["product_name"] in receipt.text
        assert beer["product_name"] not in receipt.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        states = {item["id"]: item for item in order["items"]}
        assert states[coffee["id"]]["payment_state"] == "partial" and states[coffee["id"]]["paid_quantity"] == 1
        assert states[burger["id"]]["payment_state"] == "paid"
        assert states[beer["id"]]["payment_state"] == "unpaid"

        duplicate = waiter.post(f"/api/orders/{order_id}/item-payments", json={
            "method": "card", "items": [{"order_item_id": coffee["id"], "quantity": 2}],
            "request_id": "item-payment-duplicate", "expected_version": order["version"],
        })
        assert duplicate.status_code == 409, duplicate.text

        register_orders = register.get("/api/register/payment-orders")
        assert register_orders.status_code == 200 and register_orders.json()[0]["payments"]
        order = register_orders.json()[0]
        second = register.post(f"/api/orders/{order_id}/item-payments", json={
            "method": "card",
            "items": [{"order_item_id": coffee["id"], "quantity": 1}, {"order_item_id": beer["id"], "quantity": 1}],
            "request_id": "item-payment-2", "expected_version": order["version"],
        })
        assert second.status_code == 200, second.text
        assert second.json()["closed"] is True
        closed_table = next(item for item in waiter.get("/api/bootstrap").json()["tables"] if item["id"] == table["id"])
        assert closed_table["current_order_id"] is None

        corrected = register.post(f"/api/payments/{second.json()['payment_id']}/void", json={
            "request_id": "correct-payment", "reason": "wrong payment method",
            "manager_username": "admin", "manager_password": "admin123",
        })
        assert corrected.status_code == 200, corrected.text
        reopened = register.get("/api/register/payment-orders").json()[0]
        assert reopened["payment_status"] == "partial"
        assert any(payment["id"] == second.json()["payment_id"] and payment["voided"] for payment in reopened["payments"])
        print({"ok": True, "partial_payment": first.json()["payment_id"], "closed_then_corrected": second.json()["payment_id"]})


if __name__ == "__main__":
    run()
