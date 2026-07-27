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
    "PDA_DB_PATH": str(Path(tmp.name) / "audit.db"),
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


def add_and_submit(client, table, product, quantity=2):
    opened = client.post(f"/api/tables/{table['id']}/open", json={"guest_count": 2, "request_id": "audit-open", "expected_version": table["version"]})
    order_id = opened.json()["order_id"]
    added = client.post(f"/api/orders/{order_id}/items", json={"product_id": product["id"], "quantity": quantity, "notes": "", "modifier_option_ids": required_modifiers(product), "client_token": "audit-item"})
    assert added.status_code == 200, added.text
    order = client.get(f"/api/orders/{order_id}").json()
    submitted = client.post(f"/api/orders/{order_id}/submit", json={"request_id": "audit-submit", "expected_version": order["version"]})
    assert submitted.status_code == 200, submitted.text
    return order_id


def run():
    with TestClient(target.app) as waiter, TestClient(target.app) as admin:
        login(waiter, "waiter1", "1234")
        login(admin, "admin", "admin123")
        bootstrap = waiter.get("/api/bootstrap").json()
        table = bootstrap["tables"][0]
        product = next(p for category in bootstrap["menu"] for p in category["products"] if p["available"] and p["price_cents"] > 0)

        # Draft lines prevent both full and split payment.
        opened = waiter.post(f"/api/tables/{table['id']}/open", json={"guest_count": 1, "request_id": "draft-open", "expected_version": table["version"]})
        draft_order = opened.json()["order_id"]
        waiter.post(f"/api/orders/{draft_order}/items", json={"product_id": product["id"], "quantity": 1, "notes": "", "modifier_option_ids": required_modifiers(product), "client_token": "draft-item"})
        current_table = next(t for t in waiter.get("/api/bootstrap").json()["tables"] if t["id"] == table["id"])
        blocked_full = waiter.post(f"/api/tables/{table['id']}/pay-close", json={"method": "card", "request_id": "draft-pay", "expected_version": current_table["version"]})
        assert blocked_full.status_code == 409, blocked_full.text
        draft = waiter.get(f"/api/orders/{draft_order}").json()
        blocked_split = waiter.post(f"/api/orders/{draft_order}/split", json={"mode": "equal", "parts": 2, "groups": [], "request_id": "draft-split", "expected_version": draft["version"]})
        assert blocked_split.status_code == 409, blocked_split.text
        waiter.request("DELETE", f"/api/order-items/{draft['items'][0]['id']}", json={"request_id": "draft-remove", "expected_version": draft["items"][0]["version"]})

        # Reuse the open order after removing its draft line.
        waiter.post(f"/api/orders/{draft_order}/items", json={"product_id": product["id"], "quantity": 3, "notes": "", "modifier_option_ids": required_modifiers(product), "client_token": "paid-item"})
        order = waiter.get(f"/api/orders/{draft_order}").json()
        waiter.post(f"/api/orders/{draft_order}/submit", json={"request_id": "paid-submit", "expected_version": order["version"]})
        order = waiter.get(f"/api/orders/{draft_order}").json()
        item = order["items"][0]
        paid = waiter.post(f"/api/orders/{draft_order}/item-payments", json={"method": "card", "items": [{"order_item_id": item["id"], "quantity": 2}], "request_id": "partial-item-pay", "expected_version": order["version"]})
        assert paid.status_code == 200 and not paid.json()["closed"], paid.text
        order = waiter.get(f"/api/orders/{draft_order}").json()

        # Paid quantity and collected value cannot be invalidated by edits/discounts/cancellation.
        reduce_paid = admin.patch(f"/api/order-items/{item['id']}", json={"quantity": 1, "notes": "", "request_id": "bad-qty", "expected_version": order["items"][0]["version"]})
        assert reduce_paid.status_code == 409, reduce_paid.text
        cancel_paid = admin.post(f"/api/order-items/{item['id']}/status", json={"status": "cancelled", "reason": "mistake", "request_id": "bad-cancel", "expected_version": order["items"][0]["version"]})
        assert cancel_paid.status_code == 409, cancel_paid.text
        excessive_discount = admin.post(f"/api/orders/{draft_order}/discount", json={"discount_cents": product["price_cents"] * 3, "reason": "test correction", "request_id": "bad-discount", "expected_version": order["version"]})
        assert excessive_discount.status_code == 409, excessive_discount.text
        mixed_split = waiter.post(f"/api/orders/{draft_order}/split", json={"mode": "equal", "parts": 2, "groups": [], "request_id": "mixed-split", "expected_version": order["version"]})
        assert mixed_split.status_code == 409, mixed_split.text

        # Status transitions cannot jump backward or skip preparation.
        invalid_status = admin.post(f"/api/order-items/{item['id']}/status", json={"status": "ready", "request_id": "skip-status", "expected_version": order["items"][0]["version"]})
        assert invalid_status.status_code == 409, invalid_status.text

        # The active administrator and final administrator cannot be disabled.
        admin_id = next(user["id"] for user in admin.get("/api/admin/overview").json()["users"] if user["username"] == "admin")
        disable_self = admin.patch(f"/api/admin/users/{admin_id}", json={"active": False})
        assert disable_self.status_code == 409, disable_self.text

        # Spoofed forwarding headers do not alter the recorded/rate-limited client IP.
        attacker = TestClient(target.app)
        attacker.post("/api/auth/login", json={"username": "ghost", "password": "wrong"}, headers={"x-forwarded-for": "203.0.113.55"})
        attempt = target.row("SELECT ip_address FROM login_attempts WHERE username='ghost' ORDER BY id DESC LIMIT 1")
        assert attempt["ip_address"] == "testclient"
        attacker.close()

        # Backups include data + manifest, never the session signing secret.
        backup = target.create_database_backup("../../unsafe name", admin_id)
        assert ".." not in backup["filename"] and "/" not in backup["filename"]
        import zipfile
        with zipfile.ZipFile(Path(os.environ["PDA_BACKUP_DIR"]) / backup["filename"]) as archive:
            assert set(archive.namelist()) == {"restaurant.db", "manifest.json"}

        print({"ok": True, "financial_guards": True, "transition_guards": True, "backup_secret_excluded": True, "proxy_spoof_blocked": True})


if __name__ == "__main__":
    run()
