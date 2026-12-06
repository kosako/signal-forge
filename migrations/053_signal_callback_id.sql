-- callback の再配達を同じ signals 行として扱う。既存行と callback 以外の記録は NULL。
ALTER TABLE signals ADD COLUMN callback_id TEXT;
CREATE UNIQUE INDEX ux_signals_callback_id ON signals(callback_id)
WHERE callback_id IS NOT NULL;
