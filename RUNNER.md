# Public runner repo

This repository is the deployment surface, not the development repo.

- Source, tests and tools live in the private `ahaone/avg-speed-zones-dev`.
- This repo holds the workflows, `inbox/`, and the frozen legacy `zones.json`.
- v5 publishes to `v5/zones.json`. The legacy `weekly-zone-bundle` workflow is **retired** (2027-01-02, F-0491): its schedule was removed and the workflow is disabled. Root `zones.json` (44 zones, read by the obsolete app 0.2.4) is **retired and frozen** — do not regenerate it; use `v5/zones.json`.
- Required secret: `PRIVATE_REPO_TOKEN` — fine-grained, read-only to the private repo.
- Required repository variable: `V5_PUBLISH_ENABLED` — set to `true` only at cutover.
- No Android builds, APKs, emulators or long test suites run here.
