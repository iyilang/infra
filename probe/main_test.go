package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestHeaderProbeReportsForwardingWithoutCredentials(t *testing.T) {
	req := httptest.NewRequest(http.MethodGet, "https://probe.example/public/_probe/headers", nil)
	req.Header.Add("X-Forwarded-For", "198.51.100.1")
	req.Header.Add("X-Forwarded-For", "203.0.113.2")
	req.Header.Set("X-Fah-Client-Ip", "192.0.2.1")
	req.Header.Set("Authorization", "Bearer example-secret")
	req.Header.Set("Cookie", "session=example-secret")
	req.Header.Set("X-Other-Secret", "example-secret")

	response := httptest.NewRecorder()
	handle(response, req)
	if response.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", response.Code)
	}
	if response.Header().Get("Cache-Control") != "no-store, private" ||
		response.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("unsafe response headers: %v", response.Header())
	}
	if strings.Contains(response.Body.String(), "example-secret") {
		t.Fatal("header probe exposed a credential value")
	}
	var result struct {
		Host        string              `json:"host"`
		Headers     map[string][]string `json:"headers"`
		HeaderNames []string            `json:"header_names"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if result.Host != "probe.example" {
		t.Fatalf("host = %q", result.Host)
	}
	forwarded := result.Headers["X-Forwarded-For"]
	if len(forwarded) != 2 || forwarded[0] != "198.51.100.1" || forwarded[1] != "203.0.113.2" {
		t.Fatalf("forwarded = %v", forwarded)
	}
	if got := result.Headers["X-Fah-Client-Ip"]; len(got) != 1 || got[0] != "192.0.2.1" {
		t.Fatalf("firebase client IP = %v", got)
	}
	if strings.Join(result.HeaderNames, ",") != "Authorization,Cookie,X-Fah-Client-Ip,X-Forwarded-For,X-Other-Secret" {
		t.Fatalf("header names = %v", result.HeaderNames)
	}
}
