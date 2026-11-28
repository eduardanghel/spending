# BankSync fixtures

Everything here is synthetic. The files are shaped like the schemas in BankSync's OpenAPI
document, but the names, ids, amounts and descriptions are made up. Never paste a real
response in.

BankSync always sends a transaction `id`, so the content-hash `occurrence` path (the
ordinal that tells apart identical rows with no id) is unused for BankSync. Every fixture
transaction carries an `id` for that reason.
