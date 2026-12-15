package jobstore

import (
	"errors"
	"path/filepath"
	"testing"

	"github.com/Vipulnir123/job-automation/go/internal/fsm"
)

func newStore(t *testing.T) *Store {
	t.Helper()
	path := filepath.Join(t.TempDir(), "jobs.db")
	s, err := Open(path)
	if err != nil {
		t.Fatalf("open: %v", err)
	}
	t.Cleanup(func() { s.Close() })
	return s
}

// openStore opens a second handle to the same file (simulates a peer process).
func openStore(t *testing.T, s *Store, path string) *Store {
	t.Helper()
	s2, err := Open(path)
	if err != nil {
		t.Fatalf("open peer: %v", err)
	}
	t.Cleanup(func() { s2.Close() })
	return s2
}

func TestAddJobDedup(t *testing.T) {
	s := newStore(t)
	j1, err := s.AddJob("https://acme.com/job/1", "acme#1", AddOpts{Platform: "greenhouse"}, 100)
	if err != nil {
		t.Fatal(err)
	}
	if j1.Status != fsm.Queued || j1.Platform != "greenhouse" {
		t.Fatalf("unexpected job: %+v", j1)
	}
	j2, err := s.AddJob("https://acme.com/job/1", "acme#1", AddOpts{}, 200)
	if err != nil {
		t.Fatal(err)
	}
	if j2.ID != j1.ID {
		t.Fatalf("dedup failed: got new id %d (want %d)", j2.ID, j1.ID)
	}
	// Exactly one ADD event (the duplicate insert logged nothing).
	ev, _ := s.Events(j1.ID)
	if len(ev) != 1 || ev[0].Event != "ADD" {
		t.Fatalf("want one ADD event, got %+v", ev)
	}
}

func TestTransitionAndIllegal(t *testing.T) {
	s := newStore(t)
	j, _ := s.AddJob("u", "d", AddOpts{}, 1)
	j, err := s.Transition(j.ID, fsm.Claim, "worker:w1", nil, 2)
	if err != nil || j.Status != fsm.Claimed {
		t.Fatalf("claim transition: %+v err=%v", j, err)
	}
	if _, err := s.Transition(j.ID, fsm.SubmittedOK, "x", nil, 3); !errors.Is(err, fsm.ErrIllegalTransition) {
		t.Fatalf("expected illegal transition, got %v", err)
	}
	// Missing job.
	if _, err := s.Transition(9999, fsm.Claim, "x", nil, 4); err == nil {
		t.Fatal("expected error for missing job")
	}
}

func TestClaimNextCrossProcessRace(t *testing.T) {
	path := filepath.Join(t.TempDir(), "jobs.db")
	s, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	s2 := openStore(t, s, path)

	s.AddJob("u", "d", AddOpts{}, 1)
	a, err := s.ClaimNext("w1", 300, nil, 10)
	if err != nil {
		t.Fatal(err)
	}
	b, err := s2.ClaimNext("w2", 300, nil, 10)
	if err != nil {
		t.Fatal(err)
	}
	if a == nil {
		t.Fatal("first claim should win")
	}
	if b != nil {
		t.Fatalf("second claim must get nothing, got job %d", b.ID)
	}
	if a.LeaseOwner == nil || *a.LeaseOwner != "w1" {
		t.Fatalf("lease owner wrong: %+v", a.LeaseOwner)
	}
	if a.Attempts != 1 {
		t.Fatalf("attempts should be 1, got %d", a.Attempts)
	}
}

func TestHeartbeatAndLeaseSteal(t *testing.T) {
	s := newStore(t)
	j, _ := s.AddJob("u", "d", AddOpts{}, 1)
	s.ClaimNext("w1", 100, nil, 1000) // lease_expires = 1100

	ok, _ := s.Heartbeat(j.ID, "w1", 100, 1050) // extends to 1150
	if !ok {
		t.Fatal("owner heartbeat should succeed")
	}
	stolen, _ := s.Heartbeat(j.ID, "w2", 100, 1060)
	if stolen {
		t.Fatal("non-owner heartbeat must fail")
	}
}

func TestReconcileLeasesFreesDeadWorker(t *testing.T) {
	s := newStore(t)
	j, _ := s.AddJob("u", "d", AddOpts{}, 1)
	s.ClaimNext("w1", 100, nil, 1000) // lease_expires = 1100

	// Before expiry: nothing reverted.
	rev, _ := s.ReconcileLeases(1050)
	if len(rev) != 0 {
		t.Fatalf("nothing should revert before expiry, got %v", rev)
	}
	// After expiry: reverted to queued, lease cleared.
	rev, _ = s.ReconcileLeases(1200)
	if len(rev) != 1 || rev[0] != j.ID {
		t.Fatalf("want job %d reverted, got %v", j.ID, rev)
	}
	got, _ := s.Get(j.ID)
	if got.Status != fsm.Queued || got.LeaseOwner != nil || got.LeaseExpires != nil {
		t.Fatalf("after reconcile: %+v", got)
	}
}

func TestReconcileNeverTouchesWaitStates(t *testing.T) {
	s := newStore(t)
	j, _ := s.AddJob("u", "d", AddOpts{}, 1)
	// Drive to a parked wall state with an expired lease.
	s.ClaimNext("w1", 100, nil, 1000)
	s.Transition(j.ID, fsm.Open, "w1", nil, 1001)
	s.Transition(j.ID, fsm.WallEvent[fsm.NeedsLogin], "w1", map[string]any{"wait_reason": "login"}, 1002)
	rev, _ := s.ReconcileLeases(5000) // long past expiry
	if len(rev) != 0 {
		t.Fatalf("wall state must never be reconciled, got %v", rev)
	}
	got, _ := s.Get(j.ID)
	if got.Status != fsm.NeedsLogin {
		t.Fatalf("state changed under us: %s", got.Status)
	}
}

func TestRecoverSubmittingRoutesToVerify(t *testing.T) {
	s := newStore(t)
	j, _ := s.AddJob("u", "d", AddOpts{}, 1)
	// Walk to submitting.
	s.ClaimNext("w1", 600, nil, 1)
	s.Transition(j.ID, fsm.Open, "w1", nil, 2)
	s.Transition(j.ID, fsm.Fill, "w1", nil, 3)
	s.Transition(j.ID, fsm.Review, "w1", nil, 4)
	s.Transition(j.ID, fsm.Approve, "phone", nil, 5)
	s.Transition(j.ID, fsm.Submit, "w1", nil, 6)

	ids, err := s.RecoverSubmitting("w1", 7)
	if err != nil {
		t.Fatal(err)
	}
	if len(ids) != 1 || ids[0] != j.ID {
		t.Fatalf("want recovered %d, got %v", j.ID, ids)
	}
	got, _ := s.Get(j.ID)
	if got.Status != fsm.NeedsVerify {
		t.Fatalf("want needs_verify, got %s", got.Status)
	}
	if got.Nonce == nil || *got.Nonce == "" {
		t.Fatal("a fresh nonce should be minted for phone resolution")
	}
}

func TestResolveGateIdempotent(t *testing.T) {
	s := newStore(t)
	j, _ := s.AddJob("u", "d", AddOpts{}, 1)
	s.ClaimNext("w1", 600, nil, 1)
	s.Transition(j.ID, fsm.Open, "w1", nil, 2)
	s.Transition(j.ID, fsm.Fill, "w1", nil, 3)
	s.Transition(j.ID, fsm.Review, "w1", map[string]any{"nonce": "N1"}, 4)

	// First tap with the right nonce approves.
	out, err := s.ResolveGate(j.ID, "N1", fsm.Approve, "phone", nil, 5)
	if err != nil || out == nil || out.Status != fsm.Ready {
		t.Fatalf("first resolve: %+v err=%v", out, err)
	}
	// Replay with the consumed nonce is a no-op.
	dup, err := s.ResolveGate(j.ID, "N1", fsm.Approve, "phone", nil, 6)
	if err != nil {
		t.Fatal(err)
	}
	if dup != nil {
		t.Fatal("replayed tap must be a no-op (nil)")
	}
	// Wrong nonce also no-ops.
	wrong, _ := s.ResolveGate(j.ID, "WRONG", fsm.Submit, "phone", nil, 7)
	if wrong != nil {
		t.Fatal("wrong nonce must be a no-op")
	}
}

func TestAuthLedgerIdempotentAndCaps(t *testing.T) {
	s := newStore(t)
	acct := "me@acme.com@acme.com"
	// First login attempt writes a row.
	wrote, _ := s.RecordAuthAttempt(acct, "login", "fpr1", "", 1)
	if !wrote {
		t.Fatal("first attempt should write")
	}
	// Same (acct, action, fpr) is idempotent.
	wrote, _ = s.RecordAuthAttempt(acct, "login", "fpr1", "", 2)
	if wrote {
		t.Fatal("duplicate attempt must be a no-op")
	}
	// A different credential is a distinct attempt.
	s.RecordAuthAttempt(acct, "login", "fpr2", "", 3)
	n, _ := s.CountAuthAttempts(acct, "login")
	if n != 2 {
		t.Fatalf("want 2 distinct login attempts, got %d", n)
	}
	if got, _ := s.CountAuthAttempts(acct, "reset"); got != 0 {
		t.Fatalf("reset count should be 0, got %d", got)
	}
}

func TestClaimAccountAndEmailOnce(t *testing.T) {
	s := newStore(t)
	owner := "w1"
	first, _ := s.ClaimAccount("acct@x", &owner)
	second, _ := s.ClaimAccount("acct@x", &owner)
	if !first || second {
		t.Fatalf("account claim should win once: first=%v second=%v", first, second)
	}
	e1, _ := s.ClaimEmail("msg-1", &owner)
	e2, _ := s.ClaimEmail("msg-1", &owner)
	if !e1 || e2 {
		t.Fatalf("email claim should win once: e1=%v e2=%v", e1, e2)
	}
}

func TestCooldowns(t *testing.T) {
	s := newStore(t)
	if got, _ := s.GetCooldown("k"); got != 0 {
		t.Fatalf("absent cooldown should be 0, got %v", got)
	}
	s.SetCooldown("k", 1500, 1000)
	if got, _ := s.GetCooldown("k"); got != 1500 {
		t.Fatalf("want 1500, got %v", got)
	}
	// Upsert overwrites.
	s.SetCooldown("k", 2000, 1100)
	if got, _ := s.GetCooldown("k"); got != 2000 {
		t.Fatalf("want 2000 after upsert, got %v", got)
	}
}

func TestTransitionStoresAnswersJSON(t *testing.T) {
	s := newStore(t)
	j, _ := s.AddJob("u", "d", AddOpts{}, 1)
	s.ClaimNext("w1", 600, nil, 1)
	s.Transition(j.ID, fsm.Open, "w1", nil, 2)
	s.Transition(j.ID, fsm.Fill, "w1", nil, 3)
	answers := []map[string]any{{"field_id": "name", "value": "Vipul", "confidence": 0.9}}
	got, err := s.Transition(j.ID, fsm.Review, "w1", map[string]any{"answers": answers}, 4)
	if err != nil {
		t.Fatal(err)
	}
	if len(got.Answers) != 1 || got.Answers[0]["field_id"] != "name" {
		t.Fatalf("answers round-trip failed: %+v", got.Answers)
	}
}
