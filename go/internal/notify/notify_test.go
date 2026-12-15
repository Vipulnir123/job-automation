package notify

import (
	"errors"
	"testing"
)

type capture struct {
	url     string
	body    []byte
	headers map[string]string
	calls   int
}

func (c *capture) post(url string, body []byte, headers map[string]string) error {
	c.calls++
	c.url, c.body, c.headers = url, body, headers
	return nil
}

func TestNotifySendsHeadersAndBody(t *testing.T) {
	c := &capture{}
	n := New("mytopic", "https://ntfy.sh/", c.post, 0)
	ok := n.Notify("A job needs you", "Needs you: login",
		Options{Click: "http://10.0.0.5:8080/jobs/7", Tags: "bell"})
	if !ok {
		t.Fatal("notify should succeed")
	}
	if c.url != "https://ntfy.sh/mytopic" {
		t.Fatalf("url = %q", c.url)
	}
	if string(c.body) != "Needs you: login" {
		t.Fatalf("body = %q", c.body)
	}
	if c.headers["Title"] != "A job needs you" || c.headers["Click"] != "http://10.0.0.5:8080/jobs/7" || c.headers["Tags"] != "bell" {
		t.Fatalf("headers = %v", c.headers)
	}
}

func TestDisabledNotifierIsNoOp(t *testing.T) {
	c := &capture{}
	n := New("", "", c.post, 0) // empty topic -> disabled
	if n.Enabled {
		t.Fatal("empty topic should be disabled")
	}
	if n.Notify("t", "m", Options{}) {
		t.Fatal("disabled notify should return false")
	}
	if c.calls != 0 {
		t.Fatal("disabled notify must not call the sender")
	}
}

func TestSendFailureIsSwallowed(t *testing.T) {
	failing := func(string, []byte, map[string]string) error { return errors.New("network down") }
	n := New("topic", "", failing, 0)
	if n.Notify("t", "m", Options{}) {
		t.Fatal("a failed send must return false, not panic")
	}
}

func TestPIISafety_OnlyCallerContentIsSent(t *testing.T) {
	// The notifier must transmit exactly what it is handed and add nothing.
	c := &capture{}
	n := New("topic", "", c.post, 0)
	n.Notify("A job application needs you", "Needs you: captcha", Options{})
	blob := c.headers["Title"] + " " + string(c.body)
	for _, pii := range []string{"vipul", "@", "gmail", "rapido", "acme"} {
		if contains(blob, pii) {
			t.Fatalf("notification unexpectedly contained %q: %q", pii, blob)
		}
	}
}

func contains(haystack, needle string) bool {
	return len(needle) > 0 && len(haystack) >= len(needle) && indexOf(haystack, needle) >= 0
}

func indexOf(s, sub string) int {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return i
		}
	}
	return -1
}
