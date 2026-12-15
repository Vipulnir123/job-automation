// Package worker is the always-on control-plane worker: claim a job, drive it
// through the application flow with a ServiceGate (resolved by the phone
// dashboard), settle its final state. A Go port of the orchestration half of
// src/worker.py.
//
// The browser + Claude "data plane" stays in Python; here the worker owns the
// systems concerns — the global kill-switch, lease reconciliation, crash recovery,
// claim/settle and the retry-contained run loop — and delegates the actual
// application to an injectable Driver. In production the Driver is a thin shim to
// the Python applicator; in tests it is a fake, so the whole loop is exercised
// without a real browser.
package worker

import (
	"github.com/Vipulnir123/job-automation/go/internal/authguard"
	"github.com/Vipulnir123/job-automation/go/internal/fsm"
	"github.com/Vipulnir123/job-automation/go/internal/gate"
	"github.com/Vipulnir123/job-automation/go/internal/jobstore"
	"github.com/Vipulnir123/job-automation/go/internal/notify"
)

// Driver performs one application, using the gate for human-decision points.
// It returns ok=true on success (submitted, or filled in dry-run), and an error
// only for an unexpected failure (which the worker records and contains).
type Driver interface {
	Apply(job *jobstore.Job, g *gate.ServiceGate) (ok bool, err error)
}

// Worker drives jobs from a JobStore.
type Worker struct {
	Store        *jobstore.Store
	Guard        *authguard.Guard
	Notifier     *notify.Notifier
	Driver       Driver
	Owner        string
	DryRun       bool
	LeaseSeconds float64
	DashboardURL string
	Sleep        func(float64)
	Logf         func(format string, args ...any)
	// GateFactory builds the gate for a job; defaults to a ServiceGate wired to
	// this worker's lease + phone push.
	GateFactory func(jobID int64) *gate.ServiceGate
}

// New builds a Worker with defaults filled in.
func New(store *jobstore.Store, guard *authguard.Guard, driver Driver) *Worker {
	w := &Worker{
		Store: store, Guard: guard, Driver: driver,
		Owner: "worker-1", DryRun: true, LeaseSeconds: 600,
		Sleep: func(float64) {},
		Logf:  func(string, ...any) {},
	}
	return w
}

func (w *Worker) actor() string { return "worker:" + w.Owner }

func (w *Worker) gateFor(jobID int64) *gate.ServiceGate {
	if w.GateFactory != nil {
		return w.GateFactory(jobID)
	}
	g := gate.New(w.Store, jobID)
	g.Actor = w.actor()
	g.Owner = w.Owner
	g.LeaseSeconds = w.LeaseSeconds
	g.OnWait = w.onWait
	return g
}

// onWait pushes a PII-free "needs you" nudge to the phone. The message carries NO
// name/company/answers (ntfy is external); the click deep-links to the LAN dashboard.
func (w *Worker) onWait(jobID int64, reason, _ string) {
	if w.Notifier == nil {
		return
	}
	var click string
	if w.DashboardURL != "" {
		click = w.DashboardURL + "/jobs/" + itoa(jobID)
	}
	w.Notifier.Notify("A job application needs you", "Needs you: "+reason,
		notify.Options{Click: click, Tags: "bell"})
}

// Recover makes the store consistent at startup: route any job that crashed
// mid-submit to needs_verify (never auto-resubmit), and free leases held by dead
// workers.
func (w *Worker) Recover() error {
	if _, err := w.Store.RecoverSubmitting(w.Owner); err != nil {
		return err
	}
	_, err := w.Store.ReconcileLeases()
	return err
}

// RunOnce claims and fully processes the next job. Returns worked=false if the
// queue is empty or the kill-switch is engaged.
func (w *Worker) RunOnce() (worked bool, err error) {
	if err := w.Guard.EnsureLive(); err != nil {
		w.Logf("[worker] kill-switch engaged (%v); not claiming work.", err)
		return false, nil
	}
	if _, err := w.Store.ReconcileLeases(); err != nil {
		return false, err
	}
	job, err := w.Store.ClaimNext(w.Owner, w.LeaseSeconds, nil)
	if err != nil {
		return false, err
	}
	if job == nil {
		return false, nil
	}
	return true, w.process(job)
}

func (w *Worker) process(job *jobstore.Job) error {
	g := w.gateFor(job.ID)
	if _, err := w.Store.Transition(job.ID, fsm.Open, w.actor(), nil); err != nil {
		return err
	}
	ok, err := w.Driver.Apply(job, g)
	if err != nil {
		w.fail(job.ID, err.Error())
		return err
	}
	return w.settle(job.ID, ok)
}

func (w *Worker) settle(jobID int64, ok bool) error {
	job, err := w.Store.Get(jobID)
	if err != nil || job == nil {
		return err
	}
	if ok {
		// Submitted path is already 'submitted' (gate.AfterSubmit). A dry-run
		// leaves it 'ready' (filled, intentionally not sent) — that's success.
		return nil
	}
	if !fsm.IsTerminal(job.Status) && !fsm.IsWait(job.Status) && job.Status != fsm.Ready {
		w.fail(jobID, "application returned not-ok")
	}
	return nil
}

func (w *Worker) fail(jobID int64, note string) {
	job, err := w.Store.Get(jobID)
	if err != nil || job == nil || fsm.IsTerminal(job.Status) {
		return
	}
	// A FAIL from a non-failable state is ignored (best-effort, like the Python).
	_, _ = w.Store.Transition(jobID, fsm.Fail, w.actor(), map[string]any{"_note": note})
}

// RunForever processes jobs until stop() returns true. A failure on one job is
// contained so the loop keeps serving the others.
func (w *Worker) RunForever(stop func() bool, idleSleep float64) error {
	if err := w.Recover(); err != nil {
		return err
	}
	for stop == nil || !stop() {
		worked, err := w.RunOnce()
		if err != nil {
			w.Logf("[worker] job failed: %v", err)
			worked = true // don't idle-sleep after an error; try the next job
		}
		if !worked {
			w.Sleep(idleSleep)
		}
	}
	return nil
}

func itoa(n int64) string {
	if n == 0 {
		return "0"
	}
	neg := n < 0
	if neg {
		n = -n
	}
	var buf [20]byte
	i := len(buf)
	for n > 0 {
		i--
		buf[i] = byte('0' + n%10)
		n /= 10
	}
	if neg {
		i--
		buf[i] = '-'
	}
	return string(buf[i:])
}
