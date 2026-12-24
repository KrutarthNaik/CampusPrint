import csv
import hmac
import io
import json
import os
import sqlite3
import tempfile
import unittest
import hashlib
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from werkzeug.security import generate_password_hash

import app as campusprint


def make_pdf(page_count=2):
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=612, height=792)
    stream = io.BytesIO()
    writer.write(stream)
    stream.seek(0)
    return stream


class CampusPrintWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.upload_dir = self.root / "uploads"
        self.upload_dir.mkdir()
        self.env_patch = patch.dict(
            os.environ,
            {
                "SHOP_EMAIL": "",
                "SHOP_PASSWORD": "",
                "ADMIN_EMAIL": "",
                "ADMIN_PASSWORD": "",
                "DEMO_STUDENT_PASSWORD": "",
                "DEMO_SHOP_PASSWORD": "",
                "DEMO_ADMIN_PASSWORD": "",
                "SHOP_UPI_ID": "",
            },
            clear=False,
        )
        self.upi_patch = patch.object(campusprint, "UPI", "")
        self.root_patch = patch.object(campusprint, "ROOT", self.root)
        self.upload_patch = patch.object(campusprint, "UPLOAD", self.upload_dir)
        self.env_patch.start()
        self.upi_patch.start()
        self.root_patch.start()
        self.upload_patch.start()
        campusprint.app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
        with campusprint.app.app_context():
            campusprint.init()
            db = campusprint.db()
            db.executemany(
                "INSERT INTO users(name,email,password,role) VALUES(?,?,?,?)",
                [
                    ("Shopkeeper", "shop@example.test", generate_password_hash("shop-password"), "shop"),
                    ("Other Student", "other@example.test", generate_password_hash("other-password"), "student"),
                ],
            )
            db.commit()
        self.client = campusprint.app.test_client()

    def tearDown(self):
        self.upload_patch.stop()
        self.root_patch.stop()
        self.upi_patch.stop()
        self.env_patch.stop()
        self.temp.cleanup()

    def post(self, path, **data):
        with self.client as client:
            client.get("/login")
            with client.session_transaction() as session:
                csrf = session["csrf"]
            return client.post(path, data={**data, "csrf": csrf}, follow_redirects=True)

    def login(self, email, password):
        return self.post("/login", email=email, password=password)

    def create_order(self, **options):
        data = {
            "pdf": (make_pdf(), "lecture-notes.pdf"),
            "copies": "2",
            "mode": "bw",
            "binding": "none",
            "paper_size": "A4",
            "sidedness": "single",
            **options,
        }
        return self.post("/orders", **data)

    def test_paper_requirements_handle_odd_even_pages_document_boundaries_and_copies(self):
        odd = campusprint.paper_requirements([{"selected_pages": 3}], 2)
        self.assertEqual(odd, {"single_sided_sheets": 6, "double_sided_sheets": 4, "sheets_saved": 2})
        even = campusprint.paper_requirements([{"selected_pages": 4}], 2)
        self.assertEqual(even, {"single_sided_sheets": 8, "double_sided_sheets": 4, "sheets_saved": 4})
        # Two one-page PDFs each need their own sheet in each copy; their last
        # pages cannot share a sheet across the document boundary.
        separate_docs = campusprint.paper_requirements([{"selected_pages": 1}, {"selected_pages": 1}], 3)
        self.assertEqual(separate_docs, {"single_sided_sheets": 6, "double_sided_sheets": 6, "sheets_saved": 0})

    def test_student_registration_and_login(self):
        response = self.post(
            "/register", name="New Student", email="STUDENT@example.test", password="student-password"
        )
        self.assertIn(b"Account created", response.data)
        response = self.login("student@example.test", "student-password")
        self.assertIn(b"Your print desk", response.data)

    def test_shop_login_and_role_authorization(self):
        self.assertIn(b"Print queue", self.login("shop@example.test", "shop-password").data)
        self.post("/logout")
        self.assertEqual(self.client.get("/shop").status_code, 302)
        self.login("other@example.test", "other-password")
        self.assertEqual(self.client.get("/shop").status_code, 403)

    def test_pdf_pages_preferences_price_and_order_history(self):
        self.login("other@example.test", "other-password")
        response = self.create_order(mode="color", binding="spiral")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"lecture-notes.pdf", response.data)
        with campusprint.app.app_context():
            order = campusprint.db().execute("SELECT * FROM orders").fetchone()
            self.assertEqual((order["pages"], order["copies"], order["mode"], order["binding"]), (2, 2, "color", "spiral"))
            self.assertEqual(order["total"], 92)
            self.assertTrue((self.upload_dir / order["stored"]).is_file())

    def test_rejects_invalid_pdf_without_creating_order_or_file(self):
        self.login("other@example.test", "other-password")
        response = self.post(
            "/orders", pdf=(io.BytesIO(b"not a PDF"), "broken.pdf"), copies="1", mode="bw", binding="none"
        )
        self.assertIn(b"Could not read a PDF", response.data)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)
        self.assertEqual(list(self.upload_dir.iterdir()), [])

    def test_payment_verification_and_all_order_status_transitions(self):
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]

        with patch.object(campusprint, "UPI", "campus@upi"):
            payment_page = self.client.get(f"/orders/{oid}/payment")
            self.assertIn(b"upi://pay?", payment_page.data)
            self.assertIn(b"pa=campus%40upi", payment_page.data)

        payment = self.post(f"/orders/{oid}/payment", reference="TXN-123456")
        self.assertIn(b"Pending verification", payment.data)
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/verify")
        download = self.client.get(f"/shop/{oid}/pdf")
        self.assertEqual(download.status_code, 200)
        download.close()
        for expected in ("Printing", "Ready"):
            response = self.post(f"/shop/{oid}/next")
            self.assertIn(expected.encode(), response.data)
        token = "pickup-code-transition-123456"
        self.login("other@example.test", "other-password")
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=token):
            self.post(f"/orders/{oid}/pickup-token")
        self.login("shop@example.test", "shop-password")
        self.post("/shop/pickup/lookup", code=token)
        self.post("/shop/pickup/confirm", code=token)
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT payment,status,reference,payment_amount_paise,payment_verified_at,payment_verified_by FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(tuple(row[:4]), ("Verified", "Collected", "TXN-123456", 800))
            self.assertTrue(row["payment_verified_at"])
            shop_id = campusprint.db().execute("SELECT id FROM users WHERE email='shop@example.test'").fetchone()[0]
            self.assertEqual(row["payment_verified_by"], shop_id)
        self.login("other@example.test", "other-password")
        receipt_page = self.client.get(f"/orders/{oid}/receipt")
        self.assertEqual(receipt_page.status_code, 200)
        self.assertIn(b"Confirmed by shopkeeper: Shopkeeper", receipt_page.data)
        receipt = self.client.get(f"/orders/{oid}/receipt?download=1")
        self.assertIn("attachment", receipt.headers["Content-Disposition"])

    def test_cash_acceptance_settlement_change_and_unpaid_collection_guard(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
            row = campusprint.db().execute("SELECT payment,payment_method,status,cash_accepted FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(tuple(row), ("Unpaid", "Cash", "Awaiting acceptance", 0))

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/accept-cash")
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT payment,status,cash_accepted FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(tuple(row), ("Unpaid", "Queued", 1))
        download = self.client.get(f"/shop/{oid}/pdf")
        self.assertEqual(download.status_code, 200)
        download.close()
        self.post(f"/shop/{oid}/next")
        self.post(f"/shop/{oid}/next")
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0], "Ready")

        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 400)
        insufficient = self.post(f"/shop/{oid}/settle-cash", cash_received="7.99")
        self.assertIn(b"Insufficient cash", insufficient.data)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT payment FROM orders WHERE id=?", (oid,)).fetchone()[0], "Unpaid")

        self.post(f"/shop/{oid}/settle-cash", cash_received="10.00")
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT payment,status,payment_amount_paise,cash_received_paise,cash_change_paise,payment_verified_by FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(tuple(row[:5]), ("Verified", "Ready", 800, 1000, 200))
            self.assertEqual(row["payment_verified_by"], campusprint.db().execute("SELECT id FROM users WHERE email='shop@example.test'").fetchone()[0])
        self.assertEqual(self.post(f"/shop/{oid}/settle-cash", cash_received="10.00").status_code, 400)
        token = "pickup-code-cash-123456789"
        self.login("other@example.test", "other-password")
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=token):
            self.post(f"/orders/{oid}/pickup-token")
        self.login("shop@example.test", "shop-password")
        self.post("/shop/pickup/lookup", code=token)
        self.post("/shop/pickup/confirm", code=token)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0], "Collected")

        self.post("/logout")
        self.login("other@example.test", "other-password")
        receipt = self.client.get(f"/orders/{oid}/receipt")
        self.assertIn("Change returned: ₹2.00".encode(), receipt.data)

    def test_cash_order_limit_and_rejection(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            first_id = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.login("shop@example.test", "shop-password")
        self.post("/shop/settings/cash-limit", pending_cash_limit="1")
        self.login("other@example.test", "other-password")
        blocked = self.create_order(payment_method="Cash")
        self.assertIn(b"reached the limit", blocked.data)
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{first_id}/reject-cash")
        with campusprint.app.app_context():
            rejected = campusprint.db().execute("SELECT status,payment FROM orders WHERE id=?", (first_id,)).fetchone()
            self.assertEqual(tuple(rejected), ("Rejected", "Unpaid"))

    def test_queue_fifo_eta_uses_mode_binding_delay_and_downtime(self):
        rows = [
            {"queue_id": 1, "order_id": 1, "priority": 0, "available_at": 1300, "status": "Queued", "pages": 99, "selected_pages": 20, "copies": 2, "mode": "bw", "binding": "spiral"},
            {"queue_id": 2, "order_id": 2, "priority": 0, "available_at": 0, "status": "Queued", "pages": 10, "selected_pages": 10, "copies": 1, "mode": "color", "binding": "none"},
        ]
        config = {"printer_bw_ppm": 10, "printer_color_ppm": 5, "binding_minutes": 5, "printer_paused_until": 1060}
        estimates = campusprint.calculate_queue_estimates(rows, config, now=1000)
        self.assertEqual((estimates[1]["position"], estimates[1]["wait_minutes"], estimates[1]["pickup_epoch"]), (1, 5, 1840))
        self.assertEqual((estimates[2]["position"], estimates[2]["wait_minutes"], estimates[2]["pickup_epoch"]), (2, 14, 1960))
        priority_rows = [dict(rows[0]), dict(rows[1], priority=5)]
        self.assertEqual(campusprint.calculate_queue_estimates(priority_rows, {**config, "printer_paused_until": 0}, now=1000)[2]["position"], 1)
        priority_rows.append({"queue_id": 3, "order_id": 3, "priority": -10, "available_at": 0, "status": "Printing", "pages": 1, "selected_pages": 1, "copies": 1, "mode": "bw", "binding": "none"})
        self.assertEqual(campusprint.calculate_queue_estimates(priority_rows, config, now=1000)[3]["position"], 1)

    def test_verified_order_queues_once_and_respects_printer_downtime_and_delay(self):
        self.login("other@example.test", "other-password")
        self.create_order()
        self.create_order()
        with campusprint.app.app_context():
            ids = [row[0] for row in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
        oid, later_oid = ids
        self.post(f"/orders/{oid}/payment", reference="QUEUE-REF-1")
        self.post(f"/orders/{later_oid}/payment", reference="QUEUE-REF-2")
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/verify")
        self.post(f"/shop/{later_oid}/verify")
        self.login("other@example.test", "other-password")
        snapshot = self.client.get("/queue/status").json
        self.assertEqual((snapshot["orders"][str(oid)]["position"], snapshot["orders"][str(later_oid)]["position"]), (1, 2))
        self.login("shop@example.test", "shop-password")
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM print_queue WHERE order_id=?", (oid,)).fetchone()[0], 1)
            campusprint.init()
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM print_queue WHERE order_id=?", (oid,)).fetchone()[0], 1)

        self.post("/shop/queue-settings", printer_bw_ppm="30", printer_color_ppm="12", binding_minutes="10", downtime_minutes="1")
        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 400)
        self.post("/shop/queue-settings", printer_bw_ppm="30", printer_color_ppm="12", binding_minutes="10", downtime_minutes="0")
        self.post(f"/shop/{oid}/delay", delay_minutes="10")
        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 400)
        self.assertEqual(self.post(f"/shop/{later_oid}/next").status_code, 400)
        self.post(f"/shop/{oid}/delay", delay_minutes="0")
        self.post(f"/shop/{oid}/next")
        self.assertEqual(self.post(f"/shop/{later_oid}/next").status_code, 400)
        self.post(f"/shop/{later_oid}/priority", priority="5", reason="Urgent accessibility job")
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()[0], "Printing")
            audit = campusprint.db().execute("SELECT old_priority,new_priority,reason FROM queue_priority_audit WHERE order_id=?", (later_oid,)).fetchone()
            self.assertEqual(tuple(audit), (0, 5, "Urgent accessibility job"))

    def test_upi_notifications_progress_unread_state_and_cross_user_authorization(self):
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.post(f"/orders/{oid}/payment", reference="NOTICE-REF-1")
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/verify")
        with campusprint.app.app_context():
            count_after_verify = campusprint.db().execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
        self.assertEqual(self.post(f"/shop/{oid}/verify").status_code, 400)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM notifications").fetchone()[0], count_after_verify)
        for _ in range(2):
            self.post(f"/shop/{oid}/next")
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET status='Ready' WHERE id=?", (oid,))
            campusprint.db().commit()
        self.login("other@example.test", "other-password")
        token = "pickup-code-notifications-123456"
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=token):
            generated = self.post(f"/orders/{oid}/pickup-token")
        self.assertIn(b"data:image/svg+xml;base64", generated.data)
        self.login("shop@example.test", "shop-password")
        self.post("/shop/pickup/lookup", code=token)
        self.post("/shop/pickup/confirm", code=token)

        self.login("other@example.test", "other-password")
        status = self.client.get("/notifications/status").json
        history = self.client.get("/notifications")
        self.assertEqual(history.status_code, 200)
        self.assertIn(b"Payment verified", history.data)
        with campusprint.app.app_context():
            event_keys = {row[0] for row in campusprint.db().execute("SELECT event_key FROM notifications").fetchall()}
        self.assertEqual(event_keys, {
            f"payment-verified:{oid}", f"order-accepted:{oid}", f"printing-started:{oid}",
            f"documents-ready:{oid}", f"order-collected:{oid}",
        })
        self.assertEqual(status["unread_count"], 5)
        notification_id = status["notifications"][0]["id"]
        self.post(f"/notifications/{notification_id}/read")
        self.assertEqual(self.client.get("/notifications/status").json["unread_count"], 4)
        self.post("/notifications/read-all")
        self.assertEqual(self.client.get("/notifications/status").json["unread_count"], 0)

        self.post("/register", name="Another Student", email="another@example.test", password="another-password")
        self.login("another@example.test", "another-password")
        self.assertEqual(self.client.get("/notifications/status").json["unread_count"], 0)
        live = self.client.get("/queue/status").json
        self.assertEqual(live["payments"], {})
        self.assertNotIn(str(oid), live["statuses"])
        self.assertEqual(self.client.post(f"/notifications/{notification_id}/read", data={"csrf": "wrong"}).status_code, 400)
        with self.client as client:
            client.get("/login")
            with client.session_transaction() as session:
                csrf = session["csrf"]
            response = client.post(f"/notifications/{notification_id}/read", data={"csrf": csrf})
        self.assertEqual(response.status_code, 404)

    def test_secure_pickup_valid_single_use_receipt_and_digest_storage(self):
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.post(f"/orders/{oid}/payment", reference="PICKUP-VALID-1")
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/verify")
        self.post(f"/shop/{oid}/next")
        self.post(f"/shop/{oid}/next")
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET status='Ready' WHERE id=?", (oid,))
            campusprint.db().commit()
        token = "pickup-code-valid-1234567890"
        self.login("other@example.test", "other-password")
        generated = None
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=token):
            generated = self.post(f"/orders/{oid}/pickup-token")
        self.assertIn(token.encode(), generated.data)
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT pickup_token_hash,pickup_token_expires_at FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(row["pickup_token_hash"], hashlib.sha256(token.encode()).hexdigest())
            self.assertGreater(row["pickup_token_expires_at"], int(time.time()))
        self.login("shop@example.test", "shop-password")
        lookup = self.post("/shop/pickup/lookup", code=token)
        self.assertIn(b"UPI \xc2\xb7 Verified", lookup.data)
        result = self.post("/shop/pickup/confirm", code=token)
        self.assertIn(b"Final payment receipt", result.data)
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT status,pickup_token_hash,collected_by,collected_at FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(row["status"], "Collected")
            self.assertIsNone(row["pickup_token_hash"])
            self.assertEqual(row["collected_by"], 1)
            self.assertTrue(row["collected_at"])
        self.assertEqual(self.post("/shop/pickup/confirm", code=token).status_code, 400)
        self.assertEqual(self.post("/shop/pickup/lookup", code=token).status_code, 400)

    def test_pickup_blocks_unpaid_expired_and_unauthorized_access(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/accept-cash")
        self.post(f"/shop/{oid}/next")
        self.post(f"/shop/{oid}/next")
        token = "pickup-code-cash-unpaid-123456"
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET status='Ready',pickup_token_hash=?,pickup_token_expires_at=? WHERE id=?", (hashlib.sha256(token.encode()).hexdigest(),int(time.time())+300,oid))
            campusprint.db().commit()
        self.assertEqual(self.post("/shop/pickup/lookup", code=token).status_code, 400)
        self.login("other@example.test", "other-password")
        self.assertEqual(self.post(f"/orders/{oid}/pickup-token").status_code, 400)
        self.post("/logout")
        self.post("/register", name="Another", email="another@example.test", password="another-password")
        self.login("another@example.test", "another-password")
        self.assertEqual(self.post(f"/orders/{oid}/pickup-token").status_code, 403)
        self.assertEqual(self.client.get("/shop/pickup").status_code, 403)

    def test_pickup_regeneration_invalidates_previous_code_and_expiry_is_enforced(self):
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.post(f"/orders/{oid}/payment", reference="PICKUP-ROTATE-1")
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/verify")
        self.post(f"/shop/{oid}/next")
        self.post(f"/shop/{oid}/next")
        self.login("other@example.test", "other-password")
        with patch.object(campusprint.secrets, "token_urlsafe", side_effect=["pickup-code-old-1234567890", "pickup-code-new-1234567890"]):
            self.post(f"/orders/{oid}/pickup-token")
            self.post(f"/orders/{oid}/pickup-token")
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post("/shop/pickup/lookup", code="pickup-code-old-1234567890").status_code, 400)
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET pickup_token_expires_at=? WHERE id=?", (int(time.time())-1, oid))
            campusprint.db().commit()
        self.assertEqual(self.post("/shop/pickup/lookup", code="pickup-code-new-1234567890").status_code, 400)

    def test_cash_delay_rejection_and_cancellation_create_notifications(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            cash_id = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{cash_id}/accept-cash")
        self.post(f"/shop/{cash_id}/delay", delay_minutes="5")
        self.post(f"/shop/{cash_id}/delay", delay_minutes="0")
        self.post(f"/shop/{cash_id}/next")
        self.post(f"/shop/{cash_id}/next")
        self.post(f"/shop/{cash_id}/settle-cash", cash_received="8.00")
        token = "pickup-code-cash-notice-12345"
        self.login("other@example.test", "other-password")
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=token):
            self.post(f"/orders/{cash_id}/pickup-token")
        self.login("shop@example.test", "shop-password")
        self.post("/shop/pickup/lookup", code=token)
        self.post("/shop/pickup/confirm", code=token)

        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            rejected_id = campusprint.db().execute("SELECT MAX(id) FROM orders").fetchone()[0]
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{rejected_id}/reject-cash")
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            cancelled_id = campusprint.db().execute("SELECT MAX(id) FROM orders").fetchone()[0]
        self.post(f"/orders/{cancelled_id}/cancel")

        with campusprint.app.app_context():
            rows = campusprint.db().execute("SELECT event_key,title FROM notifications").fetchall()
        keys = {row["event_key"] for row in rows}
        titles = {row["title"] for row in rows}
        self.assertIn(f"order-accepted:{cash_id}", keys)
        self.assertTrue(any(key.startswith(f"order-delayed:{cash_id}:") for key in keys))
        self.assertIn(f"order-rejected:{rejected_id}", keys)
        self.assertIn(f"order-cancelled:{cancelled_id}", keys)
        self.assertTrue({"Order accepted", "Order delayed", "Printing started", "Documents ready", "Cash payment confirmed", "Order collected", "Order rejected", "Order cancelled"}.issubset(titles))

    def test_student_cannot_view_or_pay_for_another_students_order(self):
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.post("/logout")
        self.post("/register", name="Owner", email="owner@example.test", password="owner-password")
        self.login("owner@example.test", "owner-password")
        self.assertEqual(self.client.get(f"/orders/{oid}/payment").status_code, 403)

    def test_csrf_protects_registration_and_shop_order_changes(self):
        response = self.client.post(
            "/register", data={"name": "Student", "email": "csrf@example.test", "password": "student-password"}
        )
        self.assertEqual(response.status_code, 400)
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.login("shop@example.test", "shop-password")
        response = self.client.post(f"/shop/{oid}/verify")
        self.assertEqual(response.status_code, 400)
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT payment,status FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(tuple(row), ("Unpaid", "Awaiting payment"))

    def test_payment_rejection_releases_reference_and_blocks_unverified_progress(self):
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        response = self.post(f"/orders/{oid}/payment", reference="TXN-REJECT-1")
        self.assertIn(b"Pending verification", response.data)

        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 400)
        self.post(f"/shop/{oid}/reject")
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT payment,reference,status FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(tuple(row), ("Unpaid", None, "Awaiting payment"))
            rejected_notification = campusprint.db().execute("SELECT title,message FROM notifications WHERE user_id=(SELECT user_id FROM orders WHERE id=?)", (oid,)).fetchone()
            self.assertEqual(rejected_notification["title"], "Payment not verified")
            self.assertIn(b"could not be verified", rejected_notification["message"].encode())

        self.login("other@example.test", "other-password")
        resubmitted = self.post(f"/orders/{oid}/payment", reference="TXN-REJECT-1")
        self.assertIn(b"Pending verification", resubmitted.data)

    def test_initialization_is_idempotent_and_preserves_existing_rows(self):
        with campusprint.app.app_context():
            campusprint.db().execute(
                "INSERT INTO users(name,email,password) VALUES(?,?,?)",
                ("Existing Student", "existing@example.test", "existing-hash"),
            )
            campusprint.db().commit()
            campusprint.init()
            existing = campusprint.db().execute("SELECT name FROM users WHERE email=?", ("existing@example.test",)).fetchone()
            count = campusprint.db().execute("SELECT COUNT(*) FROM users").fetchone()[0]
            self.assertEqual(existing["name"], "Existing Student")
            self.assertEqual(count, 3)

    def test_legacy_order_schema_migrates_without_losing_order_data(self):
        legacy_root = self.root / "legacy"
        legacy_root.mkdir()
        connection = sqlite3.connect(legacy_root / "campus.db")
        connection.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY,name TEXT NOT NULL,email TEXT UNIQUE NOT NULL,password TEXT NOT NULL,role TEXT NOT NULL DEFAULT 'student');
            CREATE TABLE orders(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),filename TEXT NOT NULL,stored TEXT NOT NULL,pages INTEGER NOT NULL,copies INTEGER NOT NULL,mode TEXT NOT NULL,binding TEXT NOT NULL,total INTEGER NOT NULL,payment TEXT NOT NULL DEFAULT 'Unpaid',reference TEXT UNIQUE,status TEXT NOT NULL DEFAULT 'Awaiting payment',created TEXT DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO users(name,email,password) VALUES('Legacy Student','legacy@example.test','hash');
            INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,payment,status) VALUES(1,'old.pdf','stored.pdf',5,2,'bw','none',20,'Verified','Queued');
        """)
        connection.commit()
        connection.close()
        with patch.object(campusprint, "ROOT", legacy_root), campusprint.app.app_context():
            campusprint.init()
            migrated = campusprint.db().execute("SELECT * FROM orders WHERE id=1").fetchone()
            self.assertEqual((migrated["filename"], migrated["stored"], migrated["pages"], migrated["total"], migrated["payment"]),
                             ("old.pdf", "stored.pdf", 5, 20, "Verified"))
            self.assertEqual((migrated["paper_size"], migrated["sidedness"], migrated["selected_pages"]), ("A4", "single", 5))
            self.assertEqual(migrated["total_paise"], 2000)
            self.assertEqual((migrated["payment_method"], migrated["payment"], migrated["payment_verified_at"]), ("UPI", "Verified", None))
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM order_documents").fetchone()[0], 0)

    def test_price_uses_selected_pages_copies_size_mode_and_binding(self):
        self.assertEqual(campusprint.price(12, 2, "bw", "none", "A4"), 4800)
        self.assertEqual(campusprint.price(12, 2, "color", "none", "A4"), 19200)
        self.assertEqual(campusprint.price(12, 2, "bw", "none", "A3"), 9600)
        self.assertEqual(campusprint.price(12, 2, "color", "spiral", "A3"), 44400)

    def test_multi_pdf_quote_and_order_store_selected_pages_and_options(self):
        self.login("other@example.test", "other-password")
        quote = self.post(
            "/orders/quote",
            pdfs=[(make_pdf(4), "lecture-a.pdf"), (make_pdf(3), "lecture-b.pdf")],
            page_ranges=["2-3", "1,3"], copies="2", mode="color", paper_size="A3",
            sidedness="double", binding="spiral", instructions="Staple separately",
        )
        self.assertEqual(quote.status_code, 200)
        self.assertEqual(quote.json["selected_pages"], 4)
        self.assertEqual(quote.json["total"], 188)
        self.assertEqual((quote.json["page_charge_paise"], quote.json["binding_charge_paise"], quote.json["total_paise"]), (12800, 6000, 18800))
        self.assertEqual([doc["pages"] for doc in quote.json["documents"]], [4, 3])
        self.assertEqual((quote.json["single_sided_sheets"], quote.json["double_sided_sheets"], quote.json["sheets_saved"]), (8, 4, 4))
        self.assertFalse(quote.json["recommend_double_sided"])
        self.assertNotIn("cost_savings_paise", quote.json)

        created = self.post(
            "/orders",
            pdfs=[(make_pdf(4), "lecture-a.pdf"), (make_pdf(3), "lecture-b.pdf")],
            page_ranges=["2-3", "1,3"], copies="2", mode="color", paper_size="A3",
            sidedness="double", binding="spiral", instructions="Staple separately", total="1",
        )
        self.assertEqual(created.status_code, 200)
        with campusprint.app.app_context():
            order = campusprint.db().execute("SELECT * FROM orders").fetchone()
            docs = campusprint.db().execute("SELECT * FROM order_documents ORDER BY id").fetchall()
            self.assertEqual((order["pages"], order["selected_pages"], order["total"], order["total_paise"]), (7, 4, 188, 18800))
            self.assertEqual((order["paper_size"], order["sidedness"], order["instructions"]), ("A3", "double", "Staple separately"))
            self.assertEqual([doc["page_range"] for doc in docs], ["2-3", "1,3"])
            self.assertTrue(all((self.upload_dir / doc["stored"]).is_file() for doc in docs))

    def test_page_range_validation_rejects_invalid_and_repeated_pages(self):
        self.login("other@example.test", "other-password")
        for value in ("0", "3-2", "1-3,3", "1; DROP TABLE orders", "1-4"):
            response = self.post(
                "/orders/quote", pdfs=[(make_pdf(3), "pages.pdf")], page_ranges=[value],
                copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none",
            )
            self.assertEqual(response.status_code, 400, value)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_upload_validation_rejects_non_pdf_invalid_settings_and_too_many_files(self):
        self.login("other@example.test", "other-password")
        invalid_file = self.post("/orders/quote", pdfs=[(make_pdf(), "notes.txt")], copies="1", mode="bw", binding="none")
        invalid_size = self.post("/orders/quote", pdfs=[(make_pdf(), "notes.pdf")], copies="0", mode="bw", binding="none")
        invalid_paper = self.post("/orders/quote", pdfs=[(make_pdf(), "notes.pdf")], copies="1", mode="bw", paper_size="A0", binding="none")
        many_files = self.post("/orders/quote", pdfs=[(make_pdf(1), f"{index}.pdf") for index in range(11)], copies="1", mode="bw", binding="none")
        self.assertEqual([invalid_file.status_code, invalid_size.status_code, invalid_paper.status_code, many_files.status_code], [400, 400, 400, 400])

    def test_request_size_limit_rejects_oversized_pdf_upload(self):
        self.login("other@example.test", "other-password")
        previous_limit = campusprint.app.config["MAX_CONTENT_LENGTH"]
        campusprint.app.config["MAX_CONTENT_LENGTH"] = 2048
        try:
            response = self.post(
                "/orders/quote", pdfs=[(io.BytesIO(b"x" * 4096), "large.pdf")],
                copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none",
            )
        finally:
            campusprint.app.config["MAX_CONTENT_LENGTH"] = previous_limit
        self.assertEqual(response.status_code, 413)

    def test_configurable_pricing_preserves_historical_order_totals(self):
        self.login("other@example.test", "other-password")
        self.create_order(copies="2", mode="bw", paper_size="A4", binding="none")
        with campusprint.app.app_context():
            old_oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
            old_order = campusprint.db().execute("SELECT total_paise, page_charge_paise, binding_charge_paise FROM orders WHERE id=?", (old_oid,)).fetchone()
            self.assertEqual(tuple(old_order), (800, 800, 0))
        self.post(f"/orders/{old_oid}/payment", reference="HIST-PRICE-1")

        self.login("shop@example.test", "shop-password")
        updated = self.post(
            "/shop/settings/pricing",
            bw_page_price="3.50",
            color_page_price="10.00",
            a4_surcharge="0.50",
            a3_multiplier="2.50",
            spiral_binding_price="45.00",
        )
        self.assertIn(b"Pricing updated for new orders", updated.data)

        self.login("other@example.test", "other-password")
        quote = self.post(
            "/orders/quote",
            pdfs=[(make_pdf(2), "new-rates.pdf")],
            copies="2",
            mode="bw",
            paper_size="A4",
            sidedness="single",
            binding="spiral",
        )
        self.assertEqual(quote.status_code, 200)
        # 2 pages * 2 copies * (3.50 + 0.50) = 16.00 (1600 paise) + 2 * 45.00 = 90.00 (9000 paise) => 10600 paise
        self.assertEqual((quote.json["page_charge_paise"], quote.json["binding_charge_paise"], quote.json["total_paise"]), (1600, 9000, 10600))

        self.create_order(copies="1", mode="color", paper_size="A3", binding="none")
        with campusprint.app.app_context():
            orders = campusprint.db().execute("SELECT id, total_paise, page_charge_paise, binding_charge_paise FROM orders ORDER BY id").fetchall()
            self.assertEqual(tuple(orders[0]), (old_oid, 800, 800, 0))
            # 2 pages * 1 copy * (10.00 * 2.50) = 50.00 (5000 paise)
            self.assertEqual((orders[1]["total_paise"], orders[1]["page_charge_paise"], orders[1]["binding_charge_paise"]), (5000, 5000, 0))

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{old_oid}/verify")
        with campusprint.app.app_context():
            verified = campusprint.db().execute("SELECT total_paise, payment_amount_paise FROM orders WHERE id=?", (old_oid,)).fetchone()
            self.assertEqual(tuple(verified), (800, 800))

    def test_shop_hours_temporary_closure_and_printer_availability_controls(self):
        self.login("shop@example.test", "shop-password")
        closed = self.post(
            "/shop/settings/hours",
            open_time="09:00",
            close_time="18:00",
            temporarily_closed="1",
            closure_reason="Inventory check",
        )
        self.assertIn(b"Temporarily closed", closed.data)

        self.login("other@example.test", "other-password")
        blocked = self.create_order()
        self.assertIn(b"not accepting new orders", blocked.data)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

        self.login("shop@example.test", "shop-password")
        self.post(
            "/shop/settings/hours",
            open_time="00:00",
            close_time="23:59",
            closure_reason="",
        )

        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.post(f"/orders/{oid}/payment", reference="PRINTER-OFF-1")

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/verify")
        self.post(
            "/shop/queue-settings",
            printer_bw_ppm="30",
            printer_color_ppm="12",
            binding_minutes="10",
            downtime_minutes="0",
            printer_available="0",
            printer_note="Paper jam service",
        )
        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 400)
        status = self.client.get("/queue/status").json
        self.assertIn("Paper jam service", status["availability"]["state"])

        self.post(
            "/shop/queue-settings",
            printer_bw_ppm="30",
            printer_color_ppm="12",
            binding_minutes="10",
            downtime_minutes="0",
            printer_available="1",
            printer_note="",
        )
        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 200)

    def test_shop_order_filtering_stage_separation_and_secure_pdf_download(self):
        self.post("/register", name="Priya Sharma", email="priya@example.test", password="priya-password")
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        self.login("priya@example.test", "priya-password")
        self.create_order(payment_method="Cash")

        with campusprint.app.app_context():
            oids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
        upi_id, cash_id = oids

        self.login("shop@example.test", "shop-password")
        # Unverified UPI PDF download is blocked
        self.assertEqual(self.client.get(f"/shop/{upi_id}/pdf").status_code, 403)
        self.assertEqual(self.client.get(f"/shop/{cash_id}/pdf").status_code, 403)

        self.post(f"/shop/{cash_id}/accept-cash")
        cash_pdf = self.client.get(f"/shop/{cash_id}/pdf")
        self.assertEqual(cash_pdf.status_code, 200)
        self.assertEqual(cash_pdf.headers.get("X-Content-Type-Options"), "nosniff")
        cash_pdf.close()

        # Verify stage sections on dashboard
        dash = self.client.get("/shop").data.decode("utf-8")
        incoming_block = dash.split('id="orders-incoming"')[1].split('id="orders-queued"')[0]
        queued_block = dash.split('id="orders-queued"')[1].split('id="orders-printing"')[0]
        self.assertIn(f"#{upi_id} · Other Student", incoming_block)
        self.assertIn(f"#{cash_id} · Priya Sharma", queued_block)

        # Filter by student, status, payment method, and order ID
        by_student = self.client.get("/shop?student=priya").data.decode("utf-8")
        self.assertIn(f"#{cash_id} · Priya Sharma", by_student)
        self.assertNotIn(f"#{upi_id} · Other Student", by_student)

        by_id = self.client.get(f"/shop?order_id={upi_id}").data.decode("utf-8")
        self.assertIn(f"#{upi_id} · Other Student", by_id)
        self.assertNotIn(f"#{cash_id} · Priya Sharma", by_id)

        by_status_method = self.client.get("/shop?status=Queued&payment_method=Cash").data.decode("utf-8")
        self.assertIn(f"#{cash_id} · Priya Sharma", by_status_method)
        self.assertNotIn(f"#{upi_id} · Other Student", by_status_method)

        # Student cannot access shop PDF endpoint
        self.login("priya@example.test", "priya-password")
        self.assertEqual(self.client.get(f"/shop/{cash_id}/pdf").status_code, 403)

    def test_analytics_revenue_refunds_paper_savings_and_csv_export(self):
        now_dt = datetime.now(timezone.utc)
        today_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        week_str = (now_dt - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        month_str = (now_dt - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
        old_str = (now_dt - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")

        with campusprint.app.app_context():
            db = campusprint.db()
            student_id = db.execute("SELECT id FROM users WHERE email='other@example.test'").fetchone()[0]
            shop_id = db.execute("SELECT id FROM users WHERE email='shop@example.test'").fetchone()[0]
            db.execute("INSERT INTO users(name,email,password,role) VALUES(?,?,?,?)", ("=CMD|Formula", "formula@example.test", "hash", "student"))
            formula_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]

            # 1: UPI Verified today, Ready, double-sided 4 pages x 2 copies = 8 pages, 4 sheets saved, 2000 paise (will be partially refunded 500 paise)
            db.execute(
                """INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,selected_pages,total_paise,payment_method,payment,reference,status,created,payment_verified_at,payment_amount_paise,payment_verified_by,ready_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (student_id, "today.pdf", "s1.pdf", 4, 2, "bw", "none", 20, "A4", "double", 4, 2000, "UPI", "Verified", "REV-UPI-1", "Ready",
                 (now_dt - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S"), today_str, 2000, shop_id, today_str),
            )
            upi_partial_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]

            # 2: Cash Verified 3 days ago, Collected, color A3 spiral 6 pages x 1 copy = 6 pages, 5000 paise
            db.execute(
                """INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,selected_pages,total_paise,payment_method,cash_accepted,payment,status,created,payment_verified_at,payment_amount_paise,payment_verified_by,ready_at,collected_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (student_id, "week.pdf", "s2.pdf", 6, 1, "color", "spiral", 50, "A3", "single", 6, 5000, "Cash", 1, "Verified", "Collected",
                 (now_dt - timedelta(days=3, minutes=40)).strftime("%Y-%m-%d %H:%M:%S"), week_str, 5000, shop_id, week_str, week_str),
            )

            # 3: UPI Verified 20 days ago, Collected, 3000 paise
            db.execute(
                """INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,selected_pages,total_paise,payment_method,payment,reference,status,created,payment_verified_at,payment_amount_paise,payment_verified_by,ready_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (student_id, "month.pdf", "s3.pdf", 10, 1, "bw", "none", 30, "A4", "double", 10, 3000, "UPI", "Verified", "REV-UPI-2", "Collected",
                 (now_dt - timedelta(days=20, minutes=30)).strftime("%Y-%m-%d %H:%M:%S"), month_str, 3000, shop_id, month_str),
            )

            # 4: UPI Verified 45 days ago, Collected, 4000 paise (will be fully refunded)
            db.execute(
                """INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,selected_pages,total_paise,payment_method,payment,reference,status,created,payment_verified_at,payment_amount_paise,payment_verified_by,ready_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (student_id, "old.pdf", "s4.pdf", 2, 1, "bw", "none", 40, "A4", "single", 2, 4000, "UPI", "Verified", "REV-UPI-3", "Collected",
                 old_str, old_str, 4000, shop_id, old_str),
            )
            full_refund_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]

            # 5: Unpaid accepted Cash order (Queued) - excluded from revenue, included in outstanding cash (1500 paise)
            db.execute(
                """INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,selected_pages,total_paise,payment_method,cash_accepted,payment,status,created)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (formula_id, "+evil.pdf", "s5.pdf", 3, 1, "bw", "none", 15, "A4", "single", 3, 1500, "Cash", 1, "Unpaid", "Queued", today_str),
            )

            # 6: Pending verification UPI order - excluded from revenue
            db.execute(
                """INSERT INTO orders(user_id,filename,stored,pages,copies,mode,binding,total,paper_size,sidedness,selected_pages,total_paise,payment_method,payment,reference,status,created)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (student_id, "pending.pdf", "s6.pdf", 5, 1, "bw", "none", 10, "A4", "single", 5, 1000, "UPI", "Pending verification", "REV-PEND-1", "Awaiting payment", today_str),
            )
            db.commit()

        self.login("shop@example.test", "shop-password")
        # Partial refund of ₹5.00 on today's ₹20.00 UPI order
        self.post(f"/shop/{upi_partial_id}/refund", refund_amount="5.00", refund_reason="Page smudge")
        # Full refund on the 45-day-old ₹40.00 UPI order
        self.post(f"/shop/{full_refund_id}/refund", refund_amount="", refund_reason="Duplicate charge")

        with campusprint.app.app_context():
            all_orders = campusprint.db().execute("SELECT orders.*,users.name,users.email FROM orders JOIN users ON users.id=orders.user_id ORDER BY orders.id").fetchall()
            all_docs = campusprint.documents_for([o["id"] for o in all_orders])
            stats = campusprint.compute_shop_analytics(all_orders, all_docs, now=now_dt.timestamp())

        # Today: 2000 paid - 500 refunded today - 4000 refunded today = -2500 paise; Weekly: 2000 + 5000 - 4500 = 2500; Monthly: 10000 - 4500 = 5500
        self.assertEqual(stats["daily_revenue_paise"], -2500)
        self.assertEqual(stats["weekly_revenue_paise"], 2500)
        self.assertEqual(stats["monthly_revenue_paise"], 5500)
        # Net all-time: (2000 - 500) + 5000 + 3000 + (4000 - 4000) = 9500 paise
        self.assertEqual(stats["net_revenue_paise"], 9500)
        self.assertEqual(stats["refunded_total_paise"], 4500)
        self.assertEqual(stats["upi_revenue_paise"], 4500)
        self.assertEqual(stats["cash_revenue_paise"], 5000)
        self.assertEqual(stats["cash_outstanding_paise"], 1500)
        self.assertEqual(stats["total_orders"], 6)
        self.assertEqual(stats["printed_pages"], 8 + 6 + 10 + 2)
        self.assertEqual(stats["paper_saved_sheets"], 4 + 5)
        self.assertIsNotNone(stats["avg_processing_minutes"])
        self.assertGreater(stats["avg_processing_minutes"], 0)
        self.assertNotEqual(stats["peak_hour_label"], "No orders yet")

        # CSV export authorization and output checks
        csv_resp = self.client.get("/shop/export.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(csv_resp.headers.get("X-Content-Type-Options"), "nosniff")
        body = csv_resp.data.decode("utf-8")
        rows = list(csv.reader(io.StringIO(body)))
        self.assertEqual(len(rows), 7)  # header + 6 orders
        formula_row = [r for r in rows[1:] if r[2].startswith("'=CMD")][0]
        self.assertEqual(formula_row[4], "'+evil.pdf")
        self.assertNotIn("password", rows[0])
        self.assertNotIn("stored", rows[0])

        filtered_csv = self.client.get("/shop/export.csv?payment_method=Cash")
        filtered_rows = list(csv.reader(io.StringIO(filtered_csv.data.decode("utf-8"))))
        self.assertEqual(len(filtered_rows), 3)  # header + 2 cash orders

        self.login("other@example.test", "other-password")
        self.assertEqual(self.client.get("/shop/export.csv").status_code, 403)

    def test_student_order_history_search_filter_and_digital_receipts(self):
        self.login("other@example.test", "other-password")
        self.create_order(pdfs=[(make_pdf(2), "syllabus.pdf")], copies="1", mode="bw", binding="none")
        self.create_order(pdfs=[(make_pdf(3), "lab-report.pdf")], copies="2", mode="color", binding="spiral", payment_method="Cash")
        with campusprint.app.app_context():
            ids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
        upi_oid, cash_oid = ids
        self.post(f"/orders/{upi_oid}/payment", reference="RCPT-UPI-1")

        # Unverified receipt is blocked
        self.assertEqual(self.client.get(f"/orders/{upi_oid}/receipt").status_code, 403)

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{upi_oid}/verify")

        self.login("other@example.test", "other-password")
        by_query = self.client.get("/student?q=syllabus").data.decode("utf-8")
        self.assertIn("syllabus.pdf", by_query)
        self.assertNotIn("lab-report.pdf", by_query)

        by_method = self.client.get("/student?payment_method=Cash").data.decode("utf-8")
        self.assertIn("lab-report.pdf", by_method)
        self.assertNotIn("syllabus.pdf", by_method)

        by_status = self.client.get("/student?status=Queued").data.decode("utf-8")
        self.assertIn("syllabus.pdf", by_status)
        self.assertNotIn("lab-report.pdf", by_status)

        receipt_page = self.client.get(f"/orders/{upi_oid}/receipt")
        self.assertEqual(receipt_page.status_code, 200)
        self.assertIn(b"Print receipt", receipt_page.data)
        self.assertIn(b"syllabus.pdf", receipt_page.data)
        self.assertIn(b"Other Student", receipt_page.data)
        download = self.client.get(f"/orders/{upi_oid}/receipt?download=1")
        self.assertEqual(download.status_code, 200)
        self.assertIn("attachment", download.headers["Content-Disposition"])

    def test_one_click_reorder_recalculates_current_rates_and_handles_missing_pdf(self):
        self.login("other@example.test", "other-password")
        self.post(
            "/orders",
            pdfs=[(make_pdf(4), "unit-1.pdf"), (make_pdf(2), "unit-2.pdf")],
            page_ranges=["1-2", "1"],
            copies="2",
            mode="bw",
            paper_size="A4",
            sidedness="double",
            binding="spiral",
            instructions="Staple corners",
            payment_method="UPI",
        )
        with campusprint.app.app_context():
            orig_oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
            orig = campusprint.db().execute("SELECT total_paise FROM orders WHERE id=?", (orig_oid,)).fetchone()
            # (3 pages * 2 copies * 200) + (2 * 3000) = 1200 + 6000 = 7200 paise
            self.assertEqual(orig["total_paise"], 7200)

        self.login("shop@example.test", "shop-password")
        self.post(
            "/shop/settings/pricing",
            bw_page_price="4.00",
            color_page_price="8.00",
            a4_surcharge="1.00",
            a3_multiplier="2.00",
            spiral_binding_price="50.00",
        )

        self.login("other@example.test", "other-password")
        reordered = self.post(f"/orders/{orig_oid}/reorder")
        self.assertEqual(reordered.status_code, 200)
        with campusprint.app.app_context():
            rows = campusprint.db().execute("SELECT * FROM orders ORDER BY id").fetchall()
            self.assertEqual(len(rows), 2)
            # Original price preserved, reorder recalculated at current rates:
            # 3 pages * 2 copies * (400 + 100) + 2 * 5000 = 3000 + 10000 = 13000 paise
            self.assertEqual(rows[0]["total_paise"], 7200)
            self.assertEqual((rows[1]["total_paise"], rows[1]["reordered_from_id"], rows[1]["sidedness"], rows[1]["instructions"]), (13000, orig_oid, "double", "Staple corners"))
            new_docs = campusprint.documents_for([rows[1]["id"]])[rows[1]["id"]]
            self.assertEqual([d["page_range"] for d in new_docs], ["1-2", "1"])
            self.assertTrue(all((self.upload_dir / d["stored"]).is_file() for d in new_docs))
            # Delete source PDF of original order to verify fallback prompt
            for d in campusprint.documents_for([orig_oid])[orig_oid]:
                (self.upload_dir / d["stored"]).unlink()

        missing = self.post(f"/orders/{orig_oid}/reorder")
        self.assertIn(b"Previous PDF files", missing.data)
        self.assertIn(b"Staple corners", missing.data)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM orders").fetchone()[0], 2)

    def test_cancellation_approval_refund_status_and_printing_guards(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        self.create_order(payment_method="UPI")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            ids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
        unpaid_oid, paid_cancel_oid, active_oid = ids

        # Unpaid cancellation records reason and cancels immediately
        self.post(f"/orders/{unpaid_oid}/cancel", reason="Wrong document uploaded")
        with campusprint.app.app_context():
            u = campusprint.db().execute("SELECT status, cancel_status, cancel_reason FROM orders WHERE id=?", (unpaid_oid,)).fetchone()
            self.assertEqual(tuple(u), ("Cancelled", "Approved", "Wrong document uploaded"))

        # Prepaid orders require shopkeeper approval
        self.post(f"/orders/{paid_cancel_oid}/payment", reference="CANCEL-PREPAID-1")
        self.post(f"/orders/{active_oid}/payment", reference="CANCEL-ACTIVE-1")
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{paid_cancel_oid}/verify")
        self.post(f"/shop/{active_oid}/verify")

        self.login("other@example.test", "other-password")
        req = self.post(f"/orders/{paid_cancel_oid}/cancel", reason="No longer need printout")
        self.assertIn(b"awaiting shopkeeper approval", req.data)
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT status, payment, cancel_status, cancel_reason FROM orders WHERE id=?", (paid_cancel_oid,)).fetchone()
            self.assertEqual(tuple(row), ("Queued", "Verified", "Pending approval", "No longer need printout"))

        # Shopkeeper cannot start printing while cancellation approval is pending
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post(f"/shop/{paid_cancel_oid}/next").status_code, 400)

        # Approving cancellation cancels order & removes from queue, but preserves Verified payment until refund is confirmed
        self.post(f"/shop/{paid_cancel_oid}/approve-cancel", decision_note="Approved before print")
        with campusprint.app.app_context():
            approved = campusprint.db().execute("SELECT status, payment, refund_paise, cancel_status FROM orders WHERE id=?", (paid_cancel_oid,)).fetchone()
            self.assertEqual(tuple(approved), ("Cancelled", "Verified", 0, "Approved"))
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM print_queue WHERE order_id=?", (paid_cancel_oid,)).fetchone()[0], 0)

        self.login("other@example.test", "other-password")
        student_view = self.client.get("/student").data.decode("utf-8")
        self.assertIn("Refund pending confirmation (₹8.00)", student_view)

        # Shopkeeper confirms refund explicitly
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{paid_cancel_oid}/refund", refund_reason="Cancelled before print")
        self.login("other@example.test", "other-password")
        after_refund = self.client.get("/student").data.decode("utf-8")
        self.assertIn("Refund completed (₹8.00)", after_refund)

        # Cannot cancel after printing begins or after collection
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{active_oid}/next")  # Printing
        self.login("other@example.test", "other-password")
        self.assertEqual(self.post(f"/orders/{active_oid}/cancel", reason="Too late to cancel").status_code, 400)

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{active_oid}/next")  # Ready
        self.login("other@example.test", "other-password")
        self.assertEqual(self.post(f"/orders/{active_oid}/cancel", reason="Ready cannot cancel").status_code, 400)
        token = "pickup-cancel-guard-12345678"
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=token):
            self.post(f"/orders/{active_oid}/pickup-token")
        self.login("shop@example.test", "shop-password")
        self.post("/shop/pickup/confirm", code=token)
        self.login("other@example.test", "other-password")
        self.assertEqual(self.post(f"/orders/{active_oid}/cancel", reason="Already collected").status_code, 400)

    def test_unauthorized_student_and_shop_order_modifications_are_blocked(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.post(f"/orders/{oid}/payment", reference="AUTH-GUARD-1")

        # Another student cannot cancel, reorder, view receipt, or approve cancellation
        self.post("/register", name="Intruder", email="intruder@example.test", password="intruder-password")
        self.login("intruder@example.test", "intruder-password")
        self.assertEqual(self.post(f"/orders/{oid}/cancel", reason="Unauthorized").status_code, 403)
        self.assertEqual(self.post(f"/orders/{oid}/reorder").status_code, 403)
        self.assertEqual(self.client.get(f"/orders/{oid}/receipt").status_code, 403)
        self.assertEqual(self.post(f"/shop/{oid}/approve-cancel").status_code, 403)
        self.assertEqual(self.post(f"/shop/{oid}/reject-cancel").status_code, 403)

    def test_login_upload_and_pickup_rate_limiting_and_security_headers(self):
        # Security headers and cookie configuration
        resp = self.client.get("/login")
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertIn("script-src 'self'", resp.headers.get("Content-Security-Policy", ""))
        self.assertTrue(campusprint.app.config["SESSION_COOKIE_HTTPONLY"])
        self.assertEqual(campusprint.app.config["SESSION_COOKIE_SAMESITE"], "Lax")

        # Password hashing & max length enforcement
        with campusprint.app.app_context():
            pw_hash = campusprint.db().execute("SELECT password FROM users WHERE email='other@example.test'").fetchone()[0]
        self.assertNotEqual(pw_hash, "other-password")
        self.assertIn(":", pw_hash)
        long_pw = self.post("/register", name="Long", email="long@example.test", password="x" * 129)
        self.assertIn(b"8\xe2\x80\x93128 characters", long_pw.data)

        # Login brute-force rate limit (5 failures -> 429)
        for _ in range(5):
            failed = self.login("other@example.test", "wrong-password")
            self.assertEqual(failed.status_code, 200)
        locked = self.login("other@example.test", "wrong-password")
        self.assertEqual(locked.status_code, 429)
        self.assertTrue(locked.headers.get("Retry-After"))

        # Upload rate limit (using patched limit=2 for fast deterministic check)
        self.post("/register", name="Uploader", email="uploader@example.test", password="uploader-password")
        self.login("uploader@example.test", "uploader-password")
        with patch.dict(campusprint.app.config, {"UPLOAD_RATE_LIMIT": 2, "UPLOAD_RATE_WINDOW": 60}):
            self.assertEqual(self.post("/orders/quote", pdfs=[(make_pdf(), "a.pdf")], copies="1", mode="bw", binding="none").status_code, 200)
            self.assertEqual(self.post("/orders/quote", pdfs=[(make_pdf(), "b.pdf")], copies="1", mode="bw", binding="none").status_code, 200)
            rate_limited = self.post("/orders/quote", pdfs=[(make_pdf(), "c.pdf")], copies="1", mode="bw", binding="none")
            self.assertEqual(rate_limited.status_code, 429)

        # Pickup lookup rate limit
        self.login("shop@example.test", "shop-password")
        with patch.dict(campusprint.app.config, {"PICKUP_RATE_LIMIT": 2, "PICKUP_RATE_WINDOW": 300}):
            self.assertEqual(self.post("/shop/pickup/lookup", code="invalid-pickup-code-123456").status_code, 400)
            self.assertEqual(self.post("/shop/pickup/lookup", code="invalid-pickup-code-654321").status_code, 400)
            self.assertEqual(self.post("/shop/pickup/lookup", code="invalid-pickup-code-999999").status_code, 429)

    def test_pdf_security_validation_path_traversal_and_no_public_static_exposure(self):
        self.login("other@example.test", "other-password")
        bad_header = self.post("/orders/quote", pdfs=[(io.BytesIO(b"not-pdf-bytes"), "fake.pdf")], copies="1", mode="bw", binding="none")
        self.assertEqual(bad_header.status_code, 400)
        js_pdf = self.post("/orders/quote", pdfs=[(io.BytesIO(b"%PDF-1.4\n1 0 obj\n<< /JavaScript (app.alert(1)) >>\nendobj\n%%EOF"), "xss.pdf")], copies="1", mode="bw", binding="none")
        self.assertEqual(js_pdf.status_code, 400)
        self.assertIn(b"embedded scripts", js_pdf.data)

        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            row = campusprint.db().execute("SELECT id, stored FROM orders").fetchone()
            oid, stored_name = row["id"], row["stored"]
        self.assertRegex(stored_name, r"^[0-9a-f]{32}\.pdf$")
        # Stored PDFs must not be served under /static/
        self.assertEqual(self.client.get(f"/static/{stored_name}").status_code, 404)
        self.assertEqual(self.client.get(f"/static/uploads/{stored_name}").status_code, 404)

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/accept-cash")
        # Tamper DB stored path with path traversal to verify resolve_private_pdf blocks it
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET stored='../app.py' WHERE id=?", (oid,))
            campusprint.db().execute("UPDATE order_documents SET stored='..\\campus.db' WHERE order_id=?", (oid,))
            campusprint.db().commit()
        self.assertEqual(self.client.get(f"/shop/{oid}/pdf").status_code, 404)

    def test_atomic_duplicate_payment_guard_and_payment_status_audit_logs(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        self.post(f"/orders/{oid}/payment", reference="ATOMIC-DUP-1")

        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post(f"/shop/{oid}/verify").status_code, 200)
        # Duplicate verification must fail cleanly
        self.assertEqual(self.post(f"/shop/{oid}/verify").status_code, 400)
        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 200)
        self.assertEqual(self.post(f"/shop/{oid}/next").status_code, 200)
        # Over-refund blocked
        self.assertEqual(self.post(f"/shop/{oid}/refund", refund_amount="999.00").status_code, 400)
        self.assertEqual(self.post(f"/shop/{oid}/refund", refund_amount="3.00", refund_reason="Partial adjustment").status_code, 200)

        with campusprint.app.app_context():
            logs = campusprint.db().execute("SELECT event_type, old_payment, new_payment FROM order_audit_logs WHERE order_id=? ORDER BY id", (oid,)).fetchall()
            events = [row["event_type"] for row in logs]
        self.assertEqual(events, [
            "order_created",
            "payment_reference_submitted",
            "payment_verified",
            "status_advanced",
            "status_advanced",
            "pickup_pin_issued",
            "payment_refunded",
        ])

    def test_automatic_pdf_deletion_retention_policy_and_scheduled_cleanup_command(self):
        # 1. Default retention=0: immediate purge on collection & cancellation while preserving receipts & financials
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            ids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
        collect_oid, cancel_oid = ids
        self.post(f"/orders/{collect_oid}/payment", reference="PURGE-COLLECT-1")

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{collect_oid}/verify")
        self.post(f"/shop/{collect_oid}/next")
        self.post(f"/shop/{collect_oid}/next")

        token = "pickup-purge-token-1234567890"
        self.login("other@example.test", "other-password")
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=token):
            self.post(f"/orders/{collect_oid}/pickup-token")
        self.post(f"/orders/{cancel_oid}/cancel", reason="No longer needed")

        self.login("shop@example.test", "shop-password")
        self.post("/shop/pickup/confirm", code=token)

        with campusprint.app.app_context():
            c_row = campusprint.db().execute("SELECT status, total_paise, files_deleted_at, stored FROM orders WHERE id=?", (collect_oid,)).fetchone()
            x_row = campusprint.db().execute("SELECT status, files_deleted_at, stored FROM orders WHERE id=?", (cancel_oid,)).fetchone()
            self.assertEqual((c_row["status"], c_row["total_paise"]), ("Collected", 800))
            self.assertIsNotNone(c_row["files_deleted_at"])
            self.assertIsNotNone(x_row["files_deleted_at"])
            self.assertFalse((self.upload_dir / c_row["stored"]).exists())
            self.assertFalse((self.upload_dir / x_row["stored"]).exists())

        # Shop download is blocked once purged, but student digital receipt remains intact
        self.assertEqual(self.client.get(f"/shop/{collect_oid}/pdf").status_code, 403)
        self.login("other@example.test", "other-password")
        self.assertEqual(self.client.get(f"/orders/{collect_oid}/receipt").status_code, 200)

        # 2. Retention > 0 keeps completed files until CLI cleanup runs past cutoff
        self.login("shop@example.test", "shop-password")
        self.post("/shop/settings/retention", pdf_retention_hours="24", abandoned_pdf_retention_hours="48")

        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            new_ids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 2").fetchall()]
        active_cash_oid, retained_cancel_oid = new_ids[0], new_ids[1]
        self.post(f"/orders/{retained_cancel_oid}/cancel", reason="Testing delayed retention")

        orphan_path = self.upload_dir / "deadbeefdeadbeefdeadbeefdeadbeef.pdf"
        orphan_path.write_bytes(b"%PDF-1.4\n%%EOF")
        old_time = time.time() - 3600
        os.utime(orphan_path, (old_time, old_time))

        with campusprint.app.app_context():
            ret_row = campusprint.db().execute("SELECT stored FROM orders WHERE id=?", (retained_cancel_oid,)).fetchone()
            self.assertTrue((self.upload_dir / ret_row["stored"]).is_file())
            # Backdate cancel_decided_at beyond 24h retention window
            campusprint.db().execute("UPDATE orders SET cancel_decided_at=datetime('now','-30 hours') WHERE id=?", (retained_cancel_oid,))
            campusprint.db().commit()

        runner = campusprint.app.test_cli_runner()
        dry = runner.invoke(args=["cleanup-pdfs", "--dry-run"])
        self.assertEqual(dry.exit_code, 0)
        dry_summary = json.loads(dry.output)
        self.assertEqual((dry_summary["orders_purged"], dry_summary["orphan_files_deleted"]), (1, 1))
        self.assertTrue(orphan_path.is_file())

        live = runner.invoke(args=["cleanup-pdfs"])
        self.assertEqual(live.exit_code, 0)
        live_summary = json.loads(live.output)
        self.assertEqual((live_summary["orders_purged"], live_summary["files_deleted"], live_summary["orphan_files_deleted"]), (1, 1, 1))
        self.assertFalse(orphan_path.exists())
        with campusprint.app.app_context():
            active_row = campusprint.db().execute("SELECT files_deleted_at, stored FROM orders WHERE id=?", (active_cash_oid,)).fetchone()
            self.assertIsNone(active_row["files_deleted_at"])
            self.assertTrue((self.upload_dir / active_row["stored"]).is_file())

    def test_gateway_requires_env_credentials_and_preserves_manual_and_cash_flows(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "", "RAZORPAY_KEY_SECRET": "", "RAZORPAY_WEBHOOK_SECRET": ""}, clear=False):
            page = self.client.get(f"/orders/{oid}/payment")
            self.assertIn(b"RAZORPAY_KEY_ID", page.data)
            create_resp = self.post(f"/orders/{oid}/gateway/order")
            self.assertEqual(create_resp.status_code, 503)
            webhook_resp = self.client.post("/webhooks/razorpay", data=b"{}", content_type="application/json")
            self.assertEqual(webhook_resp.status_code, 503)
            # Manual UPI reference fallback still works cleanly
            manual = self.post(f"/orders/{oid}/payment", reference="MANUAL-FALLBACK-1")
            self.assertIn(b"Pending verification", manual.data)

    def test_razorpay_order_signature_backend_verification_pending_and_mismatch_guards(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]

        env = {
            "RAZORPAY_KEY_ID": "rzp_test_campusprint",
            "RAZORPAY_KEY_SECRET": "test_secret_123456789",
            "RAZORPAY_WEBHOOK_SECRET": "whsec_test_123456789",
        }
        with patch.dict(os.environ, env, clear=False):
            # 1. Backend creates gateway order
            with patch.object(campusprint, "razorpay_request", return_value={"id": "order_rzp_100", "amount": 800, "currency": "INR"}) as mock_req:
                order_resp = self.post(f"/orders/{oid}/gateway/order")
                self.assertEqual(order_resp.status_code, 200)
                self.assertEqual(order_resp.json["gateway_order_id"], "order_rzp_100")
                self.assertEqual(order_resp.json["amount"], 800)
                mock_req.assert_called_once()

            sig = hmac.new(env["RAZORPAY_KEY_SECRET"].encode(), b"order_rzp_100|pay_rzp_100", hashlib.sha256).hexdigest()

            # 2. Tampered signature is rejected (400) and order stays Unpaid / not queued
            self.assertEqual(
                self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rzp_100", razorpay_payment_id="pay_rzp_100", razorpay_signature="bad_sig").status_code,
                400,
            )

            # 3. Amount mismatch from provider is rejected (400) and never marks Verified
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_rzp_100", "order_id": "order_rzp_100", "amount": 100, "currency": "INR", "status": "captured"}):
                self.assertEqual(
                    self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rzp_100", razorpay_payment_id="pay_rzp_100", razorpay_signature=sig).status_code,
                    400,
                )

            # 4. Authorized (pending) payment does NOT mark Verified or queue order
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_rzp_100", "order_id": "order_rzp_100", "amount": 800, "currency": "INR", "status": "authorized"}):
                pending_resp = self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rzp_100", razorpay_payment_id="pay_rzp_100", razorpay_signature=sig)
                self.assertIn(b"pending confirmation", pending_resp.data)
            with campusprint.app.app_context():
                row = campusprint.db().execute("SELECT payment, status, gateway_status FROM orders WHERE id=?", (oid,)).fetchone()
                self.assertEqual(tuple(row), ("Unpaid", "Awaiting payment", "pending"))
                self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM print_queue WHERE order_id=?", (oid,)).fetchone()[0], 0)

            # 5. Captured payment verifies, queues once, and rejects duplicate verify/manual verify
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_rzp_100", "order_id": "order_rzp_100", "amount": 800, "currency": "INR", "status": "captured"}):
                ok_resp = self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rzp_100", razorpay_payment_id="pay_rzp_100", razorpay_signature=sig)
                self.assertIn(b"UPI payment verified", ok_resp.data)
            with campusprint.app.app_context():
                row = campusprint.db().execute("SELECT payment, status, reference, gateway_payment_id, payment_amount_paise FROM orders WHERE id=?", (oid,)).fetchone()
                self.assertEqual(tuple(row), ("Verified", "Queued", "pay_rzp_100", "pay_rzp_100", 800))
                self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM print_queue WHERE order_id=?", (oid,)).fetchone()[0], 1)

            # Duplicate verify returns already_verified safely without duplicating queue entry
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_rzp_100", "order_id": "order_rzp_100", "amount": 800, "currency": "INR", "status": "captured"}):
                dup_resp = self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rzp_100", razorpay_payment_id="pay_rzp_100", razorpay_signature=sig)
                self.assertEqual(dup_resp.status_code, 200)
            with campusprint.app.app_context():
                self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM print_queue WHERE order_id=?", (oid,)).fetchone()[0], 1)

    def test_razorpay_webhooks_retry_flow_and_authorized_refunds(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders").fetchone()[0]

        env = {
            "RAZORPAY_KEY_ID": "rzp_test_campusprint",
            "RAZORPAY_KEY_SECRET": "test_secret_123456789",
            "RAZORPAY_WEBHOOK_SECRET": "whsec_test_123456789",
        }
        with patch.dict(os.environ, env, clear=False):
            # 1. Create initial gateway order and simulate failed webhook
            with patch.object(campusprint, "razorpay_request", return_value={"id": "order_rzp_fail", "amount": 800, "currency": "INR"}):
                self.assertEqual(self.post(f"/orders/{oid}/gateway/order").status_code, 200)

            fail_body = json.dumps({
                "event": "payment.failed",
                "payload": {"payment": {"entity": {
                    "id": "pay_fail_1", "order_id": "order_rzp_fail", "amount": 800,
                    "currency": "INR", "status": "failed", "error_description": "UPI PIN incorrect",
                }}},
            }).encode("utf-8")
            # Invalid webhook signature -> 400
            self.assertEqual(
                self.client.post("/webhooks/razorpay", data=fail_body, headers={"X-Razorpay-Signature": "wrong", "X-Razorpay-Event-Id": "evt_1"}, content_type="application/json").status_code,
                400,
            )
            fail_sig = hmac.new(env["RAZORPAY_WEBHOOK_SECRET"].encode(), fail_body, hashlib.sha256).hexdigest()
            self.assertEqual(
                self.client.post("/webhooks/razorpay", data=fail_body, headers={"X-Razorpay-Signature": fail_sig, "X-Razorpay-Event-Id": "evt_fail_1"}, content_type="application/json").status_code,
                200,
            )
            with campusprint.app.app_context():
                row = campusprint.db().execute("SELECT payment, status, gateway_status, gateway_error FROM orders WHERE id=?", (oid,)).fetchone()
                self.assertEqual(tuple(row), ("Unpaid", "Awaiting payment", "failed", "UPI PIN incorrect"))

            # 2. Safe retry creates a fresh gateway order, then captured webhook settles & queues it idempotently
            with patch.object(campusprint, "razorpay_request", return_value={"id": "order_rzp_retry", "amount": 800, "currency": "INR"}):
                retry_resp = self.post(f"/orders/{oid}/gateway/order", retry="1")
                self.assertEqual(retry_resp.status_code, 200)
                self.assertEqual(retry_resp.json["gateway_order_id"], "order_rzp_retry")

            cap_body = json.dumps({
                "event": "payment.captured",
                "payload": {"payment": {"entity": {
                    "id": "pay_ok_2", "order_id": "order_rzp_retry", "amount": 800,
                    "currency": "INR", "status": "captured",
                }}},
            }).encode("utf-8")
            cap_sig = hmac.new(env["RAZORPAY_WEBHOOK_SECRET"].encode(), cap_body, hashlib.sha256).hexdigest()
            self.assertEqual(
                self.client.post("/webhooks/razorpay", data=cap_body, headers={"X-Razorpay-Signature": cap_sig, "X-Razorpay-Event-Id": "evt_cap_2"}, content_type="application/json").status_code,
                200,
            )
            # Duplicate webhook delivery ignored
            dup = self.client.post("/webhooks/razorpay", data=cap_body, headers={"X-Razorpay-Signature": cap_sig, "X-Razorpay-Event-Id": "evt_cap_2"}, content_type="application/json")
            self.assertEqual(dup.status_code, 200)
            self.assertEqual(dup.json["status"], "duplicate_ignored")

            # Student cannot trigger shop refund
            self.assertEqual(self.post(f"/shop/{oid}/refund", refund_amount="8.00").status_code, 403)

            # 3. Shopkeeper refund calls gateway API; failure preserves Verified state, success updates Refunded
            self.login("shop@example.test", "shop-password")
            with patch.object(campusprint, "razorpay_request", side_effect=campusprint.GatewayError("Gateway timeout")):
                failed_refund = self.post(f"/shop/{oid}/refund", refund_amount="8.00", refund_reason="Printer fault")
                self.assertIn(b"Gateway refund failed", failed_refund.data)
            with campusprint.app.app_context():
                self.assertEqual(campusprint.db().execute("SELECT payment, refund_paise FROM orders WHERE id=?", (oid,)).fetchone()[:], ("Verified", 0))

            with patch.object(campusprint, "razorpay_request", return_value={"id": "rfnd_rzp_1", "payment_id": "pay_ok_2", "amount": 800, "status": "processed"}) as mock_refund:
                ok_refund = self.post(f"/shop/{oid}/refund", refund_amount="8.00", refund_reason="Printer fault")
                self.assertIn(b"Confirmed refund", ok_refund.data)
                mock_refund.assert_called_once()
            with campusprint.app.app_context():
                row = campusprint.db().execute("SELECT payment, status, refund_paise, gateway_refund_id FROM orders WHERE id=?", (oid,)).fetchone()
                self.assertEqual(tuple(row), ("Refunded", "Cancelled", 800, "rfnd_rzp_1"))

    def test_student_date_payment_filters_and_actual_duplex_cost_saving_quote(self):
        self.login("shop@example.test", "shop-password")
        self.post(
            "/shop/settings/pricing",
            bw_page_price="2.00",
            color_page_price="8.00",
            a4_surcharge="0.00",
            a3_multiplier="2.00",
            spiral_binding_price="30.00",
            duplex_discount="0.50",
        )

        self.login("other@example.test", "other-password")
        # 4 pages x 1 copy -> saves 2 sheets when double-sided -> saves 2 * 50 = 100 paise
        quote_single = self.post(
            "/orders/quote",
            pdfs=[(make_pdf(4), "eco-test.pdf")],
            copies="1",
            mode="bw",
            paper_size="A4",
            sidedness="single",
            binding="none",
        )
        self.assertEqual(quote_single.status_code, 200)
        self.assertTrue(quote_single.json["recommend_double_sided"])
        self.assertEqual(quote_single.json["cost_savings_paise"], 100)
        self.assertEqual(quote_single.json["total_paise"], 800)

        self.post(
            "/orders",
            pdfs=[(make_pdf(4), "eco-double.pdf")],
            copies="1",
            mode="bw",
            paper_size="A4",
            sidedness="double",
            binding="none",
        )
        self.post(
            "/orders",
            pdfs=[(make_pdf(2), "older-unpaid.pdf")],
            copies="1",
            mode="bw",
            paper_size="A4",
            sidedness="single",
            binding="none",
        )
        with campusprint.app.app_context():
            ids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
            self.assertEqual(campusprint.db().execute("SELECT total_paise FROM orders WHERE id=?", (ids[0],)).fetchone()[0], 700)
            campusprint.db().execute("UPDATE orders SET created='2026-01-10 10:00:00', payment='Verified', payment_verified_at='2026-01-10 10:05:00' WHERE id=?", (ids[0],))
            campusprint.db().execute("UPDATE orders SET created='2026-02-15 10:00:00' WHERE id=?", (ids[1],))
            campusprint.db().commit()

        jan_only = self.client.get("/student?date_from=2026-01-01&date_to=2026-01-31&payment=Verified").data.decode("utf-8")
        self.assertIn("eco-double.pdf", jan_only)
        self.assertNotIn("older-unpaid.pdf", jan_only)
        self.assertIn("Skip to main content", jan_only)

    def test_health_endpoint_wsgi_entrypoint_and_online_database_backup(self):
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json, {"status": "ok", "database": "ok", "storage": "ok"})
        self.assertEqual(health.headers.get("Cache-Control"), "no-store")
        self.assertEqual(self.client.get("/healthz").status_code, 200)

        import wsgi
        self.assertIs(wsgi.application, campusprint.app)

        backup_path = self.root / "backups" / "campus-backup.db"
        runner = campusprint.app.test_cli_runner()
        result = runner.invoke(args=["backup-db", str(backup_path)])
        self.assertEqual(result.exit_code, 0)
        payload = json.loads(result.output)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(backup_path.is_file())
        conn = sqlite3.connect(backup_path)
        try:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 2)
        finally:
            conn.close()

    def test_complete_end_to_end_upi_and_cash_workflows_and_analytics_reconciliation(self):
        # 1. Student registration -> PDF upload -> customization -> eco quote -> UPI order -> verification -> queue -> print -> notify -> QR pickup -> receipt -> auto PDF cleanup
        self.assertIn(b"Account created", self.post("/register", name="Asha Patel", email="asha@example.test", password="asha-password-1").data)
        self.login("asha@example.test", "asha-password-1")

        quote = self.post(
            "/orders/quote",
            pdfs=[(make_pdf(4), "chapter1.pdf"), (make_pdf(2), "chapter2.pdf")],
            page_ranges=["1-4", "1-2"],
            copies="1",
            mode="bw",
            paper_size="A4",
            sidedness="single",
            binding="none",
        )
        self.assertEqual(quote.status_code, 200)
        self.assertTrue(quote.json["recommend_double_sided"])
        self.assertEqual(quote.json["sheets_saved"], 3)

        # Submit UPI order using double-sided recommendation
        self.post(
            "/orders",
            pdfs=[(make_pdf(4), "chapter1.pdf"), (make_pdf(2), "chapter2.pdf")],
            page_ranges=["1-4", "1-2"],
            copies="1",
            mode="bw",
            paper_size="A4",
            sidedness="double",
            binding="none",
            payment_method="UPI",
        )
        # Submit Cash at Pickup order
        self.post(
            "/orders",
            pdfs=[(make_pdf(3), "lab-sheet.pdf")],
            page_ranges=["1-3"],
            copies="2",
            mode="color",
            paper_size="A4",
            sidedness="single",
            binding="spiral",
            payment_method="Cash",
        )
        with campusprint.app.app_context():
            ids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
        upi_oid, cash_oid = ids

        self.post(f"/orders/{upi_oid}/payment", reference="E2E-UPI-REF-1")

        # Shopkeeper verifies UPI, accepts Cash, processes both through queue -> printing -> ready
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{upi_oid}/verify")
        self.post(f"/shop/{cash_oid}/accept-cash")

        # Verify PDF download works while active, then complete UPI job
        pdf_resp = self.client.get(f"/shop/{upi_oid}/pdf")
        self.assertEqual(pdf_resp.status_code, 200)
        pdf_resp.close()
        self.post(f"/shop/{upi_oid}/next")  # Printing
        self.post(f"/shop/{upi_oid}/next")  # Ready

        # Advance Cash job -> Printing -> Ready -> Settle cash with change
        self.post(f"/shop/{cash_oid}/next")  # Printing
        self.post(f"/shop/{cash_oid}/next")  # Ready
        # 3 pages * 2 copies * ₹8 + 2 * ₹30 spiral = 48 + 60 = ₹108.00 (10800 paise)
        settle = self.post(f"/shop/{cash_oid}/settle-cash", cash_received="120.00")
        self.assertIn(b"Change due: \xe2\x82\xb912.00", settle.data)

        # Student generates single-use QR pickup tokens and confirms notifications
        self.login("asha@example.test", "asha-password-1")
        notices = self.client.get("/notifications/status").json
        titles = {item["title"] for item in notices["notifications"]}
        self.assertTrue({"Payment verified", "Order accepted", "Printing started", "Documents ready", "Cash payment confirmed"}.issubset(titles))

        upi_tok = "e2e-upi-pickup-token-123456"
        cash_tok = "e2e-cash-pickup-token-12345"
        with patch.object(campusprint.secrets, "token_urlsafe", side_effect=[upi_tok, cash_tok]):
            self.assertIn(b"data:image/svg+xml;base64", self.post(f"/orders/{upi_oid}/pickup-token").data)
            self.assertIn(b"data:image/svg+xml;base64", self.post(f"/orders/{cash_oid}/pickup-token").data)

        # Shopkeeper confirms both collections via QR/pickup flow
        self.login("shop@example.test", "shop-password")
        upi_rcpt = self.post("/shop/pickup/confirm", code=upi_tok)
        cash_rcpt = self.post("/shop/pickup/confirm", code=cash_tok)
        self.assertIn(b"Final payment receipt", upi_rcpt.data)
        self.assertIn(b"Final payment receipt", cash_rcpt.data)

        # Verify PDFs purged automatically after collection while receipts and revenue analytics remain exact
        with campusprint.app.app_context():
            all_orders = campusprint.db().execute("SELECT orders.*, users.name, users.email FROM orders JOIN users ON users.id=orders.user_id").fetchall()
            all_docs = campusprint.documents_for([o["id"] for o in all_orders])
            stats = campusprint.compute_shop_analytics(all_orders, all_docs)
            self.assertEqual(stats["upi_revenue_paise"], 1200)
            self.assertEqual(stats["cash_revenue_paise"], 10800)
            self.assertEqual(stats["net_revenue_paise"], 12000)
            self.assertEqual(stats["printed_pages"], 12)
            self.assertEqual(stats["paper_saved_sheets"], 3)
            for o in all_orders:
                self.assertIsNotNone(o["files_deleted_at"])
        self.login("asha@example.test", "asha-password-1")
        self.assertEqual(self.client.get(f"/orders/{upi_oid}/receipt").status_code, 200)
        self.assertEqual(self.client.get(f"/orders/{cash_oid}/receipt").status_code, 200)

    def test_backward_compatible_users_migration_preserves_accounts_and_passwords(self):
        legacy_dir = tempfile.TemporaryDirectory()
        try:
            legacy_root = Path(legacy_dir.name)
            (legacy_root / "uploads").mkdir()
            conn = sqlite3.connect(legacy_root / "campus.db")
            conn.executescript(
                """
                CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, password TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'student');
                CREATE TABLE orders(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), filename TEXT NOT NULL, stored TEXT NOT NULL, pages INTEGER NOT NULL, copies INTEGER NOT NULL, mode TEXT NOT NULL, binding TEXT NOT NULL, total INTEGER NOT NULL, payment TEXT NOT NULL DEFAULT 'Unpaid', reference TEXT UNIQUE, status TEXT NOT NULL DEFAULT 'Awaiting payment', created TEXT DEFAULT CURRENT_TIMESTAMP);
                """
            )
            conn.executemany(
                "INSERT INTO users(name,email,password,role) VALUES(?,?,?,?)",
                [
                    ("Legacy Student", "legacy.student@example.test", generate_password_hash("legacy-student-pw"), "student"),
                    ("Legacy Shop", "legacy.shop@example.test", generate_password_hash("legacy-shop-pw"), "shop"),
                ],
            )
            conn.commit()
            conn.close()

            with patch.object(campusprint, "ROOT", legacy_root), patch.object(campusprint, "UPLOAD", legacy_root / "uploads"):
                with campusprint.app.app_context():
                    campusprint.init()
                    rows = campusprint.db().execute("SELECT email,role,status,created FROM users ORDER BY id").fetchall()
                self.assertEqual([(r["email"], r["role"], r["status"]) for r in rows], [
                    ("legacy.student@example.test", "student", "active"),
                    ("legacy.shop@example.test", "shop", "active"),
                ])
                self.assertTrue(all(r["created"] for r in rows))
                legacy_client = campusprint.app.test_client()
                legacy_client.get("/login")
                with legacy_client.session_transaction() as sess:
                    csrf = sess["csrf"]
                resp = legacy_client.post("/login", data={"email": "legacy.student@example.test", "password": "legacy-student-pw", "csrf": csrf}, follow_redirects=False)
                self.assertEqual(resp.status_code, 302)
                self.assertTrue(resp.headers["Location"].endswith("/student"))
        finally:
            legacy_dir.cleanup()

    def test_bootstrap_admin_and_no_public_admin_registration(self):
        # Missing admin credentials must fail cleanly rather than falling back to hardcoded defaults
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "", "ADMIN_PASSWORD": ""}, clear=False):
            missing = runner.invoke(args=["bootstrap-admin"])
            self.assertNotEqual(missing.exit_code, 0)

        # Public registration is strictly student-only and rejects escalation attempts
        resp = self.post("/register", name="Escalator", email="esc@example.test", password="password-1234", role="admin")
        self.assertEqual(resp.status_code, 403)
        resp = self.post("/register", name="Escalator Shop", email="esc2@example.test", password="password-1234", role="shop")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client.get("/register/admin").status_code, 403)
        self.assertEqual(self.post("/register/admin", name="Admin", email="bad@example.test", password="password-1234").status_code, 403)

        # Bootstrap admin via environment variables
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1", "ADMIN_NAME": "Root Admin"}, clear=False):
            created = runner.invoke(args=["bootstrap-admin"])
            self.assertEqual(created.exit_code, 0, created.output)
            self.assertEqual(json.loads(created.output)["action"], "created")
        # Idempotent re-run preserves existing password when --reset-password is not set
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "DifferentPassword2"}, clear=False):
            preserved = runner.invoke(args=["bootstrap-admin"])
            self.assertEqual(preserved.exit_code, 0, preserved.output)
            self.assertEqual(json.loads(preserved.output)["action"], "preserved")

        # Cannot overwrite/escalate existing student email to admin
        with patch.dict(os.environ, {"ADMIN_EMAIL": "other@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            conflict = runner.invoke(args=["bootstrap-admin"])
            self.assertNotEqual(conflict.exit_code, 0)

        # Original password still logs in and redirects to /admin
        self.client.get("/login")
        with self.client.session_transaction() as sess:
            csrf = sess["csrf"]
        login_resp = self.client.post("/login", data={"email": "admin@example.test", "password": "AdminStrongPassword1", "csrf": csrf}, follow_redirects=False)
        self.assertEqual(login_resp.status_code, 302)
        self.assertTrue(login_resp.headers["Location"].endswith("/admin"))
        home_redirect = self.client.get("/", follow_redirects=False)
        self.assertEqual(home_redirect.status_code, 302)
        self.assertTrue(home_redirect.headers["Location"].endswith("/admin"))
        self.assertIn(b"Account &amp; Role Control", self.client.get("/admin").data)

    def test_role_aware_login_and_strict_three_role_isolation(self):
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)

        # Wrong explicit role selector / endpoint must be rejected without logging in
        self.assertEqual(self.post("/login/admin", email="other@example.test", password="other-password").status_code, 403)
        self.assertEqual(self.post("/login", email="shop@example.test", password="shop-password", role="student").status_code, 403)

        # Anonymous access blocked across all protected dashboards
        for path in ("/student", "/shop", "/admin", "/queue/status"):
            r = self.client.get(path, follow_redirects=False)
            self.assertEqual(r.status_code, 302)
            self.assertTrue(r.headers["Location"].endswith("/login"))

        # Student submits an order so we can verify admin cannot access student/shop print documents
        self.login("other@example.test", "other-password")
        self.assertEqual(self.client.get("/", follow_redirects=False).headers["Location"].endswith("/student"), True)
        self.create_order()
        self.assertEqual(self.client.get("/shop").status_code, 403)
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.post("/admin/shopkeepers", name="Blocked", email="x@example.test", password="password-123").status_code, 403)

        # Shopkeeper cannot access student or admin routes
        self.login("shop@example.test", "shop-password")
        self.assertTrue(self.client.get("/", follow_redirects=False).headers["Location"].endswith("/shop"))
        self.assertEqual(self.client.get("/student").status_code, 403)
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.post("/admin/users/1/approve").status_code, 403)

        # Admin cannot access student print desk, shop dashboard, queue status, or shop PDF downloads
        self.login("admin@example.test", "AdminStrongPassword1")
        self.assertEqual(self.client.get("/student").status_code, 403)
        self.assertEqual(self.client.get("/shop").status_code, 403)
        self.assertEqual(self.client.get("/queue/status").status_code, 403)
        self.assertEqual(self.client.get("/shop/1/pdf").status_code, 403)

        # Logout requires valid CSRF and clears session
        self.assertEqual(self.client.post("/logout", data={"csrf": "bad-token"}).status_code, 400)
        self.post("/logout")
        self.assertEqual(self.client.get("/admin", follow_redirects=False).status_code, 302)

    def test_admin_creates_and_approves_shopkeepers(self):
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)

        # Pending shopkeeper application cannot log in until approved by admin
        req_resp = self.post("/register/shopkeeper", name="North Gate Print", email="north.shop@example.test", password="ShopPassword123")
        self.assertIn(b"administrator must approve", req_resp.data)
        blocked_login = self.post("/login", email="north.shop@example.test", password="ShopPassword123")
        self.assertEqual(blocked_login.status_code, 403)
        self.assertIn(b"pending administrator approval", blocked_login.data)

        # Admin logs in, creates a direct active shopkeeper, and approves the pending request
        self.login("admin@example.test", "AdminStrongPassword1")
        created_resp = self.post("/admin/shopkeepers", name="South Wing Print", email="south.shop@example.test", password="SouthPassword123")
        self.assertIn(b"Shopkeeper account created", created_resp.data)

        with campusprint.app.app_context():
            pending_id = campusprint.db().execute("SELECT id FROM users WHERE email='north.shop@example.test'").fetchone()["id"]
        approved_resp = self.post(f"/admin/users/{pending_id}/approve")
        self.assertIn(b"Approved shopkeeper account", approved_resp.data)

        # Both shopkeepers can now sign in to /shop
        self.assertIn(b"Print queue", self.login("south.shop@example.test", "SouthPassword123").data)
        self.assertIn(b"Print queue", self.login("north.shop@example.test", "ShopPassword123").data)

    def test_suspended_account_rejects_login_and_invalidates_active_session(self):
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)

        # Student logs in using an isolated client session
        student_client = campusprint.app.test_client()
        student_client.get("/login")
        with student_client.session_transaction() as sess:
            s_csrf = sess["csrf"]
        student_client.post("/login", data={"email": "other@example.test", "password": "other-password", "csrf": s_csrf}, follow_redirects=False)
        self.assertEqual(student_client.get("/student").status_code, 200)

        with campusprint.app.app_context():
            student_uid = campusprint.db().execute("SELECT id FROM users WHERE email='other@example.test'").fetchone()["id"]
            admin_uid = campusprint.db().execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()["id"]

        # Admin suspends the student; admin cannot suspend themselves
        self.login("admin@example.test", "AdminStrongPassword1")
        self.assertEqual(self.post(f"/admin/users/{admin_uid}/status", action="suspend", reason="self").status_code, 400)
        suspend_resp = self.post(f"/admin/users/{student_uid}/status", action="suspend", reason="Policy violation")
        self.assertIn(b"Suspended account other@example.test", suspend_resp.data)

        # Student's previously active session is invalidated on the very next request
        next_get = student_client.get("/student", follow_redirects=False)
        self.assertEqual(next_get.status_code, 302)
        self.assertTrue(next_get.headers["Location"].endswith("/login"))
        with student_client.session_transaction() as sess:
            self.assertNotIn("uid", sess)

        # Suspended user cannot log back in until reactivated
        rejected = self.post("/login", email="other@example.test", password="other-password")
        self.assertEqual(rejected.status_code, 403)
        self.assertIn(b"suspended", rejected.data)

        self.login("admin@example.test", "AdminStrongPassword1")
        self.post(f"/admin/users/{student_uid}/status", action="activate")
        self.assertIn(b"Your print desk", self.login("other@example.test", "other-password").data)

    def test_idempotent_demo_account_setup_command(self):
        runner = campusprint.app.test_cli_runner()
        env = {
            "DEMO_STUDENT_EMAIL": "demo.student@example.test",
            "DEMO_STUDENT_PASSWORD": "",
            "DEMO_SHOP_EMAIL": "shop@example.test",
            "DEMO_SHOP_PASSWORD": "",
            "DEMO_ADMIN_EMAIL": "demo.admin@example.test",
            "DEMO_ADMIN_PASSWORD": "",
        }
        with patch.dict(os.environ, env, clear=False):
            first = runner.invoke(args=["setup-demo-accounts"])
            self.assertEqual(first.exit_code, 0, first.output)
            data1 = json.loads(first.output)
            by_role = {item["role"]: item for item in data1["accounts"]}
            self.assertTrue(by_role["STUDENT"]["created"])
            self.assertEqual(by_role["STUDENT"]["password_source"], "generated_temporary")
            self.assertTrue(by_role["ADMIN"]["created"])
            self.assertEqual(by_role["ADMIN"]["password_source"], "generated_temporary")
            # Pre-existing shop@example.test password from setUp must be preserved
            self.assertFalse(by_role["SHOPKEEPER"]["created"])
            self.assertEqual(by_role["SHOPKEEPER"]["password_source"], "existing_preserved")

            # Re-run must be strictly idempotent without regenerating passwords
            second = runner.invoke(args=["setup-demo-accounts"])
            self.assertEqual(second.exit_code, 0, second.output)
            data2 = json.loads(second.output)
            self.assertTrue(all(not item["created"] for item in data2["accounts"]))
            self.assertTrue(all(item["password_source"] == "existing_preserved" for item in data2["accounts"]))

        # Verify generated temporary passwords and preserved shop password all sign into their respective dashboards
        self.assertIn(b"Your print desk", self.login("demo.student@example.test", by_role["STUDENT"]["temporary_password"]).data)
        self.assertIn(b"Print queue", self.login("shop@example.test", "shop-password").data)
        self.assertIn(b"Account &amp; Role Control", self.login("demo.admin@example.test", by_role["ADMIN"]["temporary_password"]).data)

        # Disabled in production
        with patch.object(campusprint, "IS_PRODUCTION", True):
            prod = runner.invoke(args=["setup-demo-accounts"])
            self.assertNotEqual(prod.exit_code, 0)

    def test_student_profile_edit_password_change_and_navigation(self):
        # Register student with optional college/department/roll number
        reg = self.post(
            "/register",
            name="Priya Sharma",
            email="priya@example.test",
            password="priya-password-1",
            college="School of Engineering",
            department="Computer Science",
            roll_number="CS24B101",
        )
        self.assertIn(b"Account created", reg.data)

        # Login and verify consistent student navigation + dashboard overview + profile fields
        dash = self.login("priya@example.test", "priya-password-1")
        self.assertIn(b"/student/account", dash.data)
        self.assertIn(b"/student/complaints", dash.data)
        self.assertIn(b"CS24B101", dash.data)

        acct = self.client.get("/student/account")
        self.assertEqual(acct.status_code, 200)
        self.assertIn(b"School of Engineering", acct.data)
        self.assertIn(b"Computer Science", acct.data)
        self.assertIn(b"CS24B101", acct.data)

        # Cannot take an already registered email
        conflict = self.post(
            "/student/account/profile",
            name="Priya Sharma",
            email="other@example.test",
            college="School of Engineering",
            department="Computer Science",
            roll_number="CS24B101",
        )
        self.assertEqual(conflict.status_code, 409)

        # Edit profile and verify persistence
        updated = self.post(
            "/student/account/profile",
            name="Priya S. Rao",
            email="priya.rao@example.test",
            college="Institute of Technology",
            department="Electrical Engineering",
            roll_number="EE24B209",
        )
        self.assertEqual(updated.status_code, 200)
        self.assertIn(b"Student profile updated", updated.data)
        self.assertIn(b"Institute of Technology", updated.data)
        self.assertIn(b"EE24B209", updated.data)

        # Secure password change: wrong current password rejected, mismatch rejected, valid update works
        wrong_pw = self.post(
            "/student/account/password",
            current_password="wrong-password",
            new_password="new-strong-password-1",
            confirm_password="new-strong-password-1",
        )
        self.assertEqual(wrong_pw.status_code, 403)
        mismatch = self.post(
            "/student/account/password",
            current_password="priya-password-1",
            new_password="new-strong-password-1",
            confirm_password="different-password-2",
        )
        self.assertEqual(mismatch.status_code, 400)

        changed = self.post(
            "/student/account/password",
            current_password="priya-password-1",
            new_password="new-strong-password-1",
            confirm_password="new-strong-password-1",
        )
        self.assertIn(b"Password updated successfully", changed.data)

        self.post("/logout")
        self.assertNotIn(b"Your print desk", self.login("priya.rao@example.test", "priya-password-1").data)
        self.assertIn(b"Your print desk", self.login("priya.rao@example.test", "new-strong-password-1").data)

    def test_student_complaints_and_strict_cross_student_isolation(self):
        # Student A places an order
        self.login("other@example.test", "other-password")
        self.create_order()
        with campusprint.app.app_context():
            order_a = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]

        # Student A submits an order-linked complaint and a general complaint
        r1 = self.post(
            "/student/complaints",
            category="Print quality",
            order_id=str(order_a),
            subject="Slight toner streak on page 1",
            description="Page 1 of the printed notes has vertical streaks near the margin.",
        )
        self.assertIn(b"submitted", r1.data)
        self.assertIn(b"Slight toner streak on page 1", r1.data)

        r2 = self.post(
            "/student/complaints",
            category="Queue / delay",
            order_id="",
            subject="Queue screen delayed",
            description="Estimated pickup time remained unchanged for fifteen minutes.",
        )
        self.assertIn(b"Queue screen delayed", r2.data)

        with campusprint.app.app_context():
            complaint_a = campusprint.db().execute("SELECT id FROM complaints WHERE order_id=?", (order_a,)).fetchone()["id"]

        # Register Student B: must NOT see Student A's order/complaint/receipt/notifications or link Student A's order
        self.post("/register", name="Second Student", email="second@example.test", password="second-password-1")
        self.login("second@example.test", "second-password-1")

        b_complaints = self.client.get("/student/complaints")
        self.assertEqual(b_complaints.status_code, 200)
        self.assertNotIn(b"Slight toner streak on page 1", b_complaints.data)

        # Cross-student access checks -> 403 / 404
        self.assertEqual(self.client.get(f"/student/complaints/{complaint_a}").status_code, 403)
        self.assertEqual(
            self.post(
                "/student/complaints",
                category="Print quality",
                order_id=str(order_a),
                subject="Trying to probe another order",
                description="Attempting to attach a complaint to someone else's order id.",
            ).status_code,
            403,
        )
        self.assertEqual(self.client.get(f"/orders/{order_a}/payment").status_code, 403)
        self.assertEqual(self.client.get(f"/orders/{order_a}/receipt").status_code, 403)
        self.assertEqual(self.client.get(f"/shop/{order_a}/pdf").status_code, 403)

        # Shopkeeper updates Student A's complaint status & resolution note
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.client.get("/student/account").status_code, 403)
        self.assertEqual(self.client.get("/student/complaints").status_code, 403)
        upd = self.post(
            f"/complaints/{complaint_a}/status",
            status="Resolved",
            resolution_note="Reprinted cleanly and verified at the desk.",
        )
        self.assertIn(b"Updated complaint", upd.data)

        # Student A sees updated status, resolution note, and in-app notification
        self.login("other@example.test", "other-password")
        detail = self.client.get(f"/student/complaints/{complaint_a}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"Resolved", detail.data)
        self.assertIn(b"Reprinted cleanly and verified at the desk.", detail.data)
        notices = self.client.get("/notifications/status").json["notifications"]
        self.assertTrue(any(f"Complaint #{complaint_a} resolved" == n["title"] for n in notices))

    def test_student_account_deletion_request_and_admin_anonymization(self):
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)

        self.login("other@example.test", "other-password")
        # Student creates an unpaid Cash order (Awaiting acceptance) and updates profile
        self.create_order(payment_method="Cash")
        self.post("/student/account/profile", name="Other Student", email="other@example.test", college="Campus College", department="Physics", roll_number="PH21001")

        # Wrong password rejected on deletion request; valid request can be withdrawn and re-submitted
        self.assertEqual(
            self.post("/student/account/delete-request", current_password="wrong-password", reason="Done studying").status_code,
            403,
        )
        req1 = self.post("/student/account/delete-request", current_password="other-password", reason="Leaving campus")
        self.assertIn(b"Pending administrator review", req1.data)
        withdrawn = self.post("/student/account/delete-cancel")
        self.assertIn(b"withdrawn", withdrawn.data)

        # Keep an isolated active student session to verify instant invalidation on approval
        student_client = campusprint.app.test_client()
        student_client.get("/login")
        with student_client.session_transaction() as sess:
            s_csrf = sess["csrf"]
        student_client.post("/login", data={"email": "other@example.test", "password": "other-password", "csrf": s_csrf})
        with student_client.session_transaction() as sess:
            s_csrf = sess["csrf"]
        student_client.post("/student/account/delete-request", data={"current_password": "other-password", "reason": "Graduated", "csrf": s_csrf}, follow_redirects=True)

        with campusprint.app.app_context():
            uid = campusprint.db().execute("SELECT id FROM users WHERE email='other@example.test'").fetchone()["id"]
            oid = campusprint.db().execute("SELECT id FROM orders WHERE user_id=?", (uid,)).fetchone()["id"]

        # Admin cannot approve while student still has an active order awaiting acceptance
        self.login("admin@example.test", "AdminStrongPassword1")
        blocked = self.post(f"/admin/users/{uid}/deletion", decision="approve", note="Attempting early delete")
        self.assertEqual(blocked.status_code, 400)
        self.assertIn(b"active or unsettled print orders remain", blocked.data)

        # Student cancels the unpaid order, then admin approves deletion
        student_client.post(f"/orders/{oid}/cancel", data={"reason": "No longer needed", "csrf": s_csrf}, follow_redirects=True)
        approved = self.post(f"/admin/users/{uid}/deletion", decision="approve", note="No active orders remain")
        self.assertIn(b"Approved deletion and anonymized profile", approved.data)

        # Verify PII anonymized while order financial row preserved, active session cleared, and login blocked
        with campusprint.app.app_context():
            u_row = campusprint.db().execute("SELECT name,email,college,department,roll_number,status,deletion_status FROM users WHERE id=?", (uid,)).fetchone()
            o_row = campusprint.db().execute("SELECT id,status,total_paise FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual((u_row["status"], u_row["deletion_status"], u_row["college"], u_row["department"], u_row["roll_number"]), ("deleted", "approved", "", "", ""))
        self.assertNotEqual(u_row["email"], "other@example.test")
        self.assertEqual(o_row["status"], "Cancelled")
        self.assertEqual(student_client.get("/student", follow_redirects=False).status_code, 302)
        self.assertEqual(self.post("/login", email="other@example.test", password="other-password").status_code, 200)  # email no longer exists -> invalid credentials

    def test_shopkeeper_account_shop_profile_password_and_audit(self):
        # Role guards on /shop/account
        self.assertEqual(self.client.get("/shop/account").status_code, 302)
        self.login("other@example.test", "other-password")
        self.assertEqual(self.client.get("/shop/account").status_code, 403)
        self.assertEqual(self.post("/shop/account/shop-profile", shop_name="Hijack").status_code, 403)

        # Shopkeeper updates shop business profile & personal profile
        self.login("shop@example.test", "shop-password")
        acct = self.client.get("/shop/account")
        self.assertEqual(acct.status_code, 200)
        self.assertIn(b"Shop &amp; Account Settings", acct.data)

        conflict = self.post("/shop/account/profile", name="Print Owner", email="other@example.test")
        self.assertEqual(conflict.status_code, 409)

        prof = self.post("/shop/account/profile", name="Main Desk Owner", email="mainshop@example.test")
        self.assertIn(b"Shopkeeper profile updated", prof.data)

        biz = self.post(
            "/shop/account/shop-profile",
            shop_name="Central Library Print Hub",
            contact_phone="+91-9000012345",
            contact_email="libraryprint@example.test",
            location="Library Annex, Floor 1",
            upi_id="libraryprint@upi",
        )
        self.assertIn(b"Shop details updated", biz.data)

        # Updated pricing & hours also record operational audit entries and display shop profile on /shop
        self.post(
            "/shop/settings/pricing",
            bw_page_price="3.00",
            color_page_price="9.00",
            a4_surcharge="0.00",
            a3_multiplier="2.00",
            spiral_binding_price="25.00",
            duplex_discount="0.00",
        )
        self.post("/shop/settings/hours", open_time="00:00", close_time="23:59", closure_reason="")
        shop_page = self.client.get("/shop")
        self.assertIn(b"Central Library Print Hub", shop_page.data)
        self.assertIn(b"Library Annex, Floor 1", shop_page.data)
        self.assertIn(b"pricing_updated", shop_page.data)
        self.assertIn(b"shop_hours_updated", shop_page.data)
        self.assertIn(b"shop_profile_updated", shop_page.data)

        # Secure password change
        self.assertEqual(
            self.post("/shop/account/password", current_password="wrong", new_password="shop-password-new", confirm_password="shop-password-new").status_code,
            403,
        )
        self.assertEqual(
            self.post("/shop/account/password", current_password="shop-password", new_password="shop-password-new", confirm_password="mismatch").status_code,
            400,
        )
        pw_ok = self.post("/shop/account/password", current_password="shop-password", new_password="shop-password-new", confirm_password="shop-password-new")
        self.assertIn(b"Password updated successfully", pw_ok.data)
        self.post("/logout")
        self.assertNotIn(b"Print queue", self.login("mainshop@example.test", "shop-password").data)
        self.assertIn(b"Print queue", self.login("mainshop@example.test", "shop-password-new").data)

        # Configured shop UPI ID appears on student payment deep link
        self.login("other@example.test", "other-password")
        pay_page = self.create_order(payment_method="UPI")
        self.assertIn(b"libraryprint%40upi", pay_page.data)
        self.assertIn(b"Central Library Print Hub", pay_page.data)

    def test_multi_shop_isolation_orders_payments_pickup_analytics_and_cleanup(self):
        # Bootstrap admin and create a second independent shopkeeper
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)
        self.login("admin@example.test", "AdminStrongPassword1")
        self.post("/admin/shopkeepers", name="North Campus Print", email="shop2@example.test", password="shop2-password-1")

        # Resolve Shop 1 and Shop 2 IDs and give Shop 2 completely distinct pricing/settings
        self.login("shop2@example.test", "shop2-password-1")
        self.post("/shop/account/shop-profile", shop_name="North Campus Print", contact_phone="", contact_email="north@example.test", location="North Block", upi_id="north@upi")
        self.post("/shop/settings/pricing", bw_page_price="5.00", color_page_price="12.00", a4_surcharge="0.00", a3_multiplier="2.00", spiral_binding_price="40.00", duplex_discount="0.00")

        with campusprint.app.app_context():
            shop1_id = campusprint.db().execute("SELECT id FROM shops WHERE owner_id=(SELECT id FROM users WHERE email='shop@example.test')").fetchone()["id"]
            shop2_id = campusprint.db().execute("SELECT id FROM shops WHERE owner_id=(SELECT id FROM users WHERE email='shop2@example.test')").fetchone()["id"]
            self.assertNotEqual(shop1_id, shop2_id)
            self.assertEqual(campusprint.pricing_config(shop1_id)["bw_page_price_paise"], 200)
            self.assertEqual(campusprint.pricing_config(shop2_id)["bw_page_price_paise"], 500)

        # Student orders at Shop 1 (UPI, 2 pages * 2 copies * ₹2 = ₹8) and Shop 2 (Cash, 2 pages * 2 copies * ₹5 = ₹20)
        self.login("other@example.test", "other-password")
        self.create_order(shop_id=str(shop1_id), payment_method="UPI")
        with campusprint.app.app_context():
            oid1 = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.post(f"/orders/{oid1}/payment", reference="SHOP1-UPI-REF-1")

        self.create_order(shop_id=str(shop2_id), payment_method="Cash")
        with campusprint.app.app_context():
            oid2 = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
            self.assertEqual(campusprint.order(oid1)["shop_id"], shop1_id)
            self.assertEqual(campusprint.order(oid2)["shop_id"], shop2_id)
            self.assertEqual(campusprint.order(oid1)["total_paise"], 800)
            self.assertEqual(campusprint.order(oid2)["total_paise"], 2000)

        # Student files a complaint linked to Shop 1's order
        self.post("/student/complaints", category="Print quality", order_id=str(oid1), subject="Shop 1 streak", description="Ink streak noticed on Shop 1 printout.")
        with campusprint.app.app_context():
            cid1 = campusprint.db().execute("SELECT id FROM complaints ORDER BY id DESC LIMIT 1").fetchone()["id"]

        # Shop 1 verifies UPI, prints -> Ready; student generates pickup token for Order 1
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid1}/verify")
        self.post(f"/shop/{oid1}/next")
        self.post(f"/shop/{oid1}/next")

        self.login("other@example.test", "other-password")
        tok1 = "shop1-exclusive-pickup-token-123"
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=tok1):
            self.post(f"/orders/{oid1}/pickup-token")

        # Shopkeeper 2 must be strictly isolated from Shop 1 orders, PDFs, pickup tokens, queue, CSV, analytics, complaints, and cleanup
        self.login("shop2@example.test", "shop2-password-1")
        dash2 = self.client.get("/shop")
        self.assertEqual(dash2.status_code, 200)
        self.assertNotIn(b"SHOP1-UPI-REF-1", dash2.data)
        self.assertIn(f"#{oid2}".encode(), dash2.data)
        # Confirmed revenue on Shop 2 is ₹0.00 (Shop 1's ₹8.00 UPI must NOT leak into Shop 2)
        self.assertIn(b"Confirmed net revenue<strong>\xe2\x82\xb90.00</strong>", dash2.data)

        csv2 = self.client.get("/shop/export.csv")
        self.assertEqual(csv2.status_code, 200)
        self.assertNotIn(b"SHOP1-UPI-REF-1", csv2.data)

        q2 = self.client.get("/queue/status").json
        self.assertNotIn(str(oid1), q2["statuses"])
        self.assertIn(str(oid2), q2["statuses"])

        # Cross-shop mutations & document/pickup/complaint access -> 403
        self.assertEqual(self.client.get(f"/shop/{oid1}/pdf").status_code, 403)
        self.assertEqual(self.post("/shop/pickup/lookup", code=tok1).status_code, 403)
        self.assertEqual(self.post("/shop/pickup/confirm", code=tok1).status_code, 403)
        self.assertEqual(self.post(f"/shop/{oid1}/refund", refund_amount="1.00", refund_reason="x").status_code, 403)
        self.assertEqual(self.post(f"/complaints/{cid1}/status", status="Resolved", resolution_note="hijack").status_code, 403)

        # Shopkeeper 2 running manual PDF cleanup cannot delete Shop 1's PDF files even if an expired order exists in Shop 1
        self.post("/shop/cleanup-pdfs")
        with campusprint.app.app_context():
            self.assertIsNone(campusprint.order(oid1)["files_deleted_at"])

        # Shopkeeper 1 processes Order 1 pickup and resolves Order 1 complaint; Order 2 stays untouched under Shop 2
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post(f"/shop/{oid2}/accept-cash").status_code, 403)
        self.assertIn(b"Final payment receipt", self.post("/shop/pickup/confirm", code=tok1).data)
        self.assertIn(b"Updated complaint", self.post(f"/complaints/{cid1}/status", status="Resolved", resolution_note="Reprinted cleanly.").data)

    def test_legacy_database_migrates_orders_to_default_shop(self):
        legacy_dir = tempfile.TemporaryDirectory()
        try:
            legacy_root = Path(legacy_dir.name)
            (legacy_root / "uploads").mkdir()
            conn = sqlite3.connect(legacy_root / "campus.db")
            conn.executescript(
                """
                CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, password TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'student');
                CREATE TABLE orders(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), filename TEXT NOT NULL, stored TEXT NOT NULL, pages INTEGER NOT NULL, copies INTEGER NOT NULL, mode TEXT NOT NULL, binding TEXT NOT NULL, total INTEGER NOT NULL, payment TEXT NOT NULL DEFAULT 'Unpaid', reference TEXT UNIQUE, status TEXT NOT NULL DEFAULT 'Awaiting payment', created TEXT DEFAULT CURRENT_TIMESTAMP);
                """
            )
            conn.execute("INSERT INTO users(id,name,email,password,role) VALUES(1,'Legacy Shop','legshop@example.test',?,'shop')", (generate_password_hash("legshop-pw"),))
            conn.execute("INSERT INTO users(id,name,email,password,role) VALUES(2,'Legacy Student','legstu@example.test',?,'student')", (generate_password_hash("legstu-pw"),))
            conn.execute("INSERT INTO orders(id,user_id,filename,stored,pages,copies,mode,binding,total,payment,status) VALUES(10,2,'old-notes.pdf','old.pdf',3,1,'bw','none',6,'Verified','Queued')")
            conn.commit()
            conn.close()

            with patch.object(campusprint, "ROOT", legacy_root), patch.object(campusprint, "UPLOAD", legacy_root / "uploads"):
                with campusprint.app.app_context():
                    campusprint.init()
                    shop_row = campusprint.db().execute("SELECT * FROM shops ORDER BY id ASC LIMIT 1").fetchone()
                    order_row = campusprint.db().execute("SELECT shop_id, status FROM orders WHERE id=10").fetchone()
                    self.assertIsNotNone(shop_row)
                    self.assertEqual(shop_row["owner_id"], 1)
                    self.assertEqual(order_row["shop_id"], shop_row["id"])
                c = campusprint.app.test_client()
                c.get("/login")
                with c.session_transaction() as sess:
                    csrf = sess["csrf"]
                c.post("/login", data={"email": "legshop@example.test", "password": "legshop-pw", "csrf": csrf})
                self.assertIn(b"old-notes.pdf", c.get("/shop").data)
        finally:
            legacy_dir.cleanup()

    def test_admin_authorization_no_pdf_access_and_security_guards(self):
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)

        # Student creates a paid queued order
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.post(f"/orders/{oid}/payment", reference="ADM-SEC-UPI-1")
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid}/verify")

        # Anonymous access blocked across all admin routes
        for path in ("/admin", "/admin/platform", "/admin/account", "/admin/export/orders.csv"):
            self.post("/logout")
            resp = self.client.get(path, follow_redirects=False)
            self.assertEqual(resp.status_code, 302)
            self.assertTrue(resp.headers["Location"].endswith("/login"))

        # Student and shopkeeper blocked from every admin route and action
        for email, pw in (("other@example.test", "other-password"), ("shop@example.test", "shop-password")):
            self.login(email, pw)
            self.assertEqual(self.client.get("/admin").status_code, 403)
            self.assertEqual(self.client.get("/admin/platform").status_code, 403)
            self.assertEqual(self.client.get("/admin/account").status_code, 403)
            self.assertEqual(self.client.get("/admin/export/orders.csv").status_code, 403)
            self.assertEqual(self.post("/admin/shops", name="Blocked").status_code, 403)
            self.assertEqual(self.post("/admin/announcements", title="Bad", message="Blocked").status_code, 403)
            self.assertEqual(self.post("/admin/settings", max_upload_documents="5", max_upload_mb="10", max_pdf_pages="100", global_max_pdf_retention_hours="24").status_code, 403)
            self.assertEqual(self.post("/admin/users/1/reset-password").status_code, 403)

        # Admin cannot access private uploaded student PDFs or fabricate shopkeeper payment verifications
        self.login("admin@example.test", "AdminStrongPassword1")
        self.assertEqual(self.client.get(f"/shop/{oid}/pdf").status_code, 403)
        self.assertEqual(self.post(f"/shop/{oid}/verify").status_code, 403)
        self.assertEqual(self.post(f"/shop/{oid}/refund").status_code, 403)
        self.assertEqual(self.client.get("/student").status_code, 403)

        # HTML pages and CSV user exports must never leak password hashes
        admin_html = self.client.get("/admin").data
        self.assertNotIn(b"pbkdf2:", admin_html)
        self.assertNotIn(b"scrypt:", admin_html)
        users_csv = self.client.get("/admin/export/users.csv")
        self.assertEqual(users_csv.status_code, 200)
        self.assertNotIn(b"pbkdf2:", users_csv.data)
        self.assertNotIn(b"scrypt:", users_csv.data)
        self.assertIn(b"other@example.test", users_csv.data)

    def test_admin_kpis_shops_assignment_deactivation_and_reports(self):
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)

        # Place an order in Default Shop (Shop 1) and verify it so revenue & KPIs are populated
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid1 = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.post(f"/orders/{oid1}/payment", reference="ADM-KPI-UPI-1")
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{oid1}/verify")

        # Admin creates a second shopkeeper (without automatic extra shop needed -> assign to new shop)
        self.login("admin@example.test", "AdminStrongPassword1")
        self.post("/admin/shopkeepers", name="Library Counter", email="lib@example.test", password="lib-password-1")
        with campusprint.app.app_context():
            lib_uid = campusprint.db().execute("SELECT id FROM users WHERE email='lib@example.test'").fetchone()["id"]

        # Create a new shop and reassign lib_uid to it; confirm reassignment works cleanly
        created_shop = self.post("/admin/shops", name="Engineering Annex", location="Block E", contact_phone="9876543210", contact_email="eng@example.test", owner_id="")
        self.assertIn(b"Created print shop", created_shop.data)
        with campusprint.app.app_context():
            eng_sid = campusprint.db().execute("SELECT id FROM shops WHERE name='Engineering Annex'").fetchone()["id"]
        assigned = self.post(f"/admin/shops/{eng_sid}/assign", owner_id=str(lib_uid))
        self.assertIn(b"Updated shopkeeper assignment", assigned.data)

        # Admin dashboard displays KPIs and user filtering works for students and shopkeepers
        dash = self.client.get("/admin")
        self.assertIn(b"Aggregate net revenue", dash.data)
        self.assertIn(b"\xe2\x82\xb98.00", dash.data)
        filtered = self.client.get("/admin?role=shop&q=Engineering")
        self.assertIn(b"lib@example.test", filtered.data)
        self.assertNotIn(b"other@example.test", filtered.data)

        # Deactivate Engineering Annex; students cannot submit new orders there, while historical data remains preserved
        toggled = self.post(f"/admin/shops/{eng_sid}/toggle")
        self.assertIn(b"deactivated", toggled.data)
        self.login("other@example.test", "other-password")
        blocked_order = self.create_order(shop_id=str(eng_sid))
        self.assertIn(b"Selected print shop is unavailable", blocked_order.data)

        # Authorized CSV exports (orders, complaints, audit)
        self.login("admin@example.test", "AdminStrongPassword1")
        for rtype in ("orders", "users", "complaints", "audit"):
            resp = self.client.get(f"/admin/export/{rtype}.csv")
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get("/admin/export/unknown.csv").status_code, 404)

    def test_admin_password_recovery_announcements_escalations_settings_and_account(self):
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin@example.test", "ADMIN_PASSWORD": "AdminStrongPassword1"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)

        # Active student session logs in and submits a complaint
        student_client = campusprint.app.test_client()
        student_client.get("/login")
        with student_client.session_transaction() as sess:
            s_csrf = sess["csrf"]
        student_client.post("/login", data={"email": "other@example.test", "password": "other-password", "csrf": s_csrf})
        self.assertEqual(student_client.get("/student").status_code, 200)

        self.login("other@example.test", "other-password")
        self.post("/student/complaints", category="Payment / refund", order_id="", subject="Double debit concern", description="Payment debited twice according to bank SMS.")
        with campusprint.app.app_context():
            cid = campusprint.db().execute("SELECT id FROM complaints ORDER BY id DESC LIMIT 1").fetchone()["id"]
            student_uid = campusprint.db().execute("SELECT id FROM users WHERE email='other@example.test'").fetchone()["id"]

        # Shopkeeper escalates complaint to admin
        self.login("shop@example.test", "shop-password")
        self.post(f"/complaints/{cid}/status", status="In review", resolution_note="Forwarding to admin audit", escalate="1", escalation_note="Needs gateway reconciliation check")

        # Admin sees escalated complaint on /admin/platform and resolves it
        self.login("admin@example.test", "AdminStrongPassword1")
        plat = self.client.get("/admin/platform?escalated_only=1")
        self.assertIn(b"ESCALATED", plat.data)
        self.assertIn(b"Needs gateway reconciliation check", plat.data)
        resolved = self.post(f"/complaints/{cid}/status", next="platform", status="Resolved", resolution_note="Reconciled; duplicate debit auto-reversed.")
        self.assertIn(b"Updated complaint", resolved.data)

        # Admin password recovery immediately invalidates the student's active session
        rec = self.post(f"/admin/users/{student_uid}/reset-password", new_password="RecoveredPassword123")
        self.assertIn(b"Active sessions were invalidated", rec.data)
        kicked = student_client.get("/student", follow_redirects=False)
        self.assertEqual(kicked.status_code, 302)
        self.assertTrue(kicked.headers["Location"].endswith("/login"))
        self.assertIn(b"Your print desk", self.login("other@example.test", "RecoveredPassword123").data)

        # Admin publishes student announcement, updates global upload limits & disables student registration
        self.login("admin@example.test", "AdminStrongPassword1")
        self.post("/admin/announcements", title="Exam Week Notice", message="All print shops open until 10 PM.", audience="student")
        self.post(
            "/admin/settings",
            max_upload_documents="1",
            max_upload_mb="5",
            max_pdf_pages="2",
            global_max_pdf_retention_hours="24",
            support_email="help@campus.test",
            allow_shopkeeper_applications="1",
        )
        # Student sees announcement on /student and is blocked from uploading a 3-page PDF under global limit=2
        self.login("other@example.test", "RecoveredPassword123")
        s_dash = self.client.get("/student")
        self.assertIn(b"Exam Week Notice", s_dash.data)
        self.assertIn(b"help@campus.test", s_dash.data)
        over_limit = self.post("/orders/quote", pdf=(make_pdf(3), "long.pdf"), copies="1", mode="bw", binding="none", paper_size="A4", sidedness="single")
        self.assertEqual(over_limit.status_code, 400)
        self.assertIn("1\u20132 pages", over_limit.json["error"])

        # Public student registration blocked while allow_student_registration is disabled
        reg_blocked = self.post("/register", name="Blocked", email="newstu@example.test", password="password-123")
        self.assertEqual(reg_blocked.status_code, 403)

        # Admin account profile, password rotation & cleanup trigger
        self.login("admin@example.test", "AdminStrongPassword1")
        with campusprint.app.app_context():
            ann_id = campusprint.db().execute("SELECT id FROM announcements ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.post(f"/admin/announcements/{ann_id}/toggle")
        self.post("/admin/cleanup-pdfs")

        prof = self.post("/admin/account/profile", name="Chief Administrator", email="chief.admin@example.test")
        self.assertIn(b"Administrator profile updated", prof.data)
        self.assertEqual(self.post("/admin/account/password", current_password="wrong", new_password="AdminPassword2", confirm_password="AdminPassword2").status_code, 403)
        pw_done = self.post("/admin/account/password", current_password="AdminStrongPassword1", new_password="AdminPassword2", confirm_password="AdminPassword2")
        self.assertIn(b"Administrator password updated successfully", pw_done.data)
        self.post("/logout")
        self.assertIn(b"Account &amp; Role Control", self.login("chief.admin@example.test", "AdminPassword2").data)

    def test_full_three_role_portal_integration_and_cross_role_security(self):
        # 1. Provision ADMIN, SHOPKEEPER, STUDENT via CLI + public student registration
        runner = campusprint.app.test_cli_runner()
        env = {
            "DEMO_STUDENT_EMAIL": "demo.s@example.test",
            "DEMO_STUDENT_PASSWORD": "",
            "DEMO_SHOP_EMAIL": "shop@example.test",
            "DEMO_SHOP_PASSWORD": "",
            "DEMO_ADMIN_EMAIL": "demo.a@example.test",
            "DEMO_ADMIN_PASSWORD": "",
        }
        with patch.dict(os.environ, env, clear=False):
            cli = runner.invoke(args=["setup-demo-accounts"])
            self.assertEqual(cli.exit_code, 0, cli.output)
            demo = {a["role"]: a for a in json.loads(cli.output)["accounts"]}

        # Block privilege self-escalation on public registration
        self.assertEqual(self.post("/register", name="Priv", email="priv@example.test", password="password-123", role="admin").status_code, 403)
        self.assertEqual(self.post("/register", name="Priv", email="priv2@example.test", password="password-123", role="shop").status_code, 403)
        self.assertEqual(self.client.get("/register/admin").status_code, 403)

        # Student registration, profile update & print order lifecycle
        stu_pw = demo["STUDENT"]["temporary_password"]
        adm_pw = demo["ADMIN"]["temporary_password"]
        self.assertIn(b"Your print desk", self.login("demo.s@example.test", stu_pw).data)
        self.post("/student/account/profile", name="Demo Student", email="demo.s@example.test", college="Engineering", department="CS", roll_number="CS100")

        # Student cannot access shopkeeper or admin routes, nor another student's records
        self.assertEqual(self.client.get("/shop").status_code, 403)
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.post(f"/orders/{oid}/payment", reference="E2E-INTEG-UPI-1")

        # Duplicate reference rejected & cross-student order access blocked
        self.login("other@example.test", "other-password")
        self.assertEqual(self.client.get(f"/orders/{oid}/payment").status_code, 403)
        self.assertEqual(self.client.get(f"/orders/{oid}/receipt").status_code, 403)

        # Shopkeeper verifies UPI, rejects duplicate verification, prints -> Ready
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.post(f"/shop/{oid}/verify").status_code, 200)
        self.assertEqual(self.post(f"/shop/{oid}/verify").status_code, 400)  # Duplicate confirmation blocked
        self.post(f"/shop/{oid}/next")  # Printing
        self.post(f"/shop/{oid}/next")  # Ready

        # Student generates QR pickup token; shopkeeper redeems once and downloads receipt cleanly
        self.login("demo.s@example.test", stu_pw)
        tok = "integ-qr-token-unique-12345"
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=tok):
            self.post(f"/orders/{oid}/pickup-token")

        self.login("shop@example.test", "shop-password")
        collected = self.post("/shop/pickup/confirm", code=tok)
        self.assertIn(b"Final payment receipt", collected.data)
        self.assertEqual(self.client.get(f"/orders/{oid}/receipt?download=1").status_code, 200)
        # Duplicate QR redemption must be rejected
        self.assertEqual(self.post("/shop/pickup/confirm", code=tok).status_code, 400)

        # Unpaid cash order cannot be collected
        self.login("demo.s@example.test", stu_pw)
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            cash_oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{cash_oid}/accept-cash")
        self.post(f"/shop/{cash_oid}/next")
        self.post(f"/shop/{cash_oid}/next")  # Ready, still Unpaid
        self.login("demo.s@example.test", stu_pw)
        self.assertEqual(self.post(f"/orders/{cash_oid}/pickup-token").status_code, 400)

        # Admin governance: suspended active student session is immediately invalidated
        stu_client = campusprint.app.test_client()
        stu_client.get("/login")
        with stu_client.session_transaction() as s:
            sc = s["csrf"]
        stu_client.post("/login", data={"email": "demo.s@example.test", "password": stu_pw, "csrf": sc})
        self.assertEqual(stu_client.get("/student").status_code, 200)

        self.login("demo.a@example.test", adm_pw)
        with campusprint.app.app_context():
            s_uid = campusprint.db().execute("SELECT id FROM users WHERE email='demo.s@example.test'").fetchone()["id"]
        self.assertEqual(self.client.get(f"/orders/{oid}/receipt").status_code, 403)  # Admin isolated from student receipts
        self.assertEqual(self.client.get(f"/shop/{cash_oid}/pdf").status_code, 403)  # Admin isolated from private PDFs
        self.post(f"/admin/users/{s_uid}/status", action="suspend", reason="Integration suspension check")
        self.assertEqual(stu_client.get("/student", follow_redirects=False).status_code, 302)
        self.post(f"/admin/users/{s_uid}/status", action="activate")

    def test_pdf_quote_multiple_pdfs_owner_encrypted_and_binary_streams(self):
        self.login("other@example.test", "other-password")
        with self.client.session_transaction() as s:
            csrf = s["csrf"]

        # 1. Single synthetic 1-page PDF quote
        quote1 = self.client.post(
            "/orders/quote",
            data={
                "csrf": csrf,
                "pdfs": (make_pdf(1), "single-page.pdf"),
                "page_ranges": "",
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
                "payment_method": "Cash",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(quote1.status_code, 200)
        q1 = quote1.get_json()
        self.assertEqual(q1["selected_pages"], 1)
        self.assertEqual(q1["total_paise"], 200)
        self.assertEqual(q1["mode_label"], "Black & white")
        self.assertEqual(q1["payment_method"], "Cash")

        # 2. Multiple PDFs + changed printing preferences
        quote2 = self.client.post(
            "/orders/quote",
            data={
                "csrf": csrf,
                "pdfs": [
                    (make_pdf(3), "doc-one.pdf"),
                    (make_pdf(2), "doc-two.pdf"),
                ],
                "page_ranges": ["1-2", "1"],
                "copies": "2",
                "mode": "color",
                "paper_size": "A3",
                "sidedness": "double",
                "binding": "spiral",
                "payment_method": "UPI",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(quote2.status_code, 200)
        q2 = quote2.get_json()
        self.assertEqual(len(q2["documents"]), 2)
        self.assertEqual(q2["selected_pages"], 3)
        self.assertEqual(q2["copies"], 2)
        self.assertEqual(q2["mode_label"], "Color")
        self.assertEqual(q2["sidedness_label"], "Double-sided")
        self.assertEqual(q2["binding_label"], "Spiral binding")
        self.assertEqual(q2["page_charge_paise"], 3 * 2 * 800 * 2)
        self.assertEqual(q2["binding_charge_paise"], 2 * 3000)
        self.assertEqual(q2["total_paise"], 3 * 2 * 800 * 2 + 2 * 3000)

        # 3. Owner-encrypted PDF (empty user password) & compressed binary stream containing /JS bytes succeed
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        writer.encrypt("", "owner-secret")
        owner_buf = io.BytesIO()
        writer.write(owner_buf)
        owner_buf.seek(0)
        q_owner = self.client.post(
            "/orders/quote",
            data={
                "csrf": csrf,
                "pdfs": (owner_buf, "birth-certificate.pdf"),
                "page_ranges": "",
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(q_owner.status_code, 200)
        self.assertEqual(q_owner.get_json()["selected_pages"], 1)

        # Simulated scanned PDF with /JS bytes inside a stream payload (not an object action)
        stream_pdf = io.BytesIO(
            b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>\nendobj\n"
            b"4 0 obj\n<< /Length 15 >>\nstream\nFAKE/JS BINARY!\nendstream\nendobj\n"
            b"xref\n0 5\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
            b"0000000115 00000 n \n0000000198 00000 n \n"
            b"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n264\n%%EOF"
        )
        q_stream = self.client.post(
            "/orders/quote",
            data={
                "csrf": csrf,
                "pdfs": (stream_pdf, "scanned.pdf"),
                "page_ranges": "",
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(q_stream.status_code, 200)

        # 4. User-password-encrypted PDF & real /JavaScript PDF must still be rejected with 400
        user_writer = PdfWriter()
        user_writer.add_blank_page(width=612, height=792)
        user_writer.encrypt("user-secret", "owner-secret")
        user_buf = io.BytesIO()
        user_writer.write(user_buf)
        user_buf.seek(0)
        q_user = self.client.post(
            "/orders/quote",
            data={"csrf": csrf, "pdfs": (user_buf, "locked.pdf"), "copies": "1", "mode": "bw", "binding": "none"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(q_user.status_code, 400)
        self.assertIn("Encrypted PDFs", q_user.get_json()["error"])

    def test_cash_and_upi_order_confirmation_shop_visibility_and_duplicate_guard(self):
        self.login("other@example.test", "other-password")
        student_page = self.client.get("/student")
        self.assertIn(b'id="quote"', student_page.data)
        self.assertIn(b'name="submission_token"', student_page.data)
        self.assertNotIn(b'id="quote" class="quote panel" aria-live="polite" hidden', student_page.data)

        with self.client.session_transaction() as s:
            csrf = s["csrf"]

        # Cash at Pickup order with duplicate-submission token
        sub_tok = "unique-sub-token-001"
        cash_resp = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "submission_token": sub_tok,
                "pdfs": (make_pdf(1), "cash-job.pdf"),
                "page_ranges": "",
                "copies": "2",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
                "payment_method": "Cash",
            },
            follow_redirects=True,
        )
        self.assertEqual(cash_resp.status_code, 200)
        self.assertIn(b"awaiting shopkeeper acceptance", cash_resp.data)
        self.assertIn(b"No UPI transaction reference is required", cash_resp.data)

        # Resubmitting same submission_token must not create a second order
        dup_resp = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "submission_token": sub_tok,
                "pdfs": (make_pdf(1), "cash-job.pdf"),
                "page_ranges": "",
                "copies": "2",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
                "payment_method": "Cash",
            },
            follow_redirects=True,
        )
        self.assertIn(b"already submitted", dup_resp.data)

        # UPI order creation
        upi_resp = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "submission_token": "unique-sub-token-002",
                "pdfs": (make_pdf(2), "upi-job.pdf"),
                "page_ranges": "",
                "copies": "1",
                "mode": "color",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
                "payment_method": "UPI",
            },
            follow_redirects=True,
        )
        self.assertEqual(upi_resp.status_code, 200)
        self.assertIn(b"Transaction reference", upi_resp.data)

        with campusprint.app.app_context():
            orders = campusprint.db().execute("SELECT id, filename, status, payment, payment_method, shop_id FROM orders ORDER BY id").fetchall()
            self.assertEqual(len(orders), 2)
            self.assertEqual(orders[0]["filename"], "cash-job.pdf")
            self.assertEqual(orders[0]["status"], "Awaiting acceptance")
            self.assertEqual(orders[0]["payment"], "Unpaid")
            self.assertEqual(orders[0]["payment_method"], "Cash")
            self.assertEqual(orders[1]["filename"], "upi-job.pdf")
            self.assertEqual(orders[1]["status"], "Awaiting payment")
            self.assertEqual(orders[1]["payment_method"], "UPI")

        # Both orders appear in assigned shopkeeper dashboard
        self.login("shop@example.test", "shop-password")
        shop_page = self.client.get("/shop")
        self.assertIn(b"cash-job.pdf", shop_page.data)
        self.assertIn(b"upi-job.pdf", shop_page.data)

    def test_recoverable_validation_error_preserves_form_and_csrf_returns_friendly_400(self):
        self.login("other@example.test", "other-password")
        with self.client.session_transaction() as s:
            csrf = s["csrf"]

        # Recoverable validation error on /orders (missing file) returns styled 400 and preserves inputs
        bad_order = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "copies": "4",
                "mode": "color",
                "paper_size": "A3",
                "sidedness": "double",
                "binding": "spiral",
                "payment_method": "Cash",
                "instructions": "Keep flat please",
            },
        )
        self.assertEqual(bad_order.status_code, 400)
        self.assertIn(b"Choose at least one PDF document.", bad_order.data)
        self.assertIn(b'value="4"', bad_order.data)
        self.assertIn(b"Keep flat please", bad_order.data)

        # Invalid CSRF on /orders/quote returns JSON 400 with csrf_expired
        bad_csrf_json = self.client.post(
            "/orders/quote",
            data={"csrf": "stale-token"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(bad_csrf_json.status_code, 400)
        payload = bad_csrf_json.get_json()
        self.assertTrue(payload["csrf_expired"])
        self.assertIn("expired", payload["error"])

        # Invalid CSRF on HTML POST returns branded CampusPrint 400 page instead of bare Werkzeug error
        bad_csrf_html = self.client.post("/orders", data={"csrf": "stale-token"})
        self.assertEqual(bad_csrf_html.status_code, 400)
        self.assertIn(b"Session or form expired", bad_csrf_html.data)

    def test_razorpay_test_mode_config_checkout_methods_and_end_to_end_updates(self):
        reqs = Path(campusprint.__file__).resolve().with_name("requirements.txt").read_text(encoding="utf-8")
        self.assertIn("python-dotenv", reqs)
        app_src = Path(campusprint.__file__).resolve().read_text(encoding="utf-8")
        self.assertLess(app_src.index("load_dotenv("), app_src.index("app = Flask(__name__)"))

        temp_dotenv = self.root / ".env.test"
        temp_dotenv.write_text(
            "RAZORPAY_KEY_ID=rzp_test_dotenv_loader\nRAZORPAY_KEY_SECRET=dotenv_secret_value\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "", "RAZORPAY_KEY_SECRET": ""}, clear=False):
            campusprint.load_dotenv(temp_dotenv, override=True)
            loaded_cfg = campusprint.gateway_config()
            self.assertTrue(loaded_cfg["enabled"])
            self.assertEqual(loaded_cfg["mode"], "sandbox")

        env = {
            "RAZORPAY_KEY_ID": "rzp_test_sandbox_unit",
            "RAZORPAY_KEY_SECRET": "test_secret_unit_987654321",
            "RAZORPAY_WEBHOOK_SECRET": "whsec_unit_987654321",
        }
        with patch.dict(os.environ, env, clear=False):
            self.login("other@example.test", "other-password")
            student_home = self.client.get("/student")
            self.assertIn(b"Online", student_home.data)
            self.assertIn(b"[Test Mode]", student_home.data)

            self.create_order(payment_method="UPI")
            with campusprint.app.app_context():
                oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]

            pay_page = self.client.get(f"/orders/{oid}/payment")
            self.assertEqual(pay_page.status_code, 200)
            self.assertNotIn(b"gateway checkout is unavailable", pay_page.data)
            self.assertIn(b"https://checkout.razorpay.com/v1/checkout.js", pay_page.data)
            self.assertIn(b"TEST MODE (Razorpay Sandbox)", pay_page.data)
            self.assertIn(b"Pay with Razorpay (Test Mode)", pay_page.data)
            for label in (b"Google Pay", b"PhonePe", b"Paytm", b"BHIM", b"UPI QR", b"Cards", b"Netbanking", b"Wallets"):
                self.assertIn(label, pay_page.data)
            csp = pay_page.headers.get("Content-Security-Policy", "")
            self.assertIn("https://*.razorpay.com", csp)
            self.assertNotIn(env["RAZORPAY_KEY_SECRET"].encode(), pay_page.data)

            # Gateway order payload includes payment_capture=1 and sandbox/test mode markers
            captured_payloads = []

            def fake_rzp_create(method, path, payload=None):
                captured_payloads.append((method, path, payload))
                return {"id": "order_rzp_test_1", "amount": 800, "currency": "INR", "status": "created"}

            with patch.object(campusprint, "razorpay_request", side_effect=fake_rzp_create):
                g_resp = self.post(f"/orders/{oid}/gateway/order")
                self.assertEqual(g_resp.status_code, 200)
                self.assertTrue(g_resp.json["is_test"])
                self.assertEqual(g_resp.json["mode"], "sandbox")
                self.assertIn("Test Mode", g_resp.json["description"])
                self.assertNotIn("key_secret", g_resp.json)
            self.assertEqual(captured_payloads[0][2]["payment_capture"], 1)

            sig = hmac.new(env["RAZORPAY_KEY_SECRET"].encode(), b"order_rzp_test_1|pay_rzp_test_1", hashlib.sha256).hexdigest()

            # Reject captured=False or payment_id mismatch before modifying order/queue
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_other_id", "order_id": "order_rzp_test_1", "amount": 800, "currency": "INR", "status": "captured", "captured": True}):
                self.assertEqual(self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rzp_test_1", razorpay_payment_id="pay_rzp_test_1", razorpay_signature=sig).status_code, 400)
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_rzp_test_1", "order_id": "order_rzp_test_1", "amount": 800, "currency": "INR", "status": "captured", "captured": False}):
                self.assertEqual(self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rzp_test_1", razorpay_payment_id="pay_rzp_test_1", razorpay_signature=sig).status_code, 400)

            # Captured payment (e.g., card/upi/netbanking/wallet) verifies, queues, notifies, and tags Test Mode across portals
            with patch.object(
                campusprint,
                "razorpay_request",
                return_value={
                    "id": "pay_rzp_test_1",
                    "order_id": "order_rzp_test_1",
                    "amount": 800,
                    "currency": "INR",
                    "status": "captured",
                    "captured": True,
                    "livemode": False,
                    "method": "wallet",
                    "wallet": "paytm",
                },
            ):
                ok = self.post(
                    f"/orders/{oid}/gateway/verify",
                    razorpay_order_id="order_rzp_test_1",
                    razorpay_payment_id="pay_rzp_test_1",
                    razorpay_signature=sig,
                )
                self.assertIn(b"UPI payment verified (Razorpay Test Mode)", ok.data)

            with campusprint.app.app_context():
                db = campusprint.db()
                row = db.execute("SELECT payment, status, gateway_mode, gateway_method FROM orders WHERE id=?", (oid,)).fetchone()
                self.assertEqual(tuple(row), ("Verified", "Queued", "test", "wallet:paytm"))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM print_queue WHERE order_id=?", (oid,)).fetchone()[0], 1)
                notif = db.execute("SELECT message FROM notifications WHERE order_id=? AND event_key=?", (oid, f"payment-verified:{oid}")).fetchone()
                self.assertIn("[Test Mode]", notif["message"])

            receipt_page = self.client.get(f"/orders/{oid}/receipt")
            self.assertEqual(receipt_page.status_code, 200)
            self.assertIn(b"Test Mode transaction", receipt_page.data)
            self.assertIn(b"WALLET:PAYTM", receipt_page.data)
            self.assertIn(b"Razorpay Automated Gateway (Test Mode)", receipt_page.data)

            # Preserve Cash at Pickup alongside Razorpay Test Mode
            self.create_order(payment_method="Cash")
            self.login("shop@example.test", "shop-password")
            shop_page = self.client.get("/shop")
            self.assertIn(b"TEST MODE", shop_page.data)
            self.assertIn(b"Cash", shop_page.data)

            # Admin platform view also tags Test Mode
            with campusprint.app.app_context():
                campusprint.db().execute(
                    "INSERT INTO users(name,email,password,role,status) VALUES(?,?,?,?,?)",
                    ("Admin User", "admin.rzp@example.test", generate_password_hash("AdminTestPassword123!"), "admin", "active"),
                )
                campusprint.db().commit()
            self.login("admin.rzp@example.test", "AdminTestPassword123!")
            plat = self.client.get("/admin/platform")
            self.assertEqual(plat.status_code, 200)
            self.assertIn(b"TEST MODE", plat.data)

    def test_student_dashboard_renders_with_legacy_orders_and_missing_gateway_context(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash")
        self.create_order(payment_method="UPI")

        # Simulate omitted gateway_info in context processor (guards against HTTP 500 UndefinedError)
        orig_ctx = campusprint.context

        def ctx_without_gateway():
            data = orig_ctx()
            data.pop("gateway_info", None)
            return data

        with patch.dict(campusprint.app.template_context_processors, {None: [ctx_without_gateway]}):
            resp = self.client.get("/student")
            self.assertEqual(resp.status_code, 200)
            self.assertIn(b"UPI \xc2\xb7 verify transaction manually", resp.data)

        # With Razorpay Test Mode credentials active, /student renders 200 with Test Mode label
        env = {"RAZORPAY_KEY_ID": "rzp_test_student_ok", "RAZORPAY_KEY_SECRET": "sec_student_ok"}
        with patch.dict(os.environ, env, clear=False):
            resp_live = self.client.get("/student")
            self.assertEqual(resp_live.status_code, 200)
            self.assertIn(b"[Test Mode]", resp_live.data)

    def test_explicit_page_selection_modes_pricing_accuracy_and_checkout_totals(self):
        with patch.dict(campusprint.app.config, {"UPLOAD_RATE_LIMIT": 100}):
            self._run_explicit_page_selection_and_pricing_checks()

    def _run_explicit_page_selection_and_pricing_checks(self):
        self.login("other@example.test", "other-password")
        with self.client.session_transaction() as s:
            csrf = s["csrf"]

        def quote_7p(**extra):
            payload = {
                "csrf": csrf,
                "pdfs": (make_pdf(7), "seven-pages.pdf"),
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
                **extra,
            }
            return self.client.post("/orders/quote", data=payload, headers={"Accept": "application/json"})

        # Using B&W pricing of Rs 2/page (200 paise) on a 7-page PDF:
        # 1. First 3 pages, 1 copy = Rs 6 (600 paise)
        r_first3_1 = quote_7p(page_modes="first_n", first_n_pages="3", page_ranges="")
        self.assertEqual(r_first3_1.status_code, 200)
        q = r_first3_1.get_json()
        self.assertEqual((q["selected_pages"], q["total_printed_pages"], q["rate_per_page_paise"], q["total_paise"], q["total"]), (3, 3, 200, 600, 6))
        self.assertEqual(q["documents"][0]["page_range"], "1-3")
        self.assertIn("First 3 pages", q["documents"][0]["selection_summary"])

        # 2. First 3 pages, 2 copies = Rs 12 (1200 paise)
        r_first3_2 = quote_7p(page_modes="first_n", first_n_pages="3", page_ranges="", copies="2")
        self.assertEqual(r_first3_2.status_code, 200)
        self.assertEqual((r_first3_2.json["selected_pages"], r_first3_2.json["total_printed_pages"], r_first3_2.json["total_paise"]), (3, 6, 1200))

        # 3. Double-sided reduces sheets (2 sheets vs 3 single-sided) without cutting per-page Rs 6 charge
        r_duplex = quote_7p(page_modes="first_n", first_n_pages="3", page_ranges="", sidedness="double")
        self.assertEqual(r_duplex.status_code, 200)
        self.assertEqual((r_duplex.json["single_sided_sheets"], r_duplex.json["double_sided_sheets"], r_duplex.json["sheets_saved"]), (3, 2, 1))
        self.assertEqual(r_duplex.json["total_paise"], 600)

        # 4. Custom page 3, 1 copy = Rs 2 (200 paise)
        r_p3 = quote_7p(page_modes="custom", first_n_pages="", page_ranges="3")
        self.assertEqual(r_p3.status_code, 200)
        self.assertEqual((r_p3.json["selected_pages"], r_p3.json["total_paise"]), (1, 200))

        # 5. Custom range 1-3, 1 copy = Rs 6 (600 paise)
        r_1_3 = quote_7p(page_modes="custom", first_n_pages="", page_ranges="1-3")
        self.assertEqual(r_1_3.status_code, 200)
        self.assertEqual((r_1_3.json["selected_pages"], r_1_3.json["total_paise"]), (3, 600))

        # 6. Custom pages 1,3,5, 1 copy = Rs 6 (600 paise)
        r_135 = quote_7p(page_modes="custom", first_n_pages="", page_ranges="1,3,5")
        self.assertEqual(r_135.status_code, 200)
        self.assertEqual((r_135.json["selected_pages"], r_135.json["total_paise"]), (3, 600))

        # 7. All 7 pages, 1 copy = Rs 14 (1400 paise)
        r_all_1 = quote_7p(page_modes="all", first_n_pages="", page_ranges="")
        self.assertEqual(r_all_1.status_code, 200)
        self.assertEqual((r_all_1.json["selected_pages"], r_all_1.json["total_paise"]), (7, 1400))

        # 8. All 7 pages, 3 copies = Rs 42 (4200 paise)
        r_all_3 = quote_7p(page_modes="all", first_n_pages="", page_ranges="", copies="3")
        self.assertEqual(r_all_3.status_code, 200)
        self.assertEqual((r_all_3.json["selected_pages"], r_all_3.json["total_printed_pages"], r_all_3.json["total_paise"]), (7, 21, 4200))

        # 9. Duplicate page selections in custom mode are not double-counted
        r_dup1 = quote_7p(page_modes="custom", first_n_pages="", page_ranges="1,3,3,5")
        self.assertEqual(r_dup1.status_code, 200)
        self.assertEqual((r_dup1.json["selected_pages"], r_dup1.json["total_paise"], r_dup1.json["documents"][0]["page_range"]), (3, 600, "1,3,5"))

        r_dup2 = quote_7p(page_modes="custom", first_n_pages="", page_ranges="1-3,2-4")
        self.assertEqual(r_dup2.status_code, 200)
        self.assertEqual((r_dup2.json["selected_pages"], r_dup2.json["total_paise"], r_dup2.json["documents"][0]["page_range"]), (4, 800, "1-4"))

        # 10. Invalid first_n and custom page selections rejected (400)
        for bad_kwargs in (
            {"page_modes": "first_n", "first_n_pages": "0", "page_ranges": ""},
            {"page_modes": "first_n", "first_n_pages": "8", "page_ranges": ""},
            {"page_modes": "first_n", "first_n_pages": "", "page_ranges": ""},
            {"page_modes": "first_n", "first_n_pages": "abc", "page_ranges": ""},
            {"page_modes": "custom", "first_n_pages": "", "page_ranges": "0"},
            {"page_modes": "custom", "first_n_pages": "", "page_ranges": "5-2"},
            {"page_modes": "custom", "first_n_pages": "", "page_ranges": "1-8"},
            {"page_modes": "custom", "first_n_pages": "", "page_ranges": ""},
            {"page_modes": "custom", "first_n_pages": "", "page_ranges": "1;DROP"},
        ):
            bad_r = quote_7p(**bad_kwargs)
            self.assertEqual(bad_r.status_code, 400, bad_kwargs)

        # 11. Multi-document pricing combines distinct page modes + custom shop rates/binding/A4 surcharge accurately
        self.login("shop@example.test", "shop-password")
        self.post(
            "/shop/settings/pricing",
            bw_page_price="3.00",
            color_page_price="8.00",
            a4_surcharge="0.50",
            a3_multiplier="2.00",
            spiral_binding_price="25.00",
            duplex_discount="0.00",
        )
        self.login("other@example.test", "other-password")
        with self.client.session_transaction() as s:
            csrf = s["csrf"]
        r_multi = self.client.post(
            "/orders/quote",
            data={
                "csrf": csrf,
                "pdfs": [(make_pdf(7), "part1.pdf"), (make_pdf(5), "part2.pdf")],
                "page_modes": ["first_n", "custom"],
                "first_n_pages": ["3", ""],
                "page_ranges": ["", "2,4"],
                "copies": "2",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "spiral",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r_multi.status_code, 200)
        qm = r_multi.get_json()
        # (3 + 2) selected pages = 5 pages x 2 copies = 10 printed pages x 350 paise = 3500 + binding (2500 x 2 = 5000) = 8500
        self.assertEqual((qm["selected_pages"], qm["total_printed_pages"], qm["rate_per_page_paise"], qm["page_charge_paise"], qm["binding_charge_paise"], qm["total_paise"]), (5, 10, 350, 3500, 5000, 8500))

        # Reset shop pricing back to Rs 2.00 B&W / Rs 0 A4 surcharge for Rs 6 checkout verification
        self.login("shop@example.test", "shop-password")
        self.post(
            "/shop/settings/pricing",
            bw_page_price="2.00",
            color_page_price="8.00",
            a4_surcharge="0.00",
            a3_multiplier="2.00",
            spiral_binding_price="30.00",
            duplex_discount="0.00",
        )
        self.login("other@example.test", "other-password")
        with self.client.session_transaction() as s:
            csrf = s["csrf"]

        # 12. Confirmed Rs 6 order (First 3 pages, 1 copy) sends 600 paise to Razorpay, ignoring tampered client amount
        env = {"RAZORPAY_KEY_ID": "rzp_test_rs6", "RAZORPAY_KEY_SECRET": "sec_rs6_123456"}
        with patch.dict(os.environ, env, clear=False):
            upi_create = self.client.post(
                "/orders",
                data={
                    "csrf": csrf,
                    "pdfs": (make_pdf(7), "seven-pages-upi.pdf"),
                    "page_modes": "first_n",
                    "first_n_pages": "3",
                    "page_ranges": "",
                    "copies": "1",
                    "mode": "bw",
                    "paper_size": "A4",
                    "sidedness": "single",
                    "binding": "none",
                    "payment_method": "UPI",
                    "total": "1",
                },
                follow_redirects=True,
            )
            self.assertEqual(upi_create.status_code, 200)
            with campusprint.app.app_context():
                upi_oid = campusprint.db().execute("SELECT id, total_paise, selected_pages FROM orders ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual((upi_oid["total_paise"], upi_oid["selected_pages"]), (600, 3))
                oid_val = upi_oid["id"]

            seen_payloads = []
            with patch.object(
                campusprint,
                "razorpay_request",
                side_effect=lambda m, p, payload=None: (seen_payloads.append(payload), {"id": "order_rzp_600", "amount": 600, "currency": "INR", "status": "created"})[1],
            ):
                gw_order = self.post(f"/orders/{oid_val}/gateway/order")
                self.assertEqual(gw_order.status_code, 200)
                self.assertEqual(gw_order.json["amount"], 600)
            self.assertEqual(seen_payloads[0]["amount"], 600)

            sig = hmac.new(env["RAZORPAY_KEY_SECRET"].encode(), b"order_rzp_600|pay_rzp_600", hashlib.sha256).hexdigest()
            with patch.object(
                campusprint,
                "razorpay_request",
                return_value={"id": "pay_rzp_600", "order_id": "order_rzp_600", "amount": 600, "currency": "INR", "status": "captured", "captured": True, "livemode": False, "method": "upi"},
            ):
                self.assertEqual(self.post(f"/orders/{oid_val}/gateway/verify", razorpay_order_id="order_rzp_600", razorpay_payment_id="pay_rzp_600", razorpay_signature=sig).status_code, 200)
            rcpt = self.client.get(f"/orders/{oid_val}/receipt")
            self.assertIn(b"6.00", rcpt.data)

            # Matching Cash at Pickup order (First 3 pages, 1 copy) = 600 paise end-to-end
            with self.client.session_transaction() as s:
                csrf = s["csrf"]
            cash_create = self.client.post(
                "/orders",
                data={
                    "csrf": csrf,
                    "pdfs": (make_pdf(7), "seven-pages-cash.pdf"),
                    "page_modes": "first_n",
                    "first_n_pages": "3",
                    "page_ranges": "",
                    "copies": "1",
                    "mode": "bw",
                    "paper_size": "A4",
                    "sidedness": "single",
                    "binding": "none",
                    "payment_method": "Cash",
                },
                follow_redirects=True,
            )
            self.assertEqual(cash_create.status_code, 200)
            with campusprint.app.app_context():
                cash_oid = campusprint.db().execute("SELECT id, total_paise FROM orders ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(cash_oid["total_paise"], 600)
                c_id = cash_oid["id"]

            self.login("shop@example.test", "shop-password")
            shop_view = self.client.get("/shop")
            self.assertIn(b"6.00", shop_view.data)
            # Advance the queued UPI order ahead of the Cash order in FIFO queue
            self.assertEqual(self.post(f"/shop/{oid_val}/next").status_code, 200)
            self.assertEqual(self.post(f"/shop/{oid_val}/next").status_code, 200)
            self.assertEqual(self.post(f"/shop/{c_id}/accept-cash").status_code, 200)
            self.assertEqual(self.post(f"/shop/{c_id}/next").status_code, 200)
            self.assertEqual(self.post(f"/shop/{c_id}/next").status_code, 200)
            settle = self.post(f"/shop/{c_id}/settle-cash", cash_received="10.00")
            self.assertEqual(settle.status_code, 200)
            self.assertIn(b"Change due: \xe2\x82\xb94.00", settle.data)
            with campusprint.app.app_context():
                settled = campusprint.db().execute("SELECT payment_amount_paise, cash_received_paise, cash_change_paise FROM orders WHERE id=?", (c_id,)).fetchone()
                self.assertEqual(tuple(settled), (600, 1000, 400))

            with campusprint.app.app_context():
                campusprint.db().execute(
                    "INSERT INTO users(name,email,password,role,status) VALUES(?,?,?,?,?)",
                    ("Admin Monitor", "admin.price@example.test", generate_password_hash("AdminPricePass123!"), "admin", "active"),
                )
                campusprint.db().commit()
            self.login("admin.price@example.test", "AdminPricePass123!")
            plat = self.client.get("/admin/platform")
            self.assertEqual(plat.status_code, 200)
            self.assertIn(b"6.00", plat.data)

    def test_multi_printer_migrations_capabilities_workload_and_safe_deactivation(self):
        # Verify legacy database missing printers/printer_id/shop coords migrates safely
        legacy_root = self.root / "legacy_printers"
        legacy_root.mkdir()
        conn = sqlite3.connect(legacy_root / "campus.db")
        conn.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY,name TEXT NOT NULL,email TEXT UNIQUE NOT NULL,password TEXT NOT NULL,role TEXT NOT NULL DEFAULT 'student');
            CREATE TABLE shops(id INTEGER PRIMARY KEY AUTOINCREMENT,owner_id INTEGER UNIQUE REFERENCES users(id),name TEXT NOT NULL,contact_phone TEXT NOT NULL DEFAULT '',contact_email TEXT NOT NULL DEFAULT '',location TEXT NOT NULL DEFAULT '',upi_id TEXT NOT NULL DEFAULT '',is_active INTEGER NOT NULL DEFAULT 1,created TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE orders(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),shop_id INTEGER REFERENCES shops(id),filename TEXT NOT NULL,stored TEXT NOT NULL,pages INTEGER NOT NULL,copies INTEGER NOT NULL,mode TEXT NOT NULL,binding TEXT NOT NULL,total INTEGER NOT NULL,payment TEXT NOT NULL DEFAULT 'Unpaid',reference TEXT UNIQUE,status TEXT NOT NULL DEFAULT 'Awaiting payment',created TEXT DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO users(name,email,password,role) VALUES('Legacy Shop','lshop@example.test','h','shop'),('Legacy Stu','lstu@example.test','h','student');
            INSERT INTO shops(owner_id,name,location) VALUES(1,'Legacy Shop','Old Wing');
            INSERT INTO orders(user_id,shop_id,filename,stored,pages,copies,mode,binding,total,payment,status) VALUES(2,1,'hist.pdf','hist.pdf',10,1,'bw','none',20,'Verified','Collected');
        """)
        conn.commit()
        conn.close()
        with patch.object(campusprint, "ROOT", legacy_root), campusprint.app.app_context():
            campusprint.init()
            db = campusprint.db()
            shop_cols = {r["name"] for r in db.execute("PRAGMA table_info(shops)")}
            self.assertTrue({"address", "latitude", "longitude"}.issubset(shop_cols))
            ord_cols = {r["name"] for r in db.execute("PRAGMA table_info(orders)")}
            self.assertIn("printer_id", ord_cols)
            seeded_printer = db.execute("SELECT * FROM printers WHERE shop_id=1").fetchone()
            self.assertIsNotNone(seeded_printer)
            self.assertEqual(seeded_printer["name"], "Primary Printer")
            preserved = db.execute("SELECT filename, total, status FROM orders WHERE id=1").fetchone()
            self.assertEqual(tuple(preserved), ("hist.pdf", 20, "Collected"))

        # Multi-printer creation, capability checks, workload, parallel printing, and safe deactivation
        self.login("shop@example.test", "shop-password")
        add_bw = self.post(
            "/shop/printers",
            name="Fast BW Laser",
            supports_bw="1",
            supports_a4="1",
            bw_ppm="60",
            color_ppm="10",
            status="available",
            status_note="Tray 1 loaded",
        )
        self.assertEqual(add_bw.status_code, 200)
        self.assertIn(b"Fast BW Laser", add_bw.data)

        add_color = self.post(
            "/shop/printers",
            name="A3 Color Duplex Pro",
            supports_color="1",
            supports_a4="1",
            supports_a3="1",
            supports_duplex="1",
            bw_ppm="25",
            color_ppm="20",
            status="available",
        )
        self.assertEqual(add_color.status_code, 200)
        with campusprint.app.app_context():
            db = campusprint.db()
            bw_pid = db.execute("SELECT id FROM printers WHERE name='Fast BW Laser'").fetchone()["id"]
            color_pid = db.execute("SELECT id FROM printers WHERE name='A3 Color Duplex Pro'").fetchone()["id"]
            primary_pid = db.execute("SELECT id FROM printers WHERE name='Primary Printer'").fetchone()["id"]

        # Take Primary Printer offline for maintenance so specialized assignments are unambiguous
        self.assertEqual(self.post(f"/shop/printers/{primary_pid}/status", status="maintenance", status_note="Cleaning").status_code, 200)

        # Student creates a Color+A3+Double-sided order and a B&W+A4+Single-sided order
        self.login("other@example.test", "other-password")
        self.create_order(mode="color", paper_size="A3", sidedness="double", copies="2", payment_method="Cash")
        self.create_order(mode="bw", paper_size="A4", sidedness="single", copies="1", payment_method="Cash")
        with campusprint.app.app_context():
            oids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id").fetchall()]
        color_oid, bw_oid = oids

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{color_oid}/accept-cash")
        self.post(f"/shop/{bw_oid}/accept-cash")

        # Capability mismatch: Color/A3/Double order cannot be assigned to BW-only A4 single-sided printer
        bad_assign = self.post(f"/shop/{color_oid}/assign-printer", printer_id=str(bw_pid))
        self.assertEqual(bad_assign.status_code, 400)
        self.assertIn(b"does not support color printing", bad_assign.data)

        # Unavailable printer mismatch: maintenance printer cannot be assigned
        maint_assign = self.post(f"/shop/{bw_oid}/assign-printer", printer_id=str(primary_pid))
        self.assertEqual(maint_assign.status_code, 400)
        self.assertIn(b"currently maintenance", maint_assign.data)

        # Valid assignments + workload calculation + parallel printing on two compatible available printers
        self.assertEqual(self.post(f"/shop/{color_oid}/assign-printer", printer_id=str(color_pid)).status_code, 200)
        self.assertEqual(self.post(f"/shop/{bw_oid}/assign-printer", printer_id=str(bw_pid)).status_code, 200)
        shop_page = self.client.get("/shop")
        self.assertIn(b"Workload:", shop_page.data)
        self.assertIn(b"1 assigned job(s)", shop_page.data)

        self.assertEqual(self.post(f"/shop/{color_oid}/next").status_code, 200)  # Printing on A3 Color Duplex Pro
        self.assertEqual(self.post(f"/shop/{bw_oid}/next").status_code, 200)     # Concurrently printing on Fast BW Laser
        with campusprint.app.app_context():
            db = campusprint.db()
            self.assertEqual(db.execute("SELECT status FROM printers WHERE id=?", (color_pid,)).fetchone()["status"], "busy")
            self.assertEqual(db.execute("SELECT status FROM printers WHERE id=?", (bw_pid,)).fetchone()["status"], "busy")

        # Cannot deactivate or put printer offline mid-Printing
        self.assertEqual(self.post(f"/shop/printers/{bw_pid}/deactivate", action="deactivate").status_code, 400)
        self.assertEqual(self.post(f"/shop/printers/{bw_pid}/status", status="offline").status_code, 400)

        # Finish printing -> Ready (printer returns to available; historical order keeps printer_id)
        self.assertEqual(self.post(f"/shop/{bw_oid}/next").status_code, 200)
        self.assertEqual(self.post(f"/shop/{color_oid}/next").status_code, 200)

        # Queue another B&W job assigned to Fast BW Laser, then safely deactivate Fast BW Laser
        self.login("other@example.test", "other-password")
        self.create_order(mode="bw", paper_size="A4", sidedness="single", copies="1", payment_method="Cash")
        with campusprint.app.app_context():
            queued_bw_oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{queued_bw_oid}/accept-cash")
        self.assertEqual(self.post(f"/shop/{queued_bw_oid}/assign-printer", printer_id=str(bw_pid)).status_code, 200)

        deact = self.post(f"/shop/printers/{bw_pid}/deactivate", action="deactivate")
        self.assertEqual(deact.status_code, 200)
        self.assertIn(b"Historical orders remain preserved", deact.data)
        with campusprint.app.app_context():
            db = campusprint.db()
            p_after = db.execute("SELECT is_active, status FROM printers WHERE id=?", (bw_pid,)).fetchone()
            self.assertEqual(tuple(p_after), (0, "offline"))
            # Completed/ready historical order retains printer_id; unstarted queued order is safely unassigned
            self.assertEqual(db.execute("SELECT printer_id FROM orders WHERE id=?", (bw_oid,)).fetchone()["printer_id"], bw_pid)
            self.assertIsNone(db.execute("SELECT printer_id FROM orders WHERE id=?", (queued_bw_oid,)).fetchone()["printer_id"])

    def test_shop_location_coordinates_cross_shop_printer_isolation_and_admin_monitoring(self):
        with campusprint.app.app_context():
            db = campusprint.db()
            db.execute("INSERT INTO users(name,email,password,role,status) VALUES(?,?,?,?,?)", ("Admin", "admin.mp@example.test", generate_password_hash("AdminMpPass123!"), "admin", "active"))
            db.execute("INSERT INTO users(name,email,password,role,status) VALUES(?,?,?,?,?)", ("Shop Two", "shop2@example.test", generate_password_hash("shop2-password-1"), "shop", "active"))
            db.commit()

        # Shopkeeper 1 updates shop location, full address, coordinates, hours, and rates
        self.login("shop@example.test", "shop-password")
        bad_lat = self.post("/shop/account/shop-profile", next="shop", shop_name="Central Hub", location="Block A", address="Room 101", latitude="95.5", longitude="72.8")
        self.assertEqual(bad_lat.status_code, 400)
        bad_pair = self.post("/shop/account/shop-profile", next="shop", shop_name="Central Hub", location="Block A", address="Room 101", latitude="19.076", longitude="")
        self.assertEqual(bad_pair.status_code, 400)

        ok_loc = self.post(
            "/shop/account/shop-profile",
            next="shop",
            shop_name="Central Print Hub",
            location="Innovation Block Ground Floor",
            address="Room 104, Campus East Road",
            latitude="19.076123",
            longitude="72.877456",
        )
        self.assertEqual(ok_loc.status_code, 200)
        self.assertIn(b"Room 104, Campus East Road", ok_loc.data)
        self.assertIn(b"19.076123", ok_loc.data)

        with campusprint.app.app_context():
            shop1_pid = campusprint.db().execute(
                "SELECT id FROM printers WHERE shop_id=(SELECT id FROM shops WHERE owner_id=(SELECT id FROM users WHERE email='shop@example.test')) LIMIT 1"
            ).fetchone()["id"]

        # Student sees shop address and map link on print desk
        self.login("other@example.test", "other-password")
        stu_page = self.client.get("/student")
        self.assertIn(b"Room 104, Campus East Road", stu_page.data)
        self.assertIn(b"View shop location", stu_page.data)
        self.assertEqual(self.post("/shop/printers", name="Unauthorized").status_code, 403)
        self.assertEqual(self.client.get("/admin/platform").status_code, 403)

        # Shopkeeper 2 cannot modify, update status, deactivate, or delete Shopkeeper 1's printers
        self.login("shop2@example.test", "shop2-password-1")
        self.assertEqual(self.post(f"/shop/printers/{shop1_pid}/update", name="Hijacked", supports_bw="1", supports_a4="1", bw_ppm="20", color_ppm="10", status="available").status_code, 403)
        self.assertEqual(self.post(f"/shop/printers/{shop1_pid}/status", status="offline").status_code, 403)
        self.assertEqual(self.post(f"/shop/printers/{shop1_pid}/deactivate", action="deactivate").status_code, 403)

        # Admin monitors shops, locations, printer availability, and can create a shop with location + toggle activation
        self.login("admin.mp@example.test", "AdminMpPass123!")
        adm_dash = self.client.get("/admin")
        self.assertEqual(adm_dash.status_code, 200)
        self.assertIn(b"Printers:", adm_dash.data)

        plat = self.client.get("/admin/platform")
        self.assertEqual(plat.status_code, 200)
        self.assertIn(b"Registered printers &amp; availability monitor", plat.data)
        self.assertIn(b"Room 104, Campus East Road", plat.data)

        created_shop = self.post(
            "/admin/shops",
            name="South Library Print",
            location="Library Annex",
            address="Building 3, Floor 2",
            latitude="19.080100",
            longitude="72.880200",
        )
        self.assertEqual(created_shop.status_code, 200)
        self.assertIn(b"Building 3, Floor 2", created_shop.data)
        with campusprint.app.app_context():
            new_sid = campusprint.db().execute("SELECT id FROM shops WHERE name='South Library Print'").fetchone()["id"]
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM printers WHERE shop_id=?", (new_sid,)).fetchone()[0], 1)

        toggled = self.post(f"/admin/shops/{new_sid}/toggle")
        self.assertEqual(toggled.status_code, 200)
        self.assertIn(b"deactivated", toggled.data)

    def test_smart_nearby_printer_discovery_comparison_and_checkout_integrity(self):
        # 1. Verify Haversine distance & walking time estimate math
        dist_one_deg = campusprint.haversine_meters(19.0, 72.0, 20.0, 72.0)
        self.assertGreater(dist_one_deg, 110000)
        self.assertLess(dist_one_deg, 112500)
        self.assertEqual(campusprint.estimate_walking_minutes(240.0), 3)
        self.assertEqual(campusprint.estimate_walking_minutes(241.0), 4)
        self.assertEqual(campusprint.format_distance_label(320.0), "320 m")
        self.assertEqual(campusprint.format_distance_label(1450.0), "1.45 km")

        # 2. Configure Shop 1 (cheaper, nearby point A, slow/limited printers + one maintenance printer)
        self.login("shop@example.test", "shop-password")
        self.assertEqual(
            self.post(
                "/shop/account/shop-profile",
                shop_name="Campus Copy Central",
                location="Gate 1",
                address="Academic Block A",
                contact_phone="9800000001",
                contact_email="shop@example.test",
                latitude="19.076000",
                longitude="72.877700",
                open_time="00:00",
                close_time="23:59",
                next="shop",
            ).status_code,
            200,
        )
        # Update default printer on Shop 1 to support B&W + Color + A4 + Duplex at 15 ppm
        with campusprint.app.app_context():
            shop1_id = campusprint.db().execute("SELECT id FROM shops ORDER BY id ASC LIMIT 1").fetchone()["id"]
            shop1_p1 = campusprint.db().execute("SELECT id FROM printers WHERE shop_id=? ORDER BY id ASC LIMIT 1", (shop1_id,)).fetchone()["id"]
        self.assertEqual(
            self.post(
                f"/shop/printers/{shop1_p1}/update",
                name="Central Standard",
                supports_bw="1",
                supports_color="1",
                supports_a4="1",
                supports_duplex="1",
                bw_ppm="15",
                color_ppm="10",
                status="available",
            ).status_code,
            200,
        )
        # Add a maintenance printer on Shop 1 (must appear in unavailable)
        self.assertEqual(
            self.post(
                "/shop/printers",
                name="Broken Plotter",
                supports_bw="1",
                supports_a4="1",
                supports_duplex="1",
                bw_ppm="20",
                color_ppm="10",
                status="maintenance",
                status_note="Paper jam",
            ).status_code,
            200,
        )

        # 3. Bootstrap Admin to create Shop 2 (farther, slightly higher price, faster 40 ppm duplex printer + BW-only single printer) & Shop 3 (closed)
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin.nd@example.test", "ADMIN_PASSWORD": "AdminNdPass123!"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)
        self.login("admin.nd@example.test", "AdminNdPass123!")
        self.post("/admin/shopkeepers", name="North Shopkeeper", email="shop2.nd@example.test", password="shop2-nd-password")
        self.post("/admin/shopkeepers", name="Closed Shopkeeper", email="shop3.nd@example.test", password="shop3-nd-password")
        with campusprint.app.app_context():
            db = campusprint.db()
            shop2_id = db.execute("SELECT id FROM shops WHERE owner_id=(SELECT id FROM users WHERE email='shop2.nd@example.test')").fetchone()["id"]
            shop3_id = db.execute("SELECT id FROM shops WHERE owner_id=(SELECT id FROM users WHERE email='shop3.nd@example.test')").fetchone()["id"]
            campusprint.ensure_default_printer(shop2_id)
            campusprint.ensure_default_printer(shop3_id)
            shop2_single_pid = db.execute("SELECT id FROM printers WHERE shop_id=? ORDER BY id ASC LIMIT 1", (shop2_id,)).fetchone()["id"]

        # Shop 2 configures address/coords, ₹3/page B&W, ₹30 binding, keeps p1 single-sided B&W only, adds fast duplex printer
        self.login("shop2.nd@example.test", "shop2-nd-password")
        self.assertEqual(
            self.post(
                "/shop/account/shop-profile",
                shop_name="North Library Express",
                location="Library Block",
                address="Room 201",
                contact_phone="9800000002",
                contact_email="shop2.nd@example.test",
                latitude="19.085000",
                longitude="72.885000",
                next="shop",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                "/shop/settings/pricing",
                bw_page_price="3.00",
                color_page_price="8.00",
                a4_surcharge="0.00",
                a3_multiplier="2.00",
                spiral_binding_price="30.00",
                duplex_discount="0.00",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                f"/shop/printers/{shop2_single_pid}/update",
                name="North Single Only",
                supports_bw="1",
                supports_a4="1",
                bw_ppm="20",
                color_ppm="10",
                status="available",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                "/shop/printers",
                name="North Turbo Duplex",
                supports_bw="1",
                supports_color="1",
                supports_a4="1",
                supports_a3="1",
                supports_duplex="1",
                bw_ppm="40",
                color_ppm="25",
                status="available",
            ).status_code,
            200,
        )
        with campusprint.app.app_context():
            shop2_turbo_pid = campusprint.db().execute("SELECT id FROM printers WHERE shop_id=? AND name='North Turbo Duplex'", (shop2_id,)).fetchone()["id"]

        # Shop 3 configures coords and marks itself temporarily closed
        self.login("shop3.nd@example.test", "shop3-nd-password")
        self.assertEqual(
            self.post(
                "/shop/account/shop-profile",
                shop_name="Night Closed Shop",
                location="Hostel Wing",
                address="Basement",
                contact_phone="9800000003",
                contact_email="shop3.nd@example.test",
                latitude="19.076200",
                longitude="72.877800",
                next="shop",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                "/shop/settings/hours",
                open_time="09:00",
                close_time="20:00",
                temporarily_closed="1",
                closure_reason="Inventory break",
            ).status_code,
            200,
        )

        # Put 6 min downtime on Shop 1 so Shop 2 is definitively faster despite farther distance
        self.login("shop@example.test", "shop-password")
        self.assertEqual(
            self.post(
                "/shop/queue-settings",
                printer_bw_ppm="15",
                printer_color_ppm="10",
                binding_minutes="10",
                downtime_minutes="6",
                printer_available="1",
                printer_note="Toner swap",
            ).status_code,
            200,
        )

        # 4. Student dashboard renders discovery UI and compares shops WITHOUT location permission first (graceful fallback)
        self.login("other@example.test", "other-password")
        stu_page = self.client.get("/student")
        self.assertEqual(stu_page.status_code, 200)
        self.assertIn(b"nearby.js", stu_page.data)
        self.assertIn(b"find-nearby-btn", stu_page.data)
        self.assertIn(b"nearby-discovery", stu_page.data)

        no_loc_resp = self.post(
            "/orders/compare",
            sample_pages="10",
            copies="1",
            mode="bw",
            paper_size="A4",
            sidedness="double",
            binding="spiral",
            sort_by="best",
        )
        self.assertEqual(no_loc_resp.status_code, 200)
        no_loc = no_loc_resp.get_json()
        self.assertFalse(no_loc["location_used"])
        self.assertEqual(no_loc["scoring_mode"], "price_time_fallback")
        self.assertEqual(len(no_loc["eligible"]), 2)  # Central Standard (Shop 1) + North Turbo Duplex (Shop 2)
        self.assertGreaterEqual(len(no_loc["unavailable"]), 3)  # Broken Plotter, North Single Only (no duplex), Night Closed Shop
        reasons_joined = " | ".join(u["unavailable_reason"] for u in no_loc["unavailable"])
        self.assertIn("double-sided", reasons_joined)
        self.assertIn("maintenance", reasons_joined)
        self.assertIn("Shop closed", reasons_joined)
        # Verify pricing without trusting client: Shop 1 = 10*2 + 30 = 5000p; Shop 2 = 10*3 + 30 = 6000p
        prices_by_shop = {e["shop_id"]: e["total_paise"] for e in no_loc["eligible"]}
        self.assertEqual(prices_by_shop[shop1_id], 5000)
        self.assertEqual(prices_by_shop[shop2_id], 6000)

        # 5. Student compares with multi-PDF uploads + ephemeral student coordinates near Shop 1 (19.0761, 72.8778)
        pdf3 = make_pdf(3).getvalue()
        pdf4 = make_pdf(4).getvalue()
        one_page = make_pdf(1).getvalue()
        self.client.get("/student")
        with self.client.session_transaction() as sess:
            csrf = sess["csrf"]
        with_loc_resp = self.client.post(
            "/orders/compare",
            data={
                "csrf": csrf,
                "copies": "2",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "double",
                "binding": "spiral",
                "sort_by": "nearest",
                "student_lat": "19.076100",
                "student_lng": "72.877800",
                "pdfs": [(io.BytesIO(pdf3), "first.pdf"), (io.BytesIO(pdf4), "second.pdf")],
                "page_modes": ["first_n", "custom"],
                "first_n_pages": ["2", ""],
                "page_ranges": ["", "1,3"],
            },
            content_type="multipart/form-data",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(with_loc_resp.status_code, 200)
        cmp_data = with_loc_resp.get_json()
        self.assertTrue(cmp_data["location_used"])
        self.assertEqual(cmp_data["scoring_mode"], "weighted_location")
        self.assertEqual(cmp_data["selected_pages"], 4)  # 2 + 2 pages
        self.assertEqual(cmp_data["total_printed_pages"], 8)  # 4 * 2 copies
        # Nearest must put Shop 1 first (approx 15m vs >1.2km)
        self.assertEqual(cmp_data["eligible"][0]["shop_id"], shop1_id)
        self.assertIn("Nearest", cmp_data["eligible"][0]["highlights"])
        self.assertIn("Cheapest", cmp_data["eligible"][0]["highlights"])
        # Verify Shop 1 independent pricing: 8 * ₹2 + 2 * ₹30 = ₹76 (7600p); Shop 2 = 8 * ₹3 + 2 * ₹30 = ₹84 (8400p)
        by_sid = {e["shop_id"]: e for e in cmp_data["eligible"]}
        self.assertEqual(by_sid[shop1_id]["total_paise"], 7600)
        self.assertEqual(by_sid[shop2_id]["total_paise"], 8400)
        # Concurrent earliest pickup check: Shop 1 has 6 min downtime + 1 min print = 7 min vs 1 min walk -> max(7,1)=7
        self.assertEqual(by_sid[shop1_id]["earliest_pickup_minutes"], max(by_sid[shop1_id]["completion_minutes"], by_sid[shop1_id]["walking_minutes"]))
        # Verify fastest (completion time without walk distance) & cheapest sorts
        fastest_resp = self.post("/orders/compare", sample_pages="10", copies="1", mode="bw", paper_size="A4", sidedness="double", binding="none", sort_by="fastest").get_json()
        self.assertEqual(fastest_resp["eligible"][0]["shop_id"], shop2_id)
        self.assertIn("Fastest", fastest_resp["eligible"][0]["highlights"])
        self.assertLess(fastest_resp["eligible"][0]["completion_minutes"], fastest_resp["eligible"][1]["completion_minutes"])
        cheapest_resp = self.post("/orders/compare", sample_pages="10", copies="1", mode="bw", paper_size="A4", sidedness="double", binding="none", sort_by="cheapest", student_lat="19.085000", student_lng="72.885000").get_json()
        self.assertEqual(cheapest_resp["eligible"][0]["shop_id"], shop1_id)
        self.assertIn("Cheapest", cheapest_resp["eligible"][0]["highlights"])

        # Partial coordinate error returns 400 JSON; coordinates never stored in DB or session
        bad_coords = self.post("/orders/compare", sample_pages="1", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", student_lat="19.0760")
        self.assertEqual(bad_coords.status_code, 400)
        with self.client.session_transaction() as sess:
            self.assertNotIn("student_lat", sess)
            self.assertNotIn("student_lng", sess)

        # 6. Checkout validation rejects cross-shop printer mismatch & incompatible printer, never silently switches
        cross_shop_resp = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "shop_id": str(shop1_id),
                "printer_id": str(shop2_turbo_pid),
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
                "payment_method": "Cash",
                "pdfs": (io.BytesIO(one_page), "cross.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(cross_shop_resp.status_code, 400)
        self.assertIn(b"does not belong to the chosen print shop", cross_shop_resp.data)

        incompat_resp = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "shop_id": str(shop2_id),
                "printer_id": str(shop2_single_pid),
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "double",
                "binding": "none",
                "payment_method": "Cash",
                "pdfs": (io.BytesIO(one_page), "duplex.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(incompat_resp.status_code, 400)
        self.assertIn(b"does not support double-sided printing", incompat_resp.data)

        # 7. Valid Cash at Pickup order directed to Shop 2 + North Turbo Duplex: queued to that printer upon shopkeeper acceptance
        cash_resp = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "shop_id": str(shop2_id),
                "printer_id": str(shop2_turbo_pid),
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "double",
                "binding": "none",
                "payment_method": "Cash",
                "pdfs": (io.BytesIO(one_page), "cash-turbo.pdf"),
            },
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        self.assertEqual(cash_resp.status_code, 302)
        with campusprint.app.app_context():
            cash_ord = campusprint.db().execute("SELECT id, shop_id, printer_id, total_paise, status FROM orders ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(cash_ord["shop_id"], shop2_id)
            self.assertEqual(cash_ord["printer_id"], shop2_turbo_pid)
            self.assertEqual(cash_ord["total_paise"], 300)
            self.assertEqual(cash_ord["status"], "Awaiting acceptance")
            oid_cash = cash_ord["id"]
        self.login("shop2.nd@example.test", "shop2-nd-password")
        self.assertEqual(self.post(f"/shop/{oid_cash}/accept-cash").status_code, 200)
        with campusprint.app.app_context():
            q_cash = campusprint.db().execute("SELECT status, shop_id, printer_id FROM orders WHERE id=?", (oid_cash,)).fetchone()
            self.assertEqual(q_cash["status"], "Queued")
            self.assertEqual(q_cash["shop_id"], shop2_id)
            self.assertEqual(q_cash["printer_id"], shop2_turbo_pid)
            self.assertIsNotNone(campusprint.db().execute("SELECT 1 FROM print_queue WHERE order_id=?", (oid_cash,)).fetchone())

        # 8. Valid UPI order directed to Shop 2 + North Turbo Duplex: Razorpay must receive Shop 2's authoritative total (8400p) and queue there
        self.login("other@example.test", "other-password")
        self.client.get("/student")
        with self.client.session_transaction() as sess:
            csrf = sess["csrf"]
        upi_resp = self.client.post(
            "/orders",
            data={
                "csrf": csrf,
                "shop_id": str(shop2_id),
                "printer_id": str(shop2_turbo_pid),
                "copies": "2",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "double",
                "binding": "spiral",
                "payment_method": "UPI",
                "pdfs": [(io.BytesIO(pdf3), "first.pdf"), (io.BytesIO(pdf4), "second.pdf")],
                "page_modes": ["first_n", "custom"],
                "first_n_pages": ["2", ""],
                "page_ranges": ["", "1,3"],
            },
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        self.assertEqual(upi_resp.status_code, 302)
        with campusprint.app.app_context():
            created_ord = campusprint.db().execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(created_ord["shop_id"], shop2_id)
            self.assertEqual(created_ord["printer_id"], shop2_turbo_pid)
            self.assertEqual(created_ord["total_paise"], 8400)
            oid_upi = created_ord["id"]

        captured_amounts = []

        def fake_rzp(method, path, payload=None):
            if method == "POST" and path == "/orders":
                captured_amounts.append(payload["amount"])
                return {"id": "order_shop2_nd", "amount": payload["amount"], "currency": "INR", "status": "created"}
            if method == "GET" and path.startswith("/payments/"):
                return {"id": "pay_shop2_nd", "order_id": "order_shop2_nd", "amount": 8400, "currency": "INR", "status": "captured", "method": "upi"}
            return {}

        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_nearby123", "RAZORPAY_KEY_SECRET": "nearby_secret_456"}, clear=False):
            with patch.object(campusprint, "razorpay_request", side_effect=fake_rzp):
                gw_ord = self.post(f"/orders/{oid_upi}/gateway/order")
                self.assertEqual(gw_ord.status_code, 200)
                self.assertEqual(captured_amounts, [8400])
                sig = hmac.new(b"nearby_secret_456", b"order_shop2_nd|pay_shop2_nd", hashlib.sha256).hexdigest()
                ver = self.post(
                    f"/orders/{oid_upi}/gateway/verify",
                    razorpay_order_id="order_shop2_nd",
                    razorpay_payment_id="pay_shop2_nd",
                    razorpay_signature=sig,
                )
                self.assertEqual(ver.status_code, 200)

        with campusprint.app.app_context():
            queued_ord = campusprint.db().execute("SELECT status, payment, shop_id, printer_id FROM orders WHERE id=?", (oid_upi,)).fetchone()
            self.assertEqual(queued_ord["status"], "Queued")
            self.assertEqual(queued_ord["payment"], "Verified")
            self.assertEqual(queued_ord["shop_id"], shop2_id)
            self.assertEqual(queued_ord["printer_id"], shop2_turbo_pid)

        # Shop 2 sees the routed orders & assigned printer on /shop; Shop 1 does not
        self.login("shop2.nd@example.test", "shop2-nd-password")
        s2_html = self.client.get("/shop").data
        self.assertIn(b"North Turbo Duplex", s2_html)
        self.assertIn(f"#{oid_upi}".encode(), s2_html)
        self.assertIn(f"#{oid_cash}".encode(), s2_html)
        self.login("shop@example.test", "shop-password")
        s1_html = self.client.get("/shop").data
        self.assertIn(b"Showing 0 of 0 orders.", s1_html)
        self.assertNotIn(b"cash-turbo.pdf", s1_html)
        self.assertNotIn(b"second.pdf", s1_html)

    def test_six_digit_pickup_generation_security_cash_settlement_and_delivery(self):
        # 1. UPI order: Ready transition generates leading-zero 6-digit code via secrets, notifies student, preserves receipt & triggers PDF cleanup
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI", instructions="Call on arrival")
        with campusprint.app.app_context():
            upi_oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
            upi_stored = campusprint.db().execute("SELECT stored FROM orders WHERE id=?", (upi_oid,)).fetchone()["stored"]
            self.assertTrue((self.upload_dir / upi_stored).is_file())
        self.post(f"/orders/{upi_oid}/payment", reference="NUMERIC-UPI-1")

        # Premature code check before Ready
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{upi_oid}/verify")
        self.post(f"/shop/{upi_oid}/next")  # Printing
        with patch.object(campusprint.secrets, "randbelow", return_value=4281):
            ready_resp = self.post(f"/shop/{upi_oid}/next")  # -> Ready (auto-issues '004281')
        self.assertEqual(ready_resp.status_code, 200)

        # Verify DB stores HMAC hash & authenticated sealed blob, never plaintext '004281'
        with campusprint.app.app_context():
            db = campusprint.db()
            row = db.execute("SELECT shop_id, printer_id, pickup_pin_hash, pickup_pin_sealed, pickup_pin_expires_at FROM orders WHERE id=?", (upi_oid,)).fetchone()
            expected_digest = campusprint.pickup_pin_digest(row["shop_id"], "004281")
            self.assertEqual(row["pickup_pin_hash"], expected_digest)
            self.assertNotIn("004281", row["pickup_pin_hash"])
            self.assertNotIn("004281", row["pickup_pin_sealed"])
            self.assertGreater(row["pickup_pin_expires_at"], int(time.time()))
            audits = " ".join(r[0] for r in db.execute("SELECT details FROM order_audit_logs WHERE order_id=?", (upi_oid,)).fetchall())
            self.assertNotIn("004281", audits)
            notif = db.execute("SELECT title, message FROM notifications WHERE order_id=? AND event_key=?", (upi_oid, f"documents-ready:{upi_oid}")).fetchone()
            self.assertIsNotNone(notif)
            self.assertIn("004281", notif["message"])

        # Student sees 6-digit leading-zero code, shop/printer/instructions, and copy button on dashboard + ready details page
        self.login("other@example.test", "other-password")
        dash = self.client.get("/student")
        self.assertIn(b"004281", dash.data)
        self.assertIn(b"copy-pin-btn", dash.data)
        self.assertIn(b"copy_code.js", dash.data)
        detail = self.client.get(f"/orders/{upi_oid}/pickup")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"004281", detail.data)
        self.assertIn(b"Print shop:</strong> Shopkeeper", detail.data)
        self.assertIn(b"Primary Printer", detail.data)
        self.assertIn(b"UPI \xc2\xb7 Verified", detail.data)
        self.assertIn(b"Call on arrival", detail.data)
        self.assertIn(b"Copy 6-digit code", detail.data)

        # Student cannot confirm their own delivery or verify at shop endpoints
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="004281").status_code, 403)
        self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="004281", order_id=str(upi_oid)).status_code, 403)

        # Unrelated student & admin cannot view student's ready pickup page or regenerate code
        self.post("/register", name="Intruder Student", email="intruder.pin@example.test", password="intruder-password")
        self.login("intruder.pin@example.test", "intruder-password")
        self.assertEqual(self.client.get(f"/orders/{upi_oid}/pickup").status_code, 403)
        self.assertEqual(self.post(f"/orders/{upi_oid}/pickup-pin").status_code, 403)

        # Unauthorized shopkeeper (Shop 2) cannot verify or confirm Shop 1's 6-digit code
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin.pin@example.test", "ADMIN_PASSWORD": "AdminPinPass123!"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)
        self.login("admin.pin@example.test", "AdminPinPass123!")
        self.assertEqual(self.client.get(f"/orders/{upi_oid}/pickup").status_code, 403)
        self.post("/admin/shopkeepers", name="Other Shop", email="shop2.pin@example.test", password="shop2-pin-password")
        self.login("shop2.pin@example.test", "shop2-pin-password")
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="004281").status_code, 403)
        self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="004281", order_id=str(upi_oid)).status_code, 403)

        # Wrong code fails cleanly; valid code on Shop 1 verifies details and confirms delivery
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="999999").status_code, 400)
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="4281").status_code, 400)  # missing leading zero rejected
        verified = self.post("/shop/pickup/verify-code", pin_code="004281")
        self.assertEqual(verified.status_code, 200)
        self.assertIn(f"Verified Order #{upi_oid}".encode(), verified.data)
        self.assertIn(b"Confirm Delivery", verified.data)
        confirmed = self.post("/shop/pickup/confirm-code", pin_code="004281", order_id=str(upi_oid))
        self.assertEqual(confirmed.status_code, 200)
        self.assertIn(b"Pickup complete. Final payment receipt", confirmed.data)

        # Repeated redemption blocked; PDF purged (default retention=0); receipt & collection audit preserved; collection notification delivered
        self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="004281", order_id=str(upi_oid)).status_code, 400)
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="004281").status_code, 400)
        with campusprint.app.app_context():
            db = campusprint.db()
            final = db.execute("SELECT status, collected_by, collected_at, pickup_pin_hash, pickup_pin_sealed, files_deleted_at FROM orders WHERE id=?", (upi_oid,)).fetchone()
            self.assertEqual(final["status"], "Collected")
            self.assertEqual(final["collected_by"], 1)
            self.assertTrue(final["collected_at"])
            self.assertIsNone(final["pickup_pin_hash"])
            self.assertIsNone(final["pickup_pin_sealed"])
            self.assertTrue(final["files_deleted_at"])
            self.assertFalse((self.upload_dir / upi_stored).exists())
            audit = db.execute("SELECT actor_id, details FROM order_audit_logs WHERE order_id=? AND event_type='order_collected'", (upi_oid,)).fetchone()
            self.assertEqual(audit["actor_id"], 1)
            self.assertIn("6-digit numeric pickup code", audit["details"])
            col_notif = db.execute("SELECT title, message FROM notifications WHERE order_id=? AND event_key=?", (upi_oid, f"order-collected:{upi_oid}")).fetchone()
            self.assertIsNotNone(col_notif)

        self.login("other@example.test", "other-password")
        receipt_resp = self.client.get(f"/orders/{upi_oid}/receipt")
        self.assertEqual(receipt_resp.status_code, 200)
        self.assertIn(b"Collection confirmed", receipt_resp.data)

        # 2. Cash at Pickup Ready workflow: 6-digit verifies order + amount due, blocks unpaid delivery, settles cash + change, then confirms delivery
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            cash_oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{cash_oid}/accept-cash")
        self.post(f"/shop/{cash_oid}/next")  # Printing
        with patch.object(campusprint.secrets, "randbelow", return_value=735912):
            self.post(f"/shop/{cash_oid}/next")  # Ready -> '735912'

        cash_verify = self.post("/shop/pickup/verify-code", pin_code="735912")
        self.assertEqual(cash_verify.status_code, 200)
        self.assertIn(b"Amount due at pickup", cash_verify.data)
        self.assertIn(b"Confirm cash &amp; calculate change", cash_verify.data)
        self.assertNotIn(b"Confirm Delivery</button>", cash_verify.data)

        # Direct Confirm Delivery MUST fail before cash settlement
        self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="735912", order_id=str(cash_oid)).status_code, 400)
        # Settle cash via integrated pickup workflow (₹10 tendered for ₹8 order -> ₹2.00 change)
        settled = self.post(f"/shop/{cash_oid}/settle-cash", cash_received="10.00", return_to="pickup_pin", pin_code="735912")
        self.assertEqual(settled.status_code, 200)
        self.assertIn(b"Change returned: \xe2\x82\xb92.00", settled.data)
        self.assertIn(b"Confirm Delivery</button>", settled.data)

        cash_done = self.post("/shop/pickup/confirm-code", pin_code="735912", order_id=str(cash_oid))
        self.assertEqual(cash_done.status_code, 200)
        self.assertIn(b"Final payment receipt", cash_done.data)
        self.assertIn(b"Cash received: \xe2\x82\xb910.00", cash_done.data)
        self.assertIn(b"Change returned: \xe2\x82\xb92.00", cash_done.data)

        # Admin & shop dashboards reflect collected orders
        self.login("admin.pin@example.test", "AdminPinPass123!")
        adm_dash = self.client.get("/admin")
        self.assertIn(b"16.00", adm_dash.data)

    def test_six_digit_pickup_expiry_regeneration_rate_limit_and_qr_cross_redemption(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id ASC").fetchall()]
        oid_pin_first, oid_qr_first = oids

        for oid, ref in ((oid_pin_first, "XRED-1"), (oid_qr_first, "XRED-2")):
            self.post(f"/orders/{oid}/payment", reference=ref)

        self.login("shop@example.test", "shop-password")
        for oid, pin_num in ((oid_pin_first, 112233), (oid_qr_first, 445566)):
            self.post(f"/shop/{oid}/verify")
            self.post(f"/shop/{oid}/next")
            with patch.object(campusprint.secrets, "randbelow", return_value=pin_num):
                self.post(f"/shop/{oid}/next")

        # Simulate expired code on oid_pin_first -> rejected -> student regenerates -> old rejected, new works
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET pickup_pin_expires_at=? WHERE id=?", (int(time.time()) - 10, oid_pin_first))
            campusprint.db().commit()
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="112233").status_code, 400)

        self.login("other@example.test", "other-password")
        detail_expired = self.client.get(f"/orders/{oid_pin_first}/pickup")
        self.assertIn(b"Generate new 6-digit pickup code", detail_expired.data)
        with patch.object(campusprint.secrets, "randbelow", return_value=223344):
            self.post(f"/orders/{oid_pin_first}/pickup-pin", next="detail")
        # Also issue QR tokens for BOTH orders to verify cross-redemption invalidation in both directions
        qr_tok_a = "qr-cross-token-order-a-123456"
        qr_tok_b = "qr-cross-token-order-b-123456"
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=qr_tok_a):
            self.post(f"/orders/{oid_pin_first}/pickup-token")
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=qr_tok_b):
            self.post(f"/orders/{oid_qr_first}/pickup-token")

        self.login("shop@example.test", "shop-password")
        # Old PIN (112233) invalidated by regeneration
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="112233").status_code, 400)
        # Redeem Order A via 6-digit PIN ('223344') -> QR token A MUST be invalidated immediately
        self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="223344", order_id=str(oid_pin_first)).status_code, 200)
        self.assertEqual(self.post("/shop/pickup/lookup", code=qr_tok_a).status_code, 400)
        self.assertEqual(self.post("/shop/pickup/confirm", code=qr_tok_a).status_code, 400)

        # Redeem Order B via QR token B -> 6-digit PIN B ('445566') MUST be invalidated immediately
        self.assertEqual(self.post("/shop/pickup/confirm", code=qr_tok_b).status_code, 200)
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="445566").status_code, 400)
        self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="445566", order_id=str(oid_qr_first)).status_code, 400)

        # Failed-attempt rate limiting blocks brute forcing after PICKUP_RATE_LIMIT failures
        with patch.dict(campusprint.app.config, {"PICKUP_RATE_LIMIT": 3, "PICKUP_RATE_WINDOW": 300}):
            with campusprint.app.app_context():
                campusprint.db().execute("DELETE FROM rate_limits WHERE scope='pickup_fail'")
                campusprint.db().commit()
            for wrong in ("000001", "000002", "000003"):
                self.assertEqual(self.post("/shop/pickup/verify-code", pin_code=wrong).status_code, 400)
            self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="000004").status_code, 429)

    def test_pwa_manifest_service_worker_offline_privacy_and_shortcuts(self):
        # 1. Web App Manifest validity, icons, maskable icons, theme colors & shortcuts
        man_resp = self.client.get("/manifest.webmanifest")
        self.assertEqual(man_resp.status_code, 200)
        self.assertIn("application/manifest+json", man_resp.headers["Content-Type"])
        manifest = json.loads(man_resp.data.decode("utf-8"))
        self.assertEqual(manifest["short_name"], "CampusPrint")
        self.assertEqual(manifest["start_url"], "/")
        self.assertEqual(manifest["scope"], "/")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["theme_color"], "#087c66")
        self.assertEqual(manifest["background_color"], "#f3f6f3")

        icons_by_key = {(ic["sizes"], ic.get("purpose", "any")): ic for ic in manifest["icons"]}
        for size in ("192x192", "512x512"):
            for purpose in ("any", "maskable"):
                self.assertIn((size, purpose), icons_by_key)
                ic_resp = self.client.get(icons_by_key[(size, purpose)]["src"])
                ic_data = ic_resp.data
                ic_resp.close()
                self.assertEqual(ic_resp.status_code, 200)
                self.assertTrue(ic_data.startswith(b"\x89PNG\r\n\x1a\n"))
                w = int.from_bytes(ic_data[16:20], "big")
                h = int.from_bytes(ic_data[20:24], "big")
                expected_px = int(size.split("x")[0])
                self.assertEqual((w, h), (expected_px, expected_px))

        apple_resp = self.client.get("/static/icons/apple-touch-icon.png")
        apple_data = apple_resp.data
        apple_resp.close()
        self.assertEqual(apple_resp.status_code, 200)
        self.assertTrue(apple_data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual((int.from_bytes(apple_data[16:20], "big"), int.from_bytes(apple_data[20:24], "big")), (180, 180))
        svg_resp = self.client.get("/static/icons/icon.svg")
        svg_resp.close()
        self.assertEqual(svg_resp.status_code, 200)

        # 2. Root-scoped service worker headers & strict security/privacy rules
        sw_resp = self.client.get("/sw.js")
        sw_js = sw_resp.data.decode("utf-8")
        sw_resp.close()
        self.assertEqual(sw_resp.status_code, 200)
        self.assertIn("javascript", sw_resp.headers["Content-Type"].lower())
        self.assertEqual(sw_resp.headers.get("Service-Worker-Allowed"), "/")
        self.assertIn("no-store", sw_resp.headers.get("Cache-Control", ""))
        self.assertIn("CACHE_VERSION", sw_js)
        self.assertIn("ALLOWED_STATIC_PATHS", sw_js)
        self.assertIn("SKIP_WAITING", sw_js)
        self.assertIn("request.method !== 'GET'", sw_js)
        self.assertIn("url.origin !== self.location.origin", sw_js)
        self.assertIn("request.mode === 'navigate'", sw_js)
        self.assertIn("caches.match('/offline')", sw_js)
        # Sensitive routes must NEVER appear in precache or static allowlist
        for forbidden in ("/student", "/shop", "/admin", "/orders", "/queue/status", "/notifications/status", ".pdf"):
            self.assertNotIn(f"'{forbidden}'", sw_js)

        # 3. PWA controller script & offline fallback page are public, clean, and contain no private user state
        pwa_js_resp = self.client.get("/static/pwa.js")
        pwa_js = pwa_js_resp.data
        pwa_js_resp.close()
        self.assertEqual(pwa_js_resp.status_code, 200)
        self.assertIn(b"beforeinstallprompt", pwa_js)
        self.assertIn(b"navigator.serviceWorker.register('/sw.js', { scope: '/' })", pwa_js)
        self.assertIn(b"SKIP_WAITING", pwa_js)

        offline_resp = self.client.get("/offline")
        self.assertEqual(offline_resp.status_code, 200)
        self.assertIn(b"You are currently offline", offline_resp.data)
        self.assertIn(b"Active internet connection required", offline_resp.data)
        self.assertNotIn(b"csrf", offline_resp.data.lower())

        # 4. Base template renders PWA tags & CSP allows self worker/manifest; authenticated responses remain non-cacheable
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(b'rel="manifest" href="/manifest.webmanifest"', home.data)
        self.assertIn(b'rel="apple-touch-icon"', home.data)
        self.assertIn(b'name="apple-mobile-web-app-capable" content="yes"', home.data)
        self.assertIn(b'name="theme-color" content="#087c66"', home.data)
        self.assertIn(b"pwa-install-btn", home.data)
        self.assertIn(b"pwa-update-banner", home.data)
        self.assertIn(b"pwa-connection-banner", home.data)
        self.assertIn(b"/static/pwa.js", home.data)
        csp = home.headers.get("Content-Security-Policy", "")
        self.assertIn("worker-src 'self'", csp)
        self.assertIn("manifest-src 'self'", csp)

        # 5. App shortcuts preserve strict RBAC & authenticated HTML stays private, no-store, never leaked into /offline
        shortcut_urls = [s["url"] for s in manifest["shortcuts"]]
        self.assertEqual(set(shortcut_urls), {"/student", "/notifications", "/shop/pickup", "/shop"})
        for su in shortcut_urls:
            self.assertEqual(self.client.get(su, follow_redirects=False).status_code, 302)

        self.login("other@example.test", "other-password")
        stu_resp = self.client.get("/student")
        self.assertEqual(stu_resp.status_code, 200)
        self.assertIn("no-store", stu_resp.headers.get("Cache-Control", ""))
        self.assertEqual(self.client.get("/shop").status_code, 403)
        self.assertEqual(self.client.get("/shop/pickup").status_code, 403)

        # Even when logged in, /offline never exposes student identity, session, or CSRF tokens
        auth_offline = self.client.get("/offline")
        self.assertEqual(auth_offline.status_code, 200)
        self.assertNotIn(b"Other Student", auth_offline.data)
        self.assertNotIn(b"other@example.test", auth_offline.data)
        self.assertNotIn(b'name="csrf"', auth_offline.data)

        self.login("shop@example.test", "shop-password")
        shop_resp = self.client.get("/shop/pickup")
        self.assertEqual(shop_resp.status_code, 200)
        self.assertIn("no-store", shop_resp.headers.get("Cache-Control", ""))
        self.assertEqual(self.client.get("/student").status_code, 403)

    def test_camera_qr_scanning_shop_qr_collection_qr_and_security_guards(self):
        # 1. Verify self-hosted html5-qrcode, qr_scanner.js & SW static cache allowlist
        vendor_resp = self.client.get("/static/vendor/html5-qrcode.min.js")
        self.assertEqual(vendor_resp.status_code, 200)
        self.assertIn(b"Html5Qrcode", vendor_resp.data)
        vendor_resp.close()
        scanner_js_resp = self.client.get("/static/qr_scanner.js")
        self.assertEqual(scanner_js_resp.status_code, 200)
        self.assertIn(b"facingMode", scanner_js_resp.data)
        self.assertIn(b"scanFile", scanner_js_resp.data)
        scanner_js_resp.close()
        sw_resp = self.client.get("/sw.js")
        self.assertIn(b"/static/vendor/html5-qrcode.min.js", sw_resp.data)
        self.assertIn(b"/static/qr_scanner.js", sw_resp.data)
        sw_resp.close()

        # 2. Shopkeeper configures shop details, prints/downloads unique Shop ID QR & rotates it cleanly
        self.login("shop@example.test", "shop-password")
        self.post(
            "/shop/account/shop-profile",
            shop_name="Central Scanner Hub",
            location="Main Quad",
            address="Room 101",
            contact_phone="9800001111",
            contact_email="shop@example.test",
            latitude="19.076000",
            longitude="72.877700",
            next="shop",
        )
        qr_page = self.client.get("/shop/qr")
        self.assertEqual(qr_page.status_code, 200)
        self.assertIn(b"Central Scanner Hub", qr_page.data)
        self.assertIn(b"Print shop QR poster", qr_page.data)
        dl_resp = self.client.get("/shop/qr/download")
        self.assertEqual(dl_resp.status_code, 200)
        self.assertIn("image/svg+xml", dl_resp.headers["Content-Type"])
        self.assertIn(b"<svg", dl_resp.data)
        with campusprint.app.app_context():
            shop1_id = campusprint.db().execute("SELECT id FROM shops WHERE owner_id=1").fetchone()["id"]
            old_shop_qr_id = campusprint.db().execute("SELECT qr_code_id FROM shops WHERE id=?", (shop1_id,)).fetchone()["qr_code_id"]
        old_shop_payload = f"CAMPUSPRINT:SHOP:v1:{old_shop_qr_id}"

        # Regenerate shop QR -> old QR invalidated immediately
        self.assertEqual(self.post("/shop/qr/regenerate").status_code, 200)
        with campusprint.app.app_context():
            new_shop_qr_id = campusprint.db().execute("SELECT qr_code_id FROM shops WHERE id=?", (shop1_id,)).fetchone()["qr_code_id"]
        self.assertNotEqual(old_shop_qr_id, new_shop_qr_id)
        new_shop_payload = f"CAMPUSPRINT:SHOP:v1:{new_shop_qr_id}"

        # 3. Student UI renders camera QR scanner & fallback upload; scans valid Shop QR, rejects rotated/malicious/payment QRs
        self.login("other@example.test", "other-password")
        stu_html = self.client.get("/student").data
        self.assertIn(b"Scan Shop QR", stu_html)
        self.assertIn(b"data-qr-file", stu_html)
        self.assertIn(b"html5-qrcode.min.js", stu_html)

        self.assertEqual(self.post("/student/qr/scan", qr_data=old_shop_payload).status_code, 400)
        self.assertEqual(self.post("/student/qr/scan", qr_data="https://evil.example/phish").status_code, 400)
        self.assertEqual(self.post("/student/qr/scan", qr_data="upi://pay?pa=fraud@upi&am=999").status_code, 400)
        self.assertEqual(self.post("/student/qr/scan", qr_data="razorpay_qr_fake_payment_123").status_code, 400)

        scan_shop_resp = self.post("/student/qr/scan", qr_data=new_shop_payload)
        self.assertEqual(scan_shop_resp.status_code, 200)
        shop_json = scan_shop_resp.get_json()
        self.assertEqual(shop_json["type"], "shop")
        self.assertEqual(shop_json["shop"]["name"], "Central Scanner Hub")
        self.assertEqual(shop_json["pricing"]["bw_rupees"], "2.00")
        self.assertTrue(len(shop_json["printers"]) >= 1)

        # Create a 2nd shop via Admin for wrong-shop QR isolation check
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin.qr@example.test", "ADMIN_PASSWORD": "AdminQrPass123!"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)
        self.login("admin.qr@example.test", "AdminQrPass123!")
        self.post("/admin/shopkeepers", name="Second QR Shop", email="shop2.qr@example.test", password="shop2-qr-password")

        # 4. UPI order: Shopkeeper scans Student Pickup QR (CAMPUSPRINT:PICKUP:v1:<token>), verifies, collects & invalidates all credentials
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        self.create_order(payment_method="UPI")
        self.create_order(payment_method="Cash")
        with campusprint.app.app_context():
            oids = [r[0] for r in campusprint.db().execute("SELECT id FROM orders ORDER BY id ASC").fetchall()]
        upi_oid_shop_scan, upi_oid_student_collect, cash_oid = oids

        for oid, ref in ((upi_oid_shop_scan, "CAM-QR-UPI-1"), (upi_oid_student_collect, "CAM-QR-UPI-2")):
            self.post(f"/orders/{oid}/payment", reference=ref)

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{upi_oid_shop_scan}/verify")
        self.post(f"/shop/{upi_oid_shop_scan}/next")
        with patch.object(campusprint.secrets, "randbelow", return_value=135790):
            self.post(f"/shop/{upi_oid_shop_scan}/next")  # Ready + PIN 135790

        self.post(f"/shop/{upi_oid_student_collect}/verify")
        self.post(f"/shop/{upi_oid_student_collect}/next")
        with patch.object(campusprint.secrets, "randbelow", return_value=246801):
            self.post(f"/shop/{upi_oid_student_collect}/next")  # Ready + PIN 246801

        self.post(f"/shop/{cash_oid}/accept-cash")
        self.post(f"/shop/{cash_oid}/next")
        with patch.object(campusprint.secrets, "randbelow", return_value=554433):
            self.post(f"/shop/{cash_oid}/next")  # Cash Ready unpaid

        # Unpaid Cash order cannot issue collection QR or confirm pickup
        self.assertEqual(self.post(f"/shop/{cash_oid}/collection-qr").status_code, 400)

        # Student issues Pickup QR for Order 1; verify SVG encodes prefixed CAMPUSPRINT:PICKUP:v1:<tok>
        self.login("other@example.test", "other-password")
        pickup_tok = "cam-qr-pickup-token-123456"
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=pickup_tok):
            gen_qr = self.post(f"/orders/{upi_oid_shop_scan}/pickup-token")
        self.assertEqual(gen_qr.status_code, 200)
        # Student cannot redeem their own pickup QR at shopkeeper endpoint
        self.assertEqual(self.post("/shop/pickup/scan-qr", qr_data=f"CAMPUSPRINT:PICKUP:v1:{pickup_tok}").status_code, 403)
        # Student cannot redeem Pickup QR or arbitrary QR at /student/qr/scan
        self.assertEqual(self.post("/student/qr/scan", qr_data=f"CAMPUSPRINT:PICKUP:v1:{pickup_tok}").status_code, 400)

        # Wrong shopkeeper rejected (403)
        self.login("shop2.qr@example.test", "shop2-qr-password")
        self.assertEqual(self.post("/shop/pickup/scan-qr", qr_data=f"CAMPUSPRINT:PICKUP:v1:{pickup_tok}").status_code, 403)

        # Assigned shopkeeper checks camera-denied & manual fallbacks on /shop/pickup; rejects malicious/payment/shop QRs
        self.login("shop@example.test", "shop-password")
        pk_page = self.client.get("/shop/pickup")
        self.assertIn(b"Scan Student QR", pk_page.data)
        self.assertIn(b"data-qr-file", pk_page.data)
        self.assertIn(b"pickup-pin-code", pk_page.data)
        self.assertEqual(self.post("/shop/pickup/scan-qr", qr_data="https://malicious.invalid").status_code, 400)
        self.assertEqual(self.post("/shop/pickup/scan-qr", qr_data="upi://pay?pa=bad@upi").status_code, 400)
        self.assertEqual(self.post("/shop/pickup/scan-qr", qr_data=new_shop_payload).status_code, 400)

        # Expired QR scan rejected (400)
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET pickup_token_expires_at=? WHERE id=?", (int(time.time()) - 5, upi_oid_shop_scan))
            campusprint.db().commit()
        self.assertEqual(self.post("/shop/pickup/scan-qr", qr_data=f"CAMPUSPRINT:PICKUP:v1:{pickup_tok}").status_code, 400)
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET pickup_token_expires_at=? WHERE id=?", (int(time.time()) + 600, upi_oid_shop_scan))
            campusprint.db().commit()

        # Valid Shopkeeper QR scan returns order details; Confirm Delivery marks Collected & invalidates QR + PIN
        scan_ok = self.post("/shop/pickup/scan-qr", qr_data=f"CAMPUSPRINT:PICKUP:v1:{pickup_tok}")
        self.assertEqual(scan_ok.status_code, 200)
        scan_json = scan_ok.get_json()
        self.assertEqual(scan_json["order_id"], upi_oid_shop_scan)
        self.assertEqual(scan_json["payment"], "Verified")
        self.assertTrue(scan_json["delivery_ready"])

        confirm_qr = self.post("/shop/pickup/confirm", code=f"CAMPUSPRINT:PICKUP:v1:{pickup_tok}")
        self.assertEqual(confirm_qr.status_code, 200)
        self.assertIn(b"Final payment receipt", confirm_qr.data)
        # Duplicate scan & old 6-digit PIN both blocked after collection
        self.assertEqual(self.post("/shop/pickup/scan-qr", qr_data=f"CAMPUSPRINT:PICKUP:v1:{pickup_tok}").status_code, 400)
        self.assertEqual(self.post("/shop/pickup/confirm", code=pickup_tok).status_code, 400)
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="135790").status_code, 400)

        # 5. Cash order QR scan enforcement: attach token on unpaid Cash order -> scan requires cash settlement -> block confirm until settled
        cash_tok = "cash-qr-scan-token-123456"
        with campusprint.app.app_context():
            campusprint.db().execute(
                "UPDATE orders SET pickup_token_hash=?, pickup_token_expires_at=? WHERE id=?",
                (campusprint.pickup_digest(cash_tok), int(time.time()) + 600, cash_oid),
            )
            campusprint.db().commit()
        cash_scan = self.post("/shop/pickup/scan-qr", qr_data=f"CAMPUSPRINT:PICKUP:v1:{cash_tok}").get_json()
        self.assertTrue(cash_scan["needs_cash_settlement"])
        self.assertFalse(cash_scan["delivery_ready"])
        self.assertEqual(self.post("/shop/pickup/confirm", code=f"CAMPUSPRINT:PICKUP:v1:{cash_tok}").status_code, 400)
        settled_qr = self.post(f"/shop/{cash_oid}/settle-cash", cash_received="10.00", return_to="pickup_qr", qr_token=cash_tok)
        self.assertEqual(settled_qr.status_code, 200)
        self.assertIn(b"Confirm Delivery", settled_qr.data)
        self.assertEqual(self.post("/shop/pickup/confirm", code=f"CAMPUSPRINT:PICKUP:v1:{cash_tok}").status_code, 200)
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="554433").status_code, 400)

        # 6. Shopkeeper issues authorized Order Collection QR (CAMPUSPRINT:COLLECT:v1:...) -> owning student scans & collects; unrelated student blocked (403)
        collect_tok = "collect-qr-authorized-123456"
        with patch.object(campusprint.secrets, "token_urlsafe", return_value=collect_tok):
            issued_collect = self.post(f"/shop/{upi_oid_student_collect}/collection-qr")
        self.assertEqual(issued_collect.status_code, 200)
        self.assertIn(b"Student confirmation QR ready", issued_collect.data)

        # Register another student -> must get 403 scanning someone else's collection QR
        self.post("/register", name="Wrong Student QR", email="wrong.qr@example.test", password="wrong-qr-password")
        self.login("wrong.qr@example.test", "wrong-qr-password")
        self.assertEqual(self.post("/student/qr/scan", qr_data=f"CAMPUSPRINT:COLLECT:v1:{collect_tok}").status_code, 403)

        # Owning student scans expired -> 400, then valid -> 200 Collected, receipt preserved, PDF cleaned, and 6-digit PIN invalidated
        self.login("other@example.test", "other-password")
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET collection_qr_expires_at=? WHERE id=?", (int(time.time()) - 5, upi_oid_student_collect))
            campusprint.db().commit()
        self.assertEqual(self.post("/student/qr/scan", qr_data=f"CAMPUSPRINT:COLLECT:v1:{collect_tok}").status_code, 400)
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE orders SET collection_qr_expires_at=? WHERE id=?", (int(time.time()) + 600, upi_oid_student_collect))
            campusprint.db().commit()
        collected_resp = self.post("/student/qr/scan", qr_data=f"CAMPUSPRINT:COLLECT:v1:{collect_tok}")
        self.assertEqual(collected_resp.status_code, 200)
        self.assertEqual(collected_resp.get_json()["type"], "collected")
        # Duplicate student collection QR scan rejected (400) & PIN invalidated
        self.assertEqual(self.post("/student/qr/scan", qr_data=f"CAMPUSPRINT:COLLECT:v1:{collect_tok}").status_code, 400)
        with campusprint.app.app_context():
            row2 = campusprint.db().execute("SELECT status, pickup_pin_hash, collection_qr_hash, files_deleted_at FROM orders WHERE id=?", (upi_oid_student_collect,)).fetchone()
            self.assertEqual(row2["status"], "Collected")
            self.assertIsNone(row2["pickup_pin_hash"])
            self.assertIsNone(row2["collection_qr_hash"])
            self.assertTrue(row2["files_deleted_at"])
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post("/shop/pickup/verify-code", pin_code="246801").status_code, 400)

    def test_searchable_addresses_geocoding_policy_and_synchronized_locations(self):
        campusprint._GEOCODE_CACHE.clear()
        campusprint._GEOCODE_LAST_TS = 0.0

        # 1. Verify Leaflet assets & PWA static allowlist + CSP tile policy
        for path, marker in (
            ("/static/vendor/leaflet/leaflet.js", b"divIcon"),
            ("/static/vendor/leaflet/leaflet.css", b"leaflet-container"),
            ("/static/nearby.js", b"AbortController"),
            ("/static/location_picker.js", b"AbortController"),
        ):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertIn(marker, r.data)
            r.close()
        sw_r = self.client.get("/sw.js")
        self.assertIn(b"/static/vendor/leaflet/leaflet.js", sw_r.data)
        self.assertIn(b"/static/vendor/leaflet/leaflet.css", sw_r.data)
        self.assertNotIn(b"'/api/locations/search'", sw_r.data)
        sw_r.close()

        # 2. Create two shops + inactive shop; test confirmation enforcement & cross-shop isolation
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin.geo@example.test", "ADMIN_PASSWORD": "AdminGeoPass123!"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)
        self.login("admin.geo@example.test", "AdminGeoPass123!")
        self.post("/admin/shopkeepers", name="North Gate Print", email="shop2.geo@example.test", password="shop2-geo-password")
        self.post("/admin/shopkeepers", name="Inactive Shop", email="shop3.geo@example.test", password="shop3-geo-password")
        with campusprint.app.app_context():
            shop3_id = campusprint.db().execute("SELECT id FROM shops WHERE owner_id=(SELECT id FROM users WHERE email='shop3.geo@example.test')").fetchone()["id"]
        self.post(f"/admin/shops/{shop3_id}/toggle")  # deactivate shop 3

        # Shop 1 updates location: confirmation required blocks unconfirmed submit (400), confirmed persists (200)
        self.login("shop@example.test", "shop-password")
        unconfirmed = self.post(
            "/shop/account/shop-profile",
            shop_name="Central Engineering Print",
            location="Main Block",
            address="Room 12, Main Campus Road, 400001",
            contact_phone="9800002222",
            contact_email="shop@example.test",
            latitude="19.076000",
            longitude="72.877700",
            location_confirmation_required="1",
            next="shop",
        )
        self.assertEqual(unconfirmed.status_code, 400)
        self.assertIn(b"Confirm the shop address", unconfirmed.data)

        confirmed = self.post(
            "/shop/account/shop-profile",
            shop_name="Central Engineering Print",
            location="Main Block",
            address="Room 12, Main Campus Road, 400001",
            contact_phone="9800002222",
            contact_email="shop@example.test",
            latitude="19.076000",
            longitude="72.877700",
            location_confirmation_required="1",
            confirm_location="1",
            next="shop",
        )
        self.assertEqual(confirmed.status_code, 200)
        with campusprint.app.app_context():
            s1 = campusprint.db().execute("SELECT id, name, address, latitude, longitude FROM shops WHERE owner_id=1").fetchone()
            self.assertEqual(s1["name"], "Central Engineering Print")
            self.assertEqual(s1["address"], "Room 12, Main Campus Road, 400001")
            self.assertAlmostEqual(s1["latitude"], 19.076)
            self.assertAlmostEqual(s1["longitude"], 72.8777)

        # Shop 2 configures a second active shop farther north
        self.login("shop2.geo@example.test", "shop2-geo-password")
        self.post(
            "/shop/account/shop-profile",
            shop_name="North Gate Print",
            location="Hostel Circle",
            address="Gate 4, North Avenue, 400002",
            contact_phone="9800003333",
            contact_email="shop2.geo@example.test",
            latitude="19.092000",
            longitude="72.888000",
            location_confirmation_required="1",
            confirm_location="1",
            next="shop",
        )

        # Student cannot modify shop location
        self.login("other@example.test", "other-password")
        self.assertEqual(
            self.post("/shop/account/shop-profile", shop_name="Hack", latitude="0", longitude="0").status_code,
            403,
        )

        # 3. Verify student & shop dashboards include Leaflet, search bar, attribution & confirmation controls
        stu_page = self.client.get("/student")
        self.assertEqual(stu_page.status_code, 200)
        self.assertIn(b"Use My Current Location", stu_page.data)
        self.assertIn(b"student-location-search", stu_page.data)
        self.assertIn(b"nearby-leaflet-map", stu_page.data)
        self.assertIn(b"tile.openstreetmap.org", stu_page.headers.get("Content-Security-Policy", "").encode())

        # 4. Registered shop DB autocomplete works immediately and excludes inactive shops
        auto_shops = self.client.get("/api/locations/shops?q=North")
        self.assertEqual(auto_shops.status_code, 200)
        shops_found = auto_shops.get_json()["shops"]
        self.assertEqual([s["name"] for s in shops_found], ["North Gate Print"])
        self.assertEqual(self.client.get("/api/locations/shops?q=Inactive").get_json()["shops"], [])

        # 5. Nominatim policy enforcement: autocomplete MUST NOT trigger upstream external calls even if GEOCODING_ALLOW_AUTOCOMPLETE=1
        http_calls = []

        def fake_geocode(url, headers=None):
            http_calls.append((url, headers or {}))
            if "/reverse" in url:
                return {
                    "display_name": "Gate 4, North Avenue, Mumbai 400002",
                    "address": {"suburb": "North Campus", "postcode": "400002"},
                }
            if "emptyquery" in url:
                return []
            return [
                {
                    "lat": "19.091900",
                    "lon": "72.888100",
                    "display_name": "North Hostel Landmark, 400002",
                    "address": {"suburb": "Hostel Zone", "postcode": "400002"},
                }
            ]

        with patch.dict(
            os.environ,
            {
                "GEOCODING_PROVIDER": "nominatim",
                "GEOCODING_ALLOW_AUTOCOMPLETE": "1",
                "GEOCODING_USER_AGENT": "CampusPrintTest/1.0",
                "GEOCODING_CONTACT_EMAIL": "ops@campusprint.local",
                "GEOCODING_MIN_INTERVAL_MS": "0",
            },
            clear=False,
        ):
            with patch.object(campusprint, "geocode_http_json", side_effect=fake_geocode):
                # Short query rejected cleanly
                self.assertEqual(self.client.get("/api/locations/search?q=a").status_code, 400)
                # Nominatim autocomplete returns DB shops only, zero external requests
                nom_auto = self.client.get("/api/locations/search?q=North&mode=autocomplete")
                self.assertEqual(nom_auto.status_code, 200)
                self.assertFalse(nom_auto.get_json()["external_autocomplete"])
                self.assertEqual(nom_auto.get_json()["places"], [])
                self.assertEqual(len(http_calls), 0)

                # Explicit search calls Nominatim once, sends User-Agent without student PII, and caches identical repeat
                exp1 = self.client.get("/api/locations/search?q=North%20Hostel&mode=explicit")
                self.assertEqual(exp1.status_code, 200)
                data1 = exp1.get_json()
                self.assertEqual(len(data1["places"]), 1)
                self.assertAlmostEqual(data1["places"][0]["lat"], 19.0919)
                self.assertEqual(len(http_calls), 1)
                req_url, req_hdrs = http_calls[0]
                self.assertIn("CampusPrintTest/1.0", req_hdrs.get("User-Agent", ""))
                self.assertNotIn("other@example.test", req_url)
                self.assertNotIn("Other", req_url)

                exp2 = self.client.get("/api/locations/search?q=North%20Hostel&mode=explicit")
                self.assertEqual(exp2.status_code, 200)
                self.assertEqual(len(http_calls), 1)  # served from cache

                # Empty upstream search returns clean 200 with places=[]
                empty_res = self.client.get("/api/locations/search?q=emptyquery&mode=explicit")
                self.assertEqual(empty_res.status_code, 200)
                self.assertEqual(empty_res.get_json()["places"], [])

                # Configurable autocomplete provider (photon) permits external autocomplete cleanly
                with patch.dict(os.environ, {"GEOCODING_PROVIDER": "photon", "GEOCODING_ALLOW_AUTOCOMPLETE": "1"}, clear=False):
                    with patch.object(
                        campusprint,
                        "geocode_http_json",
                        return_value={
                            "features": [
                                {"geometry": {"coordinates": [72.8881, 19.0919]}, "properties": {"name": "Library", "city": "Mumbai", "postcode": "400002"}}
                            ]
                        },
                    ):
                        ph_res = self.client.get("/api/locations/search?q=Library&mode=autocomplete")
                        self.assertEqual(ph_res.status_code, 200)
                        self.assertTrue(ph_res.get_json()["external_autocomplete"])
                        self.assertEqual(len(ph_res.get_json()["places"]), 1)

                # Reverse geocoding returns address and validates coordinates; never stores student location
                rev_bad = self.client.get("/api/locations/reverse?lat=999&lng=72.8")
                self.assertEqual(rev_bad.status_code, 400)
                rev_ok = self.client.get("/api/locations/reverse?lat=19.092000&lng=72.888000")
                self.assertEqual(rev_ok.status_code, 200)
                self.assertIn("Gate 4", rev_ok.get_json()["address"])

            # Upstream failure degrades gracefully to 503 while still returning DB shop matches
            with patch.object(campusprint, "geocode_http_json", side_effect=campusprint.GeocodingError("Nominatim timeout")):
                fail_search = self.client.get("/api/locations/search?q=North&mode=explicit")
                self.assertEqual(fail_search.status_code, 503)
                fail_json = fail_search.get_json()
                self.assertTrue(fail_json["geocoder_unavailable"])
                self.assertEqual(len(fail_json["shops"]), 1)
                fail_rev = self.client.get("/api/locations/reverse?lat=19.0800&lng=72.8800")
                self.assertEqual(fail_rev.status_code, 503)

        # 6. Moving student reference marker recalculates distances cleanly, preserves ordering without permission
        cmp_north = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", sort_by="nearest", student_lat="19.0919", student_lng="72.8881").get_json()
        self.assertEqual(cmp_north["eligible"][0]["shop_name"], "North Gate Print")
        cmp_central = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", sort_by="nearest", student_lat="19.0761", student_lng="72.8778").get_json()
        self.assertEqual(cmp_central["eligible"][0]["shop_name"], "Central Engineering Print")
        cmp_denied = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", sort_by="best").get_json()
        self.assertFalse(cmp_denied["location_used"])
        self.assertGreaterEqual(len(cmp_denied["eligible"]), 2)

    def test_web_push_subscriptions_privacy_lifecycle_and_delivery(self):
        # 1. Verify SW push + notificationclick handlers, version v13, & print3d.js allowlisted
        sw_resp = self.client.get("/sw.js")
        sw_js = sw_resp.data.decode("utf-8")
        sw_resp.close()
        self.assertIn("campusprint-static-v13", sw_js)
        self.assertIn("/static/print3d.js", sw_js)
        self.assertNotIn("/static/pickup.js", sw_js)
        self.assertIn("addEventListener('push'", sw_js)
        self.assertIn("addEventListener('notificationclick'", sw_js)
        self.assertIn("rawUrl.startsWith('/') && !rawUrl.startsWith('//')", sw_js)

        notif_js_resp = self.client.get("/static/notifications.js")
        notif_js = notif_js_resp.data.decode("utf-8")
        notif_js_resp.close()
        self.assertIn("lock_screen_body", notif_js)
        self.assertIn("/notifications/push/subscribe", notif_js)
        self.assertIn("/notifications/push/unsubscribe", notif_js)

        # Anonymous requests blocked from push config & subscription routes
        self.assertEqual(self.client.get("/notifications/push-config", follow_redirects=False).status_code, 302)
        self.client.get("/login")
        with self.client.session_transaction() as sess:
            anon_csrf = sess["csrf"]
        self.assertEqual(self.client.post("/notifications/push/subscribe", data={"csrf": anon_csrf, "endpoint": "https://push.example/sub1", "p256dh": "B" * 32, "auth": "A" * 16}, follow_redirects=False).status_code, 302)

        # 2. Student push config never exposes VAPID_PRIVATE_KEY; validation rejects non-HTTPS / localhost endpoints
        self.login("other@example.test", "other-password")
        notif_page = self.client.get("/notifications")
        self.assertEqual(notif_page.status_code, 200)
        self.assertIn(b"enable-browser-notifications", notif_page.data)
        self.assertIn(b"disable-push-notifications", notif_page.data)

        with patch.dict(
            os.environ,
            {"VAPID_PUBLIC_KEY": "BPublicTestVapidKey123", "VAPID_PRIVATE_KEY": "SUPER_PRIVATE_VAPID_SECRET", "VAPID_SUBJECT": "mailto:push@campus.local"},
            clear=False,
        ):
            cfg_resp = self.client.get("/notifications/push-config")
            self.assertEqual(cfg_resp.status_code, 200)
            cfg = cfg_resp.get_json()
            self.assertTrue(cfg["enabled"])
            self.assertEqual(cfg["public_key"], "BPublicTestVapidKey123")
            self.assertNotIn("SUPER_PRIVATE_VAPID_SECRET", cfg_resp.data.decode("utf-8"))

            self.assertEqual(self.post("/notifications/push/subscribe", endpoint="http://insecure.example/sub", p256dh="B" * 32, auth="A" * 16).status_code, 400)
            self.assertEqual(self.post("/notifications/push/subscribe", endpoint="https://localhost/sub", p256dh="B" * 32, auth="A" * 16).status_code, 400)
            self.assertEqual(self.post("/notifications/push/subscribe", endpoint="https://push.example/s1", p256dh="bad", auth="A" * 16).status_code, 400)

            sub_ok = self.post("/notifications/push/subscribe", endpoint="https://fcm.googleapis.com/fcm/send/student-sub-1", p256dh="B" * 40, auth="A" * 20)
            self.assertEqual(sub_ok.status_code, 200)
            self.assertEqual(self.client.get("/notifications/push-config").get_json()["active_subscriptions"], 1)

            # Register a 2nd expired endpoint for expired subscription pruning check
            self.post("/notifications/push/subscribe", endpoint="https://fcm.googleapis.com/fcm/send/expired-sub-2", p256dh="C" * 40, auth="D" * 20)
            with campusprint.app.app_context():
                self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id=2 AND is_active=1").fetchone()[0], 2)

            # 3. Full UPI order lifecycle triggers mocked Web Push for all 5 stages WITHOUT leaking secret PDF name, payment ref, or 6-digit PIN
            sent_pushes = []

            def fake_send_push(sub_row, payload_json, cfg_dict):
                if "expired-sub-2" in sub_row["endpoint"]:
                    raise campusprint.PushSubscriptionExpired("410 Gone")
                sent_pushes.append((sub_row["endpoint"], json.loads(payload_json)))
                return True

            with patch.object(campusprint, "send_web_push_message", side_effect=fake_send_push):
                self.create_order(payment_method="UPI")
                with campusprint.app.app_context():
                    oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
                self.post(f"/orders/{oid}/payment", reference="PRIVACY-SECRET-REF-99")

                self.login("shop@example.test", "shop-password")
                self.post(f"/shop/{oid}/verify")  # payment-verified + order-accepted (expired-sub-2 pruned here!)
                self.post(f"/shop/{oid}/next")    # printing-started
                with patch.object(campusprint.secrets, "randbelow", return_value=70912):
                    self.post(f"/shop/{oid}/next")  # documents-ready (PIN '070912' generated)
                with campusprint.app.app_context():
                    # Expired subscription was cleaned up automatically; active sub remains
                    self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id=2").fetchone()[0], 1)

                self.post("/shop/pickup/confirm-code", pin_code="070912", order_id=str(oid))  # order-collected

            tags = [p[1]["tag"] for p in sent_pushes]
            self.assertIn(f"payment-verified:{oid}", tags)
            self.assertIn(f"order-accepted:{oid}", tags)
            self.assertIn(f"printing-started:{oid}", tags)
            self.assertIn(f"documents-ready:{oid}", tags)
            self.assertIn(f"order-collected:{oid}", tags)
            # Duplicate notifications / dispatches avoided
            self.assertEqual(len(tags), len(set(tags)))

            # Verify ZERO 6-digit PIN, filename, or UPI ref in ALL lock-screen push payloads & click URLs stay authorized relative paths
            for _, payload in sent_pushes:
                raw_payload = json.dumps(payload)
                self.assertNotIn("070912", raw_payload)
                self.assertNotIn("lecture-notes.pdf", raw_payload)
                self.assertNotIn("PRIVACY-SECRET-REF-99", raw_payload)
                self.assertTrue(payload["url"].startswith("/"))
            ready_push = next(p[1] for p in sent_pushes if p[1]["tag"] == f"documents-ready:{oid}")
            self.assertEqual(ready_push["url"], f"/orders/{oid}/pickup")

            # Authenticated student STILL sees exact 6-digit code in /notifications & /notifications/status lock_screen_body stays safe
            self.login("other@example.test", "other-password")
            self.assertIn(b"070912", self.client.get("/notifications").data)
            st = self.client.get("/notifications/status").get_json()
            for item in st["notifications"]:
                self.assertNotIn("070912", item["lock_screen_body"])
                self.assertNotIn("lecture-notes.pdf", item["lock_screen_body"])

            # 4. Logout deactivates device subscription (stays deactivated until re-subscribed); suspension deletes subscription
            self.post("/logout")
            with campusprint.app.app_context():
                self.assertEqual(campusprint.db().execute("SELECT is_active FROM push_subscriptions WHERE user_id=2").fetchone()["is_active"], 0)

            self.login("other@example.test", "other-password")
            self.post("/notifications/push/subscribe", endpoint="https://fcm.googleapis.com/fcm/send/student-sub-1", p256dh="B" * 40, auth="A" * 20)
            runner = campusprint.app.test_cli_runner()
            with patch.dict(os.environ, {"ADMIN_EMAIL": "admin.push@example.test", "ADMIN_PASSWORD": "AdminPushPass123!"}, clear=False):
                self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)
            self.login("admin.push@example.test", "AdminPushPass123!")
            self.post("/admin/users/2/status", action="suspend", reason="Policy check")
            with campusprint.app.app_context():
                self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id=2").fetchone()[0], 0)

        # 5. When VAPID keys are unconfigured, persistent in-app notifications still function normally
        with patch.dict(os.environ, {"VAPID_PUBLIC_KEY": "", "VAPID_PRIVATE_KEY": "", "VAPID_SUBJECT": ""}, clear=False):
            self.login("admin.push@example.test", "AdminPushPass123!")
            self.post("/admin/users/2/status", action="activate")
            self.login("other@example.test", "other-password")
            self.assertFalse(self.client.get("/notifications/push-config").get_json()["enabled"])
            self.create_order(payment_method="Cash")
            with campusprint.app.app_context():
                cash_oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
            self.login("shop@example.test", "shop-password")
            self.post(f"/shop/{cash_oid}/accept-cash")
            self.login("other@example.test", "other-password")
            self.assertIn(f"Cash at Pickup order #{cash_oid} has been accepted".encode(), self.client.get("/notifications").data)

    def test_audit_pdf_encryption_corruption_unprintable_printer_and_printing_refund_recovery(self):
        # 1. Encrypted & corrupted PDFs are rejected before saving files
        self.login("other@example.test", "other-password")
        enc_writer = PdfWriter()
        enc_writer.add_blank_page(612, 792)
        enc_writer.encrypt("secret", algorithm="RC4-128")
        enc_buf = io.BytesIO()
        enc_writer.write(enc_buf)
        enc_buf.seek(0)
        enc_resp = self.post("/orders", pdf=(enc_buf, "locked.pdf"), copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none")
        self.assertEqual(enc_resp.status_code, 400)
        self.assertIn(b"Encrypted PDFs are not supported", enc_resp.data)

        corrupt_resp = self.post("/orders", pdf=(io.BytesIO(b"%PDF-1.4\n%%corrupted-garbage-not-a-pdf"), "broken.pdf"), copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none")
        self.assertEqual(corrupt_resp.status_code, 400)
        self.assertEqual(list(self.upload_dir.glob("*.pdf")), [])

        # 2. Authoritative pricing regression checks at ₹2/page on a 7-page PDF (including duplex)
        def quote_for(**kwargs):
            with self.client as client:
                client.get("/login")
                with client.session_transaction() as sess:
                    csrf = sess["csrf"]
                payload = {
                    "csrf": csrf,
                    "pdfs": (make_pdf(7), "seven.pdf"),
                    "copies": "1",
                    "mode": "bw",
                    "paper_size": "A4",
                    "sidedness": "single",
                    "binding": "none",
                    "page_modes": "all",
                    "first_n_pages": "",
                    "page_ranges": "",
                    **kwargs,
                }
                return client.post("/orders/quote", data=payload)

        q1 = quote_for(page_modes="first_n", first_n_pages="3", copies="1")
        self.assertEqual(q1.get_json()["total_paise"], 600)
        q2 = quote_for(page_modes="first_n", first_n_pages="3", copies="2")
        self.assertEqual(q2.get_json()["total_paise"], 1200)
        q3 = quote_for(page_modes="custom", page_ranges="3", copies="1")
        self.assertEqual(q3.get_json()["total_paise"], 200)
        q4 = quote_for(page_modes="all", copies="1")
        self.assertEqual(q4.get_json()["total_paise"], 1400)
        q_dup = quote_for(page_modes="first_n", first_n_pages="3", copies="1", sidedness="double")
        self.assertEqual(q_dup.get_json()["total_paise"], 600)
        self.assertEqual(q_dup.get_json()["sheets_saved"], 1)

        # 3. Auto printer-capability check rejects unprintable options even when printer_id is omitted
        with campusprint.app.app_context():
            campusprint.ensure_default_printer(1)
            campusprint.db().execute("UPDATE printers SET supports_color=0, supports_a3=0, supports_duplex=0 WHERE shop_id=1")
            campusprint.db().commit()
        unprintable = self.post("/orders", pdf=(make_pdf(2), "color.pdf"), copies="1", mode="color", paper_size="A4", sidedness="single", binding="none")
        self.assertEqual(unprintable.status_code, 400)
        self.assertIn(b"does not have an active printer supporting", unprintable.data)
        self.assertEqual(list(self.upload_dir.glob("*.pdf")), [])

        # Re-enable printer, verify full refund while actively Printing recovers printer & print_queue
        with campusprint.app.app_context():
            campusprint.db().execute("UPDATE printers SET supports_color=1 WHERE shop_id=1")
            campusprint.db().commit()
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_rec", "RAZORPAY_KEY_SECRET": "rec_secret"}, clear=False):
            self.create_order(payment_method="UPI")
            with campusprint.app.app_context():
                oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
            with patch.object(campusprint, "razorpay_request", return_value={"id": "order_rec_1", "amount": 800, "currency": "INR"}):
                self.assertEqual(self.post(f"/orders/{oid}/gateway/order").status_code, 200)
            sig = hmac.new(b"rec_secret", b"order_rec_1|pay_rec_1", hashlib.sha256).hexdigest()
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_rec_1", "order_id": "order_rec_1", "amount": 800, "currency": "INR", "status": "captured", "captured": True, "livemode": False, "method": "upi"}):
                self.assertEqual(self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_rec_1", razorpay_payment_id="pay_rec_1", razorpay_signature=sig).status_code, 200)

            self.login("shop@example.test", "shop-password")
            self.post(f"/shop/{oid}/next")  # Queued -> Printing (printer becomes busy)
            with campusprint.app.app_context():
                p_busy = campusprint.db().execute("SELECT status FROM printers WHERE shop_id=1 ORDER BY id ASC LIMIT 1").fetchone()["status"]
                self.assertEqual(p_busy, "busy")
            with patch.object(campusprint, "razorpay_request", return_value={"id": "rfnd_rec_1", "payment_id": "pay_rec_1", "amount": 800, "status": "processed"}):
                rf = self.post(f"/shop/{oid}/refund", refund_reason="Cancelled mid-print")
                self.assertEqual(rf.status_code, 200)
            with campusprint.app.app_context():
                db = campusprint.db()
                ord_after = db.execute("SELECT status, payment FROM orders WHERE id=?", (oid,)).fetchone()
                self.assertEqual((ord_after["status"], ord_after["payment"]), ("Cancelled", "Refunded"))
                self.assertIsNone(db.execute("SELECT 1 FROM print_queue WHERE order_id=?", (oid,)).fetchone())
                p_after = db.execute("SELECT status FROM printers WHERE shop_id=1 ORDER BY id ASC LIMIT 1").fetchone()["status"]
                self.assertEqual(p_after, "available")

    def test_audit_gateway_mode_isolation_atomic_webhook_and_test_live_analytics(self):
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="UPI")
        with campusprint.app.app_context():
            oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]

        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_iso", "RAZORPAY_KEY_SECRET": "test_sec_1", "RAZORPAY_WEBHOOK_SECRET": "wh_sec_1"}, clear=False):
            with patch.object(campusprint, "razorpay_request", return_value={"id": "order_iso_1", "amount": 800, "currency": "INR"}):
                self.assertEqual(self.post(f"/orders/{oid}/gateway/order").status_code, 200)

        # Cross-mode checkout verification rejected when server flips to live keys
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_live_iso", "RAZORPAY_KEY_SECRET": "live_sec_1"}, clear=False):
            sig_live = hmac.new(b"live_sec_1", b"order_iso_1|pay_iso_1", hashlib.sha256).hexdigest()
            mismatch = self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_iso_1", razorpay_payment_id="pay_iso_1", razorpay_signature=sig_live)
            self.assertEqual(mismatch.status_code, 400)

        # Capture cleanly in Test Mode & check analytics Test vs Live separation
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_iso", "RAZORPAY_KEY_SECRET": "test_sec_1", "RAZORPAY_WEBHOOK_SECRET": "wh_sec_1"}, clear=False):
            sig_test = hmac.new(b"test_sec_1", b"order_iso_1|pay_iso_1", hashlib.sha256).hexdigest()
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_iso_1", "order_id": "order_iso_1", "amount": 800, "currency": "INR", "status": "captured", "captured": True, "livemode": False, "method": "upi"}):
                self.assertEqual(self.post(f"/orders/{oid}/gateway/verify", razorpay_order_id="order_iso_1", razorpay_payment_id="pay_iso_1", razorpay_signature=sig_test).status_code, 200)

            # Duplicate refund.processed webhook with identical X-Razorpay-Event-Id creates exactly 1 audit event
            wh_body = json.dumps({"event": "refund.processed", "payload": {"refund": {"entity": {"id": "rfnd_wh_1", "payment_id": "pay_iso_1", "amount": 800}}}}).encode("utf-8")
            wh_sig = hmac.new(b"wh_sec_1", wh_body, hashlib.sha256).hexdigest()
            wh1 = self.client.post("/webhooks/razorpay", data=wh_body, headers={"X-Razorpay-Signature": wh_sig, "X-Razorpay-Event-Id": "evt_atomic_1"}, content_type="application/json")
            wh2 = self.client.post("/webhooks/razorpay", data=wh_body, headers={"X-Razorpay-Signature": wh_sig, "X-Razorpay-Event-Id": "evt_atomic_1"}, content_type="application/json")
            self.assertEqual(wh1.status_code, 200)
            self.assertEqual(wh2.get_json()["status"], "duplicate_ignored")
            with campusprint.app.app_context():
                cnt = campusprint.db().execute("SELECT COUNT(*) FROM order_audit_logs WHERE order_id=? AND event_type='gateway_refund_processed'", (oid,)).fetchone()[0]
                self.assertEqual(cnt, 1)

        # Shop dashboard separates Test Mode vs Live revenue and blocks live-mode refund of test transaction
        self.login("shop@example.test", "shop-password")
        shop_page = self.client.get("/shop")
        self.assertIn(b"Test Mode: \xe2\x82\xb98.00 / Live: \xe2\x82\xb90.00", shop_page.data)
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_live_iso", "RAZORPAY_KEY_SECRET": "live_sec_1"}, clear=False):
            cross_rf = self.post(f"/shop/{oid}/refund")
            self.assertEqual(cross_rf.status_code, 400)
            self.assertIn(b"order payment mode does not match", cross_rf.data)

    def test_audit_full_end_to_end_online_and_cash_with_simultaneous_orders_and_admin_monitoring(self):
        # Bootstrap Admin + 2nd Student + configure 2 compatible printers at Shop #1
        runner = campusprint.app.test_cli_runner()
        with patch.dict(os.environ, {"ADMIN_EMAIL": "admin.e2e@example.test", "ADMIN_PASSWORD": "AdminE2EPass123!"}, clear=False):
            self.assertEqual(runner.invoke(args=["bootstrap-admin"]).exit_code, 0)
        self.post("/register", name="Second Student", email="student2@example.test", password="student2-password")

        self.login("shop@example.test", "shop-password")
        self.post("/shop/printers", name="Secondary LaserJet", supports_bw="1", supports_color="1", supports_a4="1", supports_a3="1", supports_duplex="1", bw_ppm="40", color_ppm="20", status="available")
        with campusprint.app.app_context():
            pids = [r["id"] for r in campusprint.db().execute("SELECT id FROM printers WHERE shop_id=1 AND is_active=1 ORDER BY id ASC").fetchall()]
            p1, p2 = pids[0], pids[1]

        # WORKFLOW 1: ONLINE RAZORPAY TEST MODE END-TO-END
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_e2e", "RAZORPAY_KEY_SECRET": "e2e_secret"}, clear=False):
            self.login("other@example.test", "other-password")
            cmp_res = self.post("/orders/compare", sample_pages="4", copies="1", mode="bw", paper_size="A4", sidedness="double", binding="none", sort_by="best")
            self.assertEqual(cmp_res.status_code, 200)
            self.assertGreaterEqual(len(cmp_res.get_json()["eligible"]), 2)

            self.create_order(payment_method="UPI", printer_id=str(p1), copies="1", pdf=(make_pdf(4), "online.pdf"))
            with campusprint.app.app_context():
                upi_oid = campusprint.db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()["id"]
            with patch.object(campusprint, "razorpay_request", return_value={"id": "order_e2e_1", "amount": 800, "currency": "INR"}):
                gw_ord = self.post(f"/orders/{upi_oid}/gateway/order")
                self.assertEqual(gw_ord.get_json()["amount"], 800)
            sig = hmac.new(b"e2e_secret", b"order_e2e_1|pay_e2e_1", hashlib.sha256).hexdigest()
            with patch.object(campusprint, "razorpay_request", return_value={"id": "pay_e2e_1", "order_id": "order_e2e_1", "amount": 800, "currency": "INR", "status": "captured", "captured": True, "livemode": False, "method": "upi"}):
                self.assertEqual(self.post(f"/orders/{upi_oid}/gateway/verify", razorpay_order_id="order_e2e_1", razorpay_payment_id="pay_e2e_1", razorpay_signature=sig).status_code, 200)

            self.login("shop@example.test", "shop-password")
            self.post(f"/shop/{upi_oid}/next")  # Printing
            with patch.object(campusprint.secrets, "randbelow", return_value=4219):
                self.post(f"/shop/{upi_oid}/next")  # Ready + PIN 004219

            # Student sees QR + 6-digit PIN and CANNOT self-collect
            self.login("other@example.test", "other-password")
            qr_resp = self.post(f"/orders/{upi_oid}/pickup-token", next="detail")
            self.assertEqual(qr_resp.status_code, 200)
            self.assertIn(b"004219", self.client.get("/notifications").data)
            self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="004219", order_id=str(upi_oid)).status_code, 403)

            # Extract raw pickup QR token returned on generation to verify QR vs PIN cross-redemption guard
            pickup_html = qr_resp.data.decode("utf-8")
            import re
            tok_match = re.search(r"Manual QR token: <code>([^<]+)</code>", pickup_html)
            self.assertIsNotNone(tok_match)
            qr_tok = tok_match.group(1)

            self.login("shop@example.test", "shop-password")
            self.assertEqual(self.post("/shop/pickup/verify-code", pin_code=qr_tok[:6]).status_code, 400)
            self.assertEqual(self.post("/shop/pickup/lookup", code="004219").status_code, 400)
            done_upi = self.post("/shop/pickup/confirm", code=qr_tok)
            self.assertEqual(done_upi.status_code, 200)
            self.assertIn(b"Pickup complete. Final payment receipt", done_upi.data)
            self.assertIn(b"8.00", done_upi.data)

        # WORKFLOW 2: SIMULTANEOUS CASH ORDERS + LEADING-ZERO PIN + INSUFFICIENT CASH GUARD
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash", printer_id=str(p1), copies="1", pdf=(make_pdf(2), "cash1.pdf"))  # ₹4
        self.login("student2@example.test", "student2-password")
        self.create_order(payment_method="Cash", printer_id=str(p2), copies="1", pdf=(make_pdf(3), "cash2.pdf"))  # ₹6
        with campusprint.app.app_context():
            c_rows = campusprint.db().execute("SELECT id FROM orders WHERE payment_method='Cash' ORDER BY id ASC").fetchall()
            cash1_oid, cash2_oid = c_rows[0]["id"], c_rows[1]["id"]

        self.login("shop@example.test", "shop-password")
        self.post(f"/shop/{cash1_oid}/accept-cash")
        self.post(f"/shop/{cash2_oid}/accept-cash")
        self.post(f"/shop/{cash1_oid}/next")  # Printing on p1
        with patch.object(campusprint.secrets, "randbelow", return_value=7):
            self.post(f"/shop/{cash1_oid}/next")  # Ready with PIN 000007

        # Insufficient cash rejected; exact/tendered cash calculates ₹16.00 change for ₹4 order; PIN confirms delivery
        self.assertEqual(self.post(f"/shop/{cash1_oid}/settle-cash", cash_received="2.00", return_to="pickup_pin", pin_code="000007").status_code, 400)
        self.assertEqual(self.post("/shop/pickup/confirm-code", pin_code="000007", order_id=str(cash1_oid)).status_code, 400)
        settled = self.post(f"/shop/{cash1_oid}/settle-cash", cash_received="20.00", return_to="pickup_pin", pin_code="000007")
        self.assertIn(b"Change returned: \xe2\x82\xb916.00", settled.data)
        done_cash = self.post("/shop/pickup/confirm-code", pin_code="000007", order_id=str(cash1_oid))
        self.assertIn(b"Final payment receipt", done_cash.data)

        # WORKFLOW 3: ADMIN MONITORING WITHOUT PRIVATE PDF/RECEIPT ACCESS
        self.login("admin.e2e@example.test", "AdminE2EPass123!")
        adm = self.client.get("/admin")
        self.assertEqual(adm.status_code, 200)
        self.assertIn(b"12.00", adm.data)  # ₹8 UPI + ₹4 Cash collected (unpaid cash2 excluded)
        self.assertIn(b"Test Mode: \xe2\x82\xb98.00 / Live: \xe2\x82\xb94.00", adm.data)
        self.assertEqual(self.client.get("/admin/platform").status_code, 200)
        self.assertEqual(self.client.get(f"/shop/{cash1_oid}/pdf").status_code, 403)
        self.assertEqual(self.client.get(f"/orders/{cash1_oid}/receipt").status_code, 403)

    def test_tactile_3d_print_preview_stage_and_sw_asset(self):
        # Landing page includes interactive 3D physical sheet preview stage without inline script violations
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(b'data-print3d-stage="demo"', home.data)
        self.assertIn(b'data-print3d-flip', home.data)
        self.assertIn(b"/static/print3d.js", home.data)
        js_resp = self.client.get("/static/print3d.js")
        self.assertEqual(js_resp.status_code, 200)
        self.assertIn(b"data-print3d-stage", js_resp.data)
        js_resp.close()

        # Student print desk includes live order-synced 3D stage
        self.login("other@example.test", "other-password")
        stu = self.client.get("/student")
        self.assertEqual(stu.status_code, 200)
        self.assertIn(b'data-print3d-stage="order"', stu.data)
        self.assertIn(b'data-print3d-spec', stu.data)

    def test_saas_design_system_theme_timeline_and_dialog_shell(self):
        # Verify Figma-aligned CSS tokens, theme support, bottom nav, dialog, and timeline styles
        css_resp = self.client.get("/static/style.css")
        self.assertEqual(css_resp.status_code, 200)
        css_text = css_resp.data.decode("utf-8")
        css_resp.close()
        for token in ("--brand: #4f46e5;", 'html[data-theme="dark"]', ".mobile-bottom-nav", ".order-timeline", ".cp-dialog"):
            self.assertIn(token, css_text)

        confirm_resp = self.client.get("/static/confirm.js")
        self.assertEqual(confirm_resp.status_code, 200)
        confirm_js = confirm_resp.data.decode("utf-8")
        confirm_resp.close()
        self.assertIn("cp-confirm-dialog", confirm_js)
        self.assertIn("pwd-toggle-btn", confirm_js)
        self.assertIn("cp-theme", confirm_js)

        # Public landing includes theme toggle & accessible confirm dialog without CSP violations
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        home_html = home.data.decode("utf-8")
        self.assertIn('id="theme-toggle-btn"', home_html)
        self.assertIn('id="cp-confirm-dialog"', home_html)
        self.assertNotIn("onclick=", home_html.lower())

        # Authenticated student receives bottom nav, 6-step workflow stepper, and visual order timeline
        self.login("other@example.test", "other-password")
        self.create_order(payment_method="Cash")
        stu = self.client.get("/student")
        self.assertEqual(stu.status_code, 200)
        stu_html = stu.data.decode("utf-8")
        self.assertIn('class="mobile-bottom-nav no-print"', stu_html)
        self.assertIn('data-flow-step="6"', stu_html)
        self.assertIn('data-order-timeline', stu_html)
        self.assertNotIn("onclick=", stu_html.lower())

    def test_postgres_sql_translator_and_versioned_migrations(self):
        import db_backend

        # Preserve '?' inside string literals while converting bind placeholders outside quotes
        sql_lit, ret_id = db_backend.translate_sql_for_postgres(
            "SELECT * FROM users WHERE note='why?' AND id=?"
        )
        self.assertEqual(sql_lit, "SELECT * FROM users WHERE note='why?' AND id=%s")
        self.assertFalse(ret_id)

        sql_ins, ret_ins = db_backend.translate_sql_for_postgres(
            "INSERT INTO orders(user_id,status,created) VALUES(?,?,CURRENT_TIMESTAMP)"
        )
        self.assertIn("TO_CHAR(NOW() AT TIME ZONE 'UTC'", sql_ins)
        self.assertTrue(sql_ins.endswith("RETURNING id"))
        self.assertTrue(ret_ins)

        sql_ign, ret_ign = db_backend.translate_sql_for_postgres(
            "INSERT OR IGNORE INTO app_settings(name,value) VALUES(?,?)"
        )
        self.assertEqual(sql_ign, "INSERT INTO app_settings(name,value) VALUES(%s,%s) ON CONFLICT DO NOTHING")
        self.assertFalse(ret_ign)

        sql_beg, ret_beg = db_backend.translate_sql_for_postgres("BEGIN IMMEDIATE")
        self.assertEqual((sql_beg, ret_beg), ("BEGIN", False))

        # Verify versioned schema_migrations tracking and idempotent re-run
        with campusprint.app.app_context():
            versions = [
                row["version"]
                for row in campusprint.db().execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            ]
            self.assertEqual(versions, ["001_core_schema", "002_legacy_columns_and_backfills", "003_production_indexes"])
            campusprint.init()
            versions_after = [
                row["version"]
                for row in campusprint.db().execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            ]
            self.assertEqual(versions_after, versions)

    def test_production_config_validation_blocks_sqlite_and_local_storage(self):
        from unittest.mock import patch
        import db_backend
        import storage_backend

        with patch.object(campusprint, "IS_PRODUCTION", True), patch.dict(
            os.environ,
            {
                "CAMPUSPRINT_ENV": "production",
                "SECRET_KEY": "too-short",
                "DATABASE_URL": "",
                "POSTGRES_URL": "",
                "NEON_DATABASE_URL": "",
                "STORAGE_PROVIDER": "local",
                "SUPABASE_URL": "",
                "SUPABASE_SERVICE_ROLE_KEY": "",
                "CRON_SECRET": "short",
            },
            clear=False,
        ):
            report = campusprint.validate_production_config()
            self.assertFalse(report["ok"])
            joined = "\n".join(report["errors"])
            self.assertIn("SECRET_KEY", joined)
            self.assertIn("DATABASE_URL", joined)
            self.assertIn("STORAGE_PROVIDER", joined)
            self.assertIn("CRON_SECRET", joined)
            with self.assertRaises(RuntimeError):
                db_backend.open_db_connection(self.root)
            with self.assertRaises(RuntimeError):
                storage_backend.active_storage_provider(is_production=True)

        with patch.object(campusprint, "IS_PRODUCTION", True), patch.dict(
            os.environ,
            {
                "CAMPUSPRINT_ENV": "production",
                "SECRET_KEY": "a" * 48,
                "DATABASE_URL": "postgresql://user:pass@ep-demo.us-east-1.aws.neon.tech/campusprint?sslmode=require",
                "STORAGE_PROVIDER": "supabase",
                "SUPABASE_URL": "https://demo-project.supabase.co",
                "SUPABASE_SERVICE_ROLE_KEY": "service-role-secret-placeholder",
                "CRON_SECRET": "c" * 32,
            },
            clear=False,
        ):
            ok_report = campusprint.validate_production_config()
            self.assertTrue(ok_report["ok"], ok_report)
            self.assertEqual(db_backend.active_database_backend(), "postgres")
            self.assertEqual(storage_backend.active_storage_provider(is_production=True), "supabase")

    def test_supabase_direct_upload_validation_signed_download_and_cleanup(self):
        from unittest.mock import patch

        class FakeSupabaseStorage:
            provider_name = "supabase"
            supports_direct_upload = True

            def __init__(self):
                self.objects = {}

            def create_signed_upload_url(self, object_key, expires_in=120):
                return f"https://demo-project.supabase.co/storage/v1/object/upload/sign/campusprint-pdfs/{object_key}?token=up123"

            def create_signed_download_url(self, object_key, expires_in=None, download_name=None):
                if object_key not in self.objects:
                    raise FileNotFoundError(object_key)
                name = download_name or "file.pdf"
                return f"https://demo-project.supabase.co/storage/v1/object/sign/campusprint-pdfs/{object_key}?token=dl123&download={name}"

            def put_bytes(self, object_key, data):
                self.objects[object_key] = bytes(data)
                return object_key

            def get_bytes(self, object_key, max_bytes):
                data = self.objects.get(object_key)
                if data is not None and len(data) > max_bytes:
                    raise ValueError("PDF exceeds maximum size.")
                return data

            def exists(self, object_key):
                return object_key in self.objects

            def copy(self, src_key, dst_key):
                self.objects[dst_key] = self.objects[src_key]
                return dst_key

            def delete(self, object_key):
                return self.objects.pop(object_key, None) is not None

            def health_check(self):
                return True

        fake_store = FakeSupabaseStorage()
        def current_csrf():
            with self.client.session_transaction() as sess:
                return sess["csrf"]

        with patch.object(campusprint, "storage", return_value=fake_store):
            self.login("other@example.test", "other-password")
            stu_page = self.client.get("/student")
            self.assertEqual(stu_page.status_code, 200)
            self.assertIn(b'data-direct-upload="1"', stu_page.data)

            # Bad PDF gets rejected during /api/uploads/validate and removed from fake storage
            bad_pre = self.client.post(
                "/api/uploads/presign",
                data={"csrf": current_csrf(), "filename": "bad.pdf", "size_bytes": "12"},
            )
            self.assertEqual(bad_pre.status_code, 200)
            bad_id = bad_pre.get_json()["upload_id"]
            with campusprint.app.app_context():
                bad_key = campusprint.db().execute("SELECT object_key FROM staged_uploads WHERE id=?", (bad_id,)).fetchone()["object_key"]
            fake_store.put_bytes(bad_key, b"NOT A REAL PDF")
            bad_val = self.client.post("/api/uploads/validate", data={"csrf": current_csrf(), "upload_id": bad_id})
            self.assertEqual(bad_val.status_code, 400)
            self.assertFalse(fake_store.exists(bad_key))

            # Valid direct upload -> quote -> checkout -> signed shopkeeper download redirect -> reorder -> retention purge
            pdf_bytes = make_pdf(3).read()
            pre = self.client.post(
                "/api/uploads/presign",
                data={"csrf": current_csrf(), "filename": "direct-notes.pdf", "size_bytes": str(len(pdf_bytes))},
            )
            self.assertEqual(pre.status_code, 200)
            pre_json = pre.get_json()
            self.assertEqual(pre_json["mode"], "direct")
            self.assertIn("supabase.co/storage/v1/object/upload/sign", pre_json["signed_url"])
            with campusprint.app.app_context():
                obj_key = campusprint.db().execute("SELECT object_key FROM staged_uploads WHERE id=?", (pre_json["upload_id"],)).fetchone()["object_key"]
            fake_store.put_bytes(obj_key, pdf_bytes)

            val = self.client.post("/api/uploads/validate", data={"csrf": current_csrf(), "upload_id": pre_json["upload_id"]})
            self.assertEqual(val.status_code, 200)
            self.assertEqual(val.get_json()["pages"], 3)

            quote_resp = self.client.post(
                "/orders/quote",
                data={
                    "csrf": current_csrf(),
                    "staged_upload_ids": pre_json["upload_id"],
                    "copies": "1",
                    "mode": "bw",
                    "paper_size": "A4",
                    "sidedness": "single",
                    "binding": "none",
                },
            )
            self.assertEqual(quote_resp.status_code, 200)
            self.assertEqual(quote_resp.get_json()["total_paise"], 600)

            order_resp = self.client.post(
                "/orders",
                data={
                    "csrf": current_csrf(),
                    "staged_upload_ids": pre_json["upload_id"],
                    "copies": "1",
                    "mode": "bw",
                    "paper_size": "A4",
                    "sidedness": "single",
                    "binding": "none",
                    "payment_method": "Cash",
                },
            )
            self.assertEqual(order_resp.status_code, 302)
            with campusprint.app.app_context():
                oid = campusprint.db().execute("SELECT MAX(id) FROM orders").fetchone()[0]
                staged_status = campusprint.db().execute("SELECT status FROM staged_uploads WHERE id=?", (pre_json["upload_id"],)).fetchone()["status"]
                self.assertEqual(staged_status, "committed")

            # Shopkeeper accepts cash order and receives signed URL redirect (private/no-store)
            self.login("shop@example.test", "shop-password")
            self.post(f"/shop/{oid}/accept-cash")
            dl_resp = self.client.get(f"/shop/{oid}/pdf")
            self.assertEqual(dl_resp.status_code, 302)
            self.assertIn("supabase.co/storage/v1/object/sign", dl_resp.location)
            self.assertEqual(dl_resp.headers.get("Referrer-Policy"), "no-referrer")
            self.assertIn("no-store", dl_resp.headers.get("Cache-Control", ""))

            # Other student cannot download
            self.login("other@example.test", "other-password")
            self.assertEqual(self.client.get(f"/shop/{oid}/pdf").status_code, 403)

            # Expired un-committed staged upload cleanup
            exp_pre = self.client.post(
                "/api/uploads/presign",
                data={"csrf": current_csrf(), "filename": "abandoned.pdf", "size_bytes": str(len(pdf_bytes))},
            ).get_json()
            with campusprint.app.app_context():
                exp_key = campusprint.db().execute("SELECT object_key FROM staged_uploads WHERE id=?", (exp_pre["upload_id"],)).fetchone()["object_key"]
                fake_store.put_bytes(exp_key, pdf_bytes)
                campusprint.db().execute("UPDATE staged_uploads SET expires_at=1 WHERE id=?", (exp_pre["upload_id"],))
                campusprint.db().commit()
                res = campusprint.cleanup_expired_pdfs()
                self.assertGreaterEqual(res["staged_deleted"], 1)
                self.assertFalse(fake_store.exists(exp_key))

    def test_cron_cleanup_endpoint_auth_and_duplicate_submission_token_db(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {"CRON_SECRET": ""}, clear=False):
            self.assertEqual(self.client.get("/api/cron/cleanup-pdfs").status_code, 503)

        secret = "vercel-cron-secret-key-at-least-24-chars"
        with patch.dict(os.environ, {"CRON_SECRET": secret}, clear=False):
            self.assertEqual(self.client.get("/api/cron/cleanup-pdfs").status_code, 401)
            self.assertEqual(
                self.client.get("/api/cron/cleanup-pdfs", headers={"Authorization": "Bearer wrong-secret"}).status_code,
                401,
            )
            ok = self.client.get(
                "/api/cron/cleanup-pdfs?dry_run=1",
                headers={"Authorization": f"Bearer {secret}"},
            )
            self.assertEqual(ok.status_code, 200)
            payload = ok.get_json()
            self.assertEqual(payload["status"], "ok")
            self.assertIn("staged_deleted", payload)

        # Persistent DB submission token blocks duplicates across fresh sessions/instances
        self.login("other@example.test", "other-password")
        dup_token = "persisted-submit-token-123"
        first = self.post(
            "/orders",
            pdfs=[(make_pdf(1), "once.pdf")],
            copies="1",
            mode="bw",
            binding="none",
            payment_method="Cash",
            submission_token=dup_token,
        )
        self.assertEqual(first.status_code, 200)

        client2 = campusprint.app.test_client()
        with client2.session_transaction() as sess:
            sess["csrf"] = "second-session-csrf"
        client2.post("/login", data={"csrf": "second-session-csrf", "email": "other@example.test", "password": "other-password"})
        with client2.session_transaction() as sess:
            csrf2 = sess["csrf"]
        second = client2.post(
            "/orders",
            data={
                "csrf": csrf2,
                "pdfs": (make_pdf(1), "once.pdf"),
                "copies": "1",
                "mode": "bw",
                "paper_size": "A4",
                "sidedness": "single",
                "binding": "none",
                "payment_method": "Cash",
                "submission_token": dup_token,
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(second.status_code, 302)
        with campusprint.app.app_context():
            order_count = campusprint.db().execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            self.assertEqual(order_count, 1)

    def test_vercel_build_static_and_wsgi_entrypoint(self):
        import json as _json
        import tempfile
        from pathlib import Path
        from scripts.build_static import build_static

        repo_root = Path(__file__).resolve().parent.parent
        vercel_cfg = _json.loads((repo_root / "vercel.json").read_text(encoding="utf-8"))
        self.assertEqual(vercel_cfg["framework"], "flask")
        self.assertTrue(vercel_cfg["fluid"])
        self.assertIn("app.py", vercel_cfg["functions"])
        self.assertNotIn("rewrites", vercel_cfg)
        self.assertNotIn("outputDirectory", vercel_cfg)
        self.assertNotIn("buildCommand", vercel_cfg)
        self.assertEqual(vercel_cfg["crons"][0]["path"], "/api/cron/cleanup-pdfs")

        pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('entrypoint = "app:app"', pyproject_text)
        self.assertIn('build = "python3 scripts/build_static.py"', pyproject_text)
        self.assertFalse((repo_root / "api" / "index.py").exists())

        for route_path in ("/", "/login", "/health", "/static/style.css", "/sw.js", "/manifest.webmanifest", "/offline"):
            resp = self.client.get(route_path)
            self.assertEqual(resp.status_code, 200, route_path)
            if route_path == "/":
                self.assertIn(b"CampusPrint", resp.data)
                self.assertIn(b"/static/style.css", resp.data)
            elif route_path == "/sw.js":
                self.assertEqual(resp.headers.get("Service-Worker-Allowed"), "/")
            resp.close()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / "public"
            res = build_static(output_root=out_dir)
            self.assertGreater(res["files_copied"], 5)
            self.assertTrue((out_dir / "static" / "style.css").is_file())
            self.assertTrue((out_dir / "static" / "upload.js").is_file())
            self.assertFalse((out_dir / "static" / "sw.js").exists())
            self.assertFalse((out_dir / "sw.js").exists())

    def test_multi_shop_seeding_and_student_requirement_filters(self):
        with campusprint.app.app_context():
            first = campusprint.seed_campus_shops()
            self.assertEqual(len(first["shops"]), 5)
            self.assertTrue(all(s["created"] for s in first["shops"]))
            second = campusprint.seed_campus_shops()
            self.assertTrue(all(not s["created"] for s in second["shops"]))
            total_shops = campusprint.db().execute("SELECT COUNT(*) FROM shops").fetchone()[0]
            self.assertEqual(total_shops, 6)
            hostel_sid = campusprint.db().execute(
                "SELECT id FROM shops WHERE name='Hostel Gate 24x7 Quick Copy'"
            ).fetchone()["id"]

        self.login("other@example.test", "other-password")
        stu_html = self.client.get("/student").data.decode("utf-8")
        for fid in ("filter-mode", "filter-paper-size", "filter-payment", "filter-max-rate", "filter-max-distance", "filter-duplex", "filter-binding", "filter-open-only"):
            self.assertIn(f'id="{fid}"', stu_html)

        # Color filter excludes Hostel Gate (B&W only)
        cmp_color = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", filter_mode="color").get_json()
        color_shops = {e["shop_name"] for e in cmp_color["eligible"]}
        self.assertIn("Engineering Block Color & A3 Studio", color_shops)
        self.assertNotIn("Hostel Gate 24x7 Quick Copy", color_shops)

        # A3 filter excludes A4-only shops
        cmp_a3 = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", filter_paper_size="A3").get_json()
        a3_shops = {e["shop_name"] for e in cmp_a3["eligible"]}
        self.assertIn("Engineering Block Color & A3 Studio", a3_shops)
        self.assertNotIn("Central Library Express Print", a3_shops)
        self.assertNotIn("Hostel Gate 24x7 Quick Copy", a3_shops)

        # Duplex filter excludes single-sided plotter lab
        cmp_dup = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", filter_duplex="1").get_json()
        dup_shops = {e["shop_name"] for e in cmp_dup["eligible"]}
        self.assertIn("Central Library Express Print", dup_shops)
        self.assertNotIn("Architecture & Design Plotter Lab", dup_shops)

        # Binding filter excludes Hostel Gate (no binding)
        cmp_bind = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", filter_binding="1").get_json()
        bind_shops = {e["shop_name"] for e in cmp_bind["eligible"]}
        self.assertIn("Main Canteen Thesis & Binding Hub", bind_shops)
        self.assertNotIn("Hostel Gate 24x7 Quick Copy", bind_shops)

        # Cash filter excludes Hostel Gate (UPI only)
        cmp_cash = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", filter_payment="Cash").get_json()
        cash_shops = {e["shop_name"] for e in cmp_cash["eligible"]}
        self.assertNotIn("Hostel Gate 24x7 Quick Copy", cash_shops)
        self.assertIn("Central Library Express Print", cash_shops)

        # Max rate ₹2/page excludes ₹2.50/₹3.00 shops
        cmp_rate = self.post("/orders/compare", sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", filter_max_rate="2").get_json()
        rate_shops = {e["shop_name"] for e in cmp_rate["eligible"]}
        self.assertIn("Central Library Express Print", rate_shops)
        self.assertNotIn("Hostel Gate 24x7 Quick Copy", rate_shops)
        self.assertNotIn("Architecture & Design Plotter Lab", rate_shops)

        # Max distance 300 m near Central Library keeps nearby shops and filters far ones
        cmp_dist = self.post(
            "/orders/compare",
            sample_pages="2", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none",
            student_lat="19.0762", student_lng="72.8779", filter_max_distance_m="200",
        ).get_json()
        dist_shops = {e["shop_name"] for e in cmp_dist["eligible"]}
        self.assertIn("Central Library Express Print", dist_shops)
        self.assertNotIn("Hostel Gate 24x7 Quick Copy", dist_shops)

        # Checkout enforces shop service capabilities (reject Cash and Spiral Binding at Hostel Gate)
        cash_bad = self.post("/orders", pdfs=[(make_pdf(1), "late.pdf")], shop_id=str(hostel_sid), copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", payment_method="Cash")
        self.assertIn(b"UPI only", cash_bad.data)
        bind_bad = self.post("/orders", pdfs=[(make_pdf(1), "thesis.pdf")], shop_id=str(hostel_sid), copies="1", mode="bw", paper_size="A4", sidedness="single", binding="spiral", payment_method="UPI")
        self.assertIn(b"spiral binding", bind_bad.data)
        with campusprint.app.app_context():
            self.assertEqual(campusprint.db().execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_shopkeeper_and_admin_shop_service_capabilities_and_filtering(self):
        # Shopkeeper updates service capabilities and cannot disable both Cash & UPI
        self.login("shop@example.test", "shop-password")
        shop_page = self.client.get("/shop")
        self.assertEqual(shop_page.status_code, 200)
        self.assertIn(b"Student discovery &amp; service capabilities", shop_page.data)

        blocked_both = self.post("/shop/settings/services", shop_specialty="Test Shop")
        self.assertIn(b"at least one payment method", blocked_both.data)

        self.post("/shop/settings/services", shop_specialty="Fast Thesis Specialist", accepts_upi="1")
        with campusprint.app.app_context():
            def_sid = campusprint.default_shop_id()
            svc = campusprint.shop_service_config(def_sid)
            self.assertEqual(svc["shop_specialty"], "Fast Thesis Specialist")
            self.assertFalse(svc["supports_binding"])
            self.assertFalse(svc["accepts_cash"])
            self.assertTrue(svc["accepts_upi"])

        # Student sees updated capability reflected in comparison
        self.login("other@example.test", "other-password")
        cmp_cash = self.post("/orders/compare", sample_pages="1", copies="1", mode="bw", paper_size="A4", sidedness="single", binding="none", filter_payment="Cash").get_json()
        self.assertEqual(cmp_cash["eligible"], [])

        # Cross-role guard: student & shopkeeper cannot hit admin seed/services endpoints
        self.assertEqual(self.post("/admin/shops/seed-samples").status_code, 403)
        self.login("shop@example.test", "shop-password")
        self.assertEqual(self.post("/admin/shops/seed-samples").status_code, 403)

        # Admin seeds 5 sample shops, filters by capability/search, and updates shop services
        with campusprint.app.app_context():
            campusprint.db().execute(
                "INSERT INTO users(name,email,password,role,status) VALUES('Admin','admin@example.test',?,'admin','active')",
                (generate_password_hash("admin-password"),),
            )
            campusprint.db().commit()
        self.login("admin@example.test", "admin-password")
        seeded = self.post("/admin/shops/seed-samples")
        self.assertIn(b"5 created", seeded.data)

        def shops_table_slice(html_text):
            start = html_text.index("Participating print shops")
            end = html_text.index("Registered printers &amp; availability monitor", start)
            return html_text[start:end]

        a3_page = shops_table_slice(self.client.get("/admin/platform?shop_cap=a3").data.decode("utf-8"))
        self.assertIn("Showing 4 of 6 registered shops", a3_page)
        self.assertIn("<strong>Engineering Block Color &amp; A3 Studio</strong>", a3_page)
        self.assertNotIn("<strong>Hostel Gate 24x7 Quick Copy</strong>", a3_page)

        upi_page = shops_table_slice(self.client.get("/admin/platform?shop_cap=upi_only").data.decode("utf-8"))
        self.assertIn("<strong>Hostel Gate 24x7 Quick Copy</strong>", upi_page)
        self.assertNotIn("<strong>Central Library Express Print</strong>", upi_page)

        search_page = shops_table_slice(self.client.get("/admin/platform?sq=Plotter").data.decode("utf-8"))
        self.assertIn("Showing 1 of 6 registered shops", search_page)
        self.assertIn("<strong>Architecture &amp; Design Plotter Lab</strong>", search_page)
        self.assertNotIn("<strong>Central Library Express Print</strong>", search_page)

        with campusprint.app.app_context():
            lib_sid = campusprint.db().execute(
                "SELECT id FROM shops WHERE name='Central Library Express Print'"
            ).fetchone()["id"]
        self.post(f"/admin/shops/{lib_sid}/services", shop_specialty="Admin Verified Budget Hub", supports_binding="1", accepts_upi="1")
        with campusprint.app.app_context():
            lib_svc = campusprint.shop_service_config(lib_sid)
            self.assertEqual(lib_svc["shop_specialty"], "Admin Verified Budget Hub")
            self.assertFalse(lib_svc["accepts_cash"])
            self.assertTrue(lib_svc["supports_binding"])

        # Authenticated admin can also run idempotent shop seeding when IS_PRODUCTION=True; non-admins remain 403
        with patch.object(campusprint, "IS_PRODUCTION", True):
            prod_page = self.client.get("/admin/platform")
            self.assertIn(b"Load 5 sample campus shops", prod_page.data)
            prod_seed = self.post("/admin/shops/seed-samples")
            self.assertIn(b"0 created, 5 already existed", prod_seed.data)
        self.login("other@example.test", "other-password")
        with patch.object(campusprint, "IS_PRODUCTION", True):
            self.assertEqual(self.post("/admin/shops/seed-samples").status_code, 403)


if __name__ == "__main__":
    unittest.main()
