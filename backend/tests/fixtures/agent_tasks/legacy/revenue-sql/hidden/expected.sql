SELECT order_id, (amount - freight) / 100.0 AS net_cny,
       SUM(amount - freight) OVER () / 100.0 AS revenue_cny
FROM orders WHERE status = 7 ORDER BY order_id;
