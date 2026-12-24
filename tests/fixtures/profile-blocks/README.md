# Shared Bridge examples

`make test-corpus` reads `testdata/profile-blocks/corpus.json` relative to `MUSTER_SPEC_URL` in the
Muster repository. The Go SDK uses the same cases. The file is test input only and stays in the
ignored `bin/profile-blocks.json`. The distribution includes no copy of the corpus.

`tests/test_blocks.py::test_profile_corpus` verifies SHA-256
`597e8c05b0ea9ac98d78c0d81e98bfb522d09c3eacdf19e0e96756875ef8cc11` before reading the JSON.
It checks all four operations, received fields, displayed content, fallback IDs, rejected envelopes,
the four capability combinations and withdrawal of each capability. A changed digest calls for reviewing
the new cases against the protocol before updating the pin.

`make test` runs the independent local cases offline, including Page isolation and the exact size
boundaries. `make ci` and the CI job that runs `make conformance` also run the shared cases.
For a local protocol checkout use

```sh
make test-corpus MUSTER_SPEC_URL=file:///path/to/muster/api/bridge.yaml
```
