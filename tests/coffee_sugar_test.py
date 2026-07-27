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
    "PDA_DB_PATH": str(Path(tmp.name) / "coffee.db"),
    "PDA_SECRET_PATH": str(Path(tmp.name) / "secret.key"),
    "PDA_BACKUP_DIR": str(Path(tmp.name) / "backups"),
    "PDA_CERT_DIR": str(Path(tmp.name) / "certs"),
    "PDA_DISABLE_SCHEDULER": "1",
})
import app as target
importlib.reload(target)


def run():
    with TestClient(target.app) as waiter:
        login = waiter.post("/api/auth/login", json={"username": "waiter1", "password": "1234"})
        assert login.status_code == 200, login.text
        bootstrap = waiter.get("/api/bootstrap").json()
        coffee_products = [
            product for category in bootstrap["menu"] if category["slug"] == "coffee"
            for product in category["products"]
        ]
        other_products = [
            product for category in bootstrap["menu"] if category["slug"] != "coffee"
            for product in category["products"]
        ]
        assert coffee_products
        expected = ["Χωρίς ζάχαρη", "50% ζάχαρη", "Με ζάχαρη"]
        for product in coffee_products:
            groups = [group for group in product["modifier_groups"] if group["name"] == "Ζάχαρη"]
            assert len(groups) == 1
            assert groups[0]["required"] == 1 and groups[0]["min_select"] == 1 and groups[0]["max_select"] == 1
            assert [option["name"] for option in groups[0]["options"]] == expected
            assert all(option["price_cents"] == 0 for option in groups[0]["options"])
        assert all(
            group["name"] != "Ζάχαρη"
            for product in other_products for group in product["modifier_groups"]
        )

        table = bootstrap["tables"][0]
        opened = waiter.post(
            f"/api/tables/{table['id']}/open",
            json={"guest_count": 1, "request_id": "coffee-open", "expected_version": table["version"]},
        )
        assert opened.status_code == 200, opened.text
        order_id = opened.json()["order_id"]
        coffee = coffee_products[0]
        sugar = next(group for group in coffee["modifier_groups"] if group["name"] == "Ζάχαρη")
        missing = waiter.post(
            f"/api/orders/{order_id}/items",
            json={"product_id": coffee["id"], "quantity": 1, "notes": "", "modifier_option_ids": [], "client_token": "no-sugar-choice"},
        )
        assert missing.status_code == 422
        for index, option in enumerate(sugar["options"]):
            added = waiter.post(
                f"/api/orders/{order_id}/items",
                json={"product_id": coffee["id"], "quantity": 1, "notes": "", "modifier_option_ids": [option["id"]], "client_token": f"sugar-{index}"},
            )
            assert added.status_code == 200, added.text
        order = waiter.get(f"/api/orders/{order_id}").json()
        selected = [item["modifiers"][0]["option_name"] for item in order["items"]]
        assert selected == expected
        print({"ok": True, "coffee_products": len(coffee_products), "choice_count": len(selected), "non_coffee_unchanged": True})


if __name__ == "__main__":
    run()
