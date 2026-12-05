"""A document read by AI, its review, and the record created from it."""

import hashlib
import json
import logging
import re
from collections import Counter
from datetime import timedelta

from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare

from ..tools import files as doc_files
from ..tools import matching
from .doccraft_ai import get_param, in_test

_logger = logging.getLogger(__name__)

DOC_TYPES = [
    ("vendor_bill", "Vendor bill"),
    ("credit_note", "Credit note"),
    ("receipt", "Receipt"),
    ("customer_order", "Customer order"),
    ("vendor_quote", "Vendor quotation"),
    ("other", "Other"),
]
TARGETS = [
    ("in_invoice", "Vendor bill"),
    ("in_refund", "Vendor credit note"),
    ("expense", "Expense"),
    ("sale", "Sales quotation"),
    ("purchase", "Purchase order"),
]
#: model created for each target, and what the targets need installed
TARGET_MODELS = {
    "in_invoice": "account.move", "in_refund": "account.move", "expense": "hr.expense",
    "sale": "sale.order", "purchase": "purchase.order",
}
TARGET_APPS = {"expense": "Expenses", "sale": "Sales", "purchase": "Purchase"}
MAX_LINES = 300
#: amounts are equal when they differ by less than this, or 0.5 % of the total
TOLERANCE = 0.05


class DoccraftDocument(models.Model):
    _name = "doccraft.document"
    _description = "Document"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "id desc"
    _rec_name = "name"
    _check_company_auto = True

    name = fields.Char(string="Document", compute="_compute_name", store=True)
    company_id = fields.Many2one("res.company", required=True, index=True, default=lambda self: self.env.company)
    user_id = fields.Many2one("res.users", string="Uploaded by", default=lambda self: self.env.user, index=True)
    state = fields.Selection(
        [
            ("new", "To read"),
            ("review", "To review"),
            ("done", "Done"),
            ("error", "Not read"),
            ("cancel", "Cancelled"),
        ],
        default="new", required=True, index=True, tracking=True, copy=False, group_expand="_expand_states",
    )
    source = fields.Selection(
        [("upload", "Upload"), ("email", "Email"), ("sample", "Sample")], default="upload", required=True,
    )
    sample_code = fields.Char(copy=False)

    # --- the file ---
    file = fields.Binary(string="File", attachment=True, required=True, copy=False)
    filename = fields.Char(string="File name")
    mimetype = fields.Char(compute="_compute_file_info", store=True)
    is_pdf = fields.Boolean(compute="_compute_file_info", store=True)
    file_hash = fields.Char(compute="_compute_file_info", store=True, index=True)
    preview_image = fields.Binary(string="Picture", compute="_compute_preview_image")
    thumbnail = fields.Image(compute="_compute_thumbnail", store=True, attachment=True, max_width=320, max_height=320)

    # --- the reading ---
    doc_type = fields.Selection(DOC_TYPES, string="Document type", tracking=True)
    target = fields.Selection(
        TARGETS, string="Create as", tracking=True,
        help="What DocCraft AI creates from the document: a vendor bill or credit note (Invoicing), an expense "
             "(Expenses app), a sales quotation (Sales app) or a purchase order (Purchase app). You need the "
             "access rights of that app.")
    summary = fields.Char()
    language = fields.Char()
    error = fields.Text(readonly=True, copy=False)
    uncertain = fields.Char(string="Unsure about", readonly=True)
    read_date = fields.Datetime(string="Read on", readonly=True, copy=False)
    read_seconds = fields.Float(string="Reading time", digits=(16, 1), readonly=True, copy=False)
    read_by = fields.Char(string="Read by", readonly=True, copy=False)
    answer = fields.Text(string="AI answer", readonly=True, copy=False, groups="account.group_account_manager")
    text_layer = fields.Text(string="Text of the PDF", readonly=True, copy=False,
                             help="Text found in the PDF itself, used to check the AI's reading. Empty for scans and pictures.")

    # --- who issued it ---
    partner_id = fields.Many2one("res.partner", string="Partner", tracking=True, check_company=True,
                                 help="The vendor (bills, receipts, quotations) or the customer (customer orders).")
    partner_match = fields.Selection(
        [("vat", "tax ID"), ("bank", "bank account"), ("email", "email domain"), ("name", "name"),
         ("similar", "similar name"), ("created", "created from the document")],
        string="Found by", readonly=True)
    issuer_name = fields.Char(string="Name on the document")
    issuer_vat = fields.Char(string="Tax ID")
    issuer_email = fields.Char(string="Email")
    issuer_phone = fields.Char(string="Phone")
    issuer_street = fields.Char(string="Street")
    issuer_city = fields.Char(string="City")
    issuer_zip = fields.Char(string="ZIP")
    issuer_country_id = fields.Many2one("res.country", string="Country")
    issuer_iban = fields.Char(string="Bank account")
    issuer_website = fields.Char(string="Website")
    recipient_name = fields.Char(string="Addressed to")
    recipient_vat = fields.Char(string="Their tax ID")

    # --- header ---
    ref = fields.Char(string="Number", tracking=True)
    invoice_date = fields.Date(string="Date", tracking=True)
    date_due = fields.Date(string="Due date")
    currency_code = fields.Char(string="Currency on the document")
    currency_id = fields.Many2one("res.currency", string="Currency")
    currency_active = fields.Boolean(related="currency_id.active")
    order_reference = fields.Char(string="Order reference")
    payment_reference = fields.Char()
    payment_terms = fields.Char()
    amount_untaxed = fields.Monetary(string="Subtotal", currency_field="currency_id")
    amount_tax = fields.Monetary(string="Tax", currency_field="currency_id")
    amount_total = fields.Monetary(string="Total", currency_field="currency_id", tracking=True)
    line_ids = fields.One2many("doccraft.document.line", "document_id", string="Lines", copy=True)
    lines_untaxed = fields.Monetary(string="Lines subtotal", currency_field="currency_id",
                                    compute="_compute_lines_amounts")
    lines_tax = fields.Monetary(string="Lines tax", currency_field="currency_id", compute="_compute_lines_amounts")
    tax_use = fields.Char(compute="_compute_tax_use")

    # --- checks ---
    check_state = fields.Selection(
        [("ok", "Ready"), ("warning", "To check"), ("error", "To fix")],
        string="Checks", compute="_compute_checks", store=True,
    )
    check_data = fields.Text(compute="_compute_checks", store=True)
    checks_html = fields.Html(string="Checks ", compute="_compute_checks_html", sanitize=False)
    # the checks as the current user sees them: with their access rights (stored values are computed as superuser)
    my_check_state = fields.Selection(
        [("ok", "Ready"), ("warning", "To check"), ("error", "To fix")], compute="_compute_checks_html")
    check_summary = fields.Char(compute="_compute_checks_html")

    # --- result ---
    res_model = fields.Char(readonly=True, copy=False)
    res_id = fields.Integer(readonly=True, copy=False)
    result_name = fields.Char(string="Created", compute="_compute_result_name")
    move_id = fields.Many2one("account.move", string="Bill", readonly=True, copy=False, index=True)

    # ------------------------------------------------------------------
    # Computes
    # ------------------------------------------------------------------
    @api.depends("partner_id", "issuer_name", "ref", "filename")
    def _compute_name(self):
        for doc in self:
            who = doc.partner_id.name or doc.issuer_name
            if who and doc.ref:
                doc.name = "%s – %s" % (who, doc.ref)
            else:
                doc.name = who or doc.ref or doc.filename or _("Document")

    @api.depends("file", "filename")
    def _compute_file_info(self):
        for doc in self:
            raw = doc._raw()
            doc.mimetype = doc_files.sniff(raw, doc.filename) if raw else False
            doc.is_pdf = doc.mimetype == doc_files.PDF
            doc.file_hash = hashlib.sha1(raw).hexdigest() if raw else False

    @api.depends("file", "is_pdf")
    def _compute_preview_image(self):
        # a field of its own: Odoo 14 and 15 show a field once, with one widget
        for doc in self:
            doc.preview_image = doc.file if doc.file and not doc.is_pdf else False

    @api.depends("file")
    def _compute_thumbnail(self):
        for doc in self:
            raw = doc._raw()
            thumbnail = False
            if raw and (doc_files.sniff(raw, doc.filename) or "").startswith("image/"):
                try:
                    thumbnail = doc_files.prepare(raw, doc.filename)["data"]
                except doc_files.FileError:
                    thumbnail = False
            doc.thumbnail = thumbnail

    @api.depends("line_ids.price_subtotal", "line_ids.price_tax")
    def _compute_lines_amounts(self):
        for doc in self:
            doc.lines_untaxed = sum(doc.line_ids.mapped("price_subtotal"))
            doc.lines_tax = sum(doc.line_ids.mapped("price_tax"))

    @api.depends("target")
    def _compute_tax_use(self):
        for doc in self:
            doc.tax_use = "sale" if doc.target == "sale" else "purchase"

    @api.depends("res_model", "res_id")
    def _compute_result_name(self):
        for doc in self:
            record = doc._result()
            doc.result_name = record.display_name if record else False

    def _expand_states(self, states, domain, *args):
        """Inbox columns, always in the order of the work."""
        return ["new", "review", "error", "done"]

    # ------------------------------------------------------------------
    # Files
    # ------------------------------------------------------------------
    def _raw(self):
        self.ensure_one()
        return doc_files.field_bytes(self.file)

    @api.model_create_multi
    def create(self, vals_list):
        docs = super().create(vals_list)
        for doc in docs:
            if doc.file and not doc_files.is_supported(doc._raw(), doc.filename):
                raise UserError(_(
                    "%s cannot be read: only PDF files and pictures (JPEG, PNG, WebP, TIFF...) are supported.",
                    doc.filename or _("This file")))
        return docs

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------
    def action_read(self):
        """Read the documents with AI. Failures are kept on the document, not raised."""
        AI = self.env["doccraft.ai"]
        for doc in self:
            if doc.state == "done":
                continue
            started = fields.Datetime.now()
            try:
                if doc.source == "sample" and not AI._ready():
                    data, read_by = doc._sample_answer(), _("Sample (read in advance)")
                else:
                    settings = AI._check()
                    file = doc_files.prepare(doc._raw(), doc.filename)
                    data = AI._extract(file, document=doc)
                    read_by = "%s · %s" % (
                        {"anthropic": "Claude", "openai": "ChatGPT", "gemini": "Gemini"}[settings["provider"]],
                        settings["model"])
            except (UserError, doc_files.FileError) as exc:
                message = exc.args[0] if exc.args else str(exc)
                doc.write({"state": "error", "error": message})
                doc.message_post(body=_("Could not be read: %s", message))
                continue
            doc.text_layer = doc_files.pdf_text(doc._raw()) if doc.is_pdf else False
            doc._apply_answer(data)
            doc.write({
                "state": "review",
                "error": False,
                "read_date": fields.Datetime.now(),
                "read_seconds": (fields.Datetime.now() - started).total_seconds(),
                "read_by": read_by,
            })
            # sudo: the raw answer is kept for accounting administrators only, users may not write it
            doc.sudo().answer = json.dumps(data, ensure_ascii=False, indent=1)
            doc._auto_create()
        return True

    def _sample_answer(self):
        path = "doccraft_ai/static/samples/%s.json" % self.sample_code
        try:
            from odoo.tools.misc import file_open
            with file_open(path, "rb") as handle:
                return json.loads(handle.read().decode())
        except (OSError, ValueError) as exc:
            raise UserError(_("The sample's answer is missing.")) from exc

    def _apply_answer(self, data):
        """Fill the document from the provider's answer, then match it with Odoo's records."""
        self.ensure_one()
        issuer = data.get("issuer") or {}
        recipient = data.get("recipient") or {}
        text = matching.clean_text
        country = False
        if text(issuer.get("country_code")):
            country = self.env["res.country"].search(
                [("code", "=ilike", text(issuer.get("country_code"))[:2])], limit=1)
        doc_type = data.get("document_type") if data.get("document_type") in dict(DOC_TYPES) else "other"
        vals = {
            "doc_type": doc_type,
            "summary": text(data.get("summary"), 300),
            "language": text(data.get("language"), 10),
            "issuer_name": text(issuer.get("name"), 200),
            "issuer_vat": text(issuer.get("vat"), 40),
            "issuer_email": text(issuer.get("email"), 120),
            "issuer_phone": text(issuer.get("phone"), 60),
            "issuer_street": text(issuer.get("street"), 200),
            "issuer_city": text(issuer.get("city"), 100),
            "issuer_zip": text(issuer.get("zip"), 20),
            "issuer_country_id": country.id if country else False,
            "issuer_iban": text(issuer.get("iban"), 60),
            "issuer_website": text(issuer.get("website"), 120),
            "recipient_name": text(recipient.get("name"), 200),
            "recipient_vat": text(recipient.get("vat"), 40),
            "ref": text(data.get("number"), 80),
            "invoice_date": matching.to_date(data.get("date")),
            "date_due": matching.to_date(data.get("due_date")),
            "currency_code": text(data.get("currency"), 3).upper(),
            "order_reference": text(data.get("order_reference"), 80),
            "payment_reference": text(data.get("payment_reference"), 120),
            "payment_terms": text(data.get("payment_terms"), 120),
            "amount_untaxed": matching.to_float(data.get("subtotal")),
            "amount_tax": matching.to_float(data.get("tax_total")),
            "amount_total": matching.to_float(data.get("total")),
            "uncertain": ", ".join(u for u in (data.get("uncertain") or []) if isinstance(u, str))[:200],
        }
        vals["target"] = self._target_for(doc_type)
        vals["currency_id"] = self._find_currency(vals["currency_code"]).id
        if not vals["amount_untaxed"] and vals["amount_total"]:
            vals["amount_untaxed"] = vals["amount_total"] - vals["amount_tax"]
        include = bool(data.get("prices_include_tax"))
        lines = []
        for sequence, line in enumerate((data.get("lines") or [])[:MAX_LINES], start=1):
            if not isinstance(line, dict):
                continue
            quantity = matching.to_float(line.get("quantity")) or 1.0
            price = matching.to_float(line.get("unit_price"))
            rate = matching.to_float(line.get("tax_rate"))
            printed = matching.to_float(line.get("line_total"))
            if not price and printed:
                price = printed / quantity
            description = text(line.get("description"), 500) or _("Line %s", sequence)
            if include and rate:
                # Odoo lines are kept without tax: take it out of the printed price
                price = price / (1 + rate / 100.0)
                printed = (printed or price * quantity * (1 + rate / 100.0)) / (1 + rate / 100.0)
                if quantity != 1 and abs(round(price, 2) * quantity - round(printed, 2)) >= 0.005:
                    # a unit price rounded to cents would miss the total by a cent or more:
                    # one line for the whole amount, the quantity kept in its description
                    description = "%s × %s" % (("%g" % quantity), description)
                    quantity, price = 1.0, printed
            lines.append((0, 0, {
                "sequence": sequence,
                "name": description,
                "product_code": text(line.get("product_code"), 60),
                "quantity": quantity,
                "unit": text(line.get("unit"), 20),
                "price_unit": price,
                "discount": min(100.0, max(0.0, matching.to_float(line.get("discount_percent")))),
                "tax_rate": rate,
                "printed_total": printed,
            }))
        if not lines and vals["amount_total"]:
            # a receipt with only a total: one line for it
            rate = 0.0
            if vals["amount_untaxed"] and vals["amount_tax"]:
                rate = round(vals["amount_tax"] / vals["amount_untaxed"] * 100, 2)
            lines.append((0, 0, {
                "sequence": 1, "name": vals["summary"] or vals["issuer_name"] or _("Total"), "quantity": 1.0,
                "price_unit": vals["amount_untaxed"] or vals["amount_total"], "tax_rate": rate,
            }))
        self.line_ids.unlink()
        vals["line_ids"] = lines
        self.write(vals)
        self._match_partner()
        self._match_lines()

    def _target_for(self, doc_type):
        if doc_type == "credit_note":
            return "in_refund"
        if doc_type == "customer_order":
            return "sale" if "sale.order" in self.env else "in_invoice"
        if doc_type == "vendor_quote":
            return "purchase" if "purchase.order" in self.env else "in_invoice"
        if doc_type == "receipt" and "hr.expense" in self.env:
            if self.env["doccraft.ai"]._settings()["receipts"] == "expense":
                return "expense"
        return "in_invoice"

    def _find_currency(self, code):
        if not code:
            return self.company_id.currency_id
        Currency = self.env["res.currency"].with_context(active_test=False)
        return Currency.search([("name", "=", code)], limit=1) or self.company_id.currency_id

    # ------------------------------------------------------------------
    # Matching with Odoo's records
    # ------------------------------------------------------------------
    def _acc_field(self):
        """Bank account number field: account_number on Odoo 20, acc_number before."""
        return "account_number" if "account_number" in self.env["res.partner.bank"]._fields else "acc_number"

    def _partner_domain(self):
        return [("company_id", "in", [False, self.company_id.id])]

    def _match_partner(self):
        """Find the issuer among the contacts: tax ID, bank account, email domain, then name."""
        self.ensure_one()
        Partner = self.env["res.partner"]
        partner, how = Partner, False
        own = self.company_id.partner_id.commercial_partner_id
        if self.issuer_vat and len(matching.vat_key(self.issuer_vat)) >= 5:
            tail = matching.vat_key(self.issuer_vat)[-5:]
            candidates = Partner.search(self._partner_domain() + [("vat", "ilike", tail)], limit=50)
            found = candidates.filtered(lambda p: matching.same_vat(p.vat, self.issuer_vat))
            if found:
                partner, how = found[0].commercial_partner_id, "vat"
        if not partner and self.issuer_iban and len(matching.account_key(self.issuer_iban)) >= 6:
            banks = self.env["res.partner.bank"].search(
                [(self._acc_field(), "ilike", matching.account_key(self.issuer_iban)[-6:])], limit=20)
            banks = banks.filtered(
                lambda b: matching.account_key(b[self._acc_field()]) == matching.account_key(self.issuer_iban)
                and b.partner_id.active and b.partner_id.commercial_partner_id != own
                and (not b.partner_id.company_id or b.partner_id.company_id == self.company_id))
            if banks:
                partner, how = banks[0].partner_id.commercial_partner_id, "bank"
        if not partner:
            domain = matching.email_domain(self.issuer_email) or matching.web_domain(self.issuer_website)
            if domain:
                found = Partner.search(self._partner_domain() + [
                    "|", ("email", "=ilike", "%@" + domain), ("website", "ilike", domain)], limit=10)
                commercial = found.mapped("commercial_partner_id") - own
                if len(commercial) == 1:
                    partner, how = commercial, "email"
        if not partner and self.issuer_name:
            found = Partner.search(self._partner_domain() + [("name", "=ilike", self.issuer_name)], limit=5)
            commercial = found.mapped("commercial_partner_id") - own
            if len(commercial) == 1:
                partner, how = commercial, "name"
            else:
                words = [w for w in matching.name_key(self.issuer_name).split() if len(w) > 2]
                if words:
                    found = Partner.search(self._partner_domain() + [("name", "ilike", words[0])], limit=80)
                    best, score = Partner, 0.0
                    for candidate in found.mapped("commercial_partner_id") - own:
                        ratio = matching.similarity(candidate.name, self.issuer_name)
                        if ratio > score:
                            best, score = candidate, ratio
                    if score >= 0.86:
                        partner, how = best, "similar"
        self.write({"partner_id": partner.id or False, "partner_match": how or False})

    def _history(self):
        """What earlier records of the same partner used: line text -> product, account, taxes."""
        self.ensure_one()
        by_text, accounts, taxes = {}, Counter(), Counter()
        partner = self.partner_id.commercial_partner_id
        if not partner:
            return by_text, False, False
        if self.target == "sale":
            if "sale.order.line" not in self.env:
                return by_text, False, False
            lines = self.env["sale.order.line"].search([
                ("order_id.partner_id", "child_of", partner.id), ("product_id", "!=", False),
                ("company_id", "=", self.company_id.id)], order="id desc", limit=300)
            for line in lines:
                by_text.setdefault(matching.line_key(line.name), {"product": line.product_id})
            return by_text, False, False
        Line = self.env["account.move.line"]
        domain = [
            ("move_id.partner_id", "child_of", partner.id),
            ("move_id.move_type", "in", ("in_invoice", "in_refund")),
            ("move_id.state", "!=", "cancel"),
            ("company_id", "=", self.company_id.id),
        ]
        if "display_type" in Line._fields and "exclude_from_invoice_tab" not in Line._fields:
            domain.append(("display_type", "=", "product"))  # Odoo 16 and later
        else:
            domain += [("exclude_from_invoice_tab", "=", False), ("display_type", "=", False)]
        tax_field = "tax_ids"
        for line in Line.search(domain, order="id desc", limit=300):
            key = matching.line_key(line.name)
            entry = {"product": line.product_id, "account": line.account_id, "taxes": line[tax_field]}
            if key:
                by_text.setdefault(key, entry)
            if line.account_id:
                accounts[line.account_id.id] += 1
            if line[tax_field]:
                taxes[tuple(line[tax_field].ids)] += 1
        account = accounts and self.env["account.account"].browse(accounts.most_common(1)[0][0])
        common_taxes = taxes and self.env["account.tax"].browse(list(taxes.most_common(1)[0][0]))
        return by_text, account or False, common_taxes or False

    def _tax_for(self, rate, tax_use, cache):
        """The company's tax of that rate and use, or an empty recordset."""
        key = (round(rate, 3), tax_use)
        if key not in cache:
            company = self.company_id
            companies = company | (company.parent_ids if "parent_ids" in company._fields else company)
            taxes = self.env["account.tax"].search([
                ("type_tax_use", "=", tax_use), ("amount_type", "=", "percent"),
                ("company_id", "in", companies.ids)])
            found = taxes.filtered(lambda t: abs(t.amount - rate) < 0.001)
            plain = found.filtered(lambda t: not t.price_include)
            cache[key] = (plain or found)[:1]
        return cache[key]

    def _match_lines(self):
        """Product, taxes and account of every line, from the vendor's codes, the history and the names."""
        self.ensure_one()
        Product = self.env["product.product"]
        product_domain = [("company_id", "in", [False, self.company_id.id])]
        if self.target in ("sale",):
            product_domain.append(("sale_ok", "=", True))
        elif self.target in ("in_invoice", "in_refund", "purchase"):
            product_domain.append(("purchase_ok", "=", True))
        history, vendor_account, _vendor_taxes = self._history()
        tax_use = "sale" if self.target == "sale" else "purchase"
        cache = {}
        Info = self.env["product.supplierinfo"]
        info_partner = "partner_id" if Info._fields.get("partner_id") and \
            Info._fields["partner_id"].comodel_name == "res.partner" else "name"  # Odoo 14-15: "name"
        partner = self.partner_id.commercial_partner_id
        for line in self.line_ids:
            vals, note = {}, False
            product = Product
            code = line.product_code
            if code and partner and self.target != "sale":
                info = Info.search([(info_partner, "=", partner.id), ("product_code", "=ilike", code)], limit=1)
                if info:
                    product = info.product_id or info.product_tmpl_id.product_variant_id
                    note = "vendor_code"
            if not product and code:
                product = Product.search(product_domain + ["|", ("default_code", "=ilike", code),
                                                           ("barcode", "=", code)], limit=1)
                note = product and "reference" or note
            past = history.get(matching.line_key(line.name)) if history else None
            if not product and past and past.get("product"):
                product, note = past["product"], "history"
            if not product and line.name:
                found = Product.search(product_domain + [("name", "=ilike", line.name)], limit=2)
                if len(found) == 1:
                    product, note = found, "name"
            vals["product_id"] = product.id or False
            # taxes: the printed rate first, else what this partner's lines usually have
            taxes = self.env["account.tax"]
            if line.tax_rate:
                taxes = self._tax_for(line.tax_rate, tax_use, cache)
            elif past and past.get("taxes") and self.amount_tax:
                taxes = past["taxes"]
            vals["tax_ids"] = [(6, 0, taxes.ids)]
            # account (bills): earlier lines with the same text, the product's, then the vendor's usual one
            if self.target in ("in_invoice", "in_refund"):
                account = (past or {}).get("account")
                if not account and product:
                    accounts = product.product_tmpl_id.with_company(self.company_id)._get_product_accounts()
                    account = accounts.get("expense")
                account = account or vendor_account
                vals["account_id"] = account.id if account else False
            if not note and past:
                note = "history"
            vals["match_note"] = note or False
            line.write(vals)

    # ------------------------------------------------------------------
    # Checks
    # ------------------------------------------------------------------
    @api.depends(
        "state", "target", "partner_id", "issuer_name", "issuer_vat", "issuer_iban", "recipient_vat", "ref",
        "invoice_date", "currency_id", "currency_code", "amount_untaxed", "amount_tax", "amount_total",
        "uncertain", "file_hash", "text_layer", "doc_type", "line_ids.price_subtotal", "line_ids.price_tax", "line_ids.product_id",
        "line_ids.tax_ids", "line_ids.tax_rate", "line_ids.account_id",
    )
    def _compute_checks(self):
        for doc in self:
            if doc.state not in ("review", "done"):
                doc.check_state = False
                doc.check_data = False
                continue
            checks = doc._checks()
            levels = {check["level"] for check in checks}
            doc.check_state = "error" if "error" in levels else ("warning" if "warning" in levels else "ok")
            doc.check_data = json.dumps(checks)

    def _close(self, a, b):
        precision = self.currency_id.rounding if self.currency_id else 0.01
        tolerance = max(TOLERANCE, abs(b) * 0.005, precision)
        return abs(a - b) <= tolerance

    def _money(self, amount):
        currency = self.currency_id or self.company_id.currency_id
        return "%s %s" % (currency.name or "", "{:,.{}f}".format(amount, currency.decimal_places or 2))

    def _checks(self):
        """What a person would check before recording the document: [{"level", "text"}]."""
        self.ensure_one()
        checks = []

        def add(level, text):
            checks.append({"level": level, "text": text})

        settings = self.env["doccraft.ai"]._settings()
        role = _("customer") if self.target == "sale" else _("vendor")
        own = self.company_id.partner_id
        # who
        if self.issuer_vat and own.vat and matching.same_vat(self.issuer_vat, own.vat) and self.target != "sale":
            add("error", _("This document was issued by your own company: it is not a %s's document.", role))
        if self.partner_id:
            add("ok", _("%(role)s: %(name)s (found by %(how)s).", role=role.capitalize(), name=self.partner_id.name,
                        how=dict(self._fields["partner_match"]._description_selection(self.env)).get(
                            self.partner_match) or _("you")))
        elif self.issuer_name and settings["create_partners"]:
            add("warning", _("New %(role)s: %(name)s will be created with the details of the document.",
                             role=role, name=self.issuer_name))
        else:
            add("error", _("Choose the %s.", role))
        if self.partner_id and self.issuer_vat and self.partner_id.vat and \
                not matching.same_vat(self.partner_id.vat, self.issuer_vat):
            add("warning", _("The tax ID on the document (%(doc)s) differs from the contact's (%(contact)s).",
                             doc=self.issuer_vat, contact=self.partner_id.vat))
        # bank account changed: a classic fraud
        if self.target in ("in_invoice", "in_refund") and self.partner_id and self.issuer_iban:
            known = self.partner_id.commercial_partner_id.bank_ids
            if known and not any(matching.account_key(b[self._acc_field()]) == matching.account_key(self.issuer_iban)
                                 for b in known):
                add("warning", _(
                    "The bank account on the document (%s) is not one of this vendor's known accounts. "
                    "Confirm it with the vendor before paying: changed bank details are a common fraud.",
                    self.issuer_iban))
            elif known:
                add("ok", _("The bank account matches the one known for this vendor."))
        if self.recipient_vat and own.vat and not matching.same_vat(self.recipient_vat, own.vat) \
                and self.target != "sale":
            add("warning", _("The document is addressed to %(name)s (tax ID %(vat)s), not to your company.",
                             name=self.recipient_name or "?", vat=self.recipient_vat))
        # duplicates
        duplicate = self._duplicate()
        if duplicate:
            add("error", _("Already recorded: %s.", duplicate.display_name))
        elif self.partner_id and self.ref and self.target in ("in_invoice", "in_refund", "sale"):
            add("ok", _("Not recorded yet: nothing else from this %(role)s has the number %(ref)s.",
                        role=role, ref=self.ref))
        same_file = self.search([("file_hash", "=", self.file_hash), ("id", "!=", self.id),
                                 ("state", "!=", "cancel"), ("company_id", "=", self.company_id.id)], limit=1) \
            if self.file_hash and self.id else self.browse()
        if same_file:
            add("warning", _("The same file was uploaded before: %s.", same_file.display_name))
        # dates and number
        if not self.ref and self.target in ("in_invoice", "in_refund"):
            add("warning", _("No document number found."))
        if not self.invoice_date:
            add("warning", _("No date found."))
        elif self.invoice_date > fields.Date.context_today(self) + timedelta(days=1):
            add("warning", _("The date is in the future: %s.", self.invoice_date))
        elif self.invoice_date < fields.Date.context_today(self) - timedelta(days=365):
            add("warning", _("The document is dated %s, more than a year ago: is it the right one?", self.invoice_date))
        elif self.date_due and self.date_due < self.invoice_date:
            add("warning", _("The due date is before the document's date."))
        # currency
        if self.currency_code and (not self.currency_id or self.currency_id.name != self.currency_code):
            add("error", _("The currency %s is unknown in Odoo.", self.currency_code))
        elif self.currency_id and not self.currency_id.active:
            add("error", _("The currency %s is not active: activate it in the accounting settings.",
                           self.currency_id.name))
        # amounts
        if self.line_ids:
            if self.amount_untaxed and self._close(self.lines_untaxed, self.amount_untaxed):
                add("ok", _("The lines add up to the subtotal (%s).", self._money(self.amount_untaxed)))
            elif self.amount_untaxed:
                add("warning", _("The lines add up to %(lines)s, the document's subtotal is %(doc)s.",
                                 lines=self._money(self.lines_untaxed), doc=self._money(self.amount_untaxed)))
            if self.amount_total:
                total = self.lines_untaxed + self.lines_tax
                rounding = self.currency_id.rounding if self.currency_id else 0.01
                if abs(total - self.amount_total) < rounding / 2:
                    add("ok", _("With taxes, Odoo's total matches the document: %s.", self._money(self.amount_total)))
                elif self._close(total, self.amount_total):
                    add("ok", _("With taxes, Odoo's total is %(odoo)s, the document's %(doc)s: a rounding "
                                "difference you can adjust on the tax line.",
                                odoo=self._money(total), doc=self._money(self.amount_total)))
                else:
                    add("warning", _("With taxes, Odoo's total would be %(odoo)s; the document says %(doc)s.",
                                     odoo=self._money(total), doc=self._money(self.amount_total)))
        else:
            add("error", _("The document has no lines."))
        missing_tax = self.line_ids.filtered(lambda l: l.tax_rate and not l.tax_ids)
        if missing_tax:
            add("warning", _("No %(use)s tax of %(rates)s %% found: choose the tax of these lines.",
                             use=_("sales") if self.target == "sale" else _("purchase"),
                             rates=", ".join(sorted({("%g" % r) for r in missing_tax.mapped("tax_rate")}))))
        elif self.line_ids.filtered("tax_ids"):
            add("ok", _("Taxes found for every line: %s.", ", ".join(self.line_ids.mapped("tax_ids.name"))))
        matched = self.line_ids.filtered("product_id")
        if self.target in ("in_invoice", "in_refund") and matched:
            add("ok", _("%(matched)s of %(all)s lines matched to your products; the others are booked on the "
                        "vendor's usual account.", matched=len(matched), all=len(self.line_ids))
                if len(matched) < len(self.line_ids) else
                _("Every line matched to one of your products."))
        if self.target in ("sale", "purchase", "expense"):
            no_product = self.line_ids.filtered(lambda l: not l.product_id)
            if no_product and self.target != "expense":
                add("error", _("%s line(s) without a product: choose them, or press \"Create missing products\".",
                               len(no_product)))
        if self.target in TARGET_APPS and TARGET_MODELS[self.target] not in self.env:
            add("error", _("Install the %s app to create this kind of record.", TARGET_APPS[self.target]))
        self._doccraft_check_text(add)
        self._doccraft_check_access(add)
        if self.doc_type == "other":
            add("warning", _("This does not look like a bill, receipt or order: check that it is the right file."))
        if self.uncertain:
            add("warning", _("The AI was unsure about: %s. Compare with the document.", self.uncertain))
        return checks

    def _doccraft_check_text(self, add):
        """Is what the AI read printed in the PDF? Catches a reading that belongs to another document."""
        text = self.text_layer or ""
        if len(text.strip()) < 40:
            return
        compact = re.sub(r"[^0-9a-z]", "", text.lower())
        ref_found = None
        if self.ref and len(re.sub(r"[^0-9a-z]", "", self.ref.lower())) >= 2:
            ref_found = re.sub(r"[^0-9a-z]", "", self.ref.lower()) in compact
        total_found = None
        if self.amount_total:
            numbers = {round(matching.to_float(n), 2) for n in re.findall(r"\d[\d.,' ]*\d|\d", text)}
            total_found = any(abs(n - self.amount_total) < 0.006 for n in numbers)
        if ref_found is False and total_found is False:
            add("error", _("Neither the number %(ref)s nor the total %(total)s is printed in this PDF: the reading does "
                           "not match the document. Press \"Read again\".",
                           ref=self.ref, total=self._money(self.amount_total)))
        elif ref_found is False:
            add("warning", _("The number %s is not printed in this PDF as read: compare with the document.", self.ref))
        elif total_found is False:
            add("warning", _("The total %s is not printed in this PDF as read: compare with the document.",
                             self._money(self.amount_total)))
        elif ref_found or total_found:
            add("ok", _("The number and the total read by the AI are printed in the PDF."))

    def _doccraft_can_create(self, model):
        """May the current user create records of ``model``? (Odoo 14 to 20)"""
        Model = self.env[model]
        if hasattr(Model, "has_access"):  # Odoo 18 and later
            return Model.has_access("create")
        return Model.check_access_rights("create", raise_exception=False)

    def _doccraft_check_access(self, add):
        model = TARGET_MODELS.get(self.target)
        if not model or model not in self.env or self._doccraft_can_create(model):
            return
        what = dict(self._fields["target"]._description_selection(self.env)).get(self.target)
        app = {"in_invoice": _("Invoicing"), "in_refund": _("Invoicing"), "expense": _("Expenses"),
               "sale": _("Sales"), "purchase": _("Purchase")}[self.target]
        add("error", _("You may not create a %(what)s: you need access rights in the %(app)s app. Ask an "
                       "administrator, or let a colleague who has them create it.", what=what.lower(), app=app))

    def _duplicate(self):
        """A bill or order of the same partner with the same number."""
        self.ensure_one()
        partner = self.partner_id.commercial_partner_id
        if not partner or not self.ref:
            return False
        if self.target in ("in_invoice", "in_refund"):
            moves = self.env["account.move"].search([
                ("move_type", "=", self.target), ("partner_id", "child_of", partner.id),
                ("ref", "=ilike", self.ref), ("state", "!=", "cancel"), ("company_id", "=", self.company_id.id),
                ("id", "!=", self.move_id.id or 0)], limit=1)
            return moves or False
        if self.target == "sale" and "sale.order" in self.env:
            orders = self.env["sale.order"].search([
                ("partner_id", "child_of", partner.id), ("client_order_ref", "=ilike", self.ref),
                ("state", "!=", "cancel"), ("company_id", "=", self.company_id.id)], limit=1)
            if orders and not (self.res_model == "sale.order" and orders.id == self.res_id):
                return orders
        return False

    @api.depends("check_data")
    @api.depends_context("lang")
    def _compute_checks_html(self):
        icons = {"ok": ("✔", "#1e7e34"), "warning": ("!", "#b26a00"), "error": ("✖", "#c0392b")}
        for doc in self:
            # computed again, in the language of whoever looks at it
            checks = doc._checks() if doc.state in ("review", "done") and doc.id else []
            levels = {check["level"] for check in checks}
            doc.my_check_state = ("error" if "error" in levels else "warning" if "warning" in levels else "ok") \
                if checks else False
            if not checks:
                doc.checks_html = False
                doc.check_summary = False
                continue
            rows = []
            for check in checks:
                icon, color = icons.get(check["level"], icons["warning"])
                rows.append(Markup(
                    '<li style="list-style:none;margin:0 0 6px 0;display:flex;align-items:flex-start;">'
                    '<span style="flex:0 0 20px;width:20px;height:20px;margin-top:1px;margin-inline-end:8px;border-radius:10px;'
                    'text-align:center;line-height:20px;font-size:12px;font-weight:bold;color:#fff;'
                    'background:%s;">%s</span><span>%s</span></li>') % (color, icon, check["text"]))
            doc.checks_html = Markup('<ul style="padding:0;margin:0;">%s</ul>') % Markup("").join(rows)
            passed = len([c for c in checks if c["level"] == "ok"])
            doc.check_summary = _("%(ok)s of %(all)s checks passed", ok=passed, all=len(checks))

    # ------------------------------------------------------------------
    # Creating the record
    # ------------------------------------------------------------------
    def _auto_create(self):
        """Settings › "Create automatically": when every check passes, without anyone reviewing."""
        self.ensure_one()
        if self.state != "review" or self.check_state != "ok":
            return
        if not self.env["doccraft.ai"]._settings()["auto_create"]:
            return
        try:
            with self.env.cr.savepoint():
                self.action_create()
        except UserError as exc:
            self.message_post(body=_("Not created automatically: %s", exc.args[0] if exc.args else exc))

    def _partner_vals(self):
        vals = {
            "name": self.issuer_name,
            "is_company": True,
            "vat": self.issuer_vat or False,
            "email": self.issuer_email or False,
            "phone": self.issuer_phone or False,
            "street": self.issuer_street or False,
            "city": self.issuer_city or False,
            "zip": self.issuer_zip or False,
            "country_id": self.issuer_country_id.id or False,
            "website": self.issuer_website or False,
        }
        if self.target == "sale":
            vals["customer_rank"] = 1
        else:
            vals["supplier_rank"] = 1
        return vals

    def action_create_partner(self):
        """Create the vendor or customer from the details read on the document."""
        for doc in self:
            if doc.partner_id or not doc.issuer_name:
                continue
            Partner = self.env["res.partner"]
            vals = doc._partner_vals()
            try:
                with self.env.cr.savepoint():
                    partner = Partner.create(vals)
            except Exception:  # an invalid VAT number refused by base_vat: keep it out
                vals["vat"] = False
                partner = Partner.create(vals)
                doc.message_post(body=_("The tax ID %s was refused by Odoo and left out.", doc.issuer_vat))
            Bank = self.env["res.partner.bank"].with_context(active_test=False)
            sanitized = "sanitized_account_number" if "sanitized_account_number" in Bank._fields else "sanitized_acc_number"
            known = doc.issuer_iban and Bank.search([(sanitized, "=", matching.account_key(doc.issuer_iban))], limit=1)
            if doc.issuer_iban and doc.target != "sale" and not known:
                try:
                    with self.env.cr.savepoint():
                        self.env["res.partner.bank"].create({"partner_id": partner.id, doc._acc_field(): doc.issuer_iban})
                except Exception:  # an account number Odoo refuses: the vendor is still useful
                    _logger.info("DocCraft AI: bank account %s not created", doc.issuer_iban)
            doc.write({"partner_id": partner.id, "partner_match": "created"})
            doc._match_lines()
        return True

    def action_create_products(self):
        """Create a product for each line that has none, from its description and code."""
        Product = self.env["product.product"]
        if not self._doccraft_can_create("product.product"):
            raise UserError(_("You may not create products. Choose existing products on the lines, or ask an "
                              "administrator for the rights to create them."))
        for doc in self:
            for line in doc.line_ids.filtered(lambda l: not l.product_id):
                vals = {
                    "name": line.name.split("\n")[0][:120],
                    "default_code": line.product_code or False,
                    "sale_ok": True,
                    "purchase_ok": True,
                }
                if doc.target == "sale":
                    vals["list_price"] = line.price_unit
                else:
                    vals["standard_price"] = line.price_unit
                product = Product.create(vals)
                if doc.partner_id and doc.target != "sale":
                    Info = self.env["product.supplierinfo"]
                    partner_field = "partner_id" if Info._fields.get("partner_id") and \
                        Info._fields["partner_id"].comodel_name == "res.partner" else "name"
                    Info.create({partner_field: doc.partner_id.commercial_partner_id.id,
                                 "product_tmpl_id": product.product_tmpl_id.id,
                                 "product_code": line.product_code or False, "price": line.price_unit})
                line.write({"product_id": product.id, "match_note": "created"})
        return True

    def action_create(self):
        """Create the bill, credit note, expense or order from the reviewed document."""
        for doc in self:
            if doc.state != "review":
                raise UserError(_("Only documents to review can be recorded."))
            if not doc.partner_id and doc.issuer_name and doc.env["doccraft.ai"]._settings()["create_partners"]:
                doc.action_create_partner()
            errors = [c["text"] for c in doc._checks() if c["level"] == "error"]
            if errors:
                raise UserError(_("Fix these points first:\n%s", "\n".join("• " + e for e in errors)))
            target = doc.target or "in_invoice"
            if target in ("in_invoice", "in_refund"):
                record = doc._create_move()
            elif target == "expense":
                record = doc._create_expense()
            elif target == "sale":
                record = doc._create_sale()
            else:
                record = doc._create_purchase()
            doc._attach_to(record)
            doc.write({
                "state": "done", "res_model": record._name, "res_id": record.id,
                "move_id": record.id if record._name == "account.move" else False,
            })
            doc.message_post(body=Markup(_("Recorded as %s.")) % Markup(
                '<a href="#" data-oe-model="%s" data-oe-id="%s">%s</a>') % (
                record._name, record.id, record.display_name))
            doc._learn()
        if len(self) == 1:
            return self.action_open_result()
        return True

    def action_create_ready(self):
        """Action menu: record every selected document whose checks have no error."""
        created, skipped = 0, 0
        for doc in self.filtered(lambda d: d.state == "review"):
            try:
                with self.env.cr.savepoint():
                    doc.action_create()
                created += 1
            except UserError as exc:
                skipped += 1
                doc.message_post(body=_("Not recorded: %s", exc.args[0] if exc.args else exc))
        message = _("%s document(s) recorded.", created)
        if skipped:
            message += " " + _("%s need(s) your review first.", skipped)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("DocCraft AI"), "message": message,
                       "type": "success" if not skipped else "warning", "sticky": False,
                       "next": {"type": "ir.actions.client", "tag": "reload"}},
        }

    def _tax_command(self, line):
        return [(6, 0, line.tax_ids.ids)]

    def _create_move(self):
        Move = self.env["account.move"].with_company(self.company_id).with_context(
            default_move_type=self.target)
        Line = self.env["account.move.line"]
        vals = {
            "move_type": self.target,
            "partner_id": self.partner_id.id,
            "ref": self.ref or False,
            "invoice_date": self.invoice_date or False,
            "currency_id": self.currency_id.id,
            "invoice_origin": self.order_reference or False,
            "company_id": self.company_id.id,
            "invoice_line_ids": [],
        }
        if "payment_reference" in Move._fields and self.payment_reference:
            vals["payment_reference"] = self.payment_reference
        if self.date_due and self.date_due != self.invoice_date:
            vals["invoice_date_due"] = self.date_due
            vals["invoice_payment_term_id"] = False
        bank = self.issuer_iban and self.partner_id.commercial_partner_id.bank_ids.filtered(
            lambda b: matching.account_key(b[self._acc_field()]) == matching.account_key(self.issuer_iban))
        if bank and "partner_bank_id" in Move._fields:
            vals["partner_bank_id"] = bank[0].id
        for line in self.line_ids:
            line_vals = {
                "name": line.name,
                "quantity": line.quantity,
                "price_unit": line.price_unit,
                "discount": line.discount,
                "tax_ids": self._tax_command(line),
            }
            if line.product_id:
                line_vals["product_id"] = line.product_id.id
                if "product_uom_id" in Line._fields:
                    line_vals["product_uom_id"] = line.product_id.uom_id.id
            if line.account_id:
                line_vals["account_id"] = line.account_id.id
            vals["invoice_line_ids"].append((0, 0, line_vals))
        move = Move.create(vals)
        # the product may have brought its own name and taxes: keep what the document says
        for move_line, line in zip(move.invoice_line_ids.sorted("sequence"), self.line_ids):
            fix = {}
            if move_line.name != line.name:
                fix["name"] = line.name
            if set(move_line.tax_ids.ids) != set(line.tax_ids.ids):
                fix["tax_ids"] = [(6, 0, line.tax_ids.ids)]
            if float_compare(move_line.price_unit, line.price_unit, precision_digits=6):
                fix["price_unit"] = line.price_unit
            if line.account_id and move_line.account_id != line.account_id:
                fix["account_id"] = line.account_id.id
            if fix:
                move_line.write(fix)
        if self.amount_total and not self._close(move.amount_total, self.amount_total):
            move.message_post(body=_(
                "DocCraft AI: the total of the document is %(doc)s, Odoo computes %(odoo)s. Check the taxes "
                "and the rounding before posting.", doc=self._money(self.amount_total), odoo=self._money(move.amount_total)))
        return move

    def _create_expense(self):
        Expense = self.env["hr.expense"]
        employee = self.env.user.employee_id if "employee_id" in self.env.user._fields else False
        employee = employee or self.env["hr.employee"].search([("user_id", "=", self.env.uid)], limit=1)
        if not employee:
            raise UserError(_("Your user is not linked to an employee: expenses need one."))
        total = self.amount_total or (self.lines_untaxed + self.lines_tax)
        vals = {
            "name": (self.issuer_name or _("Receipt")) + (" – %s" % self.ref if self.ref else ""),
            "employee_id": employee.id,
            "date": self.invoice_date or fields.Date.context_today(self),
            "currency_id": self.currency_id.id,
            "company_id": self.company_id.id,
        }
        product = self.env.ref("hr_expense.product_product_no_cost", raise_if_not_found=False) \
            or self.env["product.product"].search([("can_be_expensed", "=", True)], limit=1)
        if product:
            vals["product_id"] = product.id
        if "unit_amount" in Expense._fields:  # Odoo 14 to 16
            vals.update(unit_amount=total, quantity=1)
            if "reference" in Expense._fields and self.ref:
                vals["reference"] = self.ref
        else:
            vals["total_amount_currency"] = total
            vals["quantity"] = 1
        taxes = self.line_ids.mapped("tax_ids")
        if taxes and "tax_ids" in Expense._fields:
            vals["tax_ids"] = [(6, 0, taxes.ids)]
        if "description" in Expense._fields:
            vals["description"] = self.summary or False
        expense = Expense.create(vals)
        if "unit_amount" not in Expense._fields and float_compare(
                expense.total_amount_currency, total, precision_digits=2):
            expense.write({"total_amount_currency": total})
        return expense

    def _order_line_vals(self, line, Line, qty_field):
        vals = {"product_id": line.product_id.id, "name": line.name, qty_field: line.quantity,
                "price_unit": line.price_unit}
        if "discount" in Line._fields:
            vals["discount"] = line.discount
        uom_field = "product_uom_id" if "product_uom_id" in Line._fields else "product_uom"
        if uom_field in Line._fields:
            uom = line.product_id.uom_id
            if uom_field == "product_uom" and getattr(line.product_id, "uom_po_id", False) and qty_field == "product_qty":
                uom = line.product_id.uom_po_id
            vals[uom_field] = uom.id
        tax_field = next(f for f in ("tax_ids", "taxes_id", "tax_id") if f in Line._fields)
        if line.tax_ids:
            vals[tax_field] = [(6, 0, line.tax_ids.ids)]
        return vals

    def _create_sale(self):
        Order = self.env["sale.order"].with_company(self.company_id)
        Line = self.env["sale.order.line"]
        vals = {
            "partner_id": self.partner_id.id,
            "client_order_ref": self.ref or False,
            "company_id": self.company_id.id,
            "order_line": [(0, 0, self._order_line_vals(line, Line, "product_uom_qty")) for line in self.line_ids],
        }
        order = Order.create(vals)
        self._keep_prices(order.order_line, Line)
        return order

    def _create_purchase(self):
        Order = self.env["purchase.order"].with_company(self.company_id)
        Line = self.env["purchase.order.line"]
        lines = []
        for line in self.line_ids:
            vals = self._order_line_vals(line, Line, "product_qty")
            vals["date_planned"] = fields.Datetime.now()
            lines.append((0, 0, vals))
        order = Order.create({
            "partner_id": self.partner_id.id,
            "partner_ref": self.ref or False,
            "currency_id": self.currency_id.id,
            "company_id": self.company_id.id,
            "order_line": lines,
        })
        self._keep_prices(order.order_line, Line)
        return order

    def _keep_prices(self, order_lines, Line):
        """Pricelists and vendor prices may have changed the prices: keep the document's."""
        for order_line, line in zip(order_lines, self.line_ids):
            fix = {}
            if float_compare(order_line.price_unit, line.price_unit, precision_digits=6):
                fix["price_unit"] = line.price_unit
            if order_line.name != line.name:
                fix["name"] = line.name
            if fix:
                order_line.write(fix)

    def _attach_to(self, record):
        attachment = self.env["ir.attachment"].create({
            "name": self.filename or "%s.pdf" % (self.ref or "document"),
            "raw": self._raw(),
            "res_model": record._name,
            "res_id": record.id,
        })
        if hasattr(record, "message_post"):
            record.message_post(
                body=_("Created by DocCraft AI from %s.", self.filename or _("a document")),
                attachment_ids=[attachment.id])
        if "message_main_attachment_id" in record._fields and not record.message_main_attachment_id:
            record.message_main_attachment_id = attachment.id

    def _learn(self):
        """Remember the vendor's article codes: the next document of this vendor matches by code."""
        if self.target == "sale" or not self.partner_id:
            return
        Info = self.env["product.supplierinfo"]
        partner_field = "partner_id" if Info._fields.get("partner_id") and \
            Info._fields["partner_id"].comodel_name == "res.partner" else "name"
        partner = self.partner_id.commercial_partner_id
        for line in self.line_ids.filtered(lambda l: l.product_id and l.product_code):
            exists = Info.search([(partner_field, "=", partner.id), ("product_code", "=ilike", line.product_code)],
                                 limit=1)
            if not exists:
                Info.create({partner_field: partner.id, "product_tmpl_id": line.product_id.product_tmpl_id.id,
                             "product_id": line.product_id.id, "product_code": line.product_code,
                             "price": line.price_unit})

    # ------------------------------------------------------------------
    # Other buttons
    # ------------------------------------------------------------------
    def _result(self):
        self.ensure_one()
        if not self.res_model or not self.res_id or self.res_model not in self.env:
            return False
        record = self.env[self.res_model].browse(self.res_id).exists()
        return record or False

    def action_open_result(self):
        self.ensure_one()
        record = self._result()
        if not record:
            raise UserError(_("The record created from this document was deleted."))
        return {
            "type": "ir.actions.act_window",
            "res_model": record._name,
            "res_id": record.id,
            "views": [(False, "form")],
            "target": "current",
        }

    def action_activate_currency(self):
        """The document's currency exists in Odoo but is turned off: turn it on."""
        if not self.env.user.has_group("account.group_account_manager"):
            raise UserError(_("Only accounting administrators can activate a currency."))
        self.mapped("currency_id").filtered(lambda c: not c.active).sudo().write({"active": True})
        return True

    def action_cancel(self):
        self.write({"state": "cancel"})

    def action_reset(self):
        """Back to review (cancelled documents) or to reading (failed ones)."""
        for doc in self:
            if doc.state == "cancel" and doc.read_date:
                doc.state = "review"
            elif doc.state in ("cancel", "error"):
                doc.state = "new"
            elif doc.state == "done" and not doc._result():
                doc.write({"state": "review", "res_model": False, "res_id": False, "move_id": False})

    def action_read_again(self):
        self.filtered(lambda d: d.state != "done").write({"state": "new"})
        return self.action_read()

    @api.model
    def action_load_samples(self):
        """Empty inbox: three sample documents, read in advance, to try the review without a key."""
        samples = [
            ("bill", "sample_vendor_bill.pdf"),
            ("receipt", "sample_receipt.jpg"),
            ("order", "sample_customer_order.pdf"),
        ]
        from odoo.tools.misc import file_open
        docs = self.browse()
        for code, filename in samples:
            if "sale.order" not in self.env and code == "order":
                continue
            with file_open("doccraft_ai/static/samples/%s" % filename, "rb") as handle:
                raw = handle.read()
            docs |= self.create({"file": doc_files.to_field(raw), "filename": filename, "source": "sample",
                                 "sample_code": code})
        docs.action_read()
        return {
            "type": "ir.actions.act_window",
            "name": _("Documents"),
            "res_model": "doccraft.document",
            "views": [(False, "kanban"), (False, "list"), (False, "form")],
            "target": "current",
        }

    # ------------------------------------------------------------------
    # Email and background reading
    # ------------------------------------------------------------------
    @api.model
    def message_new(self, msg_dict, custom_values=None):
        """An email to the DocCraft alias: one document per PDF or picture attached."""
        values = dict(custom_values or {})
        attachments = [a for a in (msg_dict.get("attachments") or [])
                       if len(a) >= 2 and a[1] and doc_files.is_supported(
                           a[1] if isinstance(a[1], bytes) else a[1].encode(), a[0])]
        if not attachments:
            values.update({"state": "error", "source": "email",
                           "error": _("The email had no PDF or picture to read.")})
            # keep the email visible in the inbox: a 1x1 picture stands for the missing file
            values["file"] = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
            values["filename"] = msg_dict.get("subject") or "email"
            return super().message_new(msg_dict, values)
        first, others = attachments[0], attachments[1:]
        raw = first[1] if isinstance(first[1], bytes) else first[1].encode()
        values.update({"file": doc_files.to_field(raw), "filename": first[0], "source": "email"})
        doc = super().message_new(msg_dict, values)
        for name, content, *_rest in others:
            raw = content if isinstance(content, bytes) else content.encode()
            self.create(dict(custom_values or {}, file=doc_files.to_field(raw), filename=name, source="email"))
        self._trigger_reading()
        return doc

    @api.model
    def _trigger_reading(self):
        cron = self.env.ref("doccraft_ai.ir_cron_doccraft_read", raise_if_not_found=False)
        if cron and hasattr(cron, "_trigger") and not in_test(self.env):
            cron.sudo()._trigger()

    @api.model
    def _cron_read(self, limit=20):
        """Read the documents waiting, one transaction each."""
        docs = self.search([("state", "=", "new")], order="id", limit=limit)
        for doc in docs:
            doc.with_company(doc.company_id).with_user(doc.user_id or self.env.user).action_read()
            if not in_test(self.env):
                self.env.cr.commit()
        return True

    @api.model
    def _stats(self):
        """Figures for the inbox banner."""
        done = self.search_count([("state", "=", "done")])
        return {"done": done, "minutes": done * 4}


class DoccraftDocumentLine(models.Model):
    _name = "doccraft.document.line"
    _description = "Line of a document read by DocCraft AI"
    _order = "sequence, id"
    _check_company_auto = True

    document_id = fields.Many2one("doccraft.document", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="document_id.company_id", store=True)
    currency_id = fields.Many2one(related="document_id.currency_id")
    sequence = fields.Integer(default=10)
    name = fields.Text(string="Description", required=True)
    product_code = fields.Char(string="Code")
    product_id = fields.Many2one("product.product", string="Product", check_company=True)
    quantity = fields.Float(default=1.0, digits="Product Unit of Measure")
    unit = fields.Char()
    price_unit = fields.Float(string="Unit price", digits="Product Price")
    discount = fields.Float(string="Disc. %", digits="Discount")
    tax_rate = fields.Float(string="Rate %", digits=(16, 2), help="Tax rate printed on the document.")
    tax_ids = fields.Many2many("account.tax", "doccraft_line_tax_rel", "line_id", "tax_id", string="Taxes",
                               check_company=True)
    account_id = fields.Many2one("account.account", string="Account", check_company=True)
    printed_total = fields.Float(string="Printed amount")
    price_subtotal = fields.Monetary(string="Amount", compute="_compute_amounts", currency_field="currency_id")
    price_tax = fields.Monetary(compute="_compute_amounts", currency_field="currency_id")
    match_note = fields.Selection(
        [("vendor_code", "Vendor's code"), ("reference", "Reference"), ("history", "Earlier records"),
         ("name", "Name"), ("created", "Created")], string="Matched by")

    @api.depends("quantity", "price_unit", "discount", "tax_ids", "tax_rate")
    def _compute_amounts(self):
        for line in self:
            base = line.quantity * line.price_unit * (1 - (line.discount or 0.0) / 100.0)
            currency = line.currency_id or line.document_id.company_id.currency_id
            if line.tax_ids:
                result = line.tax_ids.compute_all(base, currency=currency, quantity=1.0)
                line.price_subtotal = result["total_excluded"]
                line.price_tax = result["total_included"] - result["total_excluded"]
            else:
                line.price_subtotal = base
                line.price_tax = base * (line.tax_rate or 0.0) / 100.0
