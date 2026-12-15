package main

import (
	"context"
	"encoding/json"
	"log"
	"net/http"
	"time"

	"github.com/coder/websocket"
)

// newWebSocketHandler upgrades the connection and bridges it to the room:
// inbound client messages are published to Redis (never broadcast locally
// directly), and outbound messages are whatever the room's Redis
// subscription delivers back through the hub - including the sender's own
// message. That single code path is what keeps a single pod's clients and
// every other pod's clients in sync.
//
// A message's Username is always the subject of the access token verified
// at handshake time - never anything the client supplies directly - so it
// can't be used to impersonate another user. A connection with no token is
// an anonymous, read-only viewer: it receives the room's messages, but is
// closed with StatusPolicyViolation if it tries to send one. An invalid
// token is rejected with 401 rather than downgraded to anonymous, so a
// client with an expired session finds out immediately.
//
// Every connection is registered with tracker so graceful shutdown can wait
// for it: once the tracker starts draining, new upgrades are refused with
// 503 and existing connections are closed with StatusGoingAway, telling
// clients to reconnect (to another pod) rather than treating it as an error.
func newWebSocketHandler(hub *Hub, broker *Broker, verifier *tokenVerifier, tracker *connTracker) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		room := r.URL.Query().Get("room")
		if room == "" {
			http.Error(w, "room query parameter is required", http.StatusBadRequest)
			return
		}
		var username string // empty = anonymous, read-only
		if token := tokenFromRequest(r); token != "" {
			var err error
			username, err = verifier.username(token)
			if err != nil {
				w.Header().Set("WWW-Authenticate", "Bearer")
				http.Error(w, "invalid or expired access token", http.StatusUnauthorized)
				return
			}
		}

		if !tracker.acquire() {
			http.Error(w, "server is shutting down", http.StatusServiceUnavailable)
			return
		}
		defer tracker.release()

		conn, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer func() { _ = conn.CloseNow() }()

		ctx, stop := context.WithCancel(r.Context())
		defer stop()

		// On shutdown, send a Going Away close frame. Close is safe to call
		// concurrently with Read: the read loop below sees the connection
		// close and falls through to the normal cleanup path.
		go func() {
			select {
			case <-tracker.closing():
				_ = conn.Close(websocket.StatusGoingAway, "server shutting down")
			case <-ctx.Done():
			}
		}()

		c := &client{send: make(chan []byte, 16)}
		hub.join(room, c)

		writeDone := make(chan struct{})
		go func() {
			defer close(writeDone)
			for payload := range c.send {
				writeCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				err := conn.Write(writeCtx, websocket.MessageText, payload)
				cancel()
				if err != nil {
					return
				}
			}
		}()

		go func() {
			ticker := time.NewTicker(30 * time.Second)
			defer ticker.Stop()
			for {
				select {
				case <-ticker.C:
					pingCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
					err := conn.Ping(pingCtx)
					cancel()
					if err != nil {
						stop()
						return
					}
				case <-ctx.Done():
					return
				}
			}
		}()

		closeStatus, closeReason := websocket.StatusNormalClosure, ""
		for {
			// No per-read deadline here: coder/websocket closes the whole
			// connection when a Read's context is done, not just that one
			// call, so wrapping this in a short timeout would disconnect
			// idle-but-healthy clients. Liveness is instead the ping/pong
			// loop's job - it cancels ctx (via stop) on a failed ping, which
			// unblocks this Read with an error.
			_, data, err := conn.Read(ctx)
			if err != nil {
				break
			}
			if username == "" {
				closeStatus, closeReason = websocket.StatusPolicyViolation, "authentication required to send messages"
				break
			}

			msg := Message{Room: room, Username: username, Body: string(data), SentAt: time.Now().UTC()}
			payload, err := json.Marshal(msg)
			if err != nil {
				continue
			}
			if err := broker.publish(ctx, room, payload); err != nil {
				log.Printf("chat: publish to room %q failed: %v", room, err)
			}
		}

		// hub.leave must complete before closing c.send: broadcastLocal and
		// leave share a mutex, so once leave returns no future broadcast can
		// reach this client and it's safe to close its channel.
		hub.leave(room, c)
		close(c.send)
		<-writeDone

		_ = conn.Close(closeStatus, closeReason)
	}
}
