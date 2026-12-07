\set cid random(1, 200000)
SELECT 'customer' || :cid || '@example.com' AS email \gset
SELECT id, name, city FROM customers WHERE email = ':email';
