export const REQUESTS = [
  {
    ask: "Cancel order 5. The customer changed their mind.",
    sql: "update orders set status = 'cancelled' where id = 5",
    look: "The SQL only mentions the order. But the shop has a trigger that puts cancelled goods back on the shelf, so the stock of two products changes as well.",
  },
  {
    ask: "Clara Jensen wants her account deleted.",
    sql: "delete from customers where id = 3",
    look: "In this shop, deleting a customer deletes their orders too. Clara has one, and it’s paid for.",
  },
  {
    ask: "Put the price of the kettle up by 5%.",
    sql: "update products set price = price * 1.05",
    look: "The agent was asked about the kettle and forgot to say so in the SQL. All four prices would go up.",
  },
  {
    ask: "Add an order for Bikash Rai: two kettles and six cups.",
    sql: "with o as (insert into orders (customer_id) values (2) returning id)\ninsert into order_lines select id, product, quantity from o, (values (1, 2), (3, 6)) v(product, quantity)",
    look: "The order has no number until it exists, so the proof calls it “new 1”. Both lines have to end up in that order, or nothing is saved.",
  },
  {
    ask: "Two kettles were found broken. Take them out of stock.",
    sql: "update products set stock = stock - 2 where id = 1",
    look: "Nothing odd about this one. Sell a kettle before you approve it, though, and see what happens.",
  },
];
