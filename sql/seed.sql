INSERT INTO products (id, sku, name, category, price) VALUES
 (1, 'AUD-NC700', 'Aurora NC700 Noise-Cancelling Headphones', 'Audio', 249.00),
 (2, 'KIT-BR12', 'BrewMate 12-Cup Programmable Coffee Maker', 'Kitchen', 89.99),
 (3, 'FIT-PULSE3', 'Pulse 3 Fitness Tracker', 'Wearables', 129.00),
 (4, 'OFF-ERGO2', 'ErgoFlex Pro Office Chair', 'Furniture', 399.00);
SELECT setval('products_id_seq', (SELECT max(id) FROM products));

INSERT INTO inventory (product_id, warehouse, quantity) VALUES
 (1, 'east', 120), (1, 'west', 80), (2, 'east', 300), (2, 'west', 210),
 (3, 'east', 95), (3, 'west', 60), (4, 'east', 40), (4, 'west', 25);
