import os
import subprocess
import sys

import pytest

import app as leftovers


@pytest.fixture
def client(tmp_path):
    leftovers.app.config.update(DB_PATH=str(tmp_path / "test.db"), TESTING=True)
    leftovers.init_db()
    c = leftovers.app.test_client()
    c.post("/login", data={"password": leftovers.app.config["APP_PASSWORD"]})
    return c


def make_labels(client, count=2, fmt="sheet"):
    res = client.post("/labels/print", data={"count": count, "format": fmt})
    assert res.status_code == 200
    assert res.data.startswith(b"%PDF")


def import_app(tmp_path, **env):
    env = {k: v for k, v in os.environ.items()
           if k not in ("LEFTOVERS_DEV", "SECRET_KEY", "APP_PASSWORD")} | env
    env["DB_PATH"] = str(tmp_path / "test.db")
    return subprocess.run([sys.executable, "-c", "import app"], env=env,
                          cwd=os.path.dirname(leftovers.__file__), capture_output=True, text=True)


def test_refuses_to_start_without_secrets(tmp_path):
    res = import_app(tmp_path)
    assert res.returncode != 0
    assert "SECRET_KEY environment variable must be set" in res.stderr

    res = import_app(tmp_path, SECRET_KEY="x")
    assert res.returncode != 0
    assert "APP_PASSWORD environment variable must be set" in res.stderr

    assert import_app(tmp_path, SECRET_KEY="x", APP_PASSWORD="y").returncode == 0


def test_requires_login(tmp_path):
    leftovers.app.config.update(DB_PATH=str(tmp_path / "test.db"))
    leftovers.init_db()
    c = leftovers.app.test_client()
    assert c.get("/api/items").status_code == 401
    assert c.get("/").status_code == 302


def test_full_lifecycle(client):
    make_labels(client)
    assert client.get("/api/labels/LO-0001").json == {"code": "LO-0001", "item": None}

    res = client.post("/api/items", json={"label_code": "lo-0001", "name": "Chili"})
    assert res.status_code == 201
    item = res.json
    assert item["stored_at"] and item["removed_at"] is None

    assert client.post("/api/items", json={"label_code": "LO-0001", "name": "Soup"}).status_code == 409
    assert [i["name"] for i in client.get("/api/items").json] == ["Chili"]

    res = client.post(f"/api/items/{item['id']}/remove", json={"outcome": "eaten"})
    assert res.json["outcome"] == "eaten"
    assert client.get("/api/items").json == []
    # Label is free again.
    assert client.post("/api/items", json={"label_code": "LO-0001", "name": "Soup"}).status_code == 201


def test_history_includes_removed_items_with_outcome(client):
    make_labels(client)
    for code, name, outcome in [("LO-0001", "Chili", "eaten"), ("LO-0002", "Soup", "tossed")]:
        item = client.post("/api/items", json={"label_code": code, "name": name}).json
        client.post(f"/api/items/{item['id']}/remove", json={"outcome": outcome})
    client.post("/api/items", json={"label_code": "LO-0001", "name": "Rice"})

    items = {i["name"]: i for i in client.get("/api/items?active=0").json}
    assert items["Chili"]["outcome"] == "eaten" and items["Chili"]["removed_at"]
    assert items["Soup"]["outcome"] == "tossed" and items["Soup"]["removed_at"]
    assert items["Rice"]["removed_at"] is None

    page = client.get("/").get_data(as_text=True)
    assert 'id="view-history"' in page and 'id="search"' in page


def test_unknown_label(client):
    assert client.get("/api/labels/LO-9999").status_code == 404
    assert client.post("/api/items", json={"label_code": "LO-9999", "name": "X"}).status_code == 404


def test_label_numbering_continues_and_roll_format(client):
    make_labels(client, 2)
    make_labels(client, 1, fmt="roll")
    assert client.get("/api/labels/LO-0003").status_code == 200


def test_label_link_redirects(client):
    res = client.get("/l/lo-0005")
    assert res.status_code == 302
    assert res.location.endswith("/?label=LO-0005")


def test_backdated_item_and_date_edit(client):
    from datetime import datetime, timedelta, timezone
    make_labels(client)
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0)

    res = client.post("/api/items", json={"label_code": "LO-0001", "name": "Chili",
                                          "stored_at": yesterday.isoformat()})
    assert res.status_code == 201
    item = res.json
    assert item["stored_at"] == yesterday.isoformat()

    two_days = yesterday - timedelta(days=1)
    res = client.patch(f"/api/items/{item['id']}", json={"stored_at": two_days.isoformat()})
    assert res.status_code == 200 and res.json["stored_at"] == two_days.isoformat()

    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    for bad in [future, "2026-01-01T12:00:00", "not a date", None]:
        assert client.patch(f"/api/items/{item['id']}", json={"stored_at": bad}).status_code == 400
    assert client.post("/api/items", json={"label_code": "LO-0002", "name": "Soup",
                                           "stored_at": future}).status_code == 400

    client.post(f"/api/items/{item['id']}/remove", json={"outcome": "eaten"})
    assert client.patch(f"/api/items/{item['id']}",
                        json={"stored_at": two_days.isoformat()}).status_code == 404


def test_freezer_barcode_flow(client):
    # Unknown barcode: no name yet, nothing stocked.
    assert client.get("/api/barcodes/012345678905").json == {
        "barcode": "012345678905", "name": None, "items": []}

    res = client.post("/api/freezer", json={"barcode": "012345678905", "name": "Peas",
                                            "freezer": "garage", "quantity": 2})
    assert res.status_code == 201
    peas = res.json
    assert peas["quantity"] == 2 and peas["added_at"] and peas["best_by"] is None

    # The EAN-13 form of the same UPC is the same product; the name is remembered.
    info = client.get("/api/barcodes/0012345678905").json
    assert info["name"] == "Peas" and [i["id"] for i in info["items"]] == [peas["id"]]

    # Same product, freezer and best-by: the count goes up instead of a new entry.
    res = client.post("/api/freezer", json={"barcode": "0012345678905", "name": "Frozen peas",
                                            "freezer": "garage"})
    assert res.status_code == 200 and res.json["id"] == peas["id"] and res.json["quantity"] == 3
    assert client.get("/api/barcodes/012345678905").json["name"] == "Frozen peas"

    # Different freezer or best-by date: a separate entry.
    other = client.post("/api/freezer", json={"barcode": "012345678905", "name": "Frozen peas",
                                              "freezer": "kitchen", "best_by": "2027-03-01"})
    assert other.status_code == 201 and other.json["best_by"] == "2027-03-01"

    garage = client.get("/api/freezer?freezer=garage").json
    assert [(i["name"], i["quantity"]) for i in garage] == [("Frozen peas", 3)]
    assert len(client.get("/api/freezer").json) == 2


def test_freezer_use_move_and_history(client):
    item = client.post("/api/freezer", json={"name": "Ice cream", "freezer": "kitchen",
                                             "quantity": 2}).json
    assert item["barcode"] is None

    res = client.patch(f"/api/freezer/{item['id']}", json={"delta": -1})
    assert res.json["quantity"] == 1 and res.json["emptied_at"] is None

    res = client.patch(f"/api/freezer/{item['id']}",
                       json={"freezer": "garage", "best_by": "2027-01-15"})
    assert res.json["freezer"] == "garage" and res.json["best_by"] == "2027-01-15"
    res = client.patch(f"/api/freezer/{item['id']}", json={"best_by": ""})
    assert res.json["best_by"] is None

    res = client.patch(f"/api/freezer/{item['id']}", json={"delta": -1})
    assert res.json["quantity"] == 0 and res.json["emptied_at"]
    assert client.get("/api/freezer").json == []
    assert [i["id"] for i in client.get("/api/freezer?active=0").json] == [item["id"]]
    # Used up: no further changes.
    assert client.patch(f"/api/freezer/{item['id']}", json={"delta": 1}).status_code == 404


def test_freezer_validation(client):
    good = {"name": "Pizza", "freezer": "kitchen"}
    for bad in [{"name": ""}, {"freezer": "fridge"}, {"quantity": 0}, {"quantity": "lots"},
                {"best_by": "soon"}, {"barcode": "abc"}]:
        assert client.post("/api/freezer", json=good | bad).status_code == 400
    assert client.get("/api/barcodes/LO-0001").status_code == 400

    item = client.post("/api/freezer", json=good).json
    for bad in [{}, {"delta": 0}, {"delta": "1"}, {"delta": True}, {"freezer": "attic"},
                {"best_by": "2027-13-01"}]:
        assert client.patch(f"/api/freezer/{item['id']}", json=bad).status_code == 400
    assert client.patch("/api/freezer/999", json={"delta": -1}).status_code == 404
