package authguard

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/Vipulnir123/job-automation/go/internal/jobstore"
)

// These reference values were computed by src/auth_guard.py, so matching them
// proves the Go fingerprint/account-key logic is identical to the Python one.
func TestCredFprMatchesPython(t *testing.T) {
	cases := map[string]string{
		"s3cr3t-pw": "17bed32fd1c1a899",
		"":          "f179eebff3810ba8",
	}
	for pw, want := range cases {
		if got := CredFpr(pw); got != want {
			t.Errorf("CredFpr(%q) = %q, want %q", pw, got, want)
		}
	}
}

func TestAccountKeyMatchesPython(t *testing.T) {
	cases := []struct{ email, host, want string }{
		{"A@B.com", "https://jobs.acme.co.uk/x", "a@b.com@acme.co.uk"},
		{"x@y.com", "WWW.Acme.COM", "x@y.com@acme.com"},
		{"me@gmail.com", "https://boards.greenhouse.io/acme/jobs/1", "me@gmail.com@boards.greenhouse.io"},
	}
	for _, c := range cases {
		if got := AccountKey(c.email, c.host); got != c.want {
			t.Errorf("AccountKey(%q,%q) = %q, want %q", c.email, c.host, got, c.want)
		}
	}
}

func TestRegistrableDomain(t *testing.T) {
	cases := map[string]string{
		"https://jobs.acme.com/x": "acme.com",
		"acme.com":                "acme.com",
		"login.jobs.acme.co.uk":   "acme.co.uk",
		"boards.greenhouse.io":    "boards.greenhouse.io",
		"":                        "",
	}
	for in, want := range cases {
		if got := RegistrableDomain(in); got != want {
			t.Errorf("RegistrableDomain(%q) = %q, want %q", in, got, want)
		}
	}
}

func newGuard(t *testing.T) (*Guard, *jobstore.Store) {
	t.Helper()
	s, err := jobstore.Open(filepath.Join(t.TempDir(), "jobs.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	g := New(s, Config{}) // defaults: login cap 2
	g.Getenv = func(string) string { return "" }
	return g, s
}

func TestLoginCap(t *testing.T) {
	g, _ := newGuard(t)
	acct := "me@acme.com@acme.com"

	ok, _ := g.MayAttemptLogin(acct, 1)
	if !ok {
		t.Fatal("first login should be allowed")
	}
	g.RecordLogin(acct, "fprA", "wrong", 1)
	g.RecordLogin(acct, "fprB", "wrong", 2)
	// Two distinct credentials tried == cap reached.
	ok, _ = g.MayAttemptLogin(acct, 3)
	if ok {
		t.Fatal("after 2 distinct creds, login must be capped")
	}
	// Idempotent: re-recording fprA does not consume another slot.
	wrote, _ := g.RecordLogin(acct, "fprA", "wrong", 4)
	if wrote {
		t.Fatal("re-recording same fpr must be a no-op")
	}
}

func TestResetAndCreateOnce(t *testing.T) {
	g, _ := newGuard(t)
	acct := "me@acme.com@acme.com"

	if ok, _ := g.MayReset(acct, 1); !ok {
		t.Fatal("reset should be allowed once")
	}
	g.RecordReset(acct, "", "ok", 1)
	if ok, _ := g.MayReset(acct, 2); ok {
		t.Fatal("reset must be allowed only once")
	}
	if ok, _ := g.MayCreate(acct, 1); !ok {
		t.Fatal("create should be allowed once")
	}
	g.RecordCreate(acct, "", "ok", 1)
	if ok, _ := g.MayCreate(acct, 2); ok {
		t.Fatal("create must be allowed only once")
	}
}

func TestLockoutBlocksEverything(t *testing.T) {
	g, _ := newGuard(t)
	acct := "me@acme.com@acme.com"
	g.NoteLockout(acct, 24, 1000) // locked until 1000 + 24h

	for _, name := range []string{"login", "reset", "create"} {
		var ok bool
		switch name {
		case "login":
			ok, _ = g.MayAttemptLogin(acct, 1500)
		case "reset":
			ok, _ = g.MayReset(acct, 1500)
		case "create":
			ok, _ = g.MayCreate(acct, 1500)
		}
		if ok {
			t.Fatalf("%s must be blocked while locked out", name)
		}
	}
	// After the lockout window, login is allowed again.
	if ok, _ := g.MayAttemptLogin(acct, 1000+24*3600+1); !ok {
		t.Fatal("login should be allowed after lockout expires")
	}
}

func TestRateLimit(t *testing.T) {
	g, _ := newGuard(t)
	host := "acme.com"
	if ok, _ := g.RateLimit(host, 30, 1000); !ok {
		t.Fatal("first login attempt should pass the rate limit")
	}
	if ok, _ := g.RateLimit(host, 30, 1010); ok {
		t.Fatal("a second attempt 10s later must be throttled (gap 30s)")
	}
	if ok, _ := g.RateLimit(host, 30, 1031); !ok {
		t.Fatal("after the 30s gap the attempt should pass")
	}
}

func TestKillSwitch(t *testing.T) {
	g, _ := newGuard(t)
	// Env form.
	g.Getenv = func(k string) string {
		if k == "JOB_AUTOMATION_KILL" {
			return "1"
		}
		return ""
	}
	if err := g.EnsureLive(); !errors.Is(err, ErrKillSwitch) {
		t.Fatalf("env kill-switch should trip ErrKillSwitch, got %v", err)
	}
	// File form.
	g.Getenv = func(string) string { return "" }
	killFile := filepath.Join(t.TempDir(), "KILL")
	g.cfg.KillSwitchFile = killFile
	if err := g.EnsureLive(); err != nil {
		t.Fatalf("no kill file yet, should be live: %v", err)
	}
	if err := os.WriteFile(killFile, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := g.EnsureLive(); !errors.Is(err, ErrKillSwitch) {
		t.Fatalf("kill file present should trip ErrKillSwitch, got %v", err)
	}
}
