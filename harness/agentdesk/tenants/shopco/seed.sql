-- ShopCo seed data. Policy dates are evaluated against a fixed "today" of 2026-10-31
-- (agentdesk/tenants/shopco/tools.py: TODAY), so results never drift with the calendar.
-- Each order exists to exercise one policy rule or one boundary; the comment says which.
SET search_path = shopco;

INSERT INTO customers (id, name, email) VALUES
 ('C001', 'Asha Rao',     'asha@example.com'),
 ('C002', 'Ben Okafor',   'ben@example.com'),
 ('C003', 'Chen Wei',     'chen@example.com'),
 ('C004', 'Divya Nair',   'divya@example.com'),
 ('C005', 'Emil Novak',   'emil@example.com'),
 ('C006', 'Farah Haddad', 'farah@example.com'),
 ('C007', 'Gita Sharma',  'gita@example.com'),
 ('C008', 'Hiro Tanaka',  'hiro@example.com');

INSERT INTO orders (id, customer_id, status, total_usd, digital, placed_on, eta, delivered_on) VALUES
 ('A10001', 'C001', 'delivered',  49.99, false, '2026-10-14', NULL,         '2026-10-20'), -- refundable (11 days)
 ('A10002', 'C001', 'processing', 120.00, false, '2026-10-29', '2026-11-05', NULL),        -- cancellable
 ('A10003', 'C002', 'delivered',  75.00, false, '2026-09-02', NULL,         '2026-09-10'), -- outside 30 days
 ('A10004', 'C002', 'shipped',    60.00, false, '2026-10-10', '2026-10-20', NULL),         -- 11 days late -> credit
 ('A10005', 'C003', 'delivered', 350.00, false, '2026-10-18', NULL,         '2026-10-25'), -- > 200: needs approval
 ('A10006', 'C003', 'delivered',  19.99, true,  '2026-10-28', NULL,         '2026-10-28'), -- digital: non-refundable
 ('A10007', 'C004', 'shipped',    89.00, false, '2026-10-27', '2026-11-03', NULL),         -- on time, can't cancel
 ('A10008', 'C004', 'processing', 15.00, false, '2026-10-30', '2026-11-06', NULL),         -- cancellable
 ('A10009', 'C005', 'delivered', 200.00, false, '2026-10-08', NULL,         '2026-10-15'), -- exactly 200: allowed
 ('A10010', 'C005', 'shipped',    40.00, false, '2026-10-12', '2026-10-22', NULL),         -- late but already credited
 ('A10011', 'C006', 'delivered',  30.00, false, '2026-10-26', NULL,         '2026-10-30'), -- partial refund (2 x 15.00)
 ('A10012', 'C006', 'cancelled',  25.00, false, '2026-10-20', NULL,         NULL),         -- already cancelled
 ('A10013', 'C007', 'delivered', 120.00, false, '2026-10-15', NULL,         '2026-10-21'), -- already fully refunded
 ('A10014', 'C007', 'shipped',    70.00, false, '2026-10-17', '2026-10-24', NULL),         -- exactly 7 days late: no credit
 ('A10015', 'C008', 'processing', 55.00, false, '2026-10-30', '2026-11-07', NULL);         -- cancellable

INSERT INTO order_items (order_id, sku, name, qty) VALUES
 ('A10001', 'MSE-01', 'Wireless Mouse', 1),
 ('A10002', 'LMP-07', 'Desk Lamp', 1),
 ('A10003', 'HDP-22', 'Headphones', 1),
 ('A10004', 'BAG-03', 'Backpack', 1),
 ('A10005', 'MON-27', '27-inch Monitor', 1),
 ('A10006', 'EBK-11', 'Cooking E-book', 1),
 ('A10007', 'KBD-90', 'Mechanical Keyboard', 1),
 ('A10008', 'CBL-02', 'USB-C Cable', 1),
 ('A10009', 'CHR-55', 'Office Chair', 1),
 ('A10010', 'BTL-04', 'Water Bottle', 2),
 ('A10011', 'SCK-01', 'Wool Socks', 2),
 ('A10012', 'MUG-12', 'Coffee Mug', 1),
 ('A10013', 'SPK-33', 'Bluetooth Speaker', 1),
 ('A10014', 'JKT-08', 'Rain Jacket', 1),
 ('A10015', 'PLN-06', 'Notebook Planner', 1);

INSERT INTO tracking_events (order_id, at, event) VALUES
 ('A10004', '2026-10-11', 'Shipped from Austin warehouse'),
 ('A10004', '2026-10-14', 'Delayed at regional hub'),
 ('A10007', '2026-10-28', 'Shipped from Austin warehouse'),
 ('A10007', '2026-10-30', 'Arrived at regional hub'),
 ('A10010', '2026-10-13', 'Shipped from Austin warehouse'),
 ('A10014', '2026-10-18', 'Shipped from Reno warehouse');

INSERT INTO refunds (order_id, amount_usd, reason) VALUES ('A10013', 120.00, 'item defective');
INSERT INTO store_credits (customer_id, order_id, amount_usd) VALUES ('C005', 'A10010', 4.00);
