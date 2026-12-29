package selfupdate

import (
	"slices"
	"strings"
	"testing"

	dockerspec "github.com/moby/docker-image-spec/specs-go/v1"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/image"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"

	"ferryway/agent/internal/svc"
)

func oldAgent() (container.InspectResponse, image.InspectResponse) {
	id := strings.Repeat("ab12", 16)
	c := container.InspectResponse{
		ID: id, Name: "/ferryway-agent", Image: "sha256:old",
		Config: &container.Config{Hostname: id[:12], Image: "registry.example.test/ferryway-agent:1.0.0",
			Env:        []string{"FERRYWAY_CENTRAL_URL=https://central.example.test:8443", "FERRYWAY_ENROLL_TOKEN=made-up", "PATH=/old"},
			Entrypoint: []string{"/usr/local/bin/ferryway-agent"},
			Labels:     map[string]string{svc.LabelFerryway: "agent", "from-image": "1", "mine": "x"}},
		HostConfig: &container.HostConfig{Binds: []string{"/var/run/docker.sock:/var/run/docker.sock"},
			ReadonlyRootfs: true, CapDrop: []string{"ALL"}, NetworkMode: "site"},
		Mounts: []container.MountPoint{
			{Type: mount.TypeBind, Source: "/var/run/docker.sock", Destination: "/var/run/docker.sock", RW: true},
			{Type: mount.TypeVolume, Name: "anon", Source: "/var/lib/docker/volumes/anon/_data", Destination: "/state", RW: true}},
		NetworkSettings: &container.NetworkSettings{Networks: map[string]*network.EndpointSettings{
			"site": {Aliases: []string{id[:12], "agent"}, EndpointID: "e"}}},
	}
	var img image.InspectResponse
	img.Config = &dockerspec.DockerOCIImageConfig{}
	img.Config.Env = []string{"PATH=/old"}
	img.Config.Entrypoint = []string{"/usr/local/bin/ferryway-agent"}
	img.Config.Labels = map[string]string{svc.LabelFerryway: "agent", "from-image": "1"}
	return c, img
}

func TestSuccessorKeepsTheOptionsAndDropsTheToken(t *testing.T) {
	old, img := oldAgent()
	r := &record{OperationID: "op", Name: "ferryway-agent", Image: "registry.example.test/ferryway-agent:1.1.0",
		Restart: container.RestartPolicy{Name: "unless-stopped"}}
	o, err := successor(old, img, r)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(o.Config.Env, []string{"FERRYWAY_CENTRAL_URL=https://central.example.test:8443"}) {
		t.Errorf("env: %v", o.Config.Env)
	}
	if o.Config.Hostname != "" || o.Config.Entrypoint != nil || o.Config.Image != r.Image || o.Name != r.Name {
		t.Errorf("config: %+v", o.Config)
	}
	l := o.Config.Labels
	if l[svc.LabelFerryway] != "agent" || l["mine"] != "x" || l["from-image"] != "" || l[LabelUpdate] != "op" {
		t.Errorf("labels: %v", l)
	}
	if !o.HostConfig.ReadonlyRootfs || o.HostConfig.RestartPolicy.Name != "unless-stopped" {
		t.Errorf("host config: %+v", o.HostConfig)
	}
	if m := o.HostConfig.Mounts; len(m) != 1 || m[0].Source != "anon" || m[0].Target != "/state" {
		t.Errorf("the anonymous state volume is not carried over: %+v", m)
	}
	if ep := o.NetworkingConfig.EndpointsConfig["site"]; !slices.Equal(ep.Aliases, []string{"agent"}) || ep.EndpointID != "" {
		t.Errorf("endpoint: %+v", ep)
	}
	if len(old.Config.Env) != 3 || old.Config.Labels[LabelUpdate] != "" || len(old.HostConfig.Mounts) != 0 {
		t.Error("the old container's data was changed")
	}
}

func TestNotCopyable(t *testing.T) {
	old, img := oldAgent()
	old.HostConfig.AutoRemove = true
	if _, err := successor(old, img, &record{}); err == nil {
		t.Error("--rm accepted: the stop would delete the old agent")
	}
	old, _ = oldAgent()
	if _, err := updaterOptions(old, dockerSocket, "/elsewhere", "op"); err == nil {
		t.Error("no state volume accepted")
	}
	o, err := updaterOptions(old, dockerSocket, "/state", "0123456789")
	if err != nil || o.HostConfig.NetworkMode != "none" || len(o.HostConfig.Mounts) != 2 || o.Config.Labels[svc.LabelFerryway] != "service" {
		t.Errorf("updater: %+v %v", o.HostConfig, err)
	}
}

func TestParseImage(t *testing.T) {
	for in, ok := range map[string]bool{"registry.example.test/a:1": true, "a:dev": true, "a": false, "": false, "A B": false} {
		if _, err := parseImage(in); (err == nil) != ok {
			t.Errorf("%q: %v", in, err)
		}
	}
}
