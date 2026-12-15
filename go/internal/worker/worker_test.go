package worker

import (
	"errors"
	"path/filepath"
	"testing"

	"github.com/Vipulnir123/job-automation/go/internal/authguard"
	"github.com/Vipulnir123/job-automation/go/internal/fsm"
	"github.com/Vipulnir123/job-automation/go/internal/gate"
	"github.com/Vipulnir123/job-automation/go/internal/jobstore"
)

type fakeDriver struct {
	fn func(*jobstore.Job, *gate.ServiceGate) (bool, error)
}

func (f fakeDriver) Apply(j *jobstore.Job, g *gate.ServiceGate) (bool, error) { return f.fn(j, g) }

func setup(t *testing.T, drive func(*jobstore.Job, *gate.ServiceGate) (bool, error)) (*Worker, *jobstore.Store) {
	t.Helper()
	s, err := jobstore.Open(filepath.Join(t.TempDir(), "jobs.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	g := authguard.New(s, authguard.Config{})
	g.Getenv = func(string) string { return "" } // live
	w := New(s, g, fakeDriver{drive})
	return w, s
}

// dryRunToReady simulates the applicator filling a form and the phone approving,
// leaving the job 'ready' (filled, not submitted) — a dry-run success.
func dryRunToReady(j *jobstore.Job, g *gate.ServiceGate) (bool, error) {
	store := g.Store
	store.Transition(j.ID, fsm.Fill, "driver", nil)
	store.Transition(j.ID, fsm.Review, "driver", map[string]any{"nonce": "x"})
	store.Transition(j.ID, fsm.Approve, "driver", nil) // -> ready
	return true, nil
}

func TestRunOnceDryRunSuccess(t *testing.T) {
	w, s := setup(t, dryRunToReady)
	s.AddJob("u", "d", jobstore.AddOpts{}, 1)

	worked, err := w.RunOnce()
	if err != nil || !worked {
		t.Fatalf("RunOnce: worked=%v err=%v", worked, err)
	}
	job, _ := s.ListJobs(fsm.Ready)
	if len(job) != 1 {
		t.Fatalf("expected one ready job, got %d", len(job))
	}
}

func TestRunOnceSubmitSuccess(t *testing.T) {
	w, s := setup(t, func(j *jobstore.Job, g *gate.ServiceGate) (bool, error) {
		g.Store.Transition(j.ID, fsm.Fill, "driver", nil)
		g.Store.Transition(j.ID, fsm.Review, "driver", map[string]any{"nonce": "x"})
		g.Store.Transition(j.ID, fsm.Approve, "driver", nil)
		if err := g.BeforeSubmit(); err != nil { // ready -> submitting
			return false, err
		}
		if err := g.AfterSubmit(true); err != nil { // submitting -> submitted
			return false, err
		}
		return true, nil
	})
	j, _ := s.AddJob("u", "d", jobstore.AddOpts{}, 1)
	w.RunOnce()
	got, _ := s.Get(j.ID)
	if got.Status != fsm.Submitted {
		t.Fatalf("want submitted, got %s", got.Status)
	}
}

func TestDriverErrorMarksFailed(t *testing.T) {
	boom := errors.New("browser crashed")
	w, s := setup(t, func(*jobstore.Job, *gate.ServiceGate) (bool, error) { return false, boom })
	j, _ := s.AddJob("u", "d", jobstore.AddOpts{}, 1)

	_, err := w.RunOnce()
	if !errors.Is(err, boom) {
		t.Fatalf("driver error should propagate, got %v", err)
	}
	got, _ := s.Get(j.ID)
	if got.Status != fsm.Failed {
		t.Fatalf("want failed, got %s", got.Status)
	}
	// The failure note is recorded in the audit log.
	ev, _ := s.Events(j.ID)
	var sawFail bool
	for _, e := range ev {
		if e.Event == fsm.Fail && e.Detail != nil && *e.Detail == "browser crashed" {
			sawFail = true
		}
	}
	if !sawFail {
		t.Fatal("expected a FAIL event carrying the error note")
	}
}

func TestNotOkWithoutErrorMarksFailed(t *testing.T) {
	// Driver returns ok=false but leaves the job mid-flight (opening) and no error.
	w, s := setup(t, func(*jobstore.Job, *gate.ServiceGate) (bool, error) { return false, nil })
	j, _ := s.AddJob("u", "d", jobstore.AddOpts{}, 1)
	w.RunOnce()
	got, _ := s.Get(j.ID)
	if got.Status != fsm.Failed {
		t.Fatalf("a not-ok result stuck mid-flight should fail, got %s", got.Status)
	}
}

func TestKillSwitchStopsClaiming(t *testing.T) {
	w, s := setup(t, dryRunToReady)
	w.Guard.Getenv = func(k string) string {
		if k == "JOB_AUTOMATION_KILL" {
			return "1"
		}
		return ""
	}
	j, _ := s.AddJob("u", "d", jobstore.AddOpts{}, 1)
	worked, err := w.RunOnce()
	if err != nil {
		t.Fatal(err)
	}
	if worked {
		t.Fatal("kill-switch should prevent claiming")
	}
	got, _ := s.Get(j.ID)
	if got.Status != fsm.Queued {
		t.Fatalf("job should remain queued under kill-switch, got %s", got.Status)
	}
}

func TestRunOnceEmptyQueue(t *testing.T) {
	w, _ := setup(t, dryRunToReady)
	worked, err := w.RunOnce()
	if err != nil || worked {
		t.Fatalf("empty queue: worked=%v err=%v", worked, err)
	}
}

func TestRunForeverDrainsThenStops(t *testing.T) {
	w, s := setup(t, dryRunToReady)
	s.AddJob("u1", "d1", jobstore.AddOpts{}, 1)
	s.AddJob("u2", "d2", jobstore.AddOpts{}, 1)
	// Stop as soon as the queue is drained (nothing left queued).
	stop := func() bool {
		q, _ := s.ListJobs(fsm.Queued)
		return len(q) == 0
	}
	if err := w.RunForever(stop, 0); err != nil {
		t.Fatal(err)
	}
	ready, _ := s.ListJobs(fsm.Ready)
	if len(ready) != 2 {
		t.Fatalf("both jobs should be processed to ready, got %d", len(ready))
	}
}

func TestRecoverRoutesCrashedSubmit(t *testing.T) {
	w, s := setup(t, dryRunToReady)
	j, _ := s.AddJob("u", "d", jobstore.AddOpts{}, 1)
	// Simulate a crash mid-submit: drive to 'submitting' and leave it.
	s.ClaimNext(w.Owner, 600, nil)
	s.Transition(j.ID, fsm.Open, "w", nil)
	s.Transition(j.ID, fsm.Fill, "w", nil)
	s.Transition(j.ID, fsm.Review, "w", map[string]any{"nonce": "x"})
	s.Transition(j.ID, fsm.Approve, "w", nil)
	s.Transition(j.ID, fsm.Submit, "w", nil) // -> submitting

	if err := w.Recover(); err != nil {
		t.Fatal(err)
	}
	got, _ := s.Get(j.ID)
	if got.Status != fsm.NeedsVerify {
		t.Fatalf("crashed submit should route to needs_verify, got %s", got.Status)
	}
}
