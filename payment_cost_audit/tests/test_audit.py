import json
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.payment.tests.common import PaymentCommon

REQUEST = "odoo.addons.payment_cost_audit.models.service.requests.request"


def response(status, body):
    res = MagicMock()
    res.status_code = status
    res.json.return_value = body
    return res


@tagged("post_install", "-at_install")
class TestPaymentCostAudit(PaymentCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.country_id = cls.env.ref("base.nl")
        now = fields.Datetime.now()
        # płatności już zapisane w bazie (np. dane demonstracyjne) przenosimy poza badany okres
        cls.env["payment.transaction"].search([]).with_context(payment_safe_write=True).write(
            {"last_state_change": fields.Datetime.subtract(now, days=800)}
        )
        cls.txs = cls.env["payment.transaction"]
        for i, amount in enumerate((8.0, 30.0, 45.0, 120.0)):
            cls.txs |= cls._create_transaction(cls, "redirect", reference=f"PCA-{i}", amount=amount, state="done", last_state_change=now)
        # nieudana płatność i zwrot nie liczą się
        cls._create_transaction(cls, "redirect", reference="PCA-x", amount=500.0, state="cancel", last_state_change=now)
        cls._create_transaction(cls, "redirect", reference="PCA-r", amount=30.0, state="done", operation="refund", last_state_change=now)

    def _audit(self, **vals):
        return self.env["pca.audit"].create(vals)

    def test_overview_counts_only_confirmed_online_payments(self):
        audit = self._audit()
        data = json.loads(audit.overview_json)
        self.assertEqual(audit.tx_count, 4)
        self.assertAlmostEqual(audit.volume, 203.0)
        self.assertEqual(data["currency"], self.currency.name)
        self.assertEqual(sum(r[1] for r in data["baskets"]), 4)
        self.assertEqual(sum(r[1] for r in data["methods"]), 4)
        html = str(audit.overview_html)
        self.assertIn("By payment method", html)
        self.assertIn("What the full audit adds", html)

    def test_overview_empty_period(self):
        self.txs.with_context(payment_safe_write=True).write({"last_state_change": fields.Datetime.subtract(fields.Datetime.now(), days=400)})
        audit = self._audit(period_days="30")
        self.assertEqual(audit.tx_count, 0)
        self.assertIn("No confirmed online payments", str(audit.overview_html))

    def _attach(self, audit):
        att = self.env["ir.attachment"].create(
            {"name": "stripe.csv", "raw": b"balance_transaction_id,created_utc,currency,gross,fee\n", "mimetype": "text/csv", "res_model": "pca.audit"}
        )
        audit.file_ids = [(6, 0, att.ids)]
        return att

    def test_send_needs_consent_and_files(self):
        audit = self._audit()
        with self.assertRaises(UserError):
            audit.action_send_files()
        audit.consent = True
        with self.assertRaises(UserError):
            audit.action_send_files()

    def test_send_files_pay_and_open_report(self):
        audit = self._audit(consent=True, contract_pct=1.5, contract_fixed=0.25, report_lang="en")
        att = self._attach(audit)
        upload = {
            "ref": "AP-TEST1234",
            "token": "t" * 32,
            "operators": ["Stripe"],
            "from": "1 Sep 2026",
            "to": "30 Nov 2026",
            "days": 91,
            "payments": 3577,
            "currency": "EUR",
            "warnings": [],
            "price": "€69",
            "paid": False,
            "payUrl": "https://audit.example/pay/" + "t" * 32,
            "reportUrl": "https://audit.example/report/" + "t" * 32,
        }
        with patch(REQUEST, return_value=response(200, upload)) as req:
            audit.action_send_files()
        args, kwargs = req.call_args
        self.assertEqual(args[0], "POST")
        self.assertTrue(args[1].endswith("/api/upload"))
        self.assertEqual(kwargs["data"]["lang"], "en")
        self.assertEqual(kwargs["data"]["country"], "NL")
        self.assertEqual(kwargs["data"]["source"], "odoo")
        self.assertEqual(kwargs["data"]["contract_pct"], "1.5")
        self.assertEqual(kwargs["files"][0][1][0], "stripe.csv")
        self.assertEqual(audit.state, "ordered")
        self.assertEqual(audit.remote_ref, "AP-TEST1234")
        self.assertFalse(att.exists(), "files are removed after sending")
        self.assertEqual(audit.action_pay()["url"], upload["payUrl"])

        with patch(REQUEST, return_value=response(200, {"paid": False, "reportUrl": upload["reportUrl"]})):
            with self.assertRaises(UserError):
                audit.action_open_report()
        status = {"paid": True, "reportUrl": upload["reportUrl"], "recheckOpen": False, "recheckFrom": "2027-01-10", "recheckUntil": "2027-06-09"}
        with patch(REQUEST, return_value=response(200, status)):
            action = audit.action_open_report()
            self.assertEqual(audit.state, "paid")
            self.assertEqual(action["url"], upload["reportUrl"])
            with self.assertRaisesRegex(UserError, "2027-01-10"):
                audit.action_recheck()

    def test_recheck_sends_original_token(self):
        audit = self._audit(consent=True)
        audit.sudo().write({"state": "paid", "token": "o" * 32, "remote_ref": "AP-ORIG"})
        status = {"paid": True, "reportUrl": "https://audit.example/report/x", "recheckOpen": True}
        with patch(REQUEST, return_value=response(200, status)):
            action = audit.action_recheck()
        recheck = self.env["pca.audit"].browse(action["res_id"])
        self.assertEqual(recheck.recheck_of_id, audit)
        self.assertEqual(recheck.price_hint, "Free (re-check)")
        recheck.consent = True
        self._attach(recheck)
        done = {"ref": "AP-RE", "token": "r" * 32, "operators": ["Stripe"], "from": "a", "to": "b", "days": 30, "payments": 900,
                "warnings": [], "price": None, "paid": True, "payUrl": "x", "reportUrl": "y"}
        with patch(REQUEST, return_value=response(200, done)) as req:
            recheck.action_send_files()
        self.assertEqual(req.call_args.kwargs["data"]["recheck"], "o" * 32)
        self.assertEqual(recheck.state, "paid")

    def test_service_error_message_is_shown(self):
        audit = self._audit(consent=True)
        self._attach(audit)
        with patch(REQUEST, return_value=response(400, {"error": "stripe.csv: The Stripe file is missing columns"})):
            with self.assertRaisesRegex(UserError, "missing columns"):
                audit.action_send_files()
        self.assertEqual(audit.state, "draft")
