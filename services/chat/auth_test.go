package main

import (
	"errors"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

const testSecret = "test-secret-that-is-at-least-32-characters-long"

// signToken mints a token shaped exactly like the users service's
// create_access_token: HS256, {"sub": username, "exp": ...}.
func signToken(t *testing.T, secret, sub string, exp time.Time) string {
	t.Helper()
	claims := jwt.MapClaims{"exp": exp.Unix()}
	if sub != "" {
		claims["sub"] = sub
	}
	signed, err := jwt.NewWithClaims(jwt.SigningMethodHS256, claims).SignedString([]byte(secret))
	if err != nil {
		t.Fatalf("sign token: %v", err)
	}
	return signed
}

func validToken(t *testing.T, username string) string {
	t.Helper()
	return signToken(t, testSecret, username, time.Now().Add(time.Hour))
}

func TestTokenVerifier_ReturnsSubjectForValidToken(t *testing.T) {
	v := newTokenVerifier([]byte(testSecret))

	got, err := v.username(validToken(t, "alice"))
	if err != nil {
		t.Fatalf("username: unexpected error %v", err)
	}
	if got != "alice" {
		t.Fatalf("username = %q, want %q", got, "alice")
	}
}

func TestTokenVerifier_RejectsInvalidTokens(t *testing.T) {
	v := newTokenVerifier([]byte(testSecret))

	noneAlg, err := jwt.NewWithClaims(jwt.SigningMethodNone, jwt.MapClaims{
		"sub": "alice", "exp": time.Now().Add(time.Hour).Unix(),
	}).SignedString(jwt.UnsafeAllowNoneSignatureType)
	if err != nil {
		t.Fatalf("sign none token: %v", err)
	}
	hs512, err := jwt.NewWithClaims(jwt.SigningMethodHS512, jwt.MapClaims{
		"sub": "alice", "exp": time.Now().Add(time.Hour).Unix(),
	}).SignedString([]byte(testSecret))
	if err != nil {
		t.Fatalf("sign HS512 token: %v", err)
	}
	noExp, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.MapClaims{
		"sub": "alice",
	}).SignedString([]byte(testSecret))
	if err != nil {
		t.Fatalf("sign no-exp token: %v", err)
	}

	cases := map[string]string{
		"wrong secret":       signToken(t, "some-other-secret-that-is-32-chars-long!", "alice", time.Now().Add(time.Hour)),
		"expired":            signToken(t, testSecret, "alice", time.Now().Add(-time.Minute)),
		"missing sub":        signToken(t, testSecret, "", time.Now().Add(time.Hour)),
		"missing exp":        noExp,
		"alg none":           noneAlg,
		"unexpected alg":     hs512,
		"garbage":            "not-a-jwt",
		"tampered signature": validToken(t, "alice") + "x",
	}
	for name, token := range cases {
		t.Run(name, func(t *testing.T) {
			got, err := v.username(token)
			if err == nil {
				t.Fatalf("username = %q, want error", got)
			}
		})
	}
}

func TestTokenFromRequest(t *testing.T) {
	cases := []struct {
		name   string
		header string
		query  string
		want   string
	}{
		{name: "none", want: ""},
		{name: "bearer header", header: "Bearer abc.def.ghi", want: "abc.def.ghi"},
		{name: "query param", query: "?access_token=abc.def.ghi", want: "abc.def.ghi"},
		{name: "header wins over query", header: "Bearer from-header", query: "?access_token=from-query", want: "from-header"},
		{name: "non-bearer header ignored", header: "Basic dXNlcjpwYXNz", want: ""},
		{name: "lowercase bearer scheme", header: "bearer abc.def.ghi", want: "abc.def.ghi"},
		{name: "uppercase bearer scheme", header: "BEARER abc.def.ghi", want: "abc.def.ghi"},
		{name: "empty bearer falls through to query", header: "Bearer ", query: "?access_token=from-query", want: "from-query"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest("GET", "/ws"+tc.query, nil)
			if tc.header != "" {
				r.Header.Set("Authorization", tc.header)
			}
			if got := tokenFromRequest(r); got != tc.want {
				t.Fatalf("tokenFromRequest = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestResolveJWTSecret(t *testing.T) {
	strong := strings.Repeat("s", 32)

	cases := []struct {
		name        string
		environment string
		secret      string
		want        string
		wantErr     bool
	}{
		{name: "dev defaults to users-service dev secret", environment: "development", secret: "", want: insecureDevJWTSecret},
		{name: "dev accepts explicit secret", environment: "development", secret: "short", want: "short"},
		{name: "prod requires secret", environment: "production", secret: "", wantErr: true},
		{name: "prod rejects dev default", environment: "production", secret: insecureDevJWTSecret, wantErr: true},
		{name: "prod rejects short secret", environment: "production", secret: strings.Repeat("s", 31), wantErr: true},
		{name: "prod accepts strong secret", environment: "production", secret: strong, want: strong},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := resolveJWTSecret(tc.environment, tc.secret)
			if tc.wantErr {
				if err == nil {
					t.Fatalf("resolveJWTSecret = %q, want error", got)
				}
				if !errors.Is(err, errInsecureJWTSecret) {
					t.Fatalf("err = %v, want errInsecureJWTSecret", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if string(got) != tc.want {
				t.Fatalf("resolveJWTSecret = %q, want %q", got, tc.want)
			}
		})
	}
}
