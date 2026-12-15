package main

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/coder/websocket"
	"github.com/redis/go-redis/v9"
)

// startServe runs serve on a random local port in the background and
// returns the base URL, a cancel func that triggers shutdown, and a channel
// that yields serve's return value.
func startServe(t *testing.T, handler http.Handler, tracker *connTracker, timeout time.Duration) (string, context.CancelFunc, <-chan error) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)

	done := make(chan error, 1)
	go func() { done <- serve(ctx, &http.Server{Handler: handler}, ln, tracker, timeout) }()
	return "http://" + ln.Addr().String(), cancel, done
}

func waitServe(t *testing.T, done <-chan error) error {
	t.Helper()
	select {
	case err := <-done:
		return err
	case <-time.After(5 * time.Second):
		t.Fatal("serve did not return within 5s of shutdown")
		return nil
	}
}

func newChatMux(t *testing.T, tracker *connTracker) http.Handler {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	broker := newBroker(rdb)
	hub := newHub(context.Background(), broker)

	mux := http.NewServeMux()
	mux.HandleFunc("/ws", newWebSocketHandler(hub, broker, newTokenVerifier([]byte(testSecret)), tracker))
	return mux
}

func TestServe_ClosesWebSocketsWithGoingAwayOnShutdown(t *testing.T) {
	tracker := newConnTracker()
	baseURL, shutdown, done := startServe(t, newChatMux(t, tracker), tracker, 5*time.Second)

	wsURL := "ws" + strings.TrimPrefix(baseURL, "http") + "/ws?room=lobby&access_token=" + validToken(t, "alice")
	conn, _, err := websocket.Dial(context.Background(), wsURL, nil)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer func() { _ = conn.CloseNow() }()

	shutdown()

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_, _, err = conn.Read(ctx)
	if got := websocket.CloseStatus(err); got != websocket.StatusGoingAway {
		t.Fatalf("close status = %v (err %v), want StatusGoingAway so clients reconnect elsewhere", got, err)
	}

	if err := waitServe(t, done); err != nil {
		t.Fatalf("serve returned %v, want nil after a clean drain", err)
	}
	if n := tracker.activeCount(); n != 0 {
		t.Fatalf("active connections after drain = %d, want 0", n)
	}
}

func TestServe_StopsAcceptingNewConnectionsAfterShutdown(t *testing.T) {
	tracker := newConnTracker()
	baseURL, shutdown, done := startServe(t, http.NotFoundHandler(), tracker, time.Second)

	shutdown()
	if err := waitServe(t, done); err != nil {
		t.Fatalf("serve: %v", err)
	}

	client := &http.Client{Timeout: time.Second}
	if resp, err := client.Get(baseURL + "/"); err == nil {
		_ = resp.Body.Close()
		t.Fatal("request after shutdown succeeded, want connection error")
	}
}

func TestServe_LetsInFlightHTTPRequestsFinish(t *testing.T) {
	started := make(chan struct{})
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(started)
		time.Sleep(300 * time.Millisecond)
		_, _ = w.Write([]byte("ok"))
	})
	tracker := newConnTracker()
	baseURL, shutdown, done := startServe(t, handler, tracker, 5*time.Second)

	type result struct {
		status int
		err    error
	}
	res := make(chan result, 1)
	go func() {
		resp, err := http.Get(baseURL + "/")
		if err != nil {
			res <- result{err: err}
			return
		}
		_ = resp.Body.Close()
		res <- result{status: resp.StatusCode}
	}()

	<-started
	shutdown()

	r := <-res
	if r.err != nil || r.status != http.StatusOK {
		t.Fatalf("in-flight request = (%d, %v), want 200 completed during shutdown", r.status, r.err)
	}
	if err := waitServe(t, done); err != nil {
		t.Fatalf("serve: %v", err)
	}
}

func TestServe_ReturnsErrorWhenDrainDeadlineExceeded(t *testing.T) {
	tracker := newConnTracker()
	if !tracker.acquire() {
		t.Fatal("acquire before shutdown should succeed")
	}
	// Never released: simulates a connection that refuses to drain.

	_, shutdown, done := startServe(t, http.NotFoundHandler(), tracker, 100*time.Millisecond)
	shutdown()

	err := waitServe(t, done)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("serve returned %v, want context.DeadlineExceeded", err)
	}
}

func TestServe_ReturnsListenErrorWithoutShutdown(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	_ = ln.Close() // Serve on a closed listener fails immediately.

	err = serve(context.Background(), &http.Server{Handler: http.NotFoundHandler()}, ln, newConnTracker(), time.Second)
	if err == nil {
		t.Fatal("serve on a closed listener returned nil, want error")
	}
}

func TestConnTracker_RejectsNewConnectionsOnceDraining(t *testing.T) {
	tracker := newConnTracker()
	if err := tracker.drain(context.Background()); err != nil {
		t.Fatalf("drain with no connections: %v", err)
	}
	if tracker.acquire() {
		t.Fatal("acquire after drain started succeeded, want false")
	}
	select {
	case <-tracker.closing():
	default:
		t.Fatal("closing() channel not closed after drain")
	}
}

func TestConnTracker_DrainWaitsForRelease(t *testing.T) {
	tracker := newConnTracker()
	tracker.acquire()

	drained := make(chan error, 1)
	go func() { drained <- tracker.drain(context.Background()) }()

	select {
	case <-drained:
		t.Fatal("drain returned while a connection was still active")
	case <-time.After(100 * time.Millisecond):
	}

	tracker.release()
	select {
	case err := <-drained:
		if err != nil {
			t.Fatalf("drain: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("drain did not return after the last connection was released")
	}
}

func TestWebSocketHandler_Returns503WhileDraining(t *testing.T) {
	tracker := newConnTracker()
	srv := httptest.NewServer(newChatMux(t, tracker))
	t.Cleanup(srv.Close)
	_ = tracker.drain(context.Background())

	resp, err := http.Get(srv.URL + "/ws?room=lobby")
	if err != nil {
		t.Fatalf("get: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503 while draining", resp.StatusCode)
	}
}

func TestShutdownSignalContext_CancelledBySIGTERM(t *testing.T) {
	ctx, stop := shutdownSignalContext(context.Background())
	defer stop()

	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatalf("kill: %v", err)
	}
	select {
	case <-ctx.Done():
	case <-time.After(2 * time.Second):
		t.Fatal("context not cancelled after SIGTERM")
	}
}

func TestShutdownSignalContext_CancelledBySIGINT(t *testing.T) {
	ctx, stop := shutdownSignalContext(context.Background())
	defer stop()

	if err := syscall.Kill(syscall.Getpid(), syscall.SIGINT); err != nil {
		t.Fatalf("kill: %v", err)
	}
	select {
	case <-ctx.Done():
	case <-time.After(2 * time.Second):
		t.Fatal("context not cancelled after SIGINT")
	}
}
