"""Embarko runtime entrypoint for CampusPrint."""

import os

if os.environ.get("DATA_DIR") and not os.environ.get("CAMPUSPRINT_INSTANCE_DIR"):
    os.environ["CAMPUSPRINT_INSTANCE_DIR"] = os.environ["DATA_DIR"]
os.environ.setdefault("TRUST_PROXY_HEADERS", "1")
os.environ.setdefault("SQLITE_WAL", "1")

from app import IS_PRODUCTION, app, db, seed_campus_shops  # noqa: E402

if not IS_PRODUCTION and os.environ.get("EMBARKO_SEED_SHOPS", "1") == "1":
    with app.app_context():
        if db().execute("SELECT COUNT(*) FROM shops").fetchone()[0] <= 1:
            seed_campus_shops()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
