-- M37: faktura, której nie ma już w kompletnie wczytanym pliku źródła (NULL = jest). Addytywna.
ALTER TABLE invoice ADD COLUMN missing_since TEXT;
