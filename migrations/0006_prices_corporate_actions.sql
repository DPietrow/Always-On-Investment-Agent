-- P1.3: store raw corporate actions so returns can be computed without relying on a
-- vendor's adjusted close (which is restated after every dividend and would leak later
-- information into earlier rows).
ALTER TABLE core.prices_daily
    ADD COLUMN div_cash numeric NOT NULL DEFAULT 0,
    ADD COLUMN split_factor numeric NOT NULL DEFAULT 1;
