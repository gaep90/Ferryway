package definition

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/inventory"
)

// describeStack renders the description of every container, volume and network
// of an engine built by stackEngine.
func describeStack(t *testing.T, seed string, mutate func(*dockerfake.Container)) []byte {
	t.Helper()
	ids := map[string]string{"web": dockerfake.ID("web" + seed), "db": dockerfake.ID("db" + seed)}
	names := map[string]string{ids["web"]: "fw-app-web-1", ids["db"]: "fw-app-db-1"}
	db := dockerfake.Container{ID: ids["db"], Name: "fw-app-db-1", Image: "sha256:" + dockerfake.ID("pg"), ImageRef: "postgres:18",
		Labels: map[string]string{inventory.LabelProject: "fw-app", inventory.LabelDependsOn: "b:service_started:false,a:service_healthy:true"},
		Env:    []string{"A=1"}, Networks: map[string][]string{"fw-app_default": {"fw-app-db-1", "db", ids["db"][:12]}}, Restart: "unless-stopped",
		Mounts: []dockerfake.Mount{{Type: "volume", Name: "fw-app_pgdata", Destination: "/data", RW: true}}}
	web := dockerfake.Container{ID: ids["web"], Name: "fw-app-web-1", Image: "sha256:" + dockerfake.ID("webimage"), ImageRef: "fw-web:1",
		NetworkMode: "container:" + ids["db"], VolumesFrom: []string{ids["db"][:12]}}
	if mutate != nil {
		mutate(&db)
		mutate(&web)
	}
	d := &Description{}
	for _, c := range []dockerfake.Container{web, db} {
		obj, err := DescribeContainer(c.JSON(), names)
		if err != nil {
			t.Fatal(err)
		}
		d.Containers = append(d.Containers, obj)
	}
	v, _ := DescribeVolume(dockerfake.Volume("fw-app_pgdata", "local", map[string]string{"type": "none"}, nil))
	n, _ := DescribeNetwork(dockerfake.Network("n1"+seed, "fw-app_default", "bridge", nil, nil, []map[string]string{{"Subnet": "192.0.2.0/24"}}))
	d.Volumes, d.Networks = append(d.Volumes, v), append(d.Networks, n)
	b, err := d.Marshal()
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestDescriptionStableAcrossRestartAndRecreate(t *testing.T) {
	first := describeStack(t, "", nil)
	// Restart: same IDs, new state, start time and restart count.
	restarted := describeStack(t, "", func(c *dockerfake.Container) {
		c.Status, c.StartedAt, c.RestartCnt = "running", "2026-12-05T08:00:00Z", 3
	})
	// Recreate with the same config: new IDs (so new hostnames, aliases, references), created time and state.
	recreated := describeStack(t, "-recreated", func(c *dockerfake.Container) {
		c.Created, c.Status, c.Health = "2026-12-06T09:00:00Z", "exited", "starting"
		if c.Labels == nil {
			c.Labels = map[string]string{}
		}
		c.Labels[inventory.LabelReplace] = "db-1" // Compose marks recreated containers
	})
	if !bytes.Equal(first, restarted) {
		t.Fatalf("restart changed the description:\n%s\n%s", first, restarted)
	}
	if !bytes.Equal(first, recreated) {
		t.Fatalf("recreate changed the description:\n%s\n%s", first, recreated)
	}
	// A real configuration change is visible.
	changed := describeStack(t, "", func(c *dockerfake.Container) { c.Env = []string{"A=2"} })
	if bytes.Equal(first, changed) {
		t.Fatal("env change not visible")
	}
}

func TestDescriptionContent(t *testing.T) {
	b := describeStack(t, "", nil)
	var doc map[string][]map[string]any
	if err := json.Unmarshal(b, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc["containers"]) != 2 || doc["containers"][0]["Name"] != "fw-app-db-1" {
		t.Fatal("containers sorted by name")
	}
	db := doc["containers"][0]
	for _, k := range []string{"Id", "Created", "State", "Path", "Args", "RestartCount", "ResolvConfPath", "HostnamePath", "LogPath", "Mounts", "GraphDriver", "Driver", "Platform"} {
		if _, ok := db[k]; ok {
			t.Fatalf("%s kept", k)
		}
	}
	if _, ok := db["Config"].(map[string]any)["Hostname"]; ok {
		t.Fatal("default hostname kept")
	}
	ep := db["NetworkSettings"].(map[string]any)["Networks"].(map[string]any)["fw-app_default"].(map[string]any)
	if len(ep) != 3 || ep["Aliases"].([]any)[2] != "fw-app-db-1" {
		t.Fatalf("endpoint %v", ep)
	}
	if db["HostConfig"].(map[string]any)["Memory"].(float64) != float64(int64(1)<<40) {
		t.Fatal("numbers kept")
	}
	if !strings.Contains(string(b), `"Memory":1099511627776`) {
		t.Fatal("large integers written exactly")
	}
	net := doc["networks"][0]
	if _, ok := net["Containers"]; ok {
		t.Fatal("network containers kept")
	}
	if _, ok := net["Id"]; ok {
		t.Fatal("network id kept")
	}
	if strings.Contains(string(b), `<`) || bytes.HasSuffix(b, []byte("\n")) {
		t.Fatal("encoding")
	}
	// A custom hostname is part of the definition.
	custom := describeStack(t, "", func(c *dockerfake.Container) { c.Hostname = "node-example" })
	if !strings.Contains(string(custom), `"Hostname":"node-example"`) {
		t.Fatal("custom hostname dropped")
	}
}
