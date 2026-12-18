# What the shop owner can do (and why it was built this way)

## Staff (cashiers)
* **Record a sale**: pick items, cash or card. Stock drops automatically, in the same database step as the sale.

## Owner
* **Items**: add, **edit** (name, price, cost price, low-stock level), **archive/restore**, search, "running low" filter, paging. Archiving hides an item but keeps every past sale and stock record, so history never breaks. A price change never rewrites past sales.
* **Stock movements**: every change to stock (opening stock, sale, refund, restock, correction) is recorded with who, when, why and the balance afterwards. Restocks can note the total paid and the supplier. A correction needs a reason.
* **Sales history**: any date range (up to 92 days), filter by completed or refunded, paged, with a detail page for each sale.
* **Refunds**: the owner takes a whole sale back with a reason and a confirmation tick. The goods return to stock, the sale stops counting as income, and it is recorded in the audit log. Two people clicking refund at the same moment cannot restore the stock twice.
* **Reports**: income (cash and card), refunds, average sale, **gross profit and margin**, money spent on stock, best sellers and a day-by-day table. Days are South African days, not UTC days.
* **CSV downloads** (sales, stock movements, inventory) that open in Excel or Google Sheets and double as a simple backup. Cells that could run as spreadsheet formulas are neutralised.
* **Staff management, Activity log, password change**: see `SECURITY.md`.

## Design decisions worth explaining
* **Cost is stored on each sale line at the moment of sale**, so profit reports stay correct after prices or costs change. Items without a cost price are left out of profit and the report says what share of units sold had one.
* **Refunds are whole-sale only.** Partial refunds were left out on purpose to keep the books simple and provably correct.
* **A refund voids the original sale**, so it is reported on the original sale's day.
* **Archive instead of delete**, because a sale must always be able to show what was sold.
* **Stock is changed by single atomic database statements**, and the movement log is written in the same transaction, so the log and the shelf can never disagree.
* **Charts use plain `<progress>` bars**: no JavaScript is needed, which keeps the strict Content-Security-Policy intact.

## Deliberately not built
Barcode scanning and printed receipts (not needed for this shop), separate Supplier/Expense/Category modules (a supplier note and the cost of each delivery are recorded instead), Excel `.xlsx` export (CSV opens in Excel), email or SMS alerts, partial refunds, and a split into Flask blueprints or Alembic migrations (not worth the risk just before submission).
