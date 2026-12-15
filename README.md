# Vendor Bill OCR with AI – Invoice OCR, Receipt OCR & Sale Order OCR | DocCraft

Odoo app of Agile Solutions: upload or email PDFs and photos of vendor bills, credit notes, receipts and
customer orders. The AI (Claude, ChatGPT or Gemini, with your own key) reads vendor, number, dates, lines,
taxes and totals; DocCraft AI matches them with your contacts, products, taxes and accounts, checks them,
and creates draft vendor bills, credit notes, expenses, sales quotations or purchase orders.

Proprietary software: see `LICENSE`. One licence per database, sold through the Odoo Apps Store.
Copying or reusing any part of it without written permission from Agile Solutions is not allowed.

Each Odoo version has its own branch: `14.0`, `15.0`, `16.0`, `17.0`, `18.0`, `19.0`, `20.0`.
The module is in `doccraft_ai/`.

## Install
Add this repository to `addons_path`, update the apps list and install **DocCraft AI**, or:

    ./odoo-bin -d mydb -i doccraft_ai --stop-after-init

Then open DocCraft AI › Configuration › Settings, choose Claude, ChatGPT or Gemini, paste the key of
your account and press *Save and test the connection*. Without a key, *Upload › Try three samples*
shows the review screen with samples read in advance.

## Test
    ./odoo-bin -d mydb -i doccraft_ai --test-enable --test-tags doccraft_ai --stop-after-init
