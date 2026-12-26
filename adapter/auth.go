package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strings"
	"time"
)

var errUnauthorized = errors.New("invalid or expired token")

const (
	tokenIssuer   = "issuehub"
	tokenAudience = "issue-api"
)

// verifyToken checks an HS256 JWT and returns its subject. Only the one
// algorithm is accepted, so a token cannot choose how it is verified.
func verifyToken(token string, secret []byte, now time.Time) (string, error) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return "", errUnauthorized
	}
	mac := hmac.New(sha256.New, secret)
	mac.Write([]byte(parts[0] + "." + parts[1]))
	signature, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil || !hmac.Equal(signature, mac.Sum(nil)) {
		return "", errUnauthorized
	}
	var header struct {
		Alg string `json:"alg"`
	}
	var claims struct {
		Sub string `json:"sub"`
		Iss string `json:"iss"`
		Aud string `json:"aud"`
		Exp int64  `json:"exp"`
	}
	if decodeSegment(parts[0], &header) != nil || decodeSegment(parts[1], &claims) != nil {
		return "", errUnauthorized
	}
	if header.Alg != "HS256" || claims.Iss != tokenIssuer || claims.Aud != tokenAudience ||
		claims.Exp <= now.Unix() || !validUser(claims.Sub) {
		return "", errUnauthorized
	}
	return claims.Sub, nil
}

func decodeSegment(segment string, into any) error {
	raw, err := base64.RawURLEncoding.DecodeString(segment)
	if err != nil {
		return err
	}
	return json.Unmarshal(raw, into)
}

// validUser keeps the subject safe to forward as an HTTP header.
func validUser(s string) bool {
	if s == "" || len(s) > 128 {
		return false
	}
	for _, r := range s {
		if r <= ' ' || r > '~' {
			return false
		}
	}
	return true
}
