import importlib
import os
import sys
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
tmp = tempfile.TemporaryDirectory()
os.environ["PDA_DB_PATH"] = str(Path(tmp.name) / "printer.db")
os.environ["PDA_SECRET_PATH"] = str(Path(tmp.name) / "secret.key")
os.environ["PDA_BACKUP_DIR"] = str(Path(tmp.name) / "backups")
os.environ["PDA_CERT_DIR"] = str(Path(tmp.name) / "certs")
os.environ["PDA_DISABLE_SCHEDULER"] = "1"
import app as target
importlib.reload(target)


def required_modifiers(product):
    return [group["options"][0]["id"] for group in product.get("modifier_groups", []) if group["required"]]


def run():
    printed = []
    target.windows_printers = lambda: [
        {"name": "Test Thermal 80mm", "default": True, "supports_raw": True},
        {"name": "Microsoft Print to PDF", "default": False, "supports_raw": False},
    ]
    target._raw_print = lambda printer, text, document: printed.append((printer, text, document))
    with TestClient(target.app) as admin, TestClient(target.app) as waiter:
        login = admin.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        assert login.status_code == 200, login.text
        login = waiter.post("/api/auth/login", json={"username": "waiter1", "password": "1234"})
        assert login.status_code == 200, login.text
        printers = admin.get("/api/admin/printers")
        assert printers.status_code == 200 and printers.json()["printers"][0]["default"]
        selected = admin.post("/api/admin/printer", json={"printer_name": "Test Thermal 80mm"})
        assert selected.status_code == 200, selected.text
        tested = admin.post("/api/admin/printer/test")
        assert tested.status_code == 200, tested.text
        assert printed and printed[0][0] == "Test Thermal 80mm" and "PRINTER TEST" in printed[0][1]
        virtual = admin.post("/api/admin/printer", json={"printer_name": "Microsoft Print to PDF"})
        assert virtual.status_code == 422 and "not a thermal printer" in virtual.text
        pdf_test = admin.post("/api/admin/printer/test-pdf")
        assert pdf_test.status_code == 200
        assert pdf_test.headers["content-type"] == "application/pdf"
        assert pdf_test.content.startswith(b"%PDF-1.4") and pdf_test.content.rstrip().endswith(b"%%EOF")
        assert int(pdf_test.headers["content-length"]) == len(pdf_test.content)

        bootstrap = waiter.get("/api/bootstrap").json()
        table = bootstrap["tables"][0]
        product = next(product for category in bootstrap["menu"] for product in category["products"] if product["available"])
        opened = waiter.post(f"/api/tables/{table['id']}/open", json={"guest_count": 1, "request_id": "printer-open", "expected_version": table["version"]})
        assert opened.status_code == 200, opened.text
        order_id = opened.json()["order_id"]
        added = waiter.post(f"/api/orders/{order_id}/items", json={"product_id": product["id"], "quantity": 2, "notes": "", "modifier_option_ids": required_modifiers(product), "client_token": "printer-item"})
        assert added.status_code == 200, added.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        submitted = waiter.post(f"/api/orders/{order_id}/submit", json={"request_id": "printer-submit", "expected_version": order["version"]})
        assert submitted.status_code == 200, submitted.text
        for _ in range(20):
            if any(document.startswith("PDA order") for _, _, document in printed):break
            time.sleep(0.05)
        order_jobs = [(text, document) for _, text, document in printed if document.startswith("PDA order")]
        assert len(order_jobs) == 1 and "ORDER TICKET" in order_jobs[0][0] and product["name"] in order_jobs[0][0]
        order = waiter.get(f"/api/orders/{order_id}").json()
        item = order["items"][0]
        paid = waiter.post(f"/api/orders/{order_id}/item-payments", json={"method": "card", "items": [{"order_item_id": item["id"], "quantity": 1}], "request_id": "printer-pay", "expected_version": order["version"]})
        assert paid.status_code == 200, paid.text
        time.sleep(0.1)
        assert not any(document.startswith("PDA payment") for _, _, document in printed)
        report = admin.get("/api/admin/overview").json()["report"]
        assert report["sales_cents"] == item["unit_price_cents"]
        assert report["week_sales_cents"] == item["unit_price_cents"]
        assert report["week_order_count"] == 1 and report["week_start"] <= report["week_end"]
        disabled = admin.post("/api/admin/printer", json={"printer_name": ""})
        assert disabled.status_code == 200, disabled.text
        print({"ok": True, "printer": "Test Thermal 80mm", "order_ticket": True, "payment_receipt_printed": False})


if __name__ == "__main__":
    run()
