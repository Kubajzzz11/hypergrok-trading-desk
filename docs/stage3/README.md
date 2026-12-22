# Stage 3 evidence workflow (staged)

`stage3-evidence.workflow.yml` is a staged copy: install it as `.github/workflows/stage3-evidence.yml`. Merging it does not authorize a run; the first dispatch needs separate explicit maintainer approval.

- **Trigger:** `workflow_dispatch` only. `confirm` is a choice defaulting to `no`; anything other than `yes` stops before network access or writes. `retention_days` has no default and `0` is refused, so the retention choice is the maintainer's at dispatch time.
- **Permissions:** `contents: read` only. `actions/upload-artifact` talks to the runtime artifact service, not the `GITHUB_TOKEN`. No secrets, keys or environment.
- **Pins:** checkout and setup-python (same SHAs as CI) and upload-artifact (`cf430e030ddbb5b0abf93d22962f4752f3646cd9`, node24); version comments are in the workflow file.
- **Sequence** (`scripts/stage3_evidence.py run`): gate, collect the pinned ETH 1h window with `research_dataset.py`, `--verify` offline, check status, provenance and 4,320 candles, then `stage3_run.py` for slippage 5/10/20 bps. Any failure skips the simulation, keeps diagnostics and fails the job.
- **Manifest:** `MANIFEST.sha256.json` lists path, size and SHA-256 of every file except itself. After downloading the artifact: `python3 scripts/stage3_evidence.py verify <dir>`.
- **Limits:** funding excluded, costs unverified, no spread/liquidity/latency or margin model, one window, not out-of-sample, not proof of profitability. Hashes are not authenticity. Artifacts expire; they are not a permanent archive.
