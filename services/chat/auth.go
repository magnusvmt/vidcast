package main

import (
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/golang-jwt/jwt/v5"
)

// insecureDevJWTSecret must match the users service's development default
// (_INSECURE_DEFAULT_JWT_SECRET in services/users/app/config.py) so tokens
// minted by a dev users service verify here with no extra configuration.
// Like there, it's refused outside ENVIRONMENT=development.
const insecureDevJWTSecret = "dev-secret-do-not-use-in-production"

// minJWTSecretLength mirrors the users service's entropy floor for
// non-development secrets.
const minJWTSecretLength = 32

var errInsecureJWTSecret = errors.New("insecure JWT_SECRET")

// resolveJWTSecret applies the same rules as the users service's Settings:
// in development an unset secret falls back to the shared dev default; in
// any other environment the secret must be set, not the dev default, and at
// least minJWTSecretLength long. Chat and users must be configured with the
// same JWT_SECRET, since chat verifies tokens users signs.
func resolveJWTSecret(environment, secret string) ([]byte, error) {
	if environment == "development" {
		if secret == "" {
			secret = insecureDevJWTSecret
		}
		return []byte(secret), nil
	}
	if secret == "" || secret == insecureDevJWTSecret {
		return nil, fmt.Errorf("%w: JWT_SECRET must be set to a real secret when ENVIRONMENT is not 'development'", errInsecureJWTSecret)
	}
	if len(secret) < minJWTSecretLength {
		return nil, fmt.Errorf("%w: JWT_SECRET must be at least %d characters long", errInsecureJWTSecret, minJWTSecretLength)
	}
	return []byte(secret), nil
}

// tokenVerifier validates access tokens issued by the users service
// (HS256, "sub" = username, "exp" required) and yields the username they
// were issued to. That subject is the only source of a chat message's
// Username - see newWebSocketHandler.
type tokenVerifier struct {
	secret []byte
	parser *jwt.Parser
}

func newTokenVerifier(secret []byte) *tokenVerifier {
	return &tokenVerifier{
		secret: secret,
		parser: jwt.NewParser(
			// Pin the algorithm so a token can't pick its own (e.g. "none").
			jwt.WithValidMethods([]string{jwt.SigningMethodHS256.Alg()}),
			jwt.WithExpirationRequired(),
		),
	}
}

func (v *tokenVerifier) username(token string) (string, error) {
	claims := jwt.RegisteredClaims{}
	if _, err := v.parser.ParseWithClaims(token, &claims, func(*jwt.Token) (any, error) {
		return v.secret, nil
	}); err != nil {
		return "", err
	}
	if claims.Subject == "" {
		return "", errors.New("token has no subject")
	}
	return claims.Subject, nil
}

// tokenFromRequest extracts an access token from an "Authorization: Bearer"
// header, falling back to the access_token query parameter. The fallback
// exists because browsers' WebSocket API can't set request headers on the
// handshake; tokens are short-lived (users' jwt_expire_minutes) to limit
// the exposure of one ending up in a URL/access log.
func tokenFromRequest(r *http.Request) string {
	const prefix = "Bearer "
	if header := r.Header.Get("Authorization"); len(header) > len(prefix) && strings.EqualFold(header[:len(prefix)], prefix) {
		return header[len(prefix):]
	}
	return r.URL.Query().Get("access_token")
}
