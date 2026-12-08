-- Test data. All people and businesses are made up.
BEGIN;
INSERT INTO customers VALUES
 ('cust-001','Test Customer','test@example.com'),
 ('cust-002','Priya Shah','priya@example.com'),
 ('cust-003','Tom Evans','tom@example.com'),
 ('cust-004','Empty Basket','empty@example.com');
INSERT INTO producers VALUES
 ('PROD-7','Example Valley Farm','farm@example.com'),
 ('PROD-9','Sample Street Bakery','bakery@example.com'),
 ('PROD-11','Demo Dairy','dairy@example.com');
INSERT INTO inventory (product_id, producer_id, product_name, category, description, unit_price, quantity_on_hand, season_start, season_end) VALUES
 ('P-100','PROD-7','Heritage tomatoes','Vegetables','Mixed varieties',2.50,10,1,12),
 ('P-200','PROD-9','Sourdough loaf','Bakery','Slow fermented',4.00,5,1,12),
 ('P-300','PROD-11','Cheddar 250g','Dairy','Mature',5.25,20,1,12),
 ('P-400','PROD-7','Strawberries','Fruit','Summer only',3.00,15,6,8),
 ('P-500','PROD-7','Leeks','Vegetables','Bunch of three',1.80,25,9,3),
 ('P-600','PROD-11','Natural yoghurt','Dairy','Out of stock test item',1.50,0,1,12);

INSERT INTO baskets (customer_id) VALUES ('cust-001'),('cust-002'),('cust-003');
INSERT INTO basket_items
 SELECT b.basket_id, v.p, v.q FROM baskets b JOIN (VALUES
  ('cust-001','P-100',3), ('cust-001','P-200',1),
  ('cust-002','P-300',2),
  ('cust-003','P-200',50)          -- more than in stock
 ) AS v(c,p,q) ON v.c = b.customer_id;

INSERT INTO orders (order_id, customer_id, status, order_total, commission_total, transaction_id, fulfilment_choice, delivery_address, card_last4) VALUES
 ('ORD-1001','cust-001','CONFIRMED',11.50,0.58,'TXN-9001','DELIVERY','1 High Street, Bristol, BS34 8AA','4242'),
 ('ORD-1002','cust-002','PARTIAL',9.25,0.46,'TXN-9002','COLLECTION',NULL,'1111');
INSERT INTO order_items VALUES
 ('ORD-1001','P-100','PROD-7','Heritage tomatoes',3,2.50),
 ('ORD-1001','P-200','PROD-9','Sourdough loaf',1,4.00),
 ('ORD-1002','P-200','PROD-9','Sourdough loaf',1,4.00),
 ('ORD-1002','P-300','PROD-11','Cheddar 250g',1,5.25);
INSERT INTO producer_orders VALUES
 ('ORD-1001','PROD-7',7.50,0.38,7.12),
 ('ORD-1001','PROD-9',4.00,0.20,3.80),
 ('ORD-1002','PROD-9',4.00,0.20,3.80),
 ('ORD-1002','PROD-11',5.25,0.26,4.99);
INSERT INTO delivery_arrangements VALUES
 ('ORD-1002','COLLECTION',CURRENT_DATE + 3,NULL,NULL,'CONF-ORD-1002');
INSERT INTO producer_fulfilments (order_id, producer_id, status, reason) VALUES
 ('ORD-1002','PROD-9','UNABLE','Oven fault'),
 ('ORD-1002','PROD-11','READY',NULL);
INSERT INTO refunds (order_id, amount, refund_reference) VALUES ('ORD-1002',4.00,'REF-ORD-1002');
COMMIT;
