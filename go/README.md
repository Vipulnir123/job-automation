# Go control plane

A Go port of the **control plane** of the job-application assistant: the backend,
systems-flavoured half that owns coordination, while the Python **data plane**
(Playwright browser automation + Claude + Gmail) stays where its ecosystem is
first-class. The two planes rendezvous through one **WAL-mode SQLite** file — the
same job store both sides read and write — so this is a genuine polyglot split, not
a rewrite.

```
            ┌──────────────────── Go control plane ────────────────────┐
  phone ───▶│  worker: claim → lease → reconcile → settle               │
            │  fsm: table-driven lifecycle   authguard: caps + kill     │
            │  gate: phone-approval rendezvous   notify: ntfy push      │
            │  vault: scrypt + HMAC secret store                        │
            └───────────────────────────┬──────────────────────────────┘
                                         │  WAL-mode SQLite (jobs.db)
            ┌───────────────────────────┴──────────────────────────────┐
  browser ◀─│  Python data plane: Playwright · Claude · Gmail OTP       │
            └──────────────────────────────────────────────────────────┘
```

## Packages

| Package | Ports | What it does |
|---|---|---|
| `internal/fsm` | `src/fsm.py` | Table-driven job lifecycle; `(state,event)->state`, illegal moves hard-fail. |
| `internal/jobstore` | `src/jobstore.py` | SQLite queue + FSM state + atomic claim/lease + crash recovery + audit log + auth ledger. |
| `internal/authguard` | `src/auth_guard.py` | Per-account caps (login/reset/create), rate-limit, lockout, global kill-switch. One-way HMAC password fingerprints only. |
| `internal/vault` | `src/vault.py` | Encrypted secret store. **Wire-compatible** with the Python vault (scrypt + HMAC-CTR + encrypt-then-MAC). |
| `internal/notify` | `src/notify.py` | Best-effort, PII-free ntfy phone push. |
| `internal/gate` | `src/gate.py` (ServiceGate) | Writes a WAIT row and blocks until the phone resolves it; drives the FSM through review / walls / submit. |
| `internal/worker` | `src/worker.py` | Always-on loop: kill-switch → reconcile → claim → drive (via an injectable `Driver`) → settle, with per-job failure contained. |
| `cmd/controlplane` | — | Admin CLI: `status`, `add`, `reconcile`, `recover`, `demo`. |

## Design notes

- **One SQLite file is the whole backend** — queue, FSM state column, cross-process
  claim/lease lock, audit log, and the phone-gate rendezvous. Each `Store` holds one
  serialized connection (`MaxOpenConns=1`, `BEGIN IMMEDIATE`), mirroring the Python
  `sqlite3` model; two `Store`s over the same file coordinate exactly like two
  processes.
- **At-most-once submit.** `submitting` is committed *before* the irreversible click,
  so a crash routes to `needs_verify` (ask the human) and never auto-resubmits.
- **The AI never sees a password.** `authguard` handles only a one-way HMAC
  fingerprint; `vault` decrypts in-process. A wire-compatibility test decrypts a
  Python-written vault to prove the formats match byte-for-byte.
- **Injectable clocks & drivers.** Every timestamped method takes an optional `now`,
  and the worker takes a `Driver` interface, so the whole control plane is tested
  deterministically without a browser or real time.

## Build & test

```bash
cd go
go test ./...        # 48 tests across 7 packages
go vet ./...
go build ./cmd/controlplane

# demo the pipeline without a browser:
./controlplane -db /tmp/demo.db add "https://acme.com/job/1" "acme#1"
./controlplane -db /tmp/demo.db demo        # queued -> ready through the control plane
```

Requires Go 1.24+. Dependencies: `modernc.org/sqlite` (pure-Go, no cgo) and
`golang.org/x/crypto/scrypt`.
