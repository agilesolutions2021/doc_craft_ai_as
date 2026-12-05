import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError

KINDS = [
    ("storable", "Goods, tracked in inventory"),
    ("consu", "Goods, not tracked"),
    ("service", "Service"),
]
SERVICE_WORDS = re.compile(
    r"deliver|shipping|freight|transport|carriage|postage|labou?r|service|fee|hour|\bhrs?\b|install|consult|"
    r"subscription|licen[cs]e|support|maintenance|repair|training|rent|insurance", re.IGNORECASE)


class DoccraftProductWizard(models.TransientModel):
    """Confirm the products DocCraft AI is about to create from the lines of a document."""

    _name = "doccraft.product.wizard"
    _description = "Create products from a document"

    document_id = fields.Many2one("doccraft.document", required=True, ondelete="cascade")
    line_ids = fields.One2many("doccraft.product.wizard.line", "wizard_id", string="Products")
    stock_installed = fields.Boolean(compute="_compute_stock_installed")

    def _compute_stock_installed(self):
        for wizard in self:
            wizard.stock_installed = "stock.quant" in self.env

    @api.model
    def _default_kind(self, description):
        if SERVICE_WORDS.search(description or ""):
            return "service"
        return "storable" if "stock.quant" in self.env else "consu"

    @api.model
    def _type_vals(self, kind):
        """Product type of ``kind`` on this Odoo version (14 to 20)."""
        Template = self.env["product.template"]
        type_field = "detailed_type" if "detailed_type" in Template._fields else "type"  # Odoo 16 and 17
        if kind == "service":
            return {type_field: "service"}
        storable = kind == "storable"
        if "is_storable" in Template._fields:  # Odoo 18 and later
            return {"type": "consu", "is_storable": storable}
        return {type_field: "product" if storable else "consu"}

    def action_confirm(self):
        self.ensure_one()
        doc = self.document_id
        lines = self.line_ids.filtered("create_product")
        if not lines:
            raise UserError(_("Tick at least one product to create, or close this window."))
        if any(line.kind == "storable" for line in lines) and "stock.quant" not in self.env:
            raise UserError(_("Inventory is not installed: products cannot be tracked. Choose \"Goods, not tracked\" "
                              "or \"Service\"."))
        Product = self.env["product.product"]
        Info = self.env["product.supplierinfo"]
        partner_field = "partner_id" if Info._fields.get("partner_id") and \
            Info._fields["partner_id"].comodel_name == "res.partner" else "name"  # Odoo 14-15: "name"
        for line in lines:
            vals = {
                "name": line.name,
                "default_code": line.default_code or False,
                "sale_ok": True,
                "purchase_ok": True,
                "list_price" if doc.target == "sale" else "standard_price": line.price,
            }
            if line.categ_id:
                vals["categ_id"] = line.categ_id.id
            vals.update(self._type_vals(line.kind))
            product = Product.create(vals)
            if doc.partner_id and doc.target != "sale":
                Info.create({partner_field: doc.partner_id.commercial_partner_id.id,
                             "product_tmpl_id": product.product_tmpl_id.id,
                             "product_code": line.default_code or False, "price": line.price})
            line.doc_line_id.write({"product_id": product.id, "match_note": "created"})
        doc.message_post(body=_("Products created: %s", ", ".join(lines.mapped("name"))))
        return {"type": "ir.actions.act_window_close"}


class DoccraftProductWizardLine(models.TransientModel):
    _name = "doccraft.product.wizard.line"
    _description = "Product to create from a document"

    wizard_id = fields.Many2one("doccraft.product.wizard", required=True, ondelete="cascade")
    doc_line_id = fields.Many2one("doccraft.document.line", required=True, ondelete="cascade")
    create_product = fields.Boolean(string="Create", default=True)
    name = fields.Char(string="Product", required=True)
    default_code = fields.Char(string="Internal reference")
    kind = fields.Selection(KINDS, string="Product type", required=True,
                            help="Goods tracked in inventory need the Inventory app; they get stock moves and quantities "
                                 "on hand. Goods not tracked and services are only bought and sold.")
    categ_id = fields.Many2one("product.category", string="Category",
                               default=lambda self: self._default_category(self.env.context.get("default_kind")))
    price = fields.Float(string="Price", digits="Product Price")

    @api.model
    def _default_category(self, kind=None):
        """Goods or Services (Odoo 19 and later), else "All"."""
        xmlid = "product.product_category_services" if kind == "service" else "product.product_category_goods"
        return self.env.ref(xmlid, raise_if_not_found=False) \
            or self.env.ref("product.product_category_all", raise_if_not_found=False) \
            or self.env["product.category"].search([("parent_id", "=", False)], limit=1)

    @api.onchange("kind")
    def _onchange_kind(self):
        self.categ_id = self._default_category(self.kind)
