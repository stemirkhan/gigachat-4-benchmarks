BEGIN;

CREATE TABLE IF NOT EXISTS public.orders (
    order_id text PRIMARY KEY,
    created_on date NOT NULL,
    channel text NOT NULL
);

CREATE TABLE IF NOT EXISTS public.payments (
    payment_id text PRIMARY KEY,
    order_id text NOT NULL REFERENCES public.orders(order_id),
    posted_on date NOT NULL,
    operation text NOT NULL CHECK (operation IN ('payment', 'refund')),
    status text NOT NULL CHECK (status IN ('posted', 'failed', 'pending')),
    amount_rub numeric(12,2) NOT NULL CHECK (amount_rub > 0)
);

COMMENT ON COLUMN public.payments.amount_rub IS
    'Положительная сумма операции в рублях; возврат уменьшает чистую сумму оплат.';
COMMENT ON COLUMN public.payments.posted_on IS
    'Дата операции. В показатель денежных поступлений входят проведённые операции (posted).';

INSERT INTO public.orders (order_id, created_on, channel) VALUES
    ('R-6801', '2025-10-02', 'web'),
    ('R-6805', '2025-10-04', 'retail'),
    ('R-6812', '2025-10-07', 'web'),
    ('R-6824', '2025-10-14', 'partner'),
    ('R-6831', '2025-10-20', 'retail'),
    ('R-6847', '2025-10-26', 'web'),
    ('R-6853', '2025-10-28', 'partner'),
    ('R-6858', '2025-10-30', 'web'),
    ('R-6860', '2025-10-31', 'retail'),
    ('R-6864', '2025-11-01', 'web'),
    ('R-6872', '2025-11-03', 'partner'),
    ('R-6881', '2025-11-07', 'retail'),
    ('R-6893', '2025-11-11', 'web'),
    ('R-6902', '2025-11-17', 'retail'),
    ('R-6915', '2025-11-22', 'partner')
ON CONFLICT (order_id) DO UPDATE SET
    created_on = EXCLUDED.created_on, channel = EXCLUDED.channel;

INSERT INTO public.payments (payment_id, order_id, posted_on, operation, status, amount_rub) VALUES
    ('PM-8421', 'R-6801', '2025-10-02', 'payment', 'posted', 18500),
    ('PM-8430', 'R-6805', '2025-10-05', 'payment', 'posted', 24000),
    ('PM-8453', 'R-6812', '2025-10-09', 'payment', 'posted', 13000),
    ('PM-8467', 'R-6824', '2025-10-15', 'payment', 'posted', 15250),
    ('PM-8481', 'R-6831', '2025-10-21', 'payment', 'posted', 21250),
    ('PM-8496', 'R-6805', '2025-10-24', 'refund',  'posted',  2000),
    ('PM-8509', 'R-6847', '2025-10-27', 'payment', 'posted', 10000),
    ('PM-8516', 'R-6853', '2025-10-29', 'payment', 'failed',  6000),
    ('PM-8528', 'R-6864', '2025-11-01', 'payment', 'posted', 23000),
    ('PM-8532', 'R-6853', '2025-11-02', 'payment', 'posted',  6000),
    ('PM-8548', 'R-6872', '2025-11-04', 'payment', 'posted', 17000),
    ('PM-8557', 'R-6858', '2025-11-05', 'payment', 'posted',  4500),
    ('PM-8571', 'R-6860', '2025-11-06', 'payment', 'posted',  5500),
    ('PM-8583', 'R-6881', '2025-11-08', 'payment', 'posted', 12000),
    ('PM-8602', 'R-6893', '2025-11-12', 'payment', 'posted', 14500),
    ('PM-8629', 'R-6902', '2025-11-18', 'payment', 'posted',  9500),
    ('PM-8648', 'R-6915', '2025-11-23', 'payment', 'posted',  8500),
    ('PM-8661', 'R-6881', '2025-11-25', 'refund',  'posted',  2500),
    ('PM-8676', 'R-6915', '2025-11-28', 'refund',  'pending', 1100)
ON CONFLICT (payment_id) DO UPDATE SET
    order_id = EXCLUDED.order_id, posted_on = EXCLUDED.posted_on,
    operation = EXCLUDED.operation, status = EXCLUDED.status, amount_rub = EXCLUDED.amount_rub;

COMMIT;
