from odoo import fields, models


class DoccraftAILog(models.Model):
    """One line per request sent to the AI provider: who, when, which model,
    how long, how many tokens, and the error if any. Used for the daily limit
    and shown to accounting administrators."""

    _name = "doccraft.ai.log"
    _description = "DocCraft AI Request"
    _order = "create_date desc, id desc"

    user_id = fields.Many2one("res.users", string="User", required=True, index=True, ondelete="cascade")
    feature = fields.Selection([("read", "Read a document"), ("test", "Connection test")], required=True)
    provider = fields.Selection(
        [("anthropic", "Claude"), ("openai", "ChatGPT"), ("gemini", "Gemini")], required=True
    )
    model_name = fields.Char(string="Model")
    document_name = fields.Char(string="Document")
    success = fields.Boolean()
    error = fields.Char()
    duration = fields.Float(string="Seconds", digits=(16, 1))
    input_tokens = fields.Integer()
    output_tokens = fields.Integer()
