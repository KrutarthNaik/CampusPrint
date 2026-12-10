import io
import sqlite3
import tempfile
import unittest
import hashlib
import time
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
        self.root_patch = patch.object(campusprint, "ROOT", self.root)
        self.upload_patch = patch.object(campusprint, "UPLOAD", self.upload_dir)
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


if __name__ == "__main__":
    unittest.main()
