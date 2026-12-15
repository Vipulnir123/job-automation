// Package fsm is a table-driven job-lifecycle state machine.
//
// One explicit state per job. Transitions are a table of (state, event) -> state;
// anything not in the table is an illegal transition and hard-fails. This is the
// single source of truth for "what can happen next" to a job, shared by the worker
// (BOT/TIMER triggered) and the dashboard (TICK triggered by the phone).
//
// It is a faithful Go port of src/fsm.py.
package fsm

import (
	"errors"
	"fmt"
)

// States.
const (
	// Discovery / matching.
	Discovered = "discovered"
	Matched    = "matched"
	// Queue + auto work (a worker holds a lease and drives these).
	Queued     = "queued"
	Claimed    = "claimed"
	Opening    = "opening"
	Filling    = "filling"
	Ready      = "ready"      // answers approved, waiting to submit
	Submitting = "submitting" // non-idempotent boundary: committed BEFORE adapter.submit()
	// Human-wall / review states (parked; no worker lease; moved only by a phone tap).
	NeedsReview      = "needs_review"
	NeedsCaptcha     = "needs_captcha"
	NeedsLogin       = "needs_login"
	NeedsAccount     = "needs_account"
	NeedsEmailVerify = "needs_email_verify"
	Needs2FA         = "needs_2fa"
	NeedsConsent     = "needs_consent"
	NeedsVerify      = "needs_verify" // crash mid-submit: human confirms if it went through
	NeedsAuthConfirm = "needs_auth_confirm"
	// Terminal.
	Submitted = "submitted"
	Failed    = "failed" // re-queueable (attempts cap)
	Skipped   = "skipped"
	Abandoned = "abandoned"
)

// Events.
const (
	Match        = "MATCH"
	Queue        = "QUEUE"
	Claim        = "CLAIM"
	Open         = "OPEN"
	Fill         = "FILL"
	Review       = "REVIEW"
	Approve      = "APPROVE"
	Edit         = "EDIT"
	Cancel       = "CANCEL"
	Submit       = "SUBMIT"
	SubmittedOK  = "SUBMITTED_OK"
	Fail         = "FAIL"
	Requeue      = "REQUEUE"
	Skip         = "SKIP"
	Resume       = "RESUME"
	LeaseExpired = "LEASE_EXPIRED"
	CrashRecover = "CRASH_RECOVER"
	ConfirmSent  = "CONFIRM_SENT"
	Retry        = "RETRY"
	AuthWall     = "AUTH_WALL"
	AuthApprove  = "AUTH_APPROVE"
	AuthDecline  = "AUTH_DECLINE"
)

// Wall event -> target state (used by the detector).
var WallEvent = map[string]string{
	NeedsCaptcha:     "WALL_CAPTCHA",
	NeedsLogin:       "WALL_LOGIN",
	NeedsAccount:     "WALL_ACCOUNT",
	NeedsEmailVerify: "WALL_EMAIL_VERIFY",
	Needs2FA:         "WALL_2FA",
	NeedsConsent:     "WALL_CONSENT",
	NeedsAuthConfirm: AuthWall,
}

// State sets.
var (
	wallStates = set(NeedsCaptcha, NeedsLogin, NeedsAccount,
		NeedsEmailVerify, Needs2FA, NeedsConsent, NeedsAuthConfirm)
	waitStates = union(wallStates, set(NeedsReview, NeedsVerify))
	// leasedStates: a worker holds a lease here; an expired lease means the worker died.
	leasedStates   = set(Claimed, Opening, Filling, Ready, Submitting)
	terminalStates = set(Submitted, Skipped, Abandoned)
)

// LeasedStates is exported for callers that reconcile leases.
func LeasedStates() []string { return keys(leasedStates) }

type key struct{ state, event string }

var transitions = buildTransitions()

func buildTransitions() map[key]string {
	t := map[key]string{
		{Discovered, Match}:        Matched,
		{Discovered, Skip}:         Skipped,
		{Matched, Queue}:           Queued,
		{Matched, Skip}:            Skipped,
		{Queued, Claim}:            Claimed,
		{Queued, Skip}:             Skipped,
		{Claimed, Open}:            Opening,
		{Claimed, Fail}:            Failed,
		{Claimed, LeaseExpired}:    Queued,
		{Opening, Fill}:            Filling,
		{Opening, Fail}:            Failed,
		{Opening, LeaseExpired}:    Queued,
		{Filling, Review}:          NeedsReview,
		{Filling, Fail}:            Failed,
		{Filling, LeaseExpired}:    Queued,
		{NeedsReview, Approve}:     Ready,
		{NeedsReview, Edit}:        NeedsReview,
		{NeedsReview, Cancel}:      Skipped,
		{Ready, Submit}:            Submitting,
		{Ready, Fill}:              Filling, // multi-step: a step was approved, go fill the next
		{Ready, LeaseExpired}:      Ready,   // re-submittable; just free the lease
		{Submitting, SubmittedOK}:  Submitted,
		{Submitting, Fail}:         Failed,
		{Submitting, CrashRecover}: NeedsVerify,
		{NeedsVerify, ConfirmSent}: Submitted,
		{NeedsVerify, Retry}:       Queued,
		{NeedsVerify, Cancel}:      Abandoned,
		{Failed, Requeue}:          Queued,
		{Failed, Cancel}:           Abandoned,
	}
	// Wall detection from OPENING or FILLING, and clearing a wall from any wall state.
	for wall, event := range WallEvent {
		t[key{Opening, event}] = wall
		t[key{Filling, event}] = wall
		t[key{wall, Resume}] = Opening // re-navigate + re-probe, never trust a stale DOM
		t[key{wall, Cancel}] = Skipped
		t[key{wall, LeaseExpired}] = wall // no-op: never steal a slow human tap
	}
	// Stage 4b auto-auth approval gate: approve re-probes (opening), decline skips.
	t[key{NeedsAuthConfirm, AuthApprove}] = Opening
	t[key{NeedsAuthConfirm, AuthDecline}] = Skipped
	return t
}

// ErrIllegalTransition is returned by Next when (state, event) is not allowed.
var ErrIllegalTransition = errors.New("illegal transition")

// Can reports whether (state, event) is an allowed transition.
func Can(state, event string) bool {
	_, ok := transitions[key{state, event}]
	return ok
}

// Next returns the state reached by applying event in state.
// It wraps ErrIllegalTransition if the move is not in the table.
func Next(state, event string) (string, error) {
	to, ok := transitions[key{state, event}]
	if !ok {
		return "", fmt.Errorf("%w: %q --%s--> ?", ErrIllegalTransition, state, event)
	}
	return to, nil
}

// IsWait reports whether a job in this state is parked for a human.
func IsWait(state string) bool { return waitStates[state] }

// IsTerminal reports whether this state is terminal.
func IsTerminal(state string) bool { return terminalStates[state] }

// --- tiny set helpers ---

func set(xs ...string) map[string]bool {
	m := make(map[string]bool, len(xs))
	for _, x := range xs {
		m[x] = true
	}
	return m
}

func union(a, b map[string]bool) map[string]bool {
	m := make(map[string]bool, len(a)+len(b))
	for x := range a {
		m[x] = true
	}
	for x := range b {
		m[x] = true
	}
	return m
}

func keys(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	return out
}
