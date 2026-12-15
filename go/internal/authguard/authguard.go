// Package authguard is the deterministic, code-only auth safety layer (Stage 4b),
// a faithful Go port of src/auth_guard.py. It carries the full safety load for the
// full-auto auth flow: per-account caps (login <= N distinct creds, reset once,
// create once) persisted in the ledger, a per-host login rate-limit, a per-account
// lockout cooldown, and the global kill-switch checked before every mutation.
//
// INVARIANT: the AI/LLM never sees, types, or generates a password. This package
// only ever handles a one-way HMAC fingerprint (CredFpr) — never the plaintext.
package authguard

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// fprKey is a fixed, non-secret local key: it only needs to be stable across
// restarts so the same password yields the same fingerprint (what makes the
// ledger's INSERT-OR-IGNORE idempotent). It is NOT a secret and protects no
// plaintext — CredFpr is one-way, used solely for caps/idempotency.
var fprKey = []byte("job-automation/auth_guard/cred-fpr/v1")

// Defaults mirror src/auth_guard.py.
const (
	DefaultLoginCap     = 2
	DefaultMinSeconds   = 30
	DefaultLockoutHours = 24.0
	DefaultKillFile     = "~/Desktop/jobs/KILL"
)

// multiSuffixes is the registrable-domain multi-label suffix set (eTLD list), a
// copy of src/credentials.py _MULTI_SUFFIXES.
var multiSuffixes = map[string]bool{
	"co.uk": true, "org.uk": true, "ac.uk": true, "gov.uk": true, "me.uk": true,
	"ltd.uk": true, "plc.uk": true, "net.uk": true, "sch.uk": true, "nhs.uk": true,
	"com.au": true, "net.au": true, "org.au": true, "edu.au": true, "gov.au": true, "id.au": true,
	"co.in": true, "net.in": true, "org.in": true, "gen.in": true, "firm.in": true, "ind.in": true,
	"co.jp": true, "or.jp": true, "ne.jp": true, "go.jp": true, "ac.jp": true,
	"co.nz": true, "co.za": true, "com.br": true, "com.sg": true, "com.mx": true,
	"com.cn": true, "co.kr": true,
	"greenhouse.io": true,
}

// ErrKillSwitch is returned by EnsureLive when the global kill-switch is engaged.
var ErrKillSwitch = errors.New("kill-switch active")

// Store is the subset of jobstore.Store that the guard needs.
type Store interface {
	GetCooldown(key string) (float64, error)
	SetCooldown(key string, until float64, now ...float64) error
	CountAuthAttempts(accountKey, action string) (int, error)
	RecordAuthAttempt(accountKey, action, credFpr, outcome string, now ...float64) (bool, error)
}

// Config holds the tunable caps/cooldowns.
type Config struct {
	LoginCap                int
	MinSecondsBetweenLogins int
	LockoutCooldownHours    float64
	KillSwitchFile          string
}

func (c Config) withDefaults() Config {
	if c.LoginCap == 0 {
		c.LoginCap = DefaultLoginCap
	}
	if c.MinSecondsBetweenLogins == 0 {
		c.MinSecondsBetweenLogins = DefaultMinSeconds
	}
	if c.LockoutCooldownHours == 0 {
		c.LockoutCooldownHours = DefaultLockoutHours
	}
	if c.KillSwitchFile == "" {
		c.KillSwitchFile = DefaultKillFile
	}
	return c
}

// Guard enforces caps + cooldowns + kill-switch over the auth ledger.
type Guard struct {
	store  Store
	cfg    Config
	Clock  func() float64
	Getenv func(string) string // injectable for tests; defaults to os.Getenv
}

// New builds a Guard.
func New(store Store, cfg Config) *Guard {
	return &Guard{
		store:  store,
		cfg:    cfg.withDefaults(),
		Clock:  func() float64 { return float64(time.Now().UnixNano()) / 1e9 },
		Getenv: os.Getenv,
	}
}

func (g *Guard) at(now ...float64) float64 {
	if len(now) > 0 {
		return now[0]
	}
	return g.Clock()
}

// --- host / account helpers ---

func hostOf(raw string) string {
	u := strings.TrimSpace(raw)
	if u == "" {
		return ""
	}
	if !strings.Contains(u, "://") {
		u = "//" + u
	}
	parsed, err := url.Parse(u)
	if err != nil {
		return ""
	}
	return strings.Trim(strings.ToLower(parsed.Hostname()), ".")
}

// RegistrableDomain returns the eTLD+1 of a URL's host, e.g. jobs.acme.com ->
// acme.com. Returns "" if none.
func RegistrableDomain(raw string) string {
	host := hostOf(raw)
	if host == "" {
		return ""
	}
	var labels []string
	for _, p := range strings.Split(host, ".") {
		if p != "" {
			labels = append(labels, p)
		}
	}
	if len(labels) <= 1 {
		return host
	}
	join := func(from int) string { return strings.Join(labels[from:], ".") }
	if len(labels) >= 3 {
		last3 := join(len(labels) - 3)
		if multiSuffixes[last3] {
			if len(labels) >= 4 {
				return join(len(labels) - 4)
			}
			return last3
		}
	}
	last2 := join(len(labels) - 2)
	if multiSuffixes[last2] {
		if len(labels) >= 3 {
			return join(len(labels) - 3)
		}
		return last2
	}
	return last2
}

// AccountKey is a stable per-account key: normalized email + registrable domain,
// so the same account on login.acme.com and jobs.acme.com maps to one key.
func AccountKey(email, host string) string {
	mail := strings.ToLower(strings.TrimSpace(email))
	return mail + "@" + RegistrableDomain(host)
}

// CredFpr is a one-way HMAC-SHA256 fingerprint of a password (hex, 16 chars).
// It never stores or returns the plaintext.
func CredFpr(password string) string {
	m := hmac.New(sha256.New, fprKey)
	m.Write([]byte(password))
	return hex.EncodeToString(m.Sum(nil))[:16]
}

func lockoutKey(acct string) string { return "lockout:" + acct }

func rateKey(host string) string {
	reg := RegistrableDomain(host)
	if reg == "" {
		reg = strings.ToLower(host)
	}
	return "rate:" + reg
}

func (g *Guard) lockedOut(acct string, now float64) (bool, error) {
	until, err := g.store.GetCooldown(lockoutKey(acct))
	if err != nil {
		return false, err
	}
	return now < until, nil
}

// NoteLockout records an account lockout for hours (<=0 uses the configured
// default), holding off any login/reset/create on this account.
func (g *Guard) NoteLockout(acct string, hours float64, now ...float64) error {
	ts := g.at(now...)
	if hours <= 0 {
		hours = g.cfg.LockoutCooldownHours
	}
	return g.store.SetCooldown(lockoutKey(acct), ts+hours*3600.0, ts)
}

// RateLimit is a per-host login rate-limit. It returns true and arms the next
// window when a login is allowed; false (too soon) without arming. minSeconds <=0
// uses the configured gap.
func (g *Guard) RateLimit(host string, minSeconds int, now ...float64) (bool, error) {
	ts := g.at(now...)
	gap := minSeconds
	if gap <= 0 {
		gap = g.cfg.MinSecondsBetweenLogins
	}
	key := rateKey(host)
	until, err := g.store.GetCooldown(key)
	if err != nil {
		return false, err
	}
	if ts < until {
		return false, nil
	}
	if err := g.store.SetCooldown(key, ts+float64(gap), ts); err != nil {
		return false, err
	}
	return true, nil
}

// --- login cap ---

// MayAttemptLogin reports whether the account is not locked out and has tried
// fewer than the cap of distinct credentials.
func (g *Guard) MayAttemptLogin(acct string, now ...float64) (bool, error) {
	locked, err := g.lockedOut(acct, g.at(now...))
	if err != nil || locked {
		return false, err
	}
	n, err := g.store.CountAuthAttempts(acct, "login")
	if err != nil {
		return false, err
	}
	return n < g.cfg.LoginCap, nil
}

// RecordLogin persists a login attempt by fingerprint. Idempotent; returns true
// iff a new row was written.
func (g *Guard) RecordLogin(acct, fpr, outcome string, now ...float64) (bool, error) {
	return g.store.RecordAuthAttempt(acct, "login", fpr, outcome, g.at(now...))
}

// --- reset (once per account) ---

func (g *Guard) MayReset(acct string, now ...float64) (bool, error) {
	locked, err := g.lockedOut(acct, g.at(now...))
	if err != nil || locked {
		return false, err
	}
	n, err := g.store.CountAuthAttempts(acct, "reset")
	if err != nil {
		return false, err
	}
	return n == 0, nil
}

func (g *Guard) RecordReset(acct, fpr, outcome string, now ...float64) (bool, error) {
	return g.store.RecordAuthAttempt(acct, "reset", fpr, outcome, g.at(now...))
}

// --- create (once per account) ---

func (g *Guard) MayCreate(acct string, now ...float64) (bool, error) {
	locked, err := g.lockedOut(acct, g.at(now...))
	if err != nil || locked {
		return false, err
	}
	n, err := g.store.CountAuthAttempts(acct, "create")
	if err != nil {
		return false, err
	}
	return n == 0, nil
}

func (g *Guard) RecordCreate(acct, fpr, outcome string, now ...float64) (bool, error) {
	return g.store.RecordAuthAttempt(acct, "create", fpr, outcome, g.at(now...))
}

// --- kill-switch ---

func expandUser(p string) string {
	if strings.HasPrefix(p, "~") {
		if home, err := os.UserHomeDir(); err == nil {
			return filepath.Join(home, strings.TrimPrefix(p, "~"))
		}
	}
	return p
}

// EnsureLive returns ErrKillSwitch if the global kill-switch is engaged (env
// JOB_AUTOMATION_KILL=1 or the kill-switch file exists). Call before every mutation.
func (g *Guard) EnsureLive() error {
	if g.Getenv("JOB_AUTOMATION_KILL") == "1" {
		return errKill("JOB_AUTOMATION_KILL=1")
	}
	path := expandUser(g.cfg.KillSwitchFile)
	if _, err := os.Stat(path); err == nil {
		return errKill("kill-switch file present: " + path)
	}
	return nil
}

func errKill(detail string) error {
	return &killErr{detail}
}

type killErr struct{ detail string }

func (e *killErr) Error() string        { return "kill-switch active: " + e.detail }
func (e *killErr) Is(target error) bool { return target == ErrKillSwitch }
