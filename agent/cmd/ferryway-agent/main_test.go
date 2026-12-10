package main

import (
	"bytes"
	"strings"
	"testing"

	"ferryway/agent/internal/version"
)

func env(m map[string]string) func(string) string { return func(k string) string { return m[k] } }

func TestVersionFlag(t *testing.T) {
	var out, errOut bytes.Buffer
	if code := run([]string{"-version"}, env(nil), &out, &errOut); code != 0 {
		t.Fatalf("exit %d", code)
	}
	if strings.TrimSpace(out.String()) != version.Version {
		t.Fatalf("output %q", out.String())
	}
}

func TestConfigErrorDoesNotEchoToken(t *testing.T) {
	var out, errOut bytes.Buffer
	code := run(nil, env(map[string]string{"FERRYWAY_ENROLL_TOKEN": "tok-example-value"}), &out, &errOut)
	if code != 2 {
		t.Fatalf("exit %d", code)
	}
	if strings.Contains(out.String()+errOut.String(), "tok-example-value") {
		t.Fatal("token printed")
	}
}
