// Command controlplane is a small admin CLI over the Go control plane. It opens
// the same WAL-mode SQLite job store the Python data plane uses, and exposes the
// queue, FSM reconciliation, crash recovery and a browser-free pipeline demo.
//
// Usage:
//
//	controlplane -db jobs.db status
//	controlplane -db jobs.db add <url> <dedup_key>
//	controlplane -db jobs.db reconcile
//	controlplane -db jobs.db recover
//	controlplane -db jobs.db demo          # run one job through a stub driver
package main

import (
	"flag"
	"fmt"
	"os"
	"sort"

	"github.com/Vipulnir123/job-automation/go/internal/authguard"
	"github.com/Vipulnir123/job-automation/go/internal/fsm"
	"github.com/Vipulnir123/job-automation/go/internal/gate"
	"github.com/Vipulnir123/job-automation/go/internal/jobstore"
	"github.com/Vipulnir123/job-automation/go/internal/worker"
)

func main() {
	dbPath := flag.String("db", "jobs.db", "path to the SQLite job store")
	flag.Parse()
	args := flag.Args()
	if len(args) == 0 {
		usage()
	}

	store, err := jobstore.Open(*dbPath)
	if err != nil {
		die("open store: %v", err)
	}
	defer store.Close()

	switch args[0] {
	case "status":
		cmdStatus(store)
	case "add":
		if len(args) < 3 {
			die("usage: add <url> <dedup_key>")
		}
		cmdAdd(store, args[1], args[2])
	case "reconcile":
		ids, err := store.ReconcileLeases()
		if err != nil {
			die("reconcile: %v", err)
		}
		fmt.Printf("reconciled %d job(s): %v\n", len(ids), ids)
	case "recover":
		ids, err := store.RecoverSubmitting("")
		if err != nil {
			die("recover: %v", err)
		}
		fmt.Printf("recovered %d crashed submit(s): %v\n", len(ids), ids)
	case "demo":
		cmdDemo(store)
	default:
		usage()
	}
}

func cmdStatus(store *jobstore.Store) {
	jobs, err := store.ListJobs("")
	if err != nil {
		die("list: %v", err)
	}
	counts := map[string]int{}
	for _, j := range jobs {
		counts[j.Status]++
	}
	fmt.Printf("%d job(s) total\n", len(jobs))
	states := make([]string, 0, len(counts))
	for s := range counts {
		states = append(states, s)
	}
	sort.Strings(states)
	for _, s := range states {
		fmt.Printf("  %-18s %d\n", s, counts[s])
	}
}

func cmdAdd(store *jobstore.Store, url, dedup string) {
	j, err := store.AddJob(url, dedup, jobstore.AddOpts{})
	if err != nil {
		die("add: %v", err)
	}
	fmt.Printf("job #%d  %s  [%s]\n", j.ID, j.URL, j.Status)
}

// stubDriver stands in for the Python applicator: it "fills" the form and the
// phone "approves", leaving the job ready (a dry-run). Real runs delegate to the
// browser + Claude data plane in Python.
type stubDriver struct{}

func (stubDriver) Apply(j *jobstore.Job, g *gate.ServiceGate) (bool, error) {
	store := g.Store
	if _, err := store.Transition(j.ID, fsm.Fill, "demo-driver", nil); err != nil {
		return false, err
	}
	if _, err := store.Transition(j.ID, fsm.Review, "demo-driver", map[string]any{"nonce": "demo"}); err != nil {
		return false, err
	}
	if _, err := store.Transition(j.ID, fsm.Approve, "demo-driver", nil); err != nil {
		return false, err
	}
	return true, nil
}

func cmdDemo(store *jobstore.Store) {
	guard := authguard.New(store, authguard.Config{})
	w := worker.New(store, guard, stubDriver{})
	w.Logf = func(format string, args ...any) { fmt.Printf(format+"\n", args...) }
	worked, err := w.RunOnce()
	if err != nil {
		die("demo: %v", err)
	}
	if !worked {
		fmt.Println("nothing to do (queue empty or kill-switch engaged)")
		return
	}
	fmt.Println("processed one job through the control plane:")
	cmdStatus(store)
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: controlplane -db <path> <status|add|reconcile|recover|demo> [args]")
	os.Exit(2)
}

func die(format string, args ...any) {
	fmt.Fprintf(os.Stderr, "controlplane: "+format+"\n", args...)
	os.Exit(1)
}
