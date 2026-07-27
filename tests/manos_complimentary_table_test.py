import importlib
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient


root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
temporary = tempfile.TemporaryDirectory()
os.environ["PDA_DB_PATH"] = str(Path(temporary.name) / "test.db")
os.environ["PDA_SECRET_PATH"] = str(Path(temporary.name) / "secret.key")
os.environ["PDA_BACKUP_DIR"] = str(Path(temporary.name) / "backups")
os.environ["PDA_CERT_DIR"] = str(Path(temporary.name) / "certs")
os.environ["PDA_DISABLE_SCHEDULER"] = "1"
import app as target

importlib.reload(target)


def login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def run():
    with TestClient(target.app) as waiter, TestClient(target.app) as register, TestClient(target.app) as admin:
        login(waiter, "waiter1", "1234")
        login(register, "register", "register123")
        login(admin, "admin", "admin123")

        waiter_bootstrap = waiter.get("/api/bootstrap").json()
        special = next(table for table in waiter_bootstrap["tables"] if table["name"] == "MANOS")
        assert special["is_complimentary"] == 1
        assert waiter_bootstrap["tables"][-1]["id"] == special["id"]
        admin_bootstrap = admin.get("/api/bootstrap").json()
        assert all(table["name"] != "MANOS" for table in admin_bootstrap["tables"])

        denied_open = admin.post(
            f"/api/tables/{special['id']}/open",
            json={"guest_count": 1, "request_id": "admin-special-open", "expected_version": special["version"]},
        )
        assert denied_open.status_code == 403
        opened = waiter.post(
            f"/api/tables/{special['id']}/open",
            json={"guest_count": 1, "request_id": "waiter-special-open", "expected_version": special["version"]},
        )
        assert opened.status_code == 200, opened.text
        order_id = opened.json()["order_id"]

        product = next(product for category in waiter_bootstrap["menu"] for product in category["products"] if product["available"])
        modifiers = [group["options"][0]["id"] for group in product.get("modifier_groups", []) if group["required"]]
        added = waiter.post(
            f"/api/orders/{order_id}/items",
            json={"product_id": product["id"], "quantity": 2, "notes": "", "modifier_option_ids": modifiers, "client_token": "free-product"},
        )
        assert added.status_code == 200, added.text
        draft = waiter.get(f"/api/orders/{order_id}").json()
        assert draft["table_name"] == "MANOS"
        assert draft["items"][0]["unit_price_cents"] == 0
        assert draft["totals"]["total_cents"] == 0

        normal_table = next(table for table in waiter_bootstrap["tables"] if not table["is_complimentary"])
        special_current = next(table for table in waiter.get("/api/bootstrap").json()["tables"] if table["id"] == special["id"])
        moved = waiter.post(
            f"/api/tables/{special['id']}/move",
            json={"target_table_id": normal_table["id"], "request_id": "no-free-transfer", "expected_version": special_current["version"]},
        )
        assert moved.status_code == 409

        submitted = waiter.post(
            f"/api/orders/{order_id}/submit",
            json={"request_id": "submit-free-order", "expected_version": draft["version"]},
        )
        assert submitted.status_code == 200, submitted.text
        register_order = next(order for order in register.get("/api/register/orders").json() if order["id"] == order_id)
        assert register_order["totals"]["total_cents"] == 0
        assert register_order["items"][0]["unit_price_cents"] == 0
        payment_order = next(order for order in register.get("/api/register/payment-orders").json() if order["id"] == order_id)
        assert payment_order["totals"]["balance_cents"] == 0

        special_current = next(table for table in waiter.get("/api/bootstrap").json()["tables"] if table["id"] == special["id"])
        too_early = waiter.post(
            f"/api/tables/{special['id']}/close-complimentary",
            json={"request_id": "too-early", "expected_version": special_current["version"]},
        )
        assert too_early.status_code == 409

        started = register.post(
            f"/api/register/orders/{order_id}/start-all",
            json={"request_id": "start-free", "expected_version": register_order["version"]},
        )
        assert started.status_code == 200, started.text
        preparing = next(order for order in register.get("/api/register/orders").json() if order["id"] == order_id)["items"][0]
        ready = register.post(
            f"/api/order-items/{preparing['id']}/status",
            json={"status": "ready", "expected_version": preparing["version"], "request_id": "ready-free", "reason": ""},
        )
        assert ready.status_code == 200, ready.text
        ready_item = next(order for order in register.get("/api/register/orders").json() if order["id"] == order_id)["items"][0]
        collected = register.post(
            f"/api/order-items/{ready_item['id']}/status",
            json={"status": "completed", "expected_version": ready_item["version"], "request_id": "collect-free", "reason": ""},
        )
        assert collected.status_code == 200, collected.text

        special_current = next(table for table in waiter.get("/api/bootstrap").json()["tables"] if table["id"] == special["id"])
        close_payload = {"request_id": "close-free", "expected_version": special_current["version"]}
        assert register.post(f"/api/tables/{special['id']}/close-complimentary", json=close_payload).status_code == 403
        assert admin.post(f"/api/tables/{special['id']}/close-complimentary", json=close_payload).status_code == 403
        closed = waiter.post(f"/api/tables/{special['id']}/close-complimentary", json=close_payload)
        assert closed.status_code == 200, closed.text
        assert closed.json()["total_cents"] == 0

        final_order = waiter.get(f"/api/orders/{order_id}").json()
        assert final_order["status"] == "closed"
        assert final_order["payment_status"] == "paid"
        assert final_order["payment_method"] == "complimentary"
        final_special = next(table for table in waiter.get("/api/bootstrap").json()["tables"] if table["id"] == special["id"])
        assert final_special["current_order_id"] is None and final_special["status"] == "closed"
        overview = admin.get("/api/admin/overview").json()
        assert all(table["name"] != "MANOS" for table in overview["tables"])
        assert all(order["table_name"] != "MANOS" for order in overview["closed_orders"])
        with target.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM payments WHERE order_id=?", (order_id,)).fetchone()[0] == 0

        print({"ok": True, "waiter_only_table": "MANOS", "register_total_cents": 0, "closed_free": True})


if __name__ == "__main__":
    run()
