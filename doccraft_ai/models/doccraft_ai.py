"""DocCraft AI: the AI side. Settings, the request sent to the provider, the log.

The provider receives the document (PDF or picture) and the instructions
below, and answers with the JSON of ``EXTRACT_SCHEMA``. It never receives
records of the database: matching the vendor, the products, the taxes and the
accounts is done afterwards, in Odoo, by ``doccraft.document``.
"""

import threading
from datetime import datetime, time

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.modules import module as odoo_module

from ..tools import ai_providers

PARAM = "doccraft_ai."
PROVIDER_LABELS = {"anthropic": "Claude", "openai": "ChatGPT", "gemini": "Gemini"}
MANAGER_GROUP = "account.group_account_manager"
USER_GROUP = "account.group_account_invoice"


def get_param(env, key):
    """A system parameter, as text ("" when not set). Odoo 14 to 20."""
    # sudo: system parameters are readable by system administrators only
    Param = env["ir.config_parameter"].sudo()
    getter = getattr(Param, "get_str", None)  # Odoo 20
    return (getter(key) if getter else Param.get_param(key)) or ""


def set_param(env, key, value):
    """Store a system parameter; False removes its value. Odoo 14 to 20."""
    Param = env["ir.config_parameter"].sudo()
    setter = getattr(Param, "set_str", None)  # Odoo 20
    return setter(key, value) if setter else Param.set_param(key, value)


def in_test(env):
    """Are we running Odoo's tests? (the flags differ between Odoo 14 and 20)"""
    if getattr(threading.current_thread(), "testing", False):
        return True
    in_test_mode = getattr(env.registry, "in_test_mode", None)
    if in_test_mode is not None and in_test_mode():
        return True
    return bool(getattr(odoo_module, "current_test", None))


# ----------------------------------------------------------------------
# What the provider answers
# ----------------------------------------------------------------------
def _string(description):
    return {"type": "string", "description": description}


def _number(description):
    return {"type": "number", "description": description}


def _enum(values, description):
    return {"type": "string", "enum": list(values), "description": description}


def _object(properties):
    # every property required and nothing else: what strict JSON schema modes ask for
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _array(items, description):
    return {"type": "array", "items": items, "description": description}


DOCUMENT_TYPES = ("vendor_bill", "credit_note", "receipt", "customer_order", "vendor_quote", "other")
UNCERTAIN_FIELDS = ("issuer", "number", "date", "due_date", "currency", "totals", "lines", "taxes")

PARTY_SCHEMA = _object({
    "name": _string("Company or person name, as printed."),
    "vat": _string("VAT, tax or company registration number, as printed. Empty if none."),
    "email": _string("Email address. Empty if none."),
    "phone": _string("Phone number. Empty if none."),
    "street": _string("Street and number. Empty if none."),
    "city": _string("City. Empty if none."),
    "zip": _string("Postal code. Empty if none."),
    "country_code": _string("ISO 3166-1 alpha-2 country code, e.g. DE, AE, US. Empty if unknown."),
    "iban": _string("Bank account (IBAN or account number) printed for payments to this party. Empty if none."),
    "website": _string("Website. Empty if none."),
})
LINE_SCHEMA = _object({
    "description": _string("What was sold, as printed on the line (one line of text)."),
    "product_code": _string("Article number, SKU or reference of the line. Empty if none."),
    "quantity": _number("Quantity. 1 when the line shows none."),
    "unit": _string("Unit of measure as printed (pcs, kg, h...). Empty if none."),
    "unit_price": _number("Price of one unit, before discount."),
    "discount_percent": _number("Discount in percent on this line, 0 if none."),
    "tax_rate": _number("Tax (VAT) rate of this line in percent, e.g. 19 or 5. 0 when the line is not taxed."),
    "line_total": _number("Amount of the line as printed."),
})
TAX_SCHEMA = _object({
    "rate": _number("Tax rate in percent."),
    "base": _number("Amount the rate applies to. 0 if not printed."),
    "amount": _number("Tax amount."),
})
EXTRACT_SCHEMA = _object({
    "document_type": _enum(DOCUMENT_TYPES, "What the document is, seen from the company that received it."),
    "language": _string("ISO 639-1 code of the document's language."),
    "issuer": PARTY_SCHEMA,
    "recipient": _object({
        "name": _string("Company or person the document is addressed to."),
        "vat": _string("Their VAT or tax number. Empty if none."),
    }),
    "number": _string("Number of the document (invoice number, receipt number, order number)."),
    "date": _string("Date of the document, YYYY-MM-DD. Empty if none."),
    "due_date": _string("Payment due date, YYYY-MM-DD. Empty if none."),
    "currency": _string("ISO 4217 code of the currency of the amounts, e.g. EUR, USD, AED."),
    "order_reference": _string(
        "Purchase order number the document refers to (\"Your order\", \"PO\"). For a customer's "
        "purchase order: empty. Empty if none."),
    "payment_reference": _string("Reference to quote when paying (structured communication...). Empty if none."),
    "payment_terms": _string("Payment terms as printed, e.g. \"30 days net\". Empty if none."),
    "prices_include_tax": {
        "type": "boolean",
        "description": "True when the unit prices of the lines already include tax (usual on receipts).",
    },
    "subtotal": _number("Total before tax."),
    "tax_total": _number("Total tax amount."),
    "total": _number("Total to pay, tax included."),
    "lines": _array(LINE_SCHEMA, "Every line of the document, in order. No line for totals or taxes."),
    "taxes": _array(TAX_SCHEMA, "Tax summary of the document, one entry per rate."),
    "summary": _string("One short sentence describing the document, in the language of the user."),
    "uncertain": _array(
        _enum(UNCERTAIN_FIELDS, "A part of the answer."),
        "Parts that were hard to read, ambiguous or guessed. Empty when everything is clearly printed.",
    ),
})
TEST_SCHEMA = _object({"ok": {"type": "boolean", "description": "Always true."}})

EXTRACT_INSTRUCTIONS = """You read business documents for the accounting team of a company that uses Odoo. \
You receive one document (a PDF or a picture: a vendor bill, a credit note, a receipt, a customer's \
purchase order or a vendor's quotation), possibly in any language, and you return its content as JSON.

Rules:
- Copy what is printed. Never invent a value: leave text empty and numbers at 0 when the document does \
not show them, and list the part in "uncertain".
- The issuer is who sent or wrote the document: the vendor on a bill, a credit note, a receipt or a \
quotation; the customer on a customer's purchase order. The recipient is who it is addressed to.
- document_type: a bill or invoice received is vendor_bill; a credit note or refund is credit_note; a \
till or card receipt (shop, restaurant, fuel, taxi, hotel) is receipt; an order a customer sends to buy \
something is customer_order; an offer or quotation from a supplier is vendor_quote.
- Dates as YYYY-MM-DD. Read the date format of the document's country (03/04/2026 is 3 April in \
Europe and 4 March in the United States).
- Amounts as plain numbers: no currency sign, no thousands separator, a dot for decimals \
(1.234,50 becomes 1234.5). Credit notes keep positive amounts.
- One entry in "lines" per line of goods or services, in the order printed, including shipping or \
fees charged as lines. Never add lines for subtotals, taxes, totals, payments or change given.
- unit_price is the price of one unit before the line's discount. When a line shows only an amount, \
quantity is 1 and unit_price is that amount.
- tax_rate is the rate of each line in percent. If the document has one rate for everything, use it \
on every line. Use 0 only when the line is clearly not taxed.
- prices_include_tax is true when line prices already contain the tax (most receipts), false when \
tax is added below the lines (most invoices).
- subtotal, tax_total and total come from the totals printed on the document.
- Check your reading: lines should add up to the subtotal (or to the total when prices include tax), \
and subtotal plus tax_total should equal total. If they do not, read again; if they still do not, \
put "lines" or "totals" in "uncertain".
- country_code from the address or the VAT number prefix."""


class DoccraftAI(models.AbstractModel):
    _name = "doccraft.ai"
    _description = "DocCraft AI"

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @api.model
    def _settings(self):
        def get(key):
            return get_param(self.env, PARAM + key)

        provider = get("provider") or "anthropic"
        if provider not in ai_providers.PROVIDERS:
            provider = "anthropic"
        try:
            daily_limit = int(get("daily_limit") or 200)
        except ValueError:
            daily_limit = 200
        return {
            "provider": provider,
            "api_key": (get("api_key") or "").strip(),
            "model": (get("model") or "").strip() or ai_providers.DEFAULT_MODELS[provider],
            "base_url": (get("base_url") or "").strip(),
            "daily_limit": daily_limit,
            "auto_create": get("auto_create") in ("True", "1"),
            "create_partners": get("create_partners") not in ("False", "0"),
            "receipts": get("receipts") or "bill",
        }

    @api.model
    def _ready(self):
        settings = self._settings()
        return bool(settings["api_key"] and settings["model"])

    @api.model
    def _check(self):
        """Settings of a reading about to be sent; raises when it may not be."""
        settings = self._settings()
        if not settings["api_key"] or not settings["model"]:
            raise UserError(_(
                "DocCraft AI is not connected to an AI provider yet. An accounting administrator can "
                "enter the key in DocCraft AI › Configuration › Settings."))
        if settings["daily_limit"] > 0:
            start = datetime.combine(fields.Date.context_today(self), time.min)
            # sudo: the request log is for administrators
            used = self.env["doccraft.ai.log"].sudo().search_count(
                [("create_date", ">=", start), ("feature", "=", "read")]
            )
            if used >= settings["daily_limit"]:
                raise UserError(_(
                    "Today's limit of %s documents read by AI is reached. It resets tomorrow; an "
                    "administrator can raise it in the settings.", settings["daily_limit"]))
        return settings

    # ------------------------------------------------------------------
    # Calling the provider
    # ------------------------------------------------------------------
    @api.model
    def _call(self, feature, instructions, request, schema, settings, files=None, document=False):
        """Send one request to the configured provider and log it."""
        complete = ai_providers.PROVIDERS[settings["provider"]]
        log = {
            "user_id": self.env.uid,
            "feature": feature,
            "provider": settings["provider"],
            "model_name": settings["model"],
            "document_name": document and document.display_name or False,
        }
        started = datetime.now()
        try:
            result = complete(
                settings["api_key"], settings["model"], instructions, request, schema,
                base_url=settings["base_url"] or None, files=files,
            )
        except ai_providers.AIError as exc:
            self._log(dict(log, success=False, error=str(exc)[:500],
                           duration=(datetime.now() - started).total_seconds()))
            raise UserError(str(exc)) from exc
        self._log(dict(
            log, success=True, duration=(datetime.now() - started).total_seconds(),
            input_tokens=result["input_tokens"], output_tokens=result["output_tokens"],
        ))
        return result["data"]

    @api.model
    def _log(self, vals):
        """Record a request in its own transaction.

        The provider bills a request even when what follows fails: the line
        must stay, for the daily limit and for the administrators.
        """
        # sudo: users write to the log, only administrators read it
        if in_test(self.env):
            # tests run in one transaction that is rolled back at the end
            self.env["doccraft.ai.log"].sudo().create(vals)
            return
        # write what is pending first: Odoo 14 drops unflushed changes when another cursor opens
        if hasattr(self.env, "flush_all"):
            self.env.flush_all()
        else:
            self.flush()
        with self.env.registry.cursor() as cr:
            self.env(cr=cr)["doccraft.ai.log"].sudo().create(vals)

    @api.model
    def _extract(self, file, document=False):
        """Read one prepared file; returns the provider's answer (``EXTRACT_SCHEMA``)."""
        settings = self._check()
        company = (document and document.company_id) or self.env.company
        lang = self.env["res.lang"]._lang_get(self.env.user.lang or "en_US")
        request = "\n".join([
            "Read this document and answer with the JSON of the schema.",
            "File name: %s" % (file.get("name") or ""),
            "The company that received it: %s%s." % (
                company.name, (", VAT %s" % company.vat) if company.vat else ""),
            "Write the summary in %s." % (lang.name if lang else "English"),
        ])
        return self._call("read", EXTRACT_INSTRUCTIONS, request, EXTRACT_SCHEMA, settings,
                          files=[file], document=document)

    @api.model
    def test_connection(self):
        """Settings button: one tiny request with the saved settings."""
        if not self.env.user.has_group(MANAGER_GROUP):
            raise AccessError(_("Only accounting administrators can test the AI connection."))
        settings = self._settings()
        if not settings["api_key"] or not settings["model"]:
            raise UserError(_("Enter the provider's key and model, then test again."))
        data = self._call("test", "Answer with the JSON object of the schema.", 'Reply {"ok": true}.',
                          TEST_SCHEMA, settings)
        if data.get("ok") is not True:
            raise UserError(_("The provider answered, but not as expected."))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("AI is ready"),
                "message": _("%(provider)s answered with the model %(model)s.",
                             provider=PROVIDER_LABELS[settings["provider"]], model=settings["model"]),
                "type": "success",
                "sticky": False,
            },
        }
