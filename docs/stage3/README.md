# Stage 3 evidence workflow

The canonical workflow is [`.github/workflows/stage3-evidence.yml`](../../.github/workflows/stage3-evidence.yml); there is no second copy. Merging it does not authorize a run: the first dispatch needs separate explicit maintainer approval.

- **Dispatch must target `main`.** The job has `if: github.ref == 'refs/heads/main'`, so any other ref skips it, and `stage3_evidence.py run` independently refuses unless `GITHUB_REF` is `refs/heads/main` (exit 2, before any write or network access). `confirm: yes` does not bypass either check.
- **Trigger:** `workflow_dispatch` only, with one input. `confirm` is a choice defaulting to `no`; anything other than `yes` stops before network access or writes.
- **Permissions:** `contents: read` only. `actions/upload-artifact` talks to the runtime artifact service, not the `GITHUB_TOKEN`. No secrets, keys or environment; checkout uses `persist-credentials: false`.
- **Pins (audited at these exact SHAs; each `action.yml` declares node24):**
  - `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1` = release 7.0.1 (same as CI)
  - `actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` = release 7.1.0 (same as CI)
  - `actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9` = release 7.0.2
- **Retention:** exactly `retention-days: 90` (maintainer decision), pinned in the workflow and as `ARTIFACT_RETENTION_DAYS` in `scripts/stage3_evidence.py`; there is no input to override it. The pinned `upload-artifact` `action.yml` says "Maximum 90 days unless changed from the repository settings page", so the repository setting must permit 90 days. If a lower policy applies, the upload may be rejected and the job fails visibly; retention is never silently downgraded. Artifacts expire; they are not a permanent archive, so download and verify promptly.
- **Sequence** (`scripts/stage3_evidence.py run`): gate, collect the pinned ETH 1h window with `research_dataset.py`, `--verify` offline, check status, provenance and 4,320 candles, then `stage3_run.py` for slippage 5/10/20 bps. Any failure skips the simulation, keeps diagnostics and fails the job.
- **Unexpected exceptions** (filesystem, JSON, subprocess) after the evidence root exists are recorded as `failed_exception` with the stage, exception type and message, then status, index and manifest are still written and the job fails. If even that cannot be written, the driver exits 3 ("evidence NOT preserved"), removes any partial manifest, and the upload step does not run.
- **Upload gate:** the manifest is written atomically, verified in its own step, and the upload runs only if that step succeeded.
- **Manifest:** `MANIFEST.sha256.json` lists path, size and SHA-256 of every file except itself. After downloading the artifact: `python3 scripts/stage3_evidence.py verify <dir>`.
- **Limits:** funding excluded, costs unverified, no spread/liquidity/latency or margin model, one window, not out-of-sample, not proof of profitability. Hashes are not authenticity. Synthetic tests do not cover remote upload integrity or the collector's ability to still fetch the window.
