// Package gate is the human-approval gate's service implementation, a Go port of
// the ServiceGate half of src/gate.py.
//
// The driver talks to a ServiceGate instead of calling input() directly. The gate
// writes a WAIT row to the JobStore and blocks (polling) until the phone dashboard
// resolves it, driving the lifecycle state machine as it goes. It owns the
// human-decision points: reviewing proposed answers, clearing a wall
// (login/CAPTCHA/consent), and authorising the final submit — with the
// at-most-once safety transition written BEFORE the irreversible click.
package gate

import (
	"crypto/rand"
	"encoding/base64"
	"fmt"
	"time"

	"github.com/Vipulnir123/job-automation/go/internal/fsm"
	"github.com/Vipulnir123/job-automation/go/internal/jobstore"
)

// FieldAnswer is one proposed answer shown for review. The JSON keys match
// src/gate.py so answers_json is wire-compatible with the Python gate.
type FieldAnswer struct {
	FieldID       string
	Label         string
	Kind          string
	Value         any
	Confidence    float64
	NeedsHuman    bool
	EditedByHuman bool
	Reasoning     string
}

// ReviewResult is the outcome of a review gate.
type ReviewResult struct {
	Approved bool
	Answers  []FieldAnswer
}

func (a FieldAnswer) toMap() map[string]any {
	return map[string]any{
		"field_id": a.FieldID, "label": a.Label, "kind": a.Kind,
		"value": a.Value, "confidence": a.Confidence,
		"needs_human": a.NeedsHuman, "edited_by_human": a.EditedByHuman,
		"reasoning": a.Reasoning,
	}
}

func fromMap(d map[string]any) FieldAnswer {
	str := func(k string) string {
		if v, ok := d[k].(string); ok {
			return v
		}
		return ""
	}
	f := func(k string) float64 {
		if v, ok := d[k].(float64); ok {
			return v
		}
		return 0
	}
	b := func(k string) bool {
		if v, ok := d[k].(bool); ok {
			return v
		}
		return false
	}
	return FieldAnswer{
		FieldID: str("field_id"), Label: str("label"), Kind: str("kind"),
		Value: d["value"], Confidence: f("confidence"),
		NeedsHuman: b("needs_human"), EditedByHuman: b("edited_by_human"),
		Reasoning: str("reasoning"),
	}
}

var reasonToWallState = map[string]string{
	"captcha":      fsm.NeedsCaptcha,
	"login":        fsm.NeedsLogin,
	"account":      fsm.NeedsAccount,
	"email_verify": fsm.NeedsEmailVerify,
	"2fa":          fsm.Needs2FA,
	"consent":      fsm.NeedsConsent,
}

// ServiceGate is the dashboard-driven gate.
type ServiceGate struct {
	Store        *jobstore.Store
	JobID        int64
	Actor        string
	Owner        string // lease owner; heartbeated while a human is at a gate
	LeaseSeconds float64
	PollS        float64
	TimeoutS     float64 // <=0 means no timeout
	Sleep        func(float64)
	NonceFactory func() string
	// OnWait fires right after a WAIT row is written (jobID, reason, prompt). The
	// worker hooks a phone push here. Best-effort: it must never panic into us.
	OnWait func(jobID int64, reason, prompt string)
}

// New builds a ServiceGate with sensible defaults.
func New(store *jobstore.Store, jobID int64) *ServiceGate {
	return &ServiceGate{
		Store: store, JobID: jobID, Actor: "worker",
		LeaseSeconds: 600, PollS: 1.0,
		Sleep:        func(s float64) { time.Sleep(time.Duration(s * float64(time.Second))) },
		NonceFactory: defaultNonce,
	}
}

func defaultNonce() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}

func (g *ServiceGate) nonce() string {
	if g.NonceFactory != nil {
		return g.NonceFactory()
	}
	return defaultNonce()
}

func (g *ServiceGate) notifyWait(reason, prompt string) {
	if g.OnWait == nil {
		return
	}
	defer func() { _ = recover() }() // a push failure must not break the flow
	g.OnWait(g.JobID, reason, prompt)
}

// waitUntilLeft blocks until the job leaves waitState (the phone resolved it) or
// the optional timeout elapses. Returns the current job.
func (g *ServiceGate) waitUntilLeft(waitState string) (*jobstore.Job, error) {
	var waited float64
	for {
		job, err := g.Store.Get(g.JobID)
		if err != nil {
			return nil, err
		}
		if job == nil {
			return nil, fmt.Errorf("gate: job %d vanished while waiting", g.JobID)
		}
		if job.Status != waitState {
			return job, nil
		}
		if g.TimeoutS > 0 && waited >= g.TimeoutS {
			return job, nil
		}
		// Keep our lease alive so a peer's reconciler can't grab this job the
		// moment the human finishes.
		if g.Owner != "" {
			if _, err := g.Store.Heartbeat(g.JobID, g.Owner, g.LeaseSeconds); err != nil {
				return nil, err
			}
		}
		g.Sleep(g.PollS)
		waited += g.PollS
	}
}

// Review shows proposed answers and returns the (possibly edited) answers + approval.
func (g *ServiceGate) Review(answers []FieldAnswer) (ReviewResult, error) {
	payload := make([]map[string]any, len(answers))
	for i, a := range answers {
		payload[i] = a.toMap()
	}
	job, err := g.Store.Get(g.JobID)
	if err != nil {
		return ReviewResult{}, err
	}
	// Enter the fill state before we can review.
	if job != nil && (job.Status == fsm.Opening || job.Status == fsm.Ready) {
		if _, err := g.Store.Transition(g.JobID, fsm.Fill, g.Actor, nil); err != nil {
			return ReviewResult{}, err
		}
	}
	prompt := "Review the proposed answers, edit any, then approve."
	if _, err := g.Store.Transition(g.JobID, fsm.Review, g.Actor, map[string]any{
		"answers": payload, "nonce": g.nonce(), "wait_reason": "review", "wait_prompt": prompt,
	}); err != nil {
		return ReviewResult{}, err
	}
	g.notifyWait("review", prompt)
	final, err := g.waitUntilLeft(fsm.NeedsReview)
	if err != nil {
		return ReviewResult{}, err
	}
	out := answers
	if len(final.Answers) > 0 {
		out = make([]FieldAnswer, len(final.Answers))
		for i, d := range final.Answers {
			out[i] = fromMap(d)
		}
	}
	return ReviewResult{Approved: final.Status == fsm.Ready, Answers: out}, nil
}

// Wall is a human-only step (login/CAPTCHA/account/consent). Returns true to
// continue (cleared), false to abort.
func (g *ServiceGate) Wall(reason, prompt, screenshot string) (bool, error) {
	state, ok := reasonToWallState[reason]
	if !ok {
		state = fsm.NeedsLogin
	}
	fields := map[string]any{"nonce": g.nonce(), "wait_reason": reason, "wait_prompt": prompt}
	if screenshot != "" {
		fields["screenshot"] = screenshot
	}
	if _, err := g.Store.Transition(g.JobID, fsm.WallEvent[state], g.Actor, fields); err != nil {
		return false, err
	}
	g.notifyWait(reason, prompt)
	final, err := g.waitUntilLeft(state)
	if err != nil {
		return false, err
	}
	return final.Status == fsm.Opening, nil // RESUME -> opening (cleared); CANCEL -> skipped
}

// Skip moves the job straight to terminal 'skipped' with no human prompt.
func (g *ServiceGate) Skip(reason, note string) error {
	state, ok := reasonToWallState[reason]
	if !ok {
		state = fsm.NeedsLogin
	}
	fields := map[string]any{"wait_reason": reason}
	if note != "" {
		fields["wait_prompt"] = note
	}
	if _, err := g.Store.Transition(g.JobID, fsm.WallEvent[state], g.Actor, fields); err != nil {
		return err
	}
	_, err := g.Store.Transition(g.JobID, fsm.Cancel, g.Actor, nil)
	return err
}

// ConfirmAction approves a code-driven auth action (reset/create) via the
// NEEDS_AUTH_CONFIRM wall. Returns true only when approved (AUTH_APPROVE -> opening).
func (g *ServiceGate) ConfirmAction(kind, prompt string) (bool, error) {
	if _, err := g.Store.Transition(g.JobID, fsm.AuthWall, g.Actor, map[string]any{
		"nonce": g.nonce(), "wait_reason": kind, "wait_prompt": prompt,
	}); err != nil {
		return false, err
	}
	g.notifyWait(kind, prompt)
	final, err := g.waitUntilLeft(fsm.NeedsAuthConfirm)
	if err != nil {
		return false, err
	}
	return final.Status == fsm.Opening, nil
}

// ConfirmSubmit reports whether the phone authorised submit (job is 'ready').
func (g *ServiceGate) ConfirmSubmit() (bool, error) {
	job, err := g.Store.Get(g.JobID)
	if err != nil {
		return false, err
	}
	return job != nil && job.Status == fsm.Ready, nil
}

// BeforeSubmit commits 'submitting' BEFORE the irreversible click: a crash here
// routes to needs_verify on restart, never an auto-resubmit (at-most-once).
func (g *ServiceGate) BeforeSubmit() error {
	_, err := g.Store.Transition(g.JobID, fsm.Submit, g.Actor, nil)
	return err
}

// AfterSubmit records the outcome of the submit attempt.
func (g *ServiceGate) AfterSubmit(ok bool) error {
	event := fsm.Fail
	if ok {
		event = fsm.SubmittedOK
	}
	_, err := g.Store.Transition(g.JobID, event, g.Actor, nil)
	return err
}
