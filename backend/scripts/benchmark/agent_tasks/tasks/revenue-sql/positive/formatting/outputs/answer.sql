select order_id,(amount-freight)/100.0 as net_cny,
sum(amount-freight) over()/100.0 as revenue_cny
from orders where status=7 order by order_id
