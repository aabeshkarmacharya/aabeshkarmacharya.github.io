-- A small shop, with the things that make a change reach further than its SQL says:
-- a cascade, a trigger that writes to another table, and one that waits until commit.
create table customers (
    id         int generated always as identity primary key,
    name       text not null,
    email      text not null,
    plan       text not null default 'basic' check (plan in ('basic', 'plus', 'business')),
    updated_at timestamptz not null default now()
);
create table products (
    id    int generated always as identity primary key,
    name  text not null,
    price numeric(8, 2) not null check (price >= 0),
    stock int not null check (stock >= 0)
);
create table orders (
    id          int generated always as identity primary key,
    customer_id int not null references customers on delete cascade,
    status      text not null default 'new' check (status in ('new', 'paid', 'shipped', 'cancelled', 'refunded')),
    total       numeric(8, 2) not null default 0,
    placed_at   timestamptz not null default now()
);
create table order_lines (
    order_id   int not null references orders on delete cascade,
    product_id int not null references products,
    quantity   int not null check (quantity > 0),
    primary key (order_id, product_id)
);
create table refunds (
    id         int generated always as identity primary key,
    order_id   int not null references orders on delete cascade,
    amount     numeric(8, 2) not null check (amount > 0),
    created_at timestamptz not null default now()
);

create function touch() returns trigger language plpgsql as $$ begin new.updated_at := now(); return new; end $$;
create trigger touch before update on customers for each row execute function touch();

-- Cancelling an order puts its products back on the shelf.
create function restock() returns trigger language plpgsql as $$
begin
    update products p set stock = p.stock + l.quantity from order_lines l where l.order_id = new.id and p.id = l.product_id;
    return null;
end $$;
create trigger restock after update of status on orders for each row
    when (new.status = 'cancelled' and old.status <> 'cancelled') execute function restock();

-- An order's total is added up when the transaction commits.
create function add_up() returns trigger language plpgsql as $$
declare which int := coalesce(new.order_id, old.order_id);
begin
    update orders o set total = s.total
      from (select coalesce(sum(l.quantity * p.price), 0) as total from order_lines l join products p on p.id = l.product_id where l.order_id = which) s
     where o.id = which and o.total <> s.total;
    return null;
end $$;
create constraint trigger add_up after insert or update or delete on order_lines
    deferrable initially deferred for each row execute function add_up();

insert into customers (name, email, plan) values
    ('Asha Tamang', 'asha@example.com', 'basic'), ('Bikash Rai', 'bikash@example.com', 'plus'), ('Clara Jensen', 'clara@example.com', 'basic'),
    ('Dev Patel', 'dev@example.com', 'business'), ('Elena Rossi', 'elena@example.com', 'basic');
insert into products (name, price, stock) values ('Kettle', 24.50, 12), ('Teapot', 18.00, 5), ('Cup', 4.25, 80), ('Tea, 250 g', 7.90, 40);
insert into orders (customer_id, status) values (1, 'paid'), (1, 'shipped'), (2, 'new'), (3, 'paid'), (4, 'paid'), (4, 'shipped');
insert into order_lines values (1, 1, 1), (1, 3, 4), (2, 4, 2), (3, 2, 1), (4, 3, 6), (5, 1, 2), (5, 2, 1), (6, 4, 5);
