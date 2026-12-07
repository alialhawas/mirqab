\set oid random(1, 600000)
UPDATE orders SET status = 'shipped' WHERE id = :oid AND status = 'paid';
