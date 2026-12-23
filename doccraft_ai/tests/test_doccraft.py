import base64
import copy
import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import SavepointCase as TransactionCase
from odoo.tools.misc import file_open

from ..models.doccraft_ai import set_param
from ..tools import ai_providers, files, matching


def sample(name):
    with file_open("doccraft_ai/static/samples/%s" % name, "rb") as handle:
        return handle.read()


def answer(code):
    return json.loads(sample("%s.json" % code).decode())


class FakeProvider:
    """Stands in for the AI provider: returns the answers it is given, records the calls."""

    def __init__(self, *answers, error=None):
        self.answers = list(answers)
        self.error = error
        self.calls = []

    def __call__(self, api_key, model, instructions, request, schema, timeout=None, base_url=None, files=None):
        self.calls.append({"request": request, "files": files, "schema": schema, "model": model})
        if self.error:
            raise ai_providers.AIError(self.error)
        data = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return {"data": copy.deepcopy(data), "input_tokens": 1200, "output_tokens": 300}


@tagged("post_install", "-at_install", "doccraft_ai")
class TestDocCraft(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        if not cls.env["account.journal"].search([("type", "=", "purchase"), ("company_id", "=", cls.company.id)], limit=1):
            cls.skipTest(cls, "The company has no chart of accounts")
        for key, value in {"api_key": "sk-test", "provider": "anthropic", "model": "claude-test",
                           "daily_limit": "50", "auto_create": "False", "create_partners": "True"}.items():
            set_param(cls.env, "doccraft_ai." + key, value)
        cls.eur = cls.env.ref("base.EUR")
        cls.eur.active = True
        # start from an empty inbox and log, without the sample's contacts and taxes a demo
        # database may already have (all rolled back after the tests)
        cls.Document = cls.env["doccraft.document"]
        cls.Document.search([]).unlink()
        cls.env["doccraft.ai.log"].sudo().search([]).unlink()
        cls.env["res.partner"].search(["|", "|", ("name", "ilike", "northwind"), ("name", "ilike", "bluewave"),
                                       ("name", "ilike", "lumi")]).write({"active": False})
        Tax = cls.env["account.tax"]
        Tax.search([("amount", "in", (19.0, 10.0)), ("type_tax_use", "=", "purchase"),
                    ("company_id", "=", cls.company.id)]).write({"active": False})
        cls.tax19 = Tax.create({"name": "DocCraft test 19%", "amount": 19.0, "amount_type": "percent",
                                "type_tax_use": "purchase", "company_id": cls.company.id})
        cls.tax10 = Tax.create({"name": "DocCraft test 10%", "amount": 10.0, "amount_type": "percent",
                                "type_tax_use": "purchase", "company_id": cls.company.id})

    def _doc(self, name="sample_vendor_bill.pdf", raw=None):
        raw = raw if raw is not None else sample(name)
        return self.Document.create({"file": base64.b64encode(raw).decode(), "filename": name})

    def _read(self, doc, *answers, **kwargs):
        fake = FakeProvider(*answers, **kwargs)
        with patch.dict(ai_providers.PROVIDERS, {"anthropic": fake}):
            doc.action_read()
        return fake

    # ------------------------------------------------------------------
    def test_bill_read_checked_and_created(self):
        doc = self._doc()
        fake = self._read(doc, answer("bill"))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0]["files"][0]["mimetype"], "application/pdf")
        self.assertEqual(doc.state, "review")
        self.assertEqual(doc.target, "in_invoice")
        self.assertEqual(doc.ref, "NW-2026-04817")
        self.assertEqual(str(doc.invoice_date), "2026-11-24")
        self.assertEqual(doc.currency_id, self.eur)
        self.assertEqual(len(doc.line_ids), 4)
        self.assertTrue(all(line.tax_ids == self.tax19 for line in doc.line_ids))
        self.assertAlmostEqual(doc.lines_untaxed, 602.5, places=2)
        self.assertFalse(doc.partner_id)
        self.assertEqual(doc.check_state, "warning")  # new vendor
        doc.action_create()
        self.assertEqual(doc.state, "done")
        move = doc.move_id
        self.assertEqual(move.move_type, "in_invoice")
        self.assertEqual(move.ref, "NW-2026-04817")
        self.assertEqual(move.partner_id.vat, "DE811234565")
        self.assertEqual(move.partner_id.name, "Northwind Office Supplies GmbH")
        self.assertAlmostEqual(move.amount_total, 716.98, places=2)
        self.assertEqual(move.state, "draft")
        self.assertEqual(str(move.invoice_date_due), "2026-12-24")
        self.assertTrue(self.env["ir.attachment"].search_count([("res_model", "=", "account.move"), ("res_id", "=", move.id)]))
        # same bill again: found by tax ID and refused as a duplicate
        again = self._doc()
        self._read(again, answer("bill"))
        self.assertEqual(again.partner_id, move.partner_id)
        self.assertEqual(again.check_state, "error")
        self.assertIn(move.display_name, again.check_data)
        with self.assertRaises(UserError):
            again.action_create()

    def test_vendor_found_by_vat_bank_and_name(self):
        vendor = self.env["res.partner"].create({"name": "Northwind Office Supplies", "is_company": True,
                                                 "vat": "DE 811 234 565"})
        doc = self._doc()
        self._read(doc, answer("bill"))
        self.assertEqual(doc.partner_id, vendor)
        vendor.vat = False
        data = answer("bill")
        data["issuer"]["vat"] = ""
        doc2 = self._doc()
        self._read(doc2, data)
        self.assertEqual(doc2.partner_id, vendor)  # similar name, without "GmbH"
        # an account number of its own: a demo database may hold the sample's one already
        self.env["res.partner.bank"].create({"partner_id": vendor.id, self.Document._acc_field(): "DE44 5001 0517 5407 3249 31"})
        data["issuer"]["name"] = "NW Supplies"
        data["issuer"]["iban"] = "DE44500105175407324931"
        doc3 = self._doc()
        self._read(doc3, data)
        self.assertEqual(doc3.partner_id, vendor)
        self.assertEqual(doc3.partner_match, "bank")

    def test_changed_bank_account_warns(self):
        vendor = self.env["res.partner"].create({"name": "Northwind Office Supplies GmbH", "vat": "DE811234565"})
        self.env["res.partner.bank"].create({"partner_id": vendor.id, self.Document._acc_field(): "DE02120300000000202051"})
        doc = self._doc()
        self._read(doc, answer("bill"))
        self.assertEqual(doc.check_state, "warning")
        self.assertIn("fraud", doc.check_data)

    def test_history_and_vendor_codes_are_learned(self):
        vendor = self.env["res.partner"].create({"name": "Northwind Office Supplies GmbH", "vat": "DE811234565"})
        product = self.env["product.product"].create({"name": "Copy paper", "purchase_ok": True})
        doc = self._doc()
        self._read(doc, answer("bill"))
        paper = doc.line_ids.filtered(lambda l: l.product_code == "NW-1001")
        self.assertFalse(paper.product_id)
        paper.product_id = product
        doc.action_create()
        # the vendor's article code is remembered
        doc2 = self._doc()
        self._read(doc2, answer("bill"))
        paper2 = doc2.line_ids.filtered(lambda l: l.product_code == "NW-1001")
        self.assertEqual(paper2.product_id, product)
        self.assertEqual(paper2.match_note, "vendor_code")
        self.assertEqual(doc2.partner_id, vendor)
        # a line without code: the earlier bill's account
        delivery = doc2.line_ids.filtered(lambda l: l.name == "Delivery")
        first_delivery = doc.move_id.invoice_line_ids.filtered(lambda l: l.name == "Delivery")
        self.assertEqual(delivery.account_id, first_delivery.account_id)

    def test_receipt_prices_with_tax(self):
        doc = self._doc("sample_receipt.jpg")
        fake = self._read(doc, answer("receipt"))
        self.assertEqual(fake.calls[0]["files"][0]["mimetype"], "image/jpeg")
        self.assertTrue(doc.thumbnail)
        self.assertFalse(doc.is_pdf)
        self.assertEqual(doc.doc_type, "receipt")
        self.assertEqual(doc.target, "in_invoice")
        self.assertTrue(all(line.tax_ids == self.tax10 for line in doc.line_ids))
        # prices printed with tax are kept without it
        # (2 x 18.50 / 1.1 rounded to the cent would miss the total: one line for the amount)
        menu, _water, coffee = doc.line_ids
        self.assertEqual(menu.quantity, 2)  # 16.82 x 2 = 33.64, as 37.00 / 1.1
        self.assertAlmostEqual(menu.price_unit, 18.5 / 1.1, places=2)
        self.assertEqual(coffee.quantity, 1)  # 2.55 x 2 = 5.10, not 5.60 / 1.1 = 5.09
        self.assertTrue(coffee.name.startswith("2 × "))
        self.assertAlmostEqual(doc.lines_untaxed + doc.lines_tax, 47.10, places=2)
        doc.action_create()
        self.assertAlmostEqual(doc.move_id.amount_total, 47.10, places=2)

    def test_customer_order_becomes_quotation(self):
        if "sale.order" not in self.env:
            self.skipTest("Sales is not installed")
        products = {}
        for code, name in (("FURN_7777", "Office Chair"), ("FURN_6741", "Large Meeting Table"), ("FURN_8888", "Office Lamp")):
            products[code] = self.env["product.product"].search([("default_code", "=", code)], limit=1) or \
                self.env["product.product"].create({"name": name, "default_code": code, "sale_ok": True})
        doc = self._doc("sample_customer_order.pdf")
        self._read(doc, answer("order"))
        self.assertEqual(doc.target, "sale")
        self.assertEqual(doc.line_ids.mapped("product_id"), products["FURN_7777"] | products["FURN_6741"] | products["FURN_8888"])
        doc.action_create()
        order = self.env["sale.order"].browse(doc.res_id)
        self.assertEqual(order.client_order_ref, "PO-7781")
        self.assertEqual(order.partner_id.name, "Bluewave Retail LLC")
        self.assertAlmostEqual(order.amount_untaxed, 4561.0, places=2)
        self.assertEqual(order.state, "draft")

    def test_order_without_tax_ignores_product_taxes(self):
        """A document that prints no tax gives an order with the same total, whatever the products' default taxes."""
        lines = [dict(line, product_code="DOCCRAFT-%s" % i) for i, line in enumerate(answer("order")["lines"])]
        Tax = self.env["account.tax"]
        sale_tax = Tax.create({"name": "DocCraft sale 17%", "amount_type": "percent", "amount": 17.0,
                               "type_tax_use": "sale", "company_id": self.company.id})
        purchase_tax = Tax.create({"name": "DocCraft purchase 17%", "amount_type": "percent", "amount": 17.0,
                                   "type_tax_use": "purchase", "company_id": self.company.id})
        for line in lines:
            self.env["product.product"].create({
                "name": line["description"], "default_code": line["product_code"], "sale_ok": True, "purchase_ok": True,
                "taxes_id": [(6, 0, sale_tax.ids)], "supplier_taxes_id": [(6, 0, purchase_tax.ids)]})
        for doc_type, model in (("customer_order", "sale.order"), ("vendor_quote", "purchase.order")):
            if model not in self.env:
                continue
            doc = self._doc("sample_customer_order.pdf")
            self._read(doc, dict(answer("order"), document_type=doc_type, lines=lines))
            doc.action_create()
            order = self.env[model].browse(doc.res_id)
            self.assertEqual(doc.res_model, model)
            self.assertAlmostEqual(order.amount_tax, 0.0, places=2)
            self.assertAlmostEqual(order.amount_total, 4561.0, places=2)

    def test_missing_products_block_orders(self):
        if "sale.order" not in self.env:
            self.skipTest("Sales is not installed")
        data = answer("order")
        for line in data["lines"]:
            line["product_code"] = "DOCCRAFT-" + line["product_code"]
            line["description"] = "Unknown " + line["description"]
        doc = self._doc("sample_customer_order.pdf")
        self._read(doc, data)
        self.assertEqual(doc.check_state, "error")
        with self.assertRaises(UserError):
            doc.action_create()
        doc.action_create_partner()
        action = doc.action_create_products()
        wizard = self.env[action["res_model"]].browse(action["res_id"])
        self.assertEqual(len(wizard.line_ids), 3)
        tracked = "stock.quant" in self.env
        self.assertEqual(set(wizard.line_ids.mapped("kind")), {"storable" if tracked else "consu"})
        wizard.line_ids[1].kind = "service"
        wizard.action_confirm()
        self.assertTrue(all(doc.line_ids.mapped("product_id")))
        products = doc.line_ids.mapped("product_id")
        self.assertEqual(products[1].type, "service")
        if tracked:
            first = products[0]
            self.assertTrue(first.is_storable if "is_storable" in first._fields else first.type == "product")
        doc.action_create()
        self.assertEqual(doc.state, "done")

    def test_reading_checked_against_the_pdf_text(self):
        doc = self._doc()
        self._read(doc, answer("bill"))
        self.assertIn("NW-2026-04817", doc.text_layer)
        self.assertIn("printed in the PDF", doc.check_data)
        # the answer of another document: refused
        wrong = self._doc()
        data = answer("bill")
        data.update(number="INV-2026-0391", total=82.95, subtotal=79.0, tax_total=3.95)
        self._read(wrong, data)
        self.assertEqual(wrong.check_state, "error")
        self.assertIn("does not match the document", wrong.check_data)

    def test_access_rights_of_the_target_app(self):
        if "sale.order" not in self.env:
            self.skipTest("Sales is not installed")
        Users = self.env["res.users"].with_context(no_reset_password=True)
        groups = "group_ids" if "group_ids" in Users._fields else "groups_id"
        user = Users.create({"name": "Billing only", "login": "doccraft_billing", groups: [(6, 0, [
            self.env.ref("base.group_user").id, self.env.ref("account.group_account_invoice").id])]})
        if user.has_group("sales_team.group_sale_salesman"):
            self.skipTest("Invoicing users are sales users in this database")
        doc = self._doc("sample_customer_order.pdf").with_user(user)
        fake = FakeProvider(answer("order"))
        with patch.dict(ai_providers.PROVIDERS, {"anthropic": fake}):
            doc.action_read()
        self.assertEqual(doc.target, "sale")
        self.assertEqual(doc.my_check_state, "error")
        self.assertIn("Sales app", doc.checks_html)
        with self.assertRaises(UserError):
            doc.action_create()

    def test_failure_is_kept_on_the_document(self):
        doc = self._doc()
        self._read(doc, error="Claude refused the API key.")
        self.assertEqual(doc.state, "error")
        self.assertIn("refused", doc.error)
        log = self.env["doccraft.ai.log"].search([], limit=1)
        self.assertFalse(log.success)

    def test_not_configured(self):
        set_param(self.env, "doccraft_ai.api_key", False)
        doc = self._doc()
        self._read(doc, answer("bill"))
        self.assertEqual(doc.state, "error")
        self.assertIn("not connected", doc.error)

    def test_daily_limit(self):
        set_param(self.env, "doccraft_ai.daily_limit", "1")
        first, second = self._doc(), self._doc()
        self._read(first, answer("bill"))
        self._read(second, answer("bill"))
        self.assertEqual(first.state, "review")
        self.assertEqual(second.state, "error")
        self.assertIn("limit", second.error)

    def test_auto_create(self):
        set_param(self.env, "doccraft_ai.auto_create", "True")
        vendor = self.env["res.partner"].create({"name": "Northwind Office Supplies GmbH", "vat": "DE811234565"})
        doc = self._doc()
        self._read(doc, answer("bill"))
        self.assertEqual(doc.check_state, "ok", doc.check_data)
        self.assertEqual(doc.state, "done")
        self.assertEqual(doc.move_id.partner_id, vendor)

    def test_own_company_document_refused(self):
        self.company.partner_id.vat = "DE811234565"
        doc = self._doc()
        self._read(doc, answer("bill"))
        self.assertEqual(doc.check_state, "error")

    def test_credit_note(self):
        data = answer("bill")
        data["document_type"] = "credit_note"
        data["number"] = "CN-1"
        doc = self._doc()
        self._read(doc, data)
        self.assertEqual(doc.target, "in_refund")
        doc.action_create()
        self.assertEqual(doc.move_id.move_type, "in_refund")
        self.assertAlmostEqual(doc.move_id.amount_total, 716.98, places=2)

    def test_unsupported_file(self):
        with self.assertRaises(UserError):
            self._doc("notes.txt", raw=b"just some text")

    def test_samples_without_key(self):
        set_param(self.env, "doccraft_ai.api_key", False)
        self.Document.action_load_samples()
        samples = self.Document.search([("source", "=", "sample")])
        self.assertGreaterEqual(len(samples), 2)
        self.assertEqual(set(samples.mapped("state")), {"review"})

    def test_email_alias(self):
        Settings = self.env["doccraft.settings"]
        settings = Settings.create({"alias_name": "doccraft-bills-test", "provider": "anthropic"})
        settings.action_save()
        self.assertEqual(Settings._alias().alias_name, "doccraft-bills-test")
        msg = {"subject": "Invoice", "from": "billing@northwind.example", "email_from": "billing@northwind.example",
               "body": "", "attachments": [("bill.pdf", sample("sample_vendor_bill.pdf"), {}),
                                            ("receipt.jpg", sample("sample_receipt.jpg"), {}),
                                            ("notes.txt", b"text", {})]}
        before = self.Document.search_count([])
        self.Document.message_new(msg)
        self.assertEqual(self.Document.search_count([]) - before, 2)
        fake = FakeProvider(answer("bill"))
        with patch.dict(ai_providers.PROVIDERS, {"anthropic": fake}):
            self.Document._cron_read()
        self.assertEqual(len(fake.calls), 2)

    def test_settings_keep_the_key_secret(self):
        settings = self.env["doccraft.settings"].create({"new_key": "sk-ant-secret-9876", "provider": "gemini"})
        settings.action_save()
        values = self.env["doccraft.settings"].default_get(["key_hint", "provider", "new_key"])
        self.assertEqual(values["key_hint"], "••••9876")
        self.assertNotIn("new_key", values)
        self.assertEqual(self.env["doccraft.ai"]._settings()["model"], "gemini-2.5-flash")

    def test_helpers(self):
        self.assertEqual(matching.to_float("1.234,50"), 1234.5)
        self.assertEqual(matching.to_float("1,234.50"), 1234.5)
        self.assertEqual(matching.to_float("12,5"), 12.5)
        self.assertTrue(matching.same_vat("DE 811.234.567", "811234567"))
        self.assertFalse(matching.same_vat("DE811234565", "FR811234567"[:5]))
        self.assertGreater(matching.similarity("Northwind GmbH", "NORTHWIND"), 0.9)
        self.assertEqual(matching.email_domain("a@gmail.com"), "")
        self.assertEqual(files.sniff(b"%PDF-1.4"), "application/pdf")
        prepared = files.prepare(sample("sample_receipt.jpg"), "r.jpg")
        self.assertEqual(prepared["mimetype"], "image/jpeg")


@tagged("post_install", "-at_install", "doccraft_ai")
class TestProviders(TransactionCase):
    """The request each provider receives (no network: requests.post is replaced)."""

    def _capture(self, provider, reply):
        sent = {}

        class Response:
            status_code = 200
            headers = {}

            def json(self):
                return reply

        def post(url, headers=None, json=None, timeout=None):
            sent.update(url=url, headers=headers, body=json)
            return Response()

        file = {"name": "b.pdf", "mimetype": "application/pdf", "data": "JVBERi0="}
        with patch("odoo.addons.doccraft_ai.tools.ai_providers.requests.post", post):
            result = ai_providers.PROVIDERS[provider]("key", "model-x", "sys", "read", {"type": "object"},
                                                      files=[file])
        return sent, result

    def test_claude(self):
        sent, result = self._capture("anthropic", {"content": [{"type": "text", "text": '{"a": 1}'}],
                                                   "stop_reason": "end_turn", "usage": {"input_tokens": 5}})
        self.assertEqual(sent["body"]["messages"][0]["content"][0]["type"], "document")
        self.assertEqual(result["data"], {"a": 1})

    def test_openai(self):
        sent, result = self._capture("openai", {"output": [{"type": "message", "content": [
            {"type": "output_text", "text": '{"a": 2}'}]}], "status": "completed"})
        self.assertEqual(sent["body"]["input"][0]["content"][0]["type"], "input_file")
        self.assertTrue(sent["body"]["input"][0]["content"][0]["file_data"].startswith("data:application/pdf;base64,"))
        self.assertEqual(result["data"], {"a": 2})

    def test_gemini(self):
        sent, result = self._capture("gemini", {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": '{"a": 3}'}]}}]})
        self.assertEqual(sent["body"]["contents"][0]["parts"][0]["inlineData"]["mimeType"], "application/pdf")
        self.assertEqual(result["data"], {"a": 3})
