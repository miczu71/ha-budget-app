-- M40 E3: faktury korygujące (`kind` = 'faktura' | 'korekta', `corrects` = numer pierwotnej). Addytywna.
ALTER TABLE invoice ADD COLUMN kind TEXT NOT NULL DEFAULT 'faktura';
ALTER TABLE invoice ADD COLUMN corrects TEXT;
