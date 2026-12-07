\set cid random(1, 200000)
SELECT id, email, name, city FROM customers WHERE id = :cid;
