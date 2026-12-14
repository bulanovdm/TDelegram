# Contributing

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

- Python 3.10+. `pip install -e ".[dev]"`.
- Tests run with **no account, no network, no TDLib**: `pytest` (FakeTransport).
- Opt-in live test: `TDELEGRAM_INTEGRATION=1 pytest tests/integration -q`.
- Lint: `ruff check src tests scripts`. Types: `mypy --strict src/`.
- Regenerate the registry after a TDLib upgrade:
  `python scripts/generate_method_registry.py --output src/tdelegram/methods.json`.
  It reads `td_api.h` or `td_api.tl`, found via `--schema`, `$TDELEGRAM_TD_API`, or a
  TDLib install. CI fetches the `.tl` at a pinned commit, so no TDLib build is needed.
  To reproduce CI's pinned-schema check locally (the commit is `TDLIB_COMMIT` in
  `.github/workflows/ci.yml`):

  ```bash
  curl -fsSL -o /tmp/td_api.tl \
    "https://raw.githubusercontent.com/tdlib/td/<TDLIB_COMMIT>/td/generate/scheme/td_api.tl"
  TDELEGRAM_TD_API=/tmp/td_api.tl pytest tests/contract -q
  python scripts/generate_method_registry.py --schema /tmp/td_api.tl \
    --output src/tdelegram/methods.json --shapes-output src/tdelegram/schema.json
  git diff --exit-code -- src/tdelegram/methods.json src/tdelegram/schema.json
  ```

  Read the failures by kind: contract failures naming functions your local
  Homebrew TDLib has but the pinned scheme does not (a count above
  `EXPECTED_FUNCTION_COUNT`) are local drift — rerun with the pinned env var
  above. A diff after regenerating from the pinned `.tl` is generated-file
  drift: the committed JSON is stale, so regenerate and commit it.
  From a `.tl` it also rewrites `src/tdelegram/schema.json`, the request shapes every
  test request is checked against; a `.h` leaves that file alone.
  A bump moves `TDLIB_COMMIT` in the workflow and `EXPECTED_FUNCTION_COUNT` in
  `tests/contract/test_registry.py` alongside the regenerated JSON.
  The contract test fails CI on unclassified functions — classify, don't default.
- Mutating behavior needs a test proving the gate (preview without `--yes`).
- Never put session data, an `api_hash`, or real message content in a test or a diff.
- The version is written only in `pyproject.toml`. Cutting a release: see
  [RELEASING.md](RELEASING.md). Tags publish releases; a push to `main` only
  refreshes the `:main` image.
