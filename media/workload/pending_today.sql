SELECT count(*) FROM orders WHERE status = 'pending' AND created_at > now() - '1 day'::interval;
