// Package jobstore is a SQLite-backed job store: queue + FSM state + cross-session
// claim/lease + audit, plus the Stage-4b auth ledger (attempts, claims, cooldowns).
//
// One WAL-mode SQLite file is the whole backend. It is simultaneously the job
// queue, the FSM state column (validated against package fsm), the cross-session
// coordination lock (atomic claim + UNIQUE(dedup_key)), the append-only audit log,
// and the rendezvous the phone dashboard reads/writes to resolve human gates.
//
// Faithful Go port of src/jobstore.py. Timestamps are injectable (via the trailing
// now float64 argument, else the Store clock) so tests are deterministic.
package jobstore

import (
	"crypto/rand"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/Vipulnir123/job-automation/go/internal/fsm"
	_ "modernc.org/sqlite"
)

const schema = `
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    url           TEXT NOT NULL,
    platform      TEXT NOT NULL DEFAULT 'generic',
    company       TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    dedup_key     TEXT NOT NULL UNIQUE,
    status        TEXT NOT NULL DEFAULT 'queued',
    priority      INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 0,
    lease_owner   TEXT,
    lease_expires REAL,
    answers_json  TEXT,
    wait_reason   TEXT,
    wait_prompt   TEXT,
    resume_state  TEXT,
    screenshot    TEXT,
    nonce         TEXT,
    created       REAL NOT NULL,
    updated       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, priority DESC, id);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id   INTEGER NOT NULL,
    ts       REAL NOT NULL,
    event    TEXT NOT NULL,
    actor    TEXT NOT NULL,
    from_st  TEXT,
    to_st    TEXT,
    detail   TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id, id);

CREATE TABLE IF NOT EXISTS claimed_emails (
    message_id TEXT PRIMARY KEY,
    claimed_by TEXT,
    ts         REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_attempts (
    account_key TEXT NOT NULL,
    action      TEXT NOT NULL CHECK (action IN ('login','reset','create')),
    cred_fpr    TEXT NOT NULL DEFAULT '',
    ts          REAL NOT NULL,
    outcome     TEXT,
    login_tries INTEGER NOT NULL DEFAULT 0,
    reset_done  INTEGER NOT NULL DEFAULT 0,
    create_done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_key, action, cred_fpr)
);

CREATE TABLE IF NOT EXISTS claimed_accounts (
    account_key TEXT PRIMARY KEY,
    claimed_by  TEXT,
    ts          REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_cooldowns (
    key   TEXT PRIMARY KEY,
    until REAL NOT NULL,
    ts    REAL NOT NULL
);
`

// Job is one row of the jobs table. Nullable columns are pointers.
type Job struct {
	ID           int64
	URL          string
	Platform     string
	Company      string
	Title        string
	DedupKey     string
	Status       string
	Priority     int
	Attempts     int
	LeaseOwner   *string
	LeaseExpires *float64
	Answers      []map[string]any
	WaitReason   *string
	WaitPrompt   *string
	ResumeState  *string
	Screenshot   *string
	Nonce        *string
	Created      float64
	Updated      float64
}

// Event is one row of the append-only audit log.
type Event struct {
	ID     int64
	JobID  int64
	TS     float64
	Event  string
	Actor  string
	FromSt *string
	ToSt   *string
	Detail *string
}

// Store is a process-safe wrapper over the SQLite file. Each Store owns one
// connection (MaxOpenConns=1), mirroring the Python single-connection model;
// multiple Stores (even in different processes) coordinate through WAL + atomic
// UPDATEs.
type Store struct {
	db    *sql.DB
	Clock func() float64
}

func defaultClock() float64 { return float64(time.Now().UnixNano()) / 1e9 }

// Open opens (creating if needed) the SQLite store at path.
func Open(path string) (*Store, error) {
	dsn := "file:" + path +
		"?_txlock=immediate" +
		"&_pragma=busy_timeout(5000)" +
		"&_pragma=journal_mode(WAL)" +
		"&_pragma=synchronous(NORMAL)" +
		"&_pragma=foreign_keys(ON)"
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	// One connection per Store: BEGIN IMMEDIATE transactions and autocommit
	// statements then share a single serialized connection, exactly like the
	// Python sqlite3 connection they port.
	db.SetMaxOpenConns(1)
	if _, err := db.Exec(schema); err != nil {
		db.Close()
		return nil, err
	}
	return &Store{db: db, Clock: defaultClock}, nil
}

// Close closes the underlying database.
func (s *Store) Close() error { return s.db.Close() }

func (s *Store) at(now ...float64) float64 {
	if len(now) > 0 {
		return now[0]
	}
	return s.Clock()
}

func newNonce() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}

// ClearAll deletes every job and its event history, returning the jobs removed.
// Auth/claim/cooldown tables are left intact.
func (s *Store) ClearAll() (int, error) {
	var n int
	if err := s.db.QueryRow("SELECT COUNT(*) FROM jobs").Scan(&n); err != nil {
		return 0, err
	}
	if _, err := s.db.Exec("DELETE FROM events"); err != nil {
		return 0, err
	}
	if _, err := s.db.Exec("DELETE FROM jobs"); err != nil {
		return 0, err
	}
	_, _ = s.db.Exec("DELETE FROM sqlite_sequence WHERE name IN ('jobs','events')")
	return n, nil
}

// querier is satisfied by both *sql.DB and *sql.Tx.
type querier interface {
	Exec(query string, args ...any) (sql.Result, error)
	QueryRow(query string, args ...any) *sql.Row
}

func logEvent(q querier, jobID int64, event, actor string, fromSt, toSt, detail *string, ts float64) error {
	_, err := q.Exec(
		"INSERT INTO events(job_id, ts, event, actor, from_st, to_st, detail) VALUES (?,?,?,?,?,?,?)",
		jobID, ts, event, actor, fromSt, toSt, detail)
	return err
}

// Events returns the audit log for a job in order.
func (s *Store) Events(jobID int64) ([]Event, error) {
	rows, err := s.db.Query("SELECT id, job_id, ts, event, actor, from_st, to_st, detail FROM events WHERE job_id=? ORDER BY id", jobID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []Event
	for rows.Next() {
		var e Event
		if err := rows.Scan(&e.ID, &e.JobID, &e.TS, &e.Event, &e.Actor, &e.FromSt, &e.ToSt, &e.Detail); err != nil {
			return nil, err
		}
		out = append(out, e)
	}
	return out, rows.Err()
}

// --- single-use email-link claiming ---

// ClaimEmail atomically claims a Gmail message-id so a single-use link is opened at
// most once across sessions. Returns true iff THIS call won the claim.
func (s *Store) ClaimEmail(messageID string, owner *string, now ...float64) (bool, error) {
	if messageID == "" {
		return false, nil
	}
	res, err := s.db.Exec(
		"INSERT OR IGNORE INTO claimed_emails(message_id, claimed_by, ts) VALUES (?,?,?)",
		messageID, owner, s.at(now...))
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// --- Stage 4b auth ledger ---

// ClaimAccount atomically claims an account for a reset/create so it fires at most
// once across sessions. Returns true iff THIS call won the claim.
func (s *Store) ClaimAccount(accountKey string, owner *string, now ...float64) (bool, error) {
	if accountKey == "" {
		return false, nil
	}
	res, err := s.db.Exec(
		"INSERT OR IGNORE INTO claimed_accounts(account_key, claimed_by, ts) VALUES (?,?,?)",
		accountKey, owner, s.at(now...))
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// RecordAuthAttempt persists one auth action idempotently (INSERT OR IGNORE keyed
// by account_key, action, cred_fpr). Returns true iff a NEW row was written. The
// password is never passed here — only its HMAC fingerprint (credFpr).
func (s *Store) RecordAuthAttempt(accountKey, action, credFpr, outcome string, now ...float64) (bool, error) {
	var outArg any
	if outcome != "" {
		outArg = outcome
	}
	bit := func(a string) int {
		if action == a {
			return 1
		}
		return 0
	}
	res, err := s.db.Exec(
		"INSERT OR IGNORE INTO auth_attempts"+
			"(account_key, action, cred_fpr, ts, outcome, login_tries, reset_done, create_done) VALUES (?,?,?,?,?,?,?,?)",
		accountKey, action, credFpr, s.at(now...), outArg, bit("login"), bit("reset"), bit("create"))
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// CountAuthAttempts returns how many distinct attempts of action are recorded.
func (s *Store) CountAuthAttempts(accountKey, action string) (int, error) {
	var n int
	err := s.db.QueryRow("SELECT COUNT(*) FROM auth_attempts WHERE account_key=? AND action=?", accountKey, action).Scan(&n)
	return n, err
}

// SetCooldown holds off an action on key until the given wall-clock time.
func (s *Store) SetCooldown(key string, until float64, now ...float64) error {
	if key == "" {
		return nil
	}
	_, err := s.db.Exec(
		"INSERT INTO auth_cooldowns(key, until, ts) VALUES (?,?,?) "+
			"ON CONFLICT(key) DO UPDATE SET until=excluded.until, ts=excluded.ts",
		key, until, s.at(now...))
	return err
}

// GetCooldown returns the 'until' time for key (0 when none is set).
func (s *Store) GetCooldown(key string) (float64, error) {
	if key == "" {
		return 0, nil
	}
	var until float64
	err := s.db.QueryRow("SELECT until FROM auth_cooldowns WHERE key=?", key).Scan(&until)
	if err == sql.ErrNoRows {
		return 0, nil
	}
	return until, err
}

// --- create / read ---

// AddOpts are the optional fields for AddJob.
type AddOpts struct {
	Platform string
	Company  string
	Title    string
	Priority int
	Status   string // defaults to fsm.Queued
}

// AddJob inserts a job. If dedupKey already exists, the existing row is returned
// (the cross-session guard against applying to the same posting twice).
func (s *Store) AddJob(url, dedupKey string, opts AddOpts, now ...float64) (*Job, error) {
	ts := s.at(now...)
	platform := opts.Platform
	if platform == "" {
		platform = "generic"
	}
	status := opts.Status
	if status == "" {
		status = fsm.Queued
	}
	res, err := s.db.Exec(
		"INSERT OR IGNORE INTO jobs(url, platform, company, title, dedup_key, status, priority, created, updated) VALUES (?,?,?,?,?,?,?,?,?)",
		url, platform, opts.Company, opts.Title, dedupKey, status, opts.Priority, ts, ts)
	if err != nil {
		return nil, err
	}
	n, _ := res.RowsAffected()
	job, err := s.GetByDedup(dedupKey)
	if err != nil {
		return nil, err
	}
	if job == nil {
		return nil, fmt.Errorf("jobstore: row vanished for dedup_key %q", dedupKey)
	}
	if n > 0 {
		if err := logEvent(s.db, job.ID, "ADD", "system", nil, &status, &url, ts); err != nil {
			return nil, err
		}
	}
	return job, nil
}

const jobCols = "id,url,platform,company,title,dedup_key,status,priority,attempts," +
	"lease_owner,lease_expires,answers_json,wait_reason,wait_prompt,resume_state,screenshot,nonce,created,updated"

func scanJob(row interface{ Scan(...any) error }) (*Job, error) {
	var j Job
	var leaseOwner, answers, waitReason, waitPrompt, resumeState, screenshot, nonce sql.NullString
	var leaseExpires sql.NullFloat64
	err := row.Scan(&j.ID, &j.URL, &j.Platform, &j.Company, &j.Title, &j.DedupKey, &j.Status,
		&j.Priority, &j.Attempts, &leaseOwner, &leaseExpires, &answers, &waitReason,
		&waitPrompt, &resumeState, &screenshot, &nonce, &j.Created, &j.Updated)
	if err != nil {
		return nil, err
	}
	j.LeaseOwner = nsToPtr(leaseOwner)
	j.WaitReason = nsToPtr(waitReason)
	j.WaitPrompt = nsToPtr(waitPrompt)
	j.ResumeState = nsToPtr(resumeState)
	j.Screenshot = nsToPtr(screenshot)
	j.Nonce = nsToPtr(nonce)
	if leaseExpires.Valid {
		j.LeaseExpires = &leaseExpires.Float64
	}
	if answers.Valid && answers.String != "" {
		if err := json.Unmarshal([]byte(answers.String), &j.Answers); err != nil {
			return nil, fmt.Errorf("jobstore: bad answers_json for job %d: %w", j.ID, err)
		}
	}
	return &j, nil
}

func nsToPtr(ns sql.NullString) *string {
	if ns.Valid {
		v := ns.String
		return &v
	}
	return nil
}

// Get returns the job by id, or nil if absent.
func (s *Store) Get(jobID int64) (*Job, error) {
	j, err := scanJob(s.db.QueryRow("SELECT "+jobCols+" FROM jobs WHERE id=?", jobID))
	if err == sql.ErrNoRows {
		return nil, nil
	}
	return j, err
}

// GetByDedup returns the job by dedup_key, or nil if absent.
func (s *Store) GetByDedup(dedupKey string) (*Job, error) {
	j, err := scanJob(s.db.QueryRow("SELECT "+jobCols+" FROM jobs WHERE dedup_key=?", dedupKey))
	if err == sql.ErrNoRows {
		return nil, nil
	}
	return j, err
}

// ListJobs lists jobs, optionally filtered by status (empty = all), highest
// priority first.
func (s *Store) ListJobs(status string) ([]Job, error) {
	var rows *sql.Rows
	var err error
	if status != "" {
		rows, err = s.db.Query("SELECT "+jobCols+" FROM jobs WHERE status=? ORDER BY priority DESC, id", status)
	} else {
		rows, err = s.db.Query("SELECT " + jobCols + " FROM jobs ORDER BY priority DESC, id")
	}
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []Job
	for rows.Next() {
		j, err := scanJob(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, *j)
	}
	return out, rows.Err()
}

// --- FSM transitions ---

var colMap = map[string]string{"answers": "answers_json"}

// encodeFields translates convenience field names to columns and JSON-encodes
// answers. The special "_note" key is dropped (it becomes the audit detail).
func encodeFields(fields map[string]any) (map[string]any, error) {
	out := make(map[string]any, len(fields))
	for k, v := range fields {
		if k == "_note" {
			continue
		}
		if k == "answers" {
			if v == nil {
				out["answers_json"] = nil
				continue
			}
			b, err := json.Marshal(v)
			if err != nil {
				return nil, err
			}
			out["answers_json"] = string(b)
			continue
		}
		if c, ok := colMap[k]; ok {
			out[c] = v
		} else {
			out[k] = v
		}
	}
	return out, nil
}

func noteOf(fields map[string]any) *string {
	if fields == nil {
		return nil
	}
	if v, ok := fields["_note"]; ok {
		if s, ok := v.(string); ok {
			return &s
		}
	}
	return nil
}

// Transition applies an FSM event to a job atomically, writing new state + extra
// column updates + an audit event. Returns fsm.ErrIllegalTransition on a
// disallowed move, and a nil job with os.ErrNotExist-style error if the job is gone.
func (s *Store) Transition(jobID int64, event, actor string, fields map[string]any, now ...float64) (*Job, error) {
	ts := s.at(now...)
	tx, err := s.db.Begin()
	if err != nil {
		return nil, err
	}
	committed := false
	defer func() {
		if !committed {
			_ = tx.Rollback()
		}
	}()

	var curState string
	err = tx.QueryRow("SELECT status FROM jobs WHERE id=?", jobID).Scan(&curState)
	if err == sql.ErrNoRows {
		return nil, fmt.Errorf("jobstore: no job %d", jobID)
	}
	if err != nil {
		return nil, err
	}
	toState, err := fsm.Next(curState, event)
	if err != nil {
		return nil, err
	}

	sets := map[string]any{"status": toState, "updated": ts}
	if fields != nil {
		enc, err := encodeFields(fields)
		if err != nil {
			return nil, err
		}
		for k, v := range enc {
			sets[k] = v
		}
	}
	cols := sortedKeys(sets)
	assigns := make([]string, len(cols))
	args := make([]any, 0, len(cols)+1)
	for i, c := range cols {
		assigns[i] = c + "=?"
		args = append(args, sets[c])
	}
	args = append(args, jobID)
	if _, err := tx.Exec("UPDATE jobs SET "+strings.Join(assigns, ", ")+" WHERE id=?", args...); err != nil {
		return nil, err
	}
	if err := logEvent(tx, jobID, event, actor, &curState, &toState, noteOf(fields), ts); err != nil {
		return nil, err
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	committed = true
	return s.Get(jobID)
}

// ClaimNext atomically claims the highest-priority claimable job, or returns nil if
// nothing is claimable. Safe across processes: the compare-and-swap UPDATE
// guarantees only one claimer wins a row.
func (s *Store) ClaimNext(owner string, leaseSeconds float64, statuses []string, now ...float64) (*Job, error) {
	if len(statuses) == 0 {
		statuses = []string{fsm.Queued}
	}
	ts := s.at(now...)
	tx, err := s.db.Begin()
	if err != nil {
		return nil, err
	}
	committed := false
	defer func() {
		if !committed {
			_ = tx.Rollback()
		}
	}()

	ph := strings.TrimSuffix(strings.Repeat("?,", len(statuses)), ",")
	selArgs := make([]any, 0, len(statuses)+1)
	for _, st := range statuses {
		selArgs = append(selArgs, st)
	}
	selArgs = append(selArgs, ts)
	var jobID int64
	var curState string
	err = tx.QueryRow(
		"SELECT id, status FROM jobs WHERE status IN ("+ph+") "+
			"AND (lease_expires IS NULL OR lease_expires < ?) "+
			"ORDER BY priority DESC, id ASC LIMIT 1", selArgs...).Scan(&jobID, &curState)
	if err == sql.ErrNoRows {
		if err := tx.Commit(); err != nil {
			return nil, err
		}
		committed = true
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	toState := curState
	if curState == fsm.Queued {
		toState = fsm.Claimed
	}
	res, err := tx.Exec(
		"UPDATE jobs SET status=?, lease_owner=?, lease_expires=?, attempts=attempts+1, updated=? "+
			"WHERE id=? AND status=? AND (lease_expires IS NULL OR lease_expires < ?)",
		toState, owner, ts+leaseSeconds, ts, jobID, curState, ts)
	if err != nil {
		return nil, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		if err := tx.Commit(); err != nil {
			return nil, err
		}
		committed = true
		return nil, nil // lost the race
	}
	if err := logEvent(tx, jobID, fsm.Claim, "worker:"+owner, &curState, &toState, nil, ts); err != nil {
		return nil, err
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	committed = true
	return s.Get(jobID)
}

// Heartbeat extends the lease if this owner still holds it. Returns false if the
// lease was stolen.
func (s *Store) Heartbeat(jobID int64, owner string, leaseSeconds float64, now ...float64) (bool, error) {
	ts := s.at(now...)
	res, err := s.db.Exec(
		"UPDATE jobs SET lease_expires=?, updated=? WHERE id=? AND lease_owner=?",
		ts+leaseSeconds, ts, jobID, owner)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// ReconcileLeases frees jobs whose worker died (expired lease) from AUTO states
// back to a safe re-entry state. WAIT states are never touched. Returns reverted ids.
func (s *Store) ReconcileLeases(now ...float64) ([]int64, error) {
	ts := s.at(now...)
	rows, err := s.db.Query(
		"SELECT id FROM jobs WHERE lease_expires IS NOT NULL AND lease_expires < ? AND status IN (?,?,?,?)",
		ts, fsm.Claimed, fsm.Opening, fsm.Filling, fsm.Ready)
	if err != nil {
		return nil, err
	}
	var ids []int64
	for rows.Next() {
		var id int64
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return nil, err
		}
		ids = append(ids, id)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}

	var reverted []int64
	for _, id := range ids {
		if _, err := s.Transition(id, fsm.LeaseExpired, "reconciler", nil, ts); err != nil {
			if errors.Is(err, fsm.ErrIllegalTransition) {
				continue
			}
			return nil, err
		}
		reverted = append(reverted, id)
	}
	for _, id := range reverted {
		if _, err := s.db.Exec("UPDATE jobs SET lease_owner=NULL, lease_expires=NULL WHERE id=?", id); err != nil {
			return nil, err
		}
	}
	return reverted, nil
}

// RecoverSubmitting routes rows stuck in 'submitting' (crashed mid-submit) to
// needs_verify for a human to confirm — never auto-resubmit (at-most-once). Only
// this worker's rows or orphaned ones are recovered. Returns the ids.
func (s *Store) RecoverSubmitting(owner string, now ...float64) ([]int64, error) {
	ts := s.at(now...)
	var ownerArg any
	if owner != "" {
		ownerArg = owner
	}
	rows, err := s.db.Query(
		"SELECT id FROM jobs WHERE status=? AND (lease_owner = ? OR lease_expires IS NULL OR lease_expires < ?)",
		fsm.Submitting, ownerArg, ts)
	if err != nil {
		return nil, err
	}
	var ids []int64
	for rows.Next() {
		var id int64
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return nil, err
		}
		ids = append(ids, id)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}

	var out []int64
	for _, id := range ids {
		prompt := "Did this application submit? Check your email, then confirm or retry."
		reason := "verify"
		nonce := newNonce()
		fields := map[string]any{"wait_reason": reason, "nonce": nonce, "wait_prompt": prompt}
		if _, err := s.Transition(id, fsm.CrashRecover, "system", fields, ts); err != nil {
			if isIllegal(err) {
				continue // another worker recovered it first
			}
			return nil, err
		}
		out = append(out, id)
	}
	return out, nil
}

// ResolveGate resolves a human gate idempotently: only applies if the job still
// carries the given nonce. A duplicate tap (nonce already consumed) returns nil.
func (s *Store) ResolveGate(jobID int64, nonce, event, actor string, fields map[string]any, now ...float64) (*Job, error) {
	if actor == "" {
		actor = "phone"
	}
	var cur sql.NullString
	var status string
	err := s.db.QueryRow("SELECT nonce, status FROM jobs WHERE id=?", jobID).Scan(&cur, &status)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if !cur.Valid || cur.String != nonce {
		return nil, nil
	}
	merged := make(map[string]any, len(fields)+1)
	for k, v := range fields {
		merged[k] = v
	}
	merged["nonce"] = nil // consume the nonce so a replay is a no-op
	return s.Transition(jobID, event, actor, merged, now...)
}

func isIllegal(err error) bool {
	return errors.Is(err, fsm.ErrIllegalTransition)
}

func sortedKeys(m map[string]any) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}
