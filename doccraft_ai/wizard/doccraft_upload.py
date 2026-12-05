from odoo import _, fields, models
from odoo.exceptions import UserError

from ..tools import files as doc_files

#: read at once; more files are read in the background
READ_NOW = 3


class DoccraftUpload(models.TransientModel):
    _name = "doccraft.upload"
    _description = "Upload documents for DocCraft AI"

    attachment_ids = fields.Many2many(
        "ir.attachment", "doccraft_upload_attachment_rel", "upload_id", "attachment_id", string="Files",
    )
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)

    def action_upload(self):
        self.ensure_one()
        if not self.attachment_ids:
            raise UserError(_("Add at least one PDF or picture."))
        Document = self.env["doccraft.document"].with_company(self.company_id)
        docs = Document.browse()
        for attachment in self.attachment_ids:
            docs |= Document.create({
                "file": doc_files.to_field(doc_files.raw_bytes(attachment.raw)),
                "filename": attachment.name,
                "company_id": self.company_id.id,
            })
        # the files now live on the documents
        self.attachment_ids.unlink()
        if len(docs) <= READ_NOW:
            docs.action_read()
        else:
            docs[:READ_NOW].action_read()
            Document._trigger_reading()
        if len(docs) == 1:
            return {
                "type": "ir.actions.act_window",
                "res_model": "doccraft.document",
                "res_id": docs.id,
                "views": [(False, "form")],
                "target": "current",
            }
        return {
            "type": "ir.actions.act_window",
            "name": _("Documents"),
            "res_model": "doccraft.document",
            "views": [(False, "list"), (False, "kanban"), (False, "form")],
            "domain": [("id", "in", docs.ids)],
            "target": "current",
        }
