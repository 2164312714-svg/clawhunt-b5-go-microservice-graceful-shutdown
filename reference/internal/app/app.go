// Package app implements the order-processing microservice: an HTTP API,
// a status page that calls it, and the liveness/readiness probes used by
// the Kubernetes deployment in deploy/k8s.yaml.
package app

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync/atomic"
	"syscall"
	"time"
)

// Config holds the runtime knobs. Durations are milliseconds so tests and
// manifests can use the same units.
type Config struct {
	Port              int
	WarmupMS          int // simulated dependency warm-up before serving traffic
	DrainDelayMS      int // wait after readiness flips off, before closing the listener
	ShutdownTimeoutMS int // max time to wait for in-flight requests to finish
}

// ConfigFromEnv reads PORT, WARMUP_MS, DRAIN_DELAY_MS and
// SHUTDOWN_TIMEOUT_MS, falling back to production-sane defaults.
func ConfigFromEnv() Config {
	return Config{
		Port:              envInt("PORT", 8080),
		WarmupMS:          envInt("WARMUP_MS", 800),
		DrainDelayMS:      envInt("DRAIN_DELAY_MS", 3000),
		ShutdownTimeoutMS: envInt("SHUTDOWN_TIMEOUT_MS", 10000),
	}
}

func envInt(name string, fallback int) int {
	if v := os.Getenv(name); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			return n
		}
	}
	return fallback
}

// Item is one seeded business record served by /api/items.
type Item struct {
	ID    int    `json:"id"`
	Name  string `json:"name"`
	Stock int    `json:"stock"`
}

var seedItems = []Item{
	{ID: 1, Name: "keyboard", Stock: 12},
	{ID: 2, Name: "mouse", Stock: 30},
	{ID: 3, Name: "monitor", Stock: 4},
}

// Server is the HTTP service. state backs /readyz: Kubernetes only
// routes traffic to pods whose readiness probe passes. Transitions are
// warming -> ready -> draining; the CAS in Run makes a warm-up that
// finishes concurrently with SIGTERM unable to flip readiness back on
// after draining has started.
type Server struct {
	cfg   Config
	state atomic.Int32 // stateWarming, stateReady or stateDraining
	srv   *http.Server
}

const (
	stateWarming int32 = iota
	stateReady
	stateDraining
)

// New builds a Server with all routes registered.
func New(cfg Config) *Server {
	s := &Server{cfg: cfg}
	mux := http.NewServeMux()
	mux.HandleFunc("/", s.handleIndex)
	mux.HandleFunc("/api/items", s.handleItems)
	mux.HandleFunc("/api/work", s.handleWork)
	mux.HandleFunc("/healthz", s.handleHealthz)
	mux.HandleFunc("/readyz", s.handleReadyz)
	s.srv = &http.Server{
		Addr:              fmt.Sprintf(":%d", cfg.Port),
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	return s
}

// Handler exposes the mux for unit tests.
func (s *Server) Handler() http.Handler { return s.srv.Handler }

// Run starts the server and blocks until SIGTERM/SIGINT, then drains:
//
//  1. Readiness stays off until warm-up completes, so a fresh pod gets
//     no traffic before its dependencies are usable.
//  2. On SIGTERM readiness flips off first; the process then waits
//     DrainDelayMS so Kubernetes endpoint removal and load-balancer
//     propagation catch up while existing connections keep working.
//  3. http.Server.Shutdown closes the listener (no new connections)
//     and waits for in-flight requests to finish, bounded by
//     ShutdownTimeoutMS. Only then does the process exit 0.
//
// The manifest must give the pod at least drain + shutdown timeout of
// terminationGracePeriodSeconds, or Kubernetes SIGKILLs mid-drain.
func Run(cfg Config) error {
	s := New(cfg)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()

	errCh := make(chan error, 1)
	go func() { errCh <- s.srv.ListenAndServe() }()
	log.Printf("listening on %s", s.srv.Addr)

	// Warm up off the serving path; readiness flips on only afterwards.
	// If termination arrives first, readiness never turns on.
	go func() {
		select {
		case <-time.After(time.Duration(cfg.WarmupMS) * time.Millisecond):
			if s.state.CompareAndSwap(stateWarming, stateReady) {
				log.Printf("warm-up complete, ready")
			}
		case <-ctx.Done():
		}
	}()

	select {
	case err := <-errCh:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	case <-ctx.Done():
	}

	log.Printf("termination signal received, draining")
	s.state.Store(stateDraining)
	if cfg.DrainDelayMS > 0 {
		time.Sleep(time.Duration(cfg.DrainDelayMS) * time.Millisecond)
	}
	shutdownCtx, cancel := context.WithTimeout(
		context.Background(), time.Duration(cfg.ShutdownTimeoutMS)*time.Millisecond)
	defer cancel()
	if err := s.srv.Shutdown(shutdownCtx); err != nil {
		return fmt.Errorf("graceful shutdown: %w", err)
	}
	log.Printf("drain complete, exiting")
	return nil
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Server) handleIndex(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "not_found"})
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	_, _ = w.Write([]byte(indexHTML))
}

func (s *Server) handleItems(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"items": seedItems})
}

// handleWork simulates a slow order-processing request. ms must be in
// [0, 5000] (otherwise 400); the sleep stands in for downstream calls.
func (s *Server) handleWork(w http.ResponseWriter, r *http.Request) {
	ms := 200
	if v := r.URL.Query().Get("ms"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 0 || n > 5000 {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid_ms"})
			return
		}
		ms = n
	}
	select {
	case <-time.After(time.Duration(ms) * time.Millisecond):
	case <-r.Context().Done():
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"status": "done", "ms": ms})
}

// handleHealthz is the liveness probe: the process is up.
func (s *Server) handleHealthz(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

// handleReadyz is the readiness probe: only pass when warmed up and not
// draining, so Kubernetes stops routing new traffic during shutdown.
func (s *Server) handleReadyz(w http.ResponseWriter, r *http.Request) {
	if s.state.Load() != stateReady {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "not_ready"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "ready"})
}

const indexHTML = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>ordersvc status</title></head>
<body>
<h1>ordersvc status</h1>
<p>Readiness: <span id="ready">?</span></p>
<button id="run">Run a work request</button>
<pre id="out"></pre>
<script>
async function refreshReady() {
  const r = await fetch('/readyz');
  document.getElementById('ready').textContent = r.ok ? 'ready' : 'not ready';
}
document.getElementById('run').onclick = async () => {
  const r = await fetch('/api/work?ms=300');
  document.getElementById('out').textContent = await r.text();
};
refreshReady();
</script>
</body></html>
`
