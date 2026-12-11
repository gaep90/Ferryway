package dockerx

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"strings"
	"testing"

	"github.com/moby/moby/api/types/system"
	"github.com/moby/moby/client"
)

type fakeAPI struct {
	pingErr   error
	version   string
	infoCalls int
}

func (f *fakeAPI) Ping(context.Context, client.PingOptions) (client.PingResult, error) {
	return client.PingResult{APIVersion: "1.52"}, f.pingErr
}

func (f *fakeAPI) ServerVersion(context.Context, client.ServerVersionOptions) (client.ServerVersionResult, error) {
	return client.ServerVersionResult{Version: f.version}, nil
}

func (f *fakeAPI) Info(context.Context, client.InfoOptions) (client.SystemInfoResult, error) {
	f.infoCalls++
	return client.SystemInfoResult{Info: system.Info{ID: "engine-id-example", Name: "node-example"}}, nil
}

func (f *fakeAPI) ClientVersion() string { return "1.52" }

func TestMonitorTransitions(t *testing.T) {
	api := &fakeAPI{version: "29.1.0"}
	m := NewMonitor(api, slog.New(slog.NewTextHandler(io.Discard, nil)))
	ctx := context.Background()

	h := m.CheckOnce(ctx)
	if !h.Reachable || h.Version != "29.1.0" || h.EngineID != "engine-id-example" || h.Name != "node-example" || h.APIVersion != "1.52" {
		t.Fatalf("health %+v", h)
	}
	m.CheckOnce(ctx)
	if api.infoCalls != 1 {
		t.Fatalf("info called %d times while reachable", api.infoCalls)
	}

	api.pingErr = errors.New("cannot connect to the Docker daemon\nsecond line")
	h = m.CheckOnce(ctx)
	if h.Reachable || h.Error != "cannot connect to the Docker daemon" {
		t.Fatalf("health %+v", h)
	}

	api.pingErr = nil
	h = m.CheckOnce(ctx)
	if !h.Reachable || api.infoCalls != 2 {
		t.Fatalf("info not refreshed after reconnection: %+v, %d", h, api.infoCalls)
	}
	if got := m.WaitFirst(ctx); !got.Reachable {
		t.Fatal("snapshot")
	}
}

func TestShortErrorBounded(t *testing.T) {
	s := shortError(errors.New(strings.Repeat("x", 500)))
	if len(s) > maxErrorLen+3 {
		t.Fatalf("len %d", len(s))
	}
}

func TestAPIBelowMinimum(t *testing.T) {
	for v, want := range map[string]bool{"1.47": true, "1.40": true, "1.48": false, "1.57": false, "": false} {
		if got := APIBelowMinimum(v); got != want {
			t.Errorf("%q: got %v", v, got)
		}
	}
}
