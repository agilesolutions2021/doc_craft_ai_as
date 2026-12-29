{
    "name": "Vendor Bill OCR with AI – Invoice OCR, Receipt OCR & Sale Order OCR | DocCraft",
    "summary": "Bill OCR and invoice OCR for Odoo: upload or email PDFs and photos of vendor bills, receipts, credit "
    "notes and customer orders. AI reads vendor, lines, taxes and totals, checks them and creates draft "
    "bills, expenses and orders. ChatGPT, Claude or Gemini with your own key. Community and Enterprise, "
    "Odoo 14 to 20.",
    "version": "19.0.1.0.1",
    "category": "Accounting/Accounting",
    "license": "Other proprietary",
    "author": "Agile Solutions",
    "website": "https://agileitsolution.com",
    "support": "apps@agileitsolution.com",
    "live_test_url": "https://doc.demo.agileitsolution.com",
    "price": 145.00,
    "currency": "USD",
    "images": ["static/description/banner.png"],
    "depends": ["account", "mail"],
    "data": [
        "security/ir.model.access.csv",
        "security/doccraft_security.xml",
        "data/doccraft_data.xml",
        "views/doccraft_document_views.xml",
        "views/doccraft_misc_views.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "doccraft_ai/static/src/scss/doccraft.scss",
        ],
    },
    "application": True,
    "installable": True,
}
