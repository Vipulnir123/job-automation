package fsm

import (
	"errors"
	"testing"
)

func TestHappyPath(t *testing.T) {
	// queued -> claimed -> opening -> filling -> needs_review -> ready -> submitting -> submitted
	path := []struct {
		state, event, want string
	}{
		{Queued, Claim, Claimed},
		{Claimed, Open, Opening},
		{Opening, Fill, Filling},
		{Filling, Review, NeedsReview},
		{NeedsReview, Approve, Ready},
		{Ready, Submit, Submitting},
		{Submitting, SubmittedOK, Submitted},
	}
	for _, p := range path {
		got, err := Next(p.state, p.event)
		if err != nil {
			t.Fatalf("Next(%q,%q) unexpected error: %v", p.state, p.event, err)
		}
		if got != p.want {
			t.Fatalf("Next(%q,%q) = %q, want %q", p.state, p.event, got, p.want)
		}
	}
	if !IsTerminal(Submitted) {
		t.Fatal("submitted should be terminal")
	}
}

func TestIllegalTransition(t *testing.T) {
	_, err := Next(Submitted, Submit)
	if !errors.Is(err, ErrIllegalTransition) {
		t.Fatalf("expected ErrIllegalTransition, got %v", err)
	}
	if Can(Queued, SubmittedOK) {
		t.Fatal("queued --SUBMITTED_OK--> should not be allowed")
	}
}

func TestWallRoundTrip(t *testing.T) {
	// opening --WALL_LOGIN--> needs_login --RESUME--> opening
	ev := WallEvent[NeedsLogin]
	got, err := Next(Opening, ev)
	if err != nil || got != NeedsLogin {
		t.Fatalf("opening --%s--> = %q,%v want needs_login", ev, got, err)
	}
	back, err := Next(NeedsLogin, Resume)
	if err != nil || back != Opening {
		t.Fatalf("needs_login --RESUME--> = %q,%v want opening", back, err)
	}
	// LEASE_EXPIRED on a wall is a no-op (never steal a slow human tap).
	same, err := Next(NeedsLogin, LeaseExpired)
	if err != nil || same != NeedsLogin {
		t.Fatalf("needs_login --LEASE_EXPIRED--> = %q,%v want needs_login (no-op)", same, err)
	}
}

func TestWaitAndTerminalClassification(t *testing.T) {
	for _, s := range []string{NeedsLogin, NeedsReview, NeedsVerify, NeedsAuthConfirm} {
		if !IsWait(s) {
			t.Errorf("%q should be a wait state", s)
		}
	}
	if IsWait(Queued) || IsWait(Opening) {
		t.Error("queued/opening must not be wait states")
	}
	for _, s := range []string{Submitted, Skipped, Abandoned} {
		if !IsTerminal(s) {
			t.Errorf("%q should be terminal", s)
		}
	}
	if IsTerminal(Failed) {
		t.Error("failed is re-queueable, not terminal")
	}
}

func TestCrashRecoverRoutesToVerify(t *testing.T) {
	got, err := Next(Submitting, CrashRecover)
	if err != nil || got != NeedsVerify {
		t.Fatalf("submitting --CRASH_RECOVER--> = %q,%v want needs_verify", got, err)
	}
}
