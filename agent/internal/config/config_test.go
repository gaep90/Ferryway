package config

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
)

const testFP = "AB:CD:" + "0123456789abcdef0123456789abcdef0123456789abcdef0123456789ab"

func env(m map[string]string) func(string) string { return func(k string) string { return m[k] } }

func TestLoadFromEnv(t *testing.T) {
	cfg, err := Load(nil, env(map[string]string{
		EnvCentralURL:    "https://central.example.test:8443",
		EnvEnrollToken:   "tok-example-value",
		EnvCAFingerprint: testFP,
	}))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.ServerName() != "central.example.test" || cfg.StateDir != DefaultStateDir || cfg.LogLevel != slog.LevelInfo {
		t.Fatalf("unexpected config: %+v", cfg)
	}
	if got := cfg.ChannelURL(); got != "wss://central.example.test:8443/agent/v1/channel" {
		t.Fatalf("channel URL %q", got)
	}
	if got := cfg.Endpoint("/agent/v1/enroll"); got != "https://central.example.test:8443/agent/v1/enroll" {
		t.Fatalf("enroll URL %q", got)
	}
	if len(cfg.CAFingerprint) != 32 || cfg.CAFingerprint[0] != 0xab {
		t.Fatalf("fingerprint %x", cfg.CAFingerprint)
	}
	if cfg.EnrollToken.Reveal() != "tok-example-value" {
		t.Fatal("token not kept")
	}
}

func TestFlagsOverrideEnv(t *testing.T) {
	cfg, err := Load([]string{"-central-url", "https://192.0.2.10:9443/", "-log-level", "debug"},
		env(map[string]string{EnvCentralURL: "https://central.example.test:8443"}))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.ServerName() != "192.0.2.10" || cfg.LogLevel != slog.LevelDebug {
		t.Fatalf("unexpected config: %+v", cfg)
	}
	if got := cfg.ChannelURL(); got != "wss://192.0.2.10:9443/agent/v1/channel" {
		t.Fatalf("channel URL %q", got)
	}
}

func TestInvalid(t *testing.T) {
	cases := map[string]map[string]string{
		"missing url":     {},
		"http url":        {EnvCentralURL: "http://central.example.test"},
		"credentials":     {EnvCentralURL: "https://u:p@central.example.test"},
		"path prefix":     {EnvCentralURL: "https://central.example.test:8443/ferryway"},
		"bad fingerprint": {EnvCentralURL: "https://central.example.test", EnvCAFingerprint: "abc"},
		"bad level":       {EnvCentralURL: "https://central.example.test", EnvLogLevel: "loud"},
	}
	for name, e := range cases {
		if _, err := Load(nil, env(e)); err == nil {
			t.Errorf("%s: expected error", name)
		}
	}
}

func TestSecretNeverPrinted(t *testing.T) {
	s := NewSecret("tok-example-value")
	var buf bytes.Buffer
	slog.New(slog.NewJSONHandler(&buf, nil)).Info("x", "token", s, "cfg", Config{EnrollToken: s})
	j, _ := json.Marshal(struct{ T Secret }{s})
	out := buf.String() + fmt.Sprint(s) + fmt.Sprintf("%v %+v %#v %s", s, s, s, s) + string(j)
	if strings.Contains(out, "tok-example-value") {
		t.Fatalf("secret leaked: %s", out)
	}
}
