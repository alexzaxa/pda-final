import importlib
import os
import sys
import tempfile
from datetime import date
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
    return response.json()


def modifiers_for(product):
    return [group["options"][0]["id"] for group in product.get("modifier_groups", []) if group["required"]]


def add_product(client, order_id, product, quantity, token):
    response = client.post(
        f"/api/orders/{order_id}/items",
        json={
            "product_id": product["id"],
            "quantity": quantity,
            "notes": "",
            "modifier_option_ids": modifiers_for(product),
            "client_token": token,
        },
    )
    assert response.status_code == 200, response.text


def run():
    with (
        TestClient(target.app) as waiter,
        TestClient(target.app) as register,
        TestClient(target.app) as manos,
        TestClient(target.app) as admin,
    ):
        login(waiter, "waiter1", "1234")
        login(register, "register", "register123")
        manos_login = login(manos, "MANOS", "manos12345")
        login(admin, "admin", "admin123")
        assert manos_login["role"] == "admin"
        assert manos.get("/admin").status_code == 200
        register_page = register.get("/register")
        assert register_page.status_code == 200
        assert '/static/register-manifest.webmanifest' in register_page.text
        assert 'Test Sound &amp; Notifications' in register_page.text
        service_worker = register.get("/register-sw.js")
        assert service_worker.status_code == 200
        assert service_worker.headers["service-worker-allowed"] == "/"
        assert "notificationclick" in service_worker.text
        manifest = register.get("/static/register-manifest.webmanifest")
        assert manifest.status_code == 200
        assert manifest.json()["start_url"] == "/register"

        bootstrap = waiter.get("/api/bootstrap").json()
        assert [table["id"] for table in bootstrap["tables"] if not table["is_complimentary"]] == list(range(1, 28))
        assert [table["name"] for table in bootstrap["tables"] if table["is_complimentary"]] == ["MANOS"]
        table = bootstrap["tables"][4]
        opened = waiter.post(
            f"/api/tables/{table['id']}/open",
            json={"guest_count": 2, "request_id": "open-table-five", "expected_version": table["version"]},
        )
        assert opened.status_code == 200, opened.text
        order_id = opened.json()["order_id"]
        available = [product for category in bootstrap["menu"] for product in category["products"] if product["available"]]
        first_product, second_product, deleted_draft_product = available[:3]
        add_product(waiter, order_id, first_product, 3, "manos-alert-first-item")
        add_product(waiter, order_id, second_product, 1, "manos-alert-second-item")
        add_product(waiter, order_id, deleted_draft_product, 2, "waiter-deletion-report-item")
        order = waiter.get(f"/api/orders/{order_id}").json()
        deleted_draft = next(item for item in order["items"] if item["product_name"] == deleted_draft_product["name"])
        deleted_response = waiter.request(
            "DELETE",
            f"/api/order-items/{deleted_draft['id']}",
            json={"request_id": "waiter-deletion-report-delete", "expected_version": deleted_draft["version"], "reason": ""},
        )
        assert deleted_response.status_code == 200, deleted_response.text
        assert waiter.get("/api/manos/removal-report").status_code == 403
        assert admin.get("/api/manos/removal-report").status_code == 403
        deletion_report = manos.get("/api/manos/removal-report")
        assert deletion_report.status_code == 200, deletion_report.text
        deletion_payload = deletion_report.json()
        deletion = next(item for item in deletion_payload["removals"] if item["product_name"] == deleted_draft_product["name"])
        assert deletion["waiter_name"] == "Αφροδίτη"
        assert deletion["table_name"] == "Τραπέζι 5"
        assert deletion["quantity"] == 2
        assert deletion["removal_type"] == "draft_deleted"
        assert any(waiter_row["display_name"] == "Αφροδίτη" and waiter_row["deleted_quantity"] == 2 for waiter_row in deletion_payload["waiters"])
        order = waiter.get(f"/api/orders/{order_id}").json()

        with register.websocket_connect("/ws") as socket:
            assert socket.receive_json()["event"] == "connected"
            submitted = waiter.post(
                f"/api/orders/{order_id}/submit",
                json={"request_id": "genuine-new-order", "expected_version": order["version"]},
            )
            assert submitted.status_code == 200, submitted.text
            event = socket.receive_json()
        assert event["event"] == "order_submitted"
        payload = event["data"]
        assert payload["notification_id"] == "order-submitted:genuine-new-order"
        assert payload["table_name"] == "Τραπέζι 5"
        assert payload["waiter_name"] == "Αφροδίτη"
        assert payload["order_time"]
        assert payload["new_item_count"] == 4
        assert payload["new_line_count"] == 2
        pending_notifications = register.get("/api/register/notifications").json()
        assert [item["notification_id"] for item in pending_notifications] == [payload["notification_id"]]
        acknowledged = register.post(
            f"/api/register/notifications/{payload['notification_id']}/acknowledge"
        )
        assert acknowledged.status_code == 200, acknowledged.text
        assert register.get("/api/register/notifications").json() == []

        duplicate = waiter.post(
            f"/api/orders/{order_id}/submit",
            json={"request_id": "genuine-new-order", "expected_version": order["version"]},
        )
        assert duplicate.status_code == 200 and duplicate.json() == submitted.json()

        submitted_order = manos.get(f"/api/orders/{order_id}").json()
        selected_item, remaining_item = submitted_order["items"][:2]
        removal_payload = {
            "items": [{"item_id": selected_item["id"], "quantity": 1}],
            "reason": "Customer cancellation",
            "confirmed": True,
            "expected_version": submitted_order["version"],
            "request_id": "manos-remove-one-product",
        }
        endpoint = f"/api/manos/orders/{order_id}/remove-items"
        assert waiter.post(endpoint, json=removal_payload).status_code == 403
        assert register.post(endpoint, json=removal_payload).status_code == 403
        assert admin.post(endpoint, json=removal_payload).status_code == 403
        assert manos.post(endpoint, json={**removal_payload, "request_id": "not-confirmed", "confirmed": False}).status_code == 422

        removed = manos.post(endpoint, json=removal_payload)
        assert removed.status_code == 200, removed.text
        assert removed.json()["removed_item_ids"] == [selected_item["id"]]
        assert removed.json()["removed_quantity"] == 1

        overview = manos.get("/api/admin/overview").json()
        assert [item["id"] for item in overview["tables"]] == list(range(1, 28))
        active_table = next(item for item in overview["tables"] if item["id"] == table["id"])
        assert active_table["current_order_id"] == order_id and active_table["status"] != "closed"
        updated_order = manos.get(f"/api/orders/{order_id}").json()
        removed_line = next(item for item in updated_order["items"] if item["id"] == selected_item["id"])
        kept_line = next(item for item in updated_order["items"] if item["id"] == remaining_item["id"])
        assert removed_line["status"] != "cancelled"
        assert removed_line["quantity"] == 2
        assert kept_line["status"] != "cancelled"
        assert updated_order["totals"]["subtotal_cents"] == (
            removed_line["quantity"] * removed_line["unit_price_cents"]
            + kept_line["quantity"] * kept_line["unit_price_cents"]
        )
        audit = next(item for item in overview["audit"] if item["action"] == "manos_remove_items")
        assert audit["user_name"] == "MANOS"
        assert "table=Τραπέζι 5" in audit["details"]
        assert "status=Products removed" in audit["details"]
        assert first_product["name"] in audit["details"]
        assert f"1x {first_product['name']}" in audit["details"]

        admin_remove = admin.request(
            "DELETE",
            f"/api/order-items/{kept_line['id']}",
            json={"request_id": "admin-cannot-remove-sent", "expected_version": kept_line["version"], "reason": "Not allowed"},
        )
        assert admin_remove.status_code == 403
        assert manos.post(f"/api/tables/{table['id']}/close-without-payment", json={}).status_code == 404
        with target.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM payments WHERE order_id=?", (order_id,)).fetchone()[0] == 0

        today = date.today().isoformat()
        custom_report = admin.get(f"/api/admin/report?start={today}&end={today}")
        assert custom_report.status_code == 200, custom_report.text
        report_payload = custom_report.json()
        assert {"payment_methods", "waiters", "products", "complimentary_quantity"} <= report_payload.keys()

        print({"ok": True, "manos_partial_removal": True, "register_notification_ack": True, "custom_report": True, "fixed_tables": True})


if __name__ == "__main__":
    run()
