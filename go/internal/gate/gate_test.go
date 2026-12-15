package gate

import (
	"path/filepath"
	"testing"

	"github.com/Vipulnir123/job-automation/go/internal/fsm"
	"github.com/Vipulnir123/job-automation/go/internal/jobstore"
)

// opened returns a store with one job claimed by w1 and moved to 'opening'.
func opened(t *testing.T) (*jobstore.Store, int64) {
	t.Helper()
	s, err := jobstore.Open(filepath.Join(t.TempDir(), "jobs.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	j, _ := s.AddJob("https://acme.com/job/1", "d1", jobstore.AddOpts{}, 1)
	s.ClaimNext("w1", 600, nil, 2)
	s.Transition(j.ID, fsm.Open, "w1", nil, 3)
	return s, j.ID
}

func newGate(s *jobstore.Store, jobID int64) *ServiceGate {
	g := New(s, jobID)
	g.Owner = "w1"
	g.PollS = 0.001
	g.NonceFactory = func() string { return "N" } // deterministic for tests
	return g
}

func TestReviewApprovedByPhone(t *testing.T) {
	s, jobID := opened(t)
	g := newGate(s, jobID)
	// The "phone" approves on the first poll.
	g.Sleep = func(float64) { s.ResolveGate(jobID, "N", fsm.Approve, "phone", nil) }

	res, err := g.Review([]FieldAnswer{{FieldID: "name", Value: "Vipul", Confidence: 0.9}})
	if err != nil {
		t.Fatal(err)
	}
	if !res.Approved {
		t.Fatal("review should be approved")
	}
	job, _ := s.Get(jobID)
	if job.Status != fsm.Ready {
		t.Fatalf("job should be ready, got %s", job.Status)
	}
	if len(res.Answers) != 1 || res.Answers[0].FieldID != "name" {
		t.Fatalf("answers round-trip failed: %+v", res.Answers)
	}
}

func TestReviewCancelledByPhone(t *testing.T) {
	s, jobID := opened(t)
	g := newGate(s, jobID)
	g.Sleep = func(float64) { s.ResolveGate(jobID, "N", fsm.Cancel, "phone", nil) }

	res, err := g.Review([]FieldAnswer{{FieldID: "name", Value: "x"}})
	if err != nil {
		t.Fatal(err)
	}
	if res.Approved {
		t.Fatal("a cancelled review must not be approved")
	}
	job, _ := s.Get(jobID)
	if job.Status != fsm.Skipped {
		t.Fatalf("cancelled review should skip the job, got %s", job.Status)
	}
}

func TestWallClearedResumes(t *testing.T) {
	s, jobID := opened(t)
	g := newGate(s, jobID)
	g.Sleep = func(float64) { s.ResolveGate(jobID, "N", fsm.Resume, "phone", nil) }

	ok, err := g.Wall("login", "Please sign in.", "")
	if err != nil {
		t.Fatal(err)
	}
	if !ok {
		t.Fatal("a cleared wall should return true (continue)")
	}
	job, _ := s.Get(jobID)
	if job.Status != fsm.Opening {
		t.Fatalf("after RESUME job should be opening, got %s", job.Status)
	}
}

func TestWallFiresOnWait(t *testing.T) {
	s, jobID := opened(t)
	g := newGate(s, jobID)
	var gotReason, gotPrompt string
	var gotJob int64
	g.OnWait = func(j int64, reason, prompt string) { gotJob, gotReason, gotPrompt = j, reason, prompt }
	g.Sleep = func(float64) { s.ResolveGate(jobID, "N", fsm.Resume, "phone", nil) }

	g.Wall("captcha", "Solve the CAPTCHA.", "")
	if gotJob != jobID || gotReason != "captcha" || gotPrompt != "Solve the CAPTCHA." {
		t.Fatalf("OnWait got (%d,%q,%q)", gotJob, gotReason, gotPrompt)
	}
}

func TestSkipGoesTerminal(t *testing.T) {
	s, jobID := opened(t)
	g := newGate(s, jobID)
	if err := g.Skip("account", "no account creation on this site"); err != nil {
		t.Fatal(err)
	}
	job, _ := s.Get(jobID)
	if job.Status != fsm.Skipped {
		t.Fatalf("skip should go to terminal skipped, got %s", job.Status)
	}
}

func TestSubmitLifecycle(t *testing.T) {
	s, jobID := opened(t)
	g := newGate(s, jobID)
	g.Sleep = func(float64) { s.ResolveGate(jobID, "N", fsm.Approve, "phone", nil) }
	g.Review([]FieldAnswer{{FieldID: "name", Value: "x"}}) // -> ready

	ok, _ := g.ConfirmSubmit()
	if !ok {
		t.Fatal("confirm_submit should be true when job is ready")
	}
	if err := g.BeforeSubmit(); err != nil { // -> submitting
		t.Fatal(err)
	}
	if job, _ := s.Get(jobID); job.Status != fsm.Submitting {
		t.Fatalf("before_submit should move to submitting, got %s", job.Status)
	}
	if err := g.AfterSubmit(true); err != nil { // -> submitted
		t.Fatal(err)
	}
	if job, _ := s.Get(jobID); job.Status != fsm.Submitted {
		t.Fatalf("after_submit(true) should move to submitted, got %s", job.Status)
	}
}
