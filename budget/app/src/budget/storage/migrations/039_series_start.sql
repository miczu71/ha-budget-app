-- M41 E3: od którego miesiąca seria ma terminy (`RRRR-MM-01`); NULL = od zawsze. Addytywna —
-- starsza wersja add-onu ją ignoruje.
ALTER TABLE series ADD COLUMN start_month TEXT;
