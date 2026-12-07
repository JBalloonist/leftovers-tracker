"""Leftovers tracker: a single-user Flask app backed by SQLite."""
import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import (Flask, g, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

import labels

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Dev defaults apply only when run directly (`uv run app.py`) or under tests (LEFTOVERS_DEV=1).
DEV = __name__ == "__main__" or os.environ.get("LEFTOVERS_DEV") == "1"


def required_setting(name, dev_default):
    value = os.environ.get(name)
    if value:
        return value
    if DEV:
        return dev_default
    raise RuntimeError(f"{name} environment variable must be set (see README: Deploy to PythonAnywhere)")


app = Flask(__name__)
app.config.update(
    SECRET_KEY=required_setting("SECRET_KEY", "dev-only-change-me"),
    APP_PASSWORD=required_setting("APP_PASSWORD", "leftovers"),
    DB_PATH=os.environ.get("DB_PATH", os.path.join(BASE_DIR, "leftovers.db")),
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "0") == "1",
    SESSION_COOKIE_SAMESITE="Lax",
)

CODE_RE = re.compile(r"LO-\d{4,}")
BARCODE_RE = re.compile(r"\d{6,14}")
FREEZERS = ("kitchen", "garage")

SCHEMA = """
CREATE TABLE IF NOT EXISTS labels (
    code       TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    label_code TEXT NOT NULL REFERENCES labels(code),
    name       TEXT NOT NULL,
    stored_at  TEXT NOT NULL,
    removed_at TEXT,
    outcome    TEXT CHECK (outcome IN ('eaten', 'tossed'))
);
-- At most one item per label can be in the fridge at a time.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_item_per_label
    ON items(label_code) WHERE removed_at IS NULL;

-- Packaged food in the freezers. A product remembers the name given to a barcode.
CREATE TABLE IF NOT EXISTS products (
    barcode    TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS freezer_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    barcode    TEXT,                -- NULL for items added without scanning
    name       TEXT NOT NULL,
    freezer    TEXT NOT NULL CHECK (freezer IN ('kitchen', 'garage')),
    quantity   INTEGER NOT NULL CHECK (quantity >= 0),
    added_at   TEXT NOT NULL,
    best_by    TEXT,                -- YYYY-MM-DD, optional
    emptied_at TEXT                 -- set when the quantity reaches 0
);
CREATE INDEX IF NOT EXISTS freezer_items_barcode ON freezer_items(barcode);
"""


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_stored_at(value):
    """Parse a client-supplied ISO timestamp; return it normalized to UTC, or None if invalid."""
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    # Must carry a time zone, and allow a few minutes of clock skew for "now".
    if dt.tzinfo is None or dt > datetime.now(timezone.utc) + timedelta(minutes=5):
        return None
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def normalize_barcode(value):
    """Return the digits of a product barcode, or None. A 13-digit EAN starting with 0 is
    the same product as its 12-digit UPC-A, and scanners report either, so store the UPC."""
    digits = str(value or "").strip()
    if not BARCODE_RE.fullmatch(digits):
        return None
    return digits[1:] if len(digits) == 13 and digits[0] == "0" else digits


def parse_best_by(value):
    """Return (ok, value): a YYYY-MM-DD string, or None for an empty value."""
    if value in (None, ""):
        return True, None
    try:
        return True, date.fromisoformat(str(value)).isoformat()
    except ValueError:
        return False, None


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(app.config["DB_PATH"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with sqlite3.connect(app.config["DB_PATH"]) as db:
        db.executescript(SCHEMA)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("authed"):
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify(error="not logged in"), 401
        return redirect(url_for("login", next=request.full_path))
    return wrapped


def item_dict(row):
    return {k: row[k] for k in row.keys()} if row else None


# ---------- pages ----------

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if request.form.get("password") == app.config["APP_PASSWORD"]:
            session.permanent = True
            session["authed"] = True
            nxt = request.args.get("next", "/")
            return redirect(nxt if nxt.startswith("/") else "/")
        error = "Wrong password"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    return render_template("index.html")


@app.route("/l/<code>")
@login_required
def label_link(code):
    # QR codes encode this URL, so the iPhone's own Camera app opens straight to the label.
    return redirect(url_for("index", label=code.upper()))


# ---------- API ----------

@app.get("/api/items")
@login_required
def list_items():
    query = "SELECT * FROM items"
    if request.args.get("active", "1") == "1":
        query += " WHERE removed_at IS NULL"
    rows = get_db().execute(query + " ORDER BY stored_at").fetchall()
    return jsonify([item_dict(r) for r in rows])


@app.get("/api/labels/<code>")
@login_required
def get_label(code):
    code = code.upper()
    db = get_db()
    if not db.execute("SELECT 1 FROM labels WHERE code = ?", (code,)).fetchone():
        return jsonify(error=f"Unknown label {code}"), 404
    item = db.execute(
        "SELECT * FROM items WHERE label_code = ? AND removed_at IS NULL", (code,)
    ).fetchone()
    return jsonify(code=code, item=item_dict(item))


@app.post("/api/items")
@login_required
def add_item():
    data = request.get_json(silent=True) or {}
    code = (data.get("label_code") or "").strip().upper()
    name = (data.get("name") or "").strip()
    if not code or not name:
        return jsonify(error="label_code and name are required"), 400
    stored_at = now_utc()
    if data.get("stored_at"):
        stored_at = parse_stored_at(data["stored_at"])
        if not stored_at:
            return jsonify(error="stored_at must be a past ISO timestamp with a time zone"), 400
    db = get_db()
    if not db.execute("SELECT 1 FROM labels WHERE code = ?", (code,)).fetchone():
        return jsonify(error=f"Unknown label {code}"), 404
    try:
        cur = db.execute(
            "INSERT INTO items (label_code, name, stored_at) VALUES (?, ?, ?)",
            (code, name, stored_at),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return jsonify(error=f"Label {code} is already in use"), 409
    row = db.execute("SELECT * FROM items WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(item_dict(row)), 201


@app.patch("/api/items/<int:item_id>")
@login_required
def update_item(item_id):
    """Change when an item in the fridge was made (e.g. it was stored a day after cooking)."""
    stored_at = parse_stored_at((request.get_json(silent=True) or {}).get("stored_at"))
    if not stored_at:
        return jsonify(error="stored_at must be a past ISO timestamp with a time zone"), 400
    db = get_db()
    cur = db.execute(
        "UPDATE items SET stored_at = ? WHERE id = ? AND removed_at IS NULL", (stored_at, item_id)
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify(error="Item not found or already removed"), 404
    return jsonify(item_dict(db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()))


@app.post("/api/items/<int:item_id>/remove")
@login_required
def remove_item(item_id):
    outcome = (request.get_json(silent=True) or {}).get("outcome")
    if outcome not in ("eaten", "tossed"):
        return jsonify(error="outcome must be 'eaten' or 'tossed'"), 400
    db = get_db()
    cur = db.execute(
        "UPDATE items SET removed_at = ?, outcome = ? WHERE id = ? AND removed_at IS NULL",
        (now_utc(), outcome, item_id),
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify(error="Item not found or already removed"), 404
    return jsonify(item_dict(db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()))


# ---------- freezer API ----------

def freezer_item(db, item_id):
    return item_dict(db.execute("SELECT * FROM freezer_items WHERE id = ?", (item_id,)).fetchone())


@app.get("/api/freezer")
@login_required
def list_freezer_items():
    query, params = "SELECT * FROM freezer_items WHERE 1=1", []
    if request.args.get("active", "1") == "1":
        query += " AND emptied_at IS NULL"
    if request.args.get("freezer"):
        query += " AND freezer = ?"
        params.append(request.args["freezer"])
    query += " ORDER BY best_by IS NULL, best_by, name COLLATE NOCASE"
    return jsonify([item_dict(r) for r in get_db().execute(query, params).fetchall()])


@app.get("/api/barcodes/<code>")
@login_required
def get_barcode(code):
    barcode = normalize_barcode(code)
    if not barcode:
        return jsonify(error="Not a product barcode"), 400
    db = get_db()
    product = db.execute("SELECT name FROM products WHERE barcode = ?", (barcode,)).fetchone()
    items = db.execute(
        "SELECT * FROM freezer_items WHERE barcode = ? AND emptied_at IS NULL"
        " ORDER BY freezer, best_by IS NULL, best_by", (barcode,)
    ).fetchall()
    return jsonify(barcode=barcode, name=product["name"] if product else None,
                   items=[item_dict(r) for r in items])


@app.post("/api/freezer")
@login_required
def add_freezer_item():
    """Put packages in a freezer. Adding a product already there with the same best-by date
    increases that entry's count instead of making a second entry."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    freezer = data.get("freezer")
    barcode = None
    if data.get("barcode"):
        barcode = normalize_barcode(data["barcode"])
        if not barcode:
            return jsonify(error="Not a product barcode"), 400
    try:
        quantity = int(data.get("quantity", 1))
    except (TypeError, ValueError):
        quantity = 0
    ok, best_by = parse_best_by(data.get("best_by"))
    if not name or freezer not in FREEZERS or not 1 <= quantity <= 999 or not ok:
        return jsonify(error="name, freezer (kitchen or garage), quantity 1-999 and an "
                             "optional best_by date (YYYY-MM-DD) are required"), 400
    db = get_db()
    now = now_utc()
    if barcode:
        db.execute("INSERT INTO products (barcode, name, updated_at) VALUES (?, ?, ?)"
                   " ON CONFLICT(barcode) DO UPDATE SET name = excluded.name,"
                   " updated_at = excluded.updated_at", (barcode, name, now))
        existing = db.execute(
            "SELECT id FROM freezer_items WHERE barcode = ? AND freezer = ? AND best_by IS ?"
            " AND emptied_at IS NULL", (barcode, freezer, best_by)
        ).fetchone()
        if existing:
            db.execute("UPDATE freezer_items SET quantity = quantity + ?, name = ? WHERE id = ?",
                       (quantity, name, existing["id"]))
            db.commit()
            return jsonify(freezer_item(db, existing["id"])), 200
    cur = db.execute(
        "INSERT INTO freezer_items (barcode, name, freezer, quantity, added_at, best_by)"
        " VALUES (?, ?, ?, ?, ?, ?)", (barcode, name, freezer, quantity, now, best_by)
    )
    db.commit()
    return jsonify(freezer_item(db, cur.lastrowid)), 201


@app.patch("/api/freezer/<int:item_id>")
@login_required
def update_freezer_item(item_id):
    """Change an entry's count (`delta`, e.g. -1 to use one), freezer, or best-by date.
    An entry whose count reaches 0 is emptied and moves to history."""
    data = request.get_json(silent=True) or {}
    db = get_db()
    item = db.execute("SELECT * FROM freezer_items WHERE id = ? AND emptied_at IS NULL",
                      (item_id,)).fetchone()
    if not item:
        return jsonify(error="Item not found or already used up"), 404
    sets, params = [], []
    if "delta" in data:
        delta = data["delta"]
        if not isinstance(delta, int) or isinstance(delta, bool) or delta == 0:
            return jsonify(error="delta must be a non-zero whole number"), 400
        quantity = max(0, min(item["quantity"] + delta, 999))
        sets.append("quantity = ?")
        params.append(quantity)
        if quantity == 0:
            sets.append("emptied_at = ?")
            params.append(now_utc())
    if "freezer" in data:
        if data["freezer"] not in FREEZERS:
            return jsonify(error="freezer must be 'kitchen' or 'garage'"), 400
        sets.append("freezer = ?")
        params.append(data["freezer"])
    if "best_by" in data:
        ok, best_by = parse_best_by(data["best_by"])
        if not ok:
            return jsonify(error="best_by must be a YYYY-MM-DD date"), 400
        sets.append("best_by = ?")
        params.append(best_by)
    if not sets:
        return jsonify(error="Nothing to change"), 400
    db.execute(f"UPDATE freezer_items SET {', '.join(sets)} WHERE id = ?", (*params, item_id))
    db.commit()
    return jsonify(freezer_item(db, item_id))


@app.post("/labels/print")
@login_required
def print_labels():
    """Create new label codes (or reprint given ones) and return a printable PDF."""
    fmt = request.form.get("format", "sheet")
    reprint = CODE_RE.findall(request.form.get("reprint", "").upper())
    db = get_db()
    if reprint:
        codes = reprint
    else:
        count = max(1, min(int(request.form.get("count", 30)), 300))
        last = db.execute(
            "SELECT code FROM labels ORDER BY CAST(substr(code, 4) AS INTEGER) DESC LIMIT 1"
        ).fetchone()
        start = int(last["code"][3:]) + 1 if last else 1
        codes = [f"LO-{n:04d}" for n in range(start, start + count)]
        ts = now_utc()
        db.executemany("INSERT INTO labels (code, created_at) VALUES (?, ?)",
                       [(c, ts) for c in codes])
        db.commit()
    base_url = request.host_url.rstrip("/")
    pdf = labels.render_pdf(codes, base_url, fmt)
    return send_file(pdf, mimetype="application/pdf", as_attachment=True,
                     download_name=f"labels-{codes[0]}-{codes[-1]}.pdf")


init_db()

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
