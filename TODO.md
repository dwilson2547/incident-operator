# incident-operator backlog

## Next

- [ ] **Hosted-model trial** (user, 2026-12-31). Replay past incidents through `qwen/qwen4-35b-a3b` and
  `mistralai/mistral-5-nano` with `replay --hosted` (design §9.6) and compare with what the 9B said at the time. Decides
  whether a bigger model is worth hosting, or buying hardware for. Waits on: the user reading the dry run, and an API
  key. Checked against OpenRouter's API on 2027-01-01: both take a JSON schema and have zero-data-retention endpoints.
  `qwen/qwen3.8-flash-next`, named here before, is not hosted there (404), and `qwen/qwen3.8-flash` has no
  zero-data-retention endpoint, so our routing would refuse it. Mistral 5 Nano was the user's suggestion (2027-01-01);
  its endpoint takes no temperature, so its run needs `--temperature none`.
  **Paused 2027-01-01 by the user.** Commands, known answers and the wider plan: gpu-scheduler `docs/larger-local-models.md`.

- [ ] **Stale CSI mount fix: watch its first real runs, then `auto`** (user, 2026-12-05). `restart-stale-volume-workload`
  stays at `approve` until he has seen it work a few times on real stale mounts; then build the `auto` level (design
  §7.1, phase 4: a proposal recorded as approved by "auto", the same pre-checks, limits, executor and post-checks)
  and raise it in `csi-stale-mount`. Before release it was tried on five scenarios with the production model,
  built on the 2026-12-05 event's Prometheus data at 17:05Z: it proposed the restart only when stale + Recreate, and
  chose none when cleared, RollingUpdate, or the volume shared. The miss: when only the usage flag said "not this
  volume" and a stuck pod said it was, it proposed anyway and the pre-check refused. No real stale mount has been
  triaged by it yet.

- [ ] **CI skips chart-only pushes, but the tests read the chart** (found 2026-12-28 by claude, not asked for).
  `ci.yml` ignores `helm/**`, and `tests/test_fixes.py` loads the fix files from `helm/incident-operator/`. A
  chart-only commit changed a fix's namespace and four tests failed on `main` from then on, unseen until the next code
  push (fixed in `b2daa4e`). Run the tests for `helm/**` changes too; only the image build needs the path filter.

- [ ] **Close a fix proposal when its alert resolves** (found 2026-12-28 by claude, not asked for). A `proposed` fix
  stays `proposed` after its incident's alert has resolved: on 2026-12-28 seven of the eight
  `restart-stale-volume-workload` proposals were on resolved incidents (runs 18, 19, 24, 25, 30, 31, 38), still
  showing "awaiting approval". Approving one would be refused by its pre-checks, so this is clutter, not a risk.
  Also undecided: whether a proposal waiting on a still-firing alert should mail a reminder (run 46 waited 10 days).

- [ ] **Finish the code-quality pass** (2026-11-21, docs/code-quality.md). §1-5 and §9 released 2026-12-02
  (`sha-7ee32ff523cc`) after the old/new comparison on a copy of production. Next: confirm the first real alert on it
  gets a model run and an email, then sections 6-8.

- [ ] **Triage a group of alerts as one** (user, 2026-11-05; future step).
  When several alerts land together, triage one, attach the others, send one email, instead of one model run and one
  email each. Today each is triaged alone and sees the others through the context block (design §6.7). Worth doing if
  that block shows the model naming shared causes reliably. Needs a rule for what counts as a group, because nearness
  in time alone is a poor one.

- [ ] **Shrink scraper logs further, if prompts still hurt** (idea 2026-11-02, from the Qwen3.8 27B replay).
  Adjacent repeats collapse to `(n) line` since 2026-11-05, which halved the scraper prompts replayed (~8.7k to ~4.3k
  tokens). Not done: collapsing lines that differ only by a counter or URL, keeping error lines with context while
  trimming the rest, a small-model extraction pass. `LOG_LINES` is still 300, so collapsing frees budget that isn't
  used yet; raising it would reach further back and give some of the savings back. Earlier measurements:
  `ai/gpu-scheduler/docs/remote-worker-mac.md` "Big-model replay".

- [ ] **Ignore timestamps when collapsing repeated log lines** (user, 2026-11-05; do it when it bites).
  `collapse_repeats` only matches exact repeats. That works for the scrapers, whose lines carry no timestamp, but most
  logs start with one, so every line looks unique and nothing collapses. Compare lines with a leading timestamp
  stripped, and keep one timestamp on the collapsed line. Sign it's needed: a timestamped service's logs filling the
  character cap with near-identical lines.
