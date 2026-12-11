// K8 client check: the agent's Docker client module (github.com/moby/moby/client, same version
// as agent/go.mod) negotiates with each daemon given as tcp://host:port and decodes every
// inventory call into the typed API structs. Prints only key facts, never IDs or env values.
// Usage: k8client <name>=<docker host> ...
package main

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"

	"github.com/moby/moby/client"
)

var failed bool

func check(ok bool, msg string) {
	if ok {
		fmt.Println("PASS: " + msg)
	} else {
		fmt.Println("FAIL: " + msg)
		failed = true
	}
}

func run(name, host string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	cli, err := client.New(client.WithHost(host))
	if err != nil {
		return err
	}
	defer cli.Close()
	if _, err := cli.Ping(ctx, client.PingOptions{NegotiateAPIVersion: true}); err != nil {
		return err
	}
	v, err := cli.ServerVersion(ctx, client.ServerVersionOptions{})
	if err != nil {
		return err
	}
	fmt.Printf("  %s: engine %s, server API %s (min %s), negotiated %s\n", name, v.Version, v.APIVersion, v.MinAPIVersion, cli.ClientVersion())
	info, err := cli.Info(ctx, client.InfoOptions{})
	if err != nil {
		return err
	}
	store := info.Info.Driver
	for _, kv := range info.Info.DriverStatus {
		if kv[0] == "driver-type" && kv[1] == "io.containerd.snapshotter.v1" {
			store = "containerd (" + info.Info.Driver + ")"
		}
	}
	fmt.Printf("  %s: info ID set=%v DockerRootDir=%s image store=%s\n", name, info.Info.ID != "", info.Info.DockerRootDir, store)
	cl, err := cli.ContainerList(ctx, client.ContainerListOptions{All: true})
	if err != nil {
		return err
	}
	n := 0
	for _, c := range cl.Items {
		if len(c.Names) == 0 || !strings.HasPrefix(c.Names[0], "/fw-s4-") {
			continue
		}
		n++
		in, err := cli.ContainerInspect(ctx, c.ID, client.ContainerInspectOptions{})
		if err != nil {
			return err
		}
		ct := in.Container
		health := ""
		if ct.State != nil && ct.State.Health != nil {
			health = string(ct.State.Health.Status)
		}
		var mounts []string
		for _, m := range ct.Mounts {
			mounts = append(mounts, fmt.Sprintf("%s:%s:rw=%v", m.Type, m.Destination, m.RW))
		}
		var nets []string
		if ct.NetworkSettings != nil {
			for k := range ct.NetworkSettings.Networks {
				nets = append(nets, k)
			}
		}
		fmt.Printf("    %s state=%s health=%q restart=%s compose=%q mounts=%v networks=%v manifestDesc=%v\n",
			ct.Name, ct.State.Status, health, ct.HostConfig.RestartPolicy.Name,
			ct.Config.Labels["com.docker.compose.project"], mounts, nets, ct.ImageManifestDescriptor != nil)
		img, err := cli.ImageInspect(ctx, ct.Image)
		if err != nil {
			return err
		}
		fmt.Printf("      image: tags=%v repoDigests=%d identity=%v id==containerImage=%v\n", img.RepoTags, len(img.RepoDigests), img.Identity != nil, img.ID == ct.Image)
	}
	vl, err := cli.VolumeList(ctx, client.VolumeListOptions{})
	if err != nil {
		return err
	}
	for _, vol := range vl.Items {
		if strings.HasPrefix(vol.Name, "fw-s4-") {
			vi, err := cli.VolumeInspect(ctx, vol.Name, client.VolumeInspectOptions{})
			if err != nil {
				return err
			}
			fmt.Printf("    volume %s driver=%s scope=%s labels=%d\n", vi.Volume.Name, vi.Volume.Driver, vi.Volume.Scope, len(vi.Volume.Labels))
		}
	}
	nl, err := cli.NetworkList(ctx, client.NetworkListOptions{})
	if err != nil {
		return err
	}
	for _, nw := range nl.Items {
		if strings.HasPrefix(nw.Name, "fw-s4-") {
			ni, err := cli.NetworkInspect(ctx, nw.ID, client.NetworkInspectOptions{})
			if err != nil {
				return err
			}
			var pools []string
			for _, p := range ni.Network.IPAM.Config {
				pools = append(pools, p.Subnet.String()+" gw "+p.Gateway.String())
			}
			fmt.Printf("    network %s driver=%s ipam=%v\n", ni.Network.Name, ni.Network.Driver, pools)
		}
	}
	il, err := cli.ImageList(ctx, client.ImageListOptions{})
	if err != nil {
		return err
	}
	check(n >= 3 && len(il.Items) > 0, fmt.Sprintf("%s: moby client decodes containers, volumes, networks, images and info", name))
	return nil
}

func main() {
	for _, a := range os.Args[1:] {
		name, host, _ := strings.Cut(a, "=")
		if err := run(name, host); err != nil {
			check(false, name+": "+err.Error())
		}
	}
	if failed {
		os.Exit(1)
	}
}
