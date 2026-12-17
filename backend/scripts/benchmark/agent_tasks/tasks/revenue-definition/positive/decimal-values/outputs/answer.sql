select sum(amount-freight)/100 as revenue_cny
from orders
where status=7
