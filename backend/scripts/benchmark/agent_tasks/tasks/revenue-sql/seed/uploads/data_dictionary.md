# Orders accounting rules

Each row represents one order, identified by order_id.
Status 3 means shipped and status 7 means completed.
Recognize revenue only for completed orders.

Both amount and freight are recorded in fen (100 fen per yuan).
The amount includes freight. Deduct freight to obtain net revenue.
