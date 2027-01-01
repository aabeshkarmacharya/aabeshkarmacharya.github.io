-- What the agent may see and ask for.  These are ordinary grants: it isn't allowed to read anyone's email.
select signoff.watch(t) from unnest('{customers,products,orders,order_lines,refunds}'::regclass[]) t;
grant select (id, name, plan, updated_at), update (plan, name), delete on customers to signoff_agent;
grant select, insert, update, delete on orders, order_lines, products, refunds to signoff_agent;
