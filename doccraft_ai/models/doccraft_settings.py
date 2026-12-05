from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from .doccraft_ai import MANAGER_GROUP, PARAM, get_param, set_param

#: settings field -> system parameter, for the plain values
PLAIN = {
    "provider": "provider",
    "model": "model",
    "base_url": "base_url",
    "daily_limit": "daily_limit",
    "auto_create": "auto_create",
    "create_partners": "create_partners",
    "receipts": "receipts",
}


class DoccraftSettings(models.TransientModel):
    """DocCraft AI › Configuration › Settings.

    A form of its own rather than a block of Odoo's settings page: the same
    screen on Odoo 14 to 20, whose settings pages differ a lot.
    """

    _name = "doccraft.settings"
    _description = "DocCraft AI Settings"
    _rec_name = "title"

    title = fields.Char(default=lambda self: _("Settings"))
    provider = fields.Selection(
        [("anthropic", "Claude (Anthropic)"), ("openai", "ChatGPT (OpenAI)"), ("gemini", "Gemini (Google)")],
        string="AI provider", default="anthropic", required=True,
    )
    model = fields.Char(
        string="Model",
        help="Model name as the provider spells it. Empty: claude-opus-5-5 for Claude, gemini-2.5-flash "
             "for Gemini. ChatGPT needs a model your account offers.",
    )
    new_key = fields.Char(string="New API key")
    key_hint = fields.Char(string="Saved API key", readonly=True)
    base_url = fields.Char(
        string="Gateway address",
        help="Leave empty to call the provider directly. Set it only if your company sends AI requests "
             "through its own gateway or proxy.",
    )
    daily_limit = fields.Integer(
        string="Documents per day", default=200,
        help="Most documents read by AI per day for the whole database, to keep the provider's bill in "
             "check. 0 for no limit.",
    )
    auto_create = fields.Boolean(
        string="Create automatically",
        help="When every check passes, create the draft bill, expense or order straight away. Nothing is "
             "ever posted or confirmed automatically.",
    )
    create_partners = fields.Boolean(
        string="Create new vendors", default=True,
        help="A document from an unknown vendor or customer creates the contact with the details printed "
             "on it (name, tax ID, address, bank account).",
    )
    receipts = fields.Selection(
        [("bill", "Vendor bills"), ("expense", "Expenses (Expenses app)")],
        string="Receipts become", default="bill", required=True,
    )
    alias_name = fields.Char(
        string="Email alias",
        help="Documents emailed to this address are read automatically. Needs incoming email to be set "
             "up in Odoo.",
    )
    alias_domain = fields.Char(compute="_compute_alias_domain")
    documents_read = fields.Integer(compute="_compute_usage")
    requests_today = fields.Integer(compute="_compute_usage")

    def _check_manager(self):
        if not self.env.user.has_group(MANAGER_GROUP):
            raise AccessError(_("Only accounting administrators can change the DocCraft AI settings."))

    @api.model
    def default_get(self, fields_list):
        self._check_manager()
        values = super().default_get(fields_list)
        for field, key in PLAIN.items():
            raw = get_param(self.env, PARAM + key)
            if not raw:
                continue
            if self._fields[field].type == "boolean":
                values[field] = raw in ("True", "1")
            elif self._fields[field].type == "integer":
                try:
                    values[field] = int(raw)
                except ValueError:
                    pass
            else:
                values[field] = raw
        key = get_param(self.env, PARAM + "api_key")
        values["key_hint"] = ("••••" + key[-4:]) if key else _("No key saved")
        alias = self._alias()
        values["alias_name"] = alias.alias_name if alias else False
        return values

    def _compute_alias_domain(self):
        domain = self.env.company.alias_domain_id.name if "alias_domain_id" in self.env.company._fields \
            else get_param(self.env, "mail.catchall.domain")
        for settings in self:
            settings.alias_domain = domain or False

    def _compute_usage(self):
        Log = self.env["doccraft.ai.log"].sudo()
        today = fields.Datetime.to_string(fields.Datetime.now().replace(hour=0, minute=0, second=0))
        for settings in self:
            settings.documents_read = self.env["doccraft.document"].search_count([("read_date", "!=", False)])
            settings.requests_today = Log.search_count([("create_date", ">=", today), ("feature", "=", "read")])

    @api.model
    def _alias(self):
        model = self.env["ir.model"]._get("doccraft.document")
        # sudo: mail aliases are managed by system administrators
        return self.env["mail.alias"].sudo().search([("alias_model_id", "=", model.id)], limit=1)

    def _fit_model(self):
        """A Claude model name left after switching to Gemini (or back) would fail: use the default."""
        prefix = {"anthropic": "claude", "gemini": "gemini"}.get(self.provider)
        model = (self.model or "").strip()
        if prefix and model and not model.lower().startswith(prefix):
            self.model = False
        elif self.provider == "openai" and model.lower().startswith(("claude", "gemini")):
            self.model = False

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        # Odoo's own save button (or leaving the page) saves the form: apply it too
        for settings in records:
            settings._apply()
        return records

    def action_save(self):
        self.ensure_one()
        self._apply()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Settings saved"), "message": _("DocCraft AI uses the new settings."),
                       "type": "success", "sticky": False},
        }

    def _apply(self):
        self.ensure_one()
        self._check_manager()
        self._fit_model()
        for field, key in PLAIN.items():
            value = self[field]
            if self._fields[field].type == "boolean":
                value = "True" if value else "False"
            elif self._fields[field].type == "integer":
                value = str(value or 0)
            set_param(self.env, PARAM + key, (value or "").strip() if isinstance(value, str) else value)
        if self.new_key:
            set_param(self.env, PARAM + "api_key", self.new_key.strip())
            # the key is not kept in the settings form's table
            self.new_key = False
        self._save_alias()

    def _save_alias(self):
        alias = self._alias()
        name = (self.alias_name or "").strip().lower()
        if not name:
            if alias:
                alias.unlink()
            return
        if alias:
            if alias.alias_name != name:
                alias.alias_name = name
            return
        model = self.env["ir.model"]._get("doccraft.document")
        vals = {"alias_name": name, "alias_model_id": model.id, "alias_contact": "everyone"}
        if "alias_parent_model_id" in self.env["mail.alias"]._fields:
            vals["alias_parent_model_id"] = model.id
        self.env["mail.alias"].sudo().create(vals)

    def action_test(self):
        self.ensure_one()
        self._apply()
        return self.env["doccraft.ai"].test_connection()

    def action_forget_key(self):
        self.ensure_one()
        self._check_manager()
        set_param(self.env, PARAM + "api_key", False)
        return self._reopen()

    def _reopen(self):
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "views": [(False, "form")],
            "target": "current",
            "name": _("Settings"),
        }

    @api.onchange("provider")
    def _onchange_provider(self):
        self._fit_model()
        if self.provider == "openai" and not self.model:
            return {"warning": {"title": _("Model"), "message": _(
                "Enter a ChatGPT model your OpenAI account offers, for example one of the GPT models listed "
                "on your OpenAI dashboard.")}}
        return None

    def action_open_log(self):
        return self.env["ir.actions.actions"]._for_xml_id("doccraft_ai.action_doccraft_ai_log") \
            if hasattr(self.env["ir.actions.actions"], "_for_xml_id") \
            else self.env.ref("doccraft_ai.action_doccraft_ai_log").read()[0]

    @api.model
    def action_open(self):
        if not self.env.user.has_group(MANAGER_GROUP):
            raise UserError(_("Only accounting administrators can change the DocCraft AI settings."))
        return self._reopen()
