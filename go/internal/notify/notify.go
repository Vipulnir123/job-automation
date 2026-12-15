// Package notify sends best-effort phone push notifications via ntfy
// (https://ntfy.sh). A faithful Go port of src/notify.py.
//
// PII SAFETY RULE (project standing rule): ntfy is an EXTERNAL service. A
// notification must contain NO personal data — no name, email, company, job title,
// or application answers. This package only transmits what it is handed, never
// invents personal content, and NEVER logs the message body. For full privacy,
// self-host ntfy and point JOBBOT_NTFY_SERVER at it.
package notify

import (
	"bytes"
	"net/http"
	"os"
	"strings"
	"time"
)

// PostFunc is the pluggable network sender (injected in tests).
type PostFunc func(url string, body []byte, headers map[string]string) error

// Notifier sends best-effort push notifications to an ntfy topic. It never adds
// personal data and never logs the message body.
type Notifier struct {
	Topic   string
	Server  string
	Enabled bool
	post    PostFunc
}

// Options are the optional ntfy headers for a single notification.
type Options struct {
	Click    string
	Actions  string
	Tags     string
	Priority string
}

func defaultPost(timeout time.Duration) PostFunc {
	client := &http.Client{Timeout: timeout}
	return func(url string, body []byte, headers map[string]string) error {
		req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(body))
		if err != nil {
			return err
		}
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		resp, err := client.Do(req)
		if err != nil {
			return err
		}
		return resp.Body.Close()
	}
}

// New builds a Notifier. An empty topic yields a disabled notifier. A nil post
// uses the real HTTP sender with the given timeout (default 5s).
func New(topic, server string, post PostFunc, timeout time.Duration) *Notifier {
	if server == "" {
		server = "https://ntfy.sh"
	}
	if timeout <= 0 {
		timeout = 5 * time.Second
	}
	if post == nil {
		post = defaultPost(timeout)
	}
	return &Notifier{Topic: topic, Server: server, Enabled: topic != "", post: post}
}

// Notify POSTs a notification. Returns true on success. Best-effort: a disabled
// notifier is a no-op returning false, and ANY send failure is swallowed and
// returns false. This method never panics and never logs the body.
func (n *Notifier) Notify(title, message string, opts Options) (ok bool) {
	if !n.Enabled {
		return false
	}
	defer func() {
		if recover() != nil {
			ok = false
		}
	}()
	url := strings.TrimRight(n.Server, "/") + "/" + n.Topic
	headers := map[string]string{}
	if title != "" {
		headers["Title"] = title
	}
	if opts.Click != "" {
		headers["Click"] = opts.Click
	}
	if opts.Actions != "" {
		headers["Actions"] = opts.Actions
	}
	if opts.Tags != "" {
		headers["Tags"] = opts.Tags
	}
	if opts.Priority != "" {
		headers["Priority"] = opts.Priority
	}
	if err := n.post(url, []byte(message), headers); err != nil {
		return false
	}
	return true
}

// FromEnv builds a Notifier from JOBBOT_NTFY_TOPIC / JOBBOT_NTFY_SERVER.
func FromEnv() *Notifier {
	return New(os.Getenv("JOBBOT_NTFY_TOPIC"), os.Getenv("JOBBOT_NTFY_SERVER"), nil, 0)
}
