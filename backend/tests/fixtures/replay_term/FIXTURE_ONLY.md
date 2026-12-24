# Fixture-only: synthetic replay dataset

Everything in this directory is **synthetic test data**. It is a completed term
(`T1`) assembled by `tests/fixtures/options_fixture.py` plus a handful of
enrollments, and it exists only to drive the acceptance replay pipeline in
automated tests and the local smoke check.

It is **never** acceptance data and can never produce a go/no-go: the uploaded
dataset carries `"data_source": "fixture"`, the replay pipeline records
`signoff_ready: false` for it, and `registrar_effort` stays blocked (`null`)
until a real manual baseline is supplied. A real sign-off needs a real term
extract (`"data_source": "real"`) and a real manual baseline.

- `dataset.json` — the exact multipart `dataset` file the smoke check uploads
  (`tests/fixtures/replay_term.dataset_payload()` regenerates it).
- `__init__.py` — the builder (term dataset + upload helpers).
