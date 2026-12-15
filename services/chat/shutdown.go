package main

import (
	"context"
	"errors"
	"net"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"
)

// shutdownTimeout bounds how long the service spends draining after
// SIGTERM. It must stay below the pod's terminationGracePeriodSeconds
// (Kubernetes default 30s) so draining finishes before the kubelet
// escalates to SIGKILL.
const shutdownTimeout = 20 * time.Second

// shutdownSignalContext returns a context that is cancelled on SIGTERM
// (what Kubernetes sends on rolling restarts and scale-downs) or SIGINT
// (Ctrl-C locally). Call stop to release the signal handler.
func shutdownSignalContext(parent context.Context) (ctx context.Context, stop context.CancelFunc) {
	return signal.NotifyContext(parent, os.Interrupt, syscall.SIGTERM)
}

// connTracker counts live WebSocket connections so shutdown can wait for
// them. http.Server.Shutdown deliberately ignores hijacked connections,
// which is exactly what a WebSocket upgrade produces, so without this
// they'd be cut off mid-stream when the process exits.
//
// Once drain starts, closing() is closed (each connection reacts by
// sending a Going Away close frame so its client reconnects to another
// pod) and acquire refuses new connections.
type connTracker struct {
	mu       sync.Mutex
	active   int
	draining bool
	closeCh  chan struct{}
	idleCh   chan struct{}
}

func newConnTracker() *connTracker {
	return &connTracker{closeCh: make(chan struct{}), idleCh: make(chan struct{})}
}

// acquire registers a new connection, returning false if the tracker is
// already draining. Every successful acquire must be paired with release.
func (t *connTracker) acquire() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.draining {
		return false
	}
	t.active++
	return true
}

func (t *connTracker) release() {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.active--
	if t.draining && t.active == 0 {
		close(t.idleCh)
	}
}

// closing is closed when drain begins; connections watch it to know when
// to start closing themselves.
func (t *connTracker) closing() <-chan struct{} { return t.closeCh }

func (t *connTracker) activeCount() int {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.active
}

// beginDrain signals every tracked connection to close and stops new ones
// being accepted. It is idempotent.
func (t *connTracker) beginDrain() {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.draining {
		return
	}
	t.draining = true
	close(t.closeCh)
	if t.active == 0 {
		close(t.idleCh)
	}
}

// drain begins draining and waits until every tracked connection has been
// released or ctx is done, whichever comes first.
func (t *connTracker) drain(ctx context.Context) error {
	t.beginDrain()
	select {
	case <-t.idleCh:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// serve runs srv on ln until ctx is cancelled, then shuts down gracefully:
// it stops accepting connections, lets in-flight HTTP requests complete,
// and asks every WebSocket connection to close, waiting at most timeout
// for all of that to finish. A non-nil error means either the server
// failed outright or draining missed its deadline.
func serve(ctx context.Context, srv *http.Server, ln net.Listener, tracker *connTracker, timeout time.Duration) error {
	// Shutdown closes the listener before running OnShutdown hooks, so
	// clients told to go away can't reconnect to this same pod.
	srv.RegisterOnShutdown(tracker.beginDrain)

	serveErr := make(chan error, 1)
	go func() { serveErr <- srv.Serve(ln) }()

	select {
	case err := <-serveErr:
		return err
	case <-ctx.Done():
	}

	shutdownCtx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()

	err := srv.Shutdown(shutdownCtx)
	if drainErr := tracker.drain(shutdownCtx); drainErr != nil {
		err = errors.Join(err, drainErr)
	}
	if sErr := <-serveErr; sErr != nil && !errors.Is(sErr, http.ErrServerClosed) {
		err = errors.Join(err, sErr)
	}
	return err
}
