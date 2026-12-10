#!/usr/bin/env bash
# K5: telling a locally made image from a pulled one. `docker build` is not run here (no image
# builds in this spike): `docker commit` and `docker import` stand in for "made on this host".
source "$(dirname "$0")/lib.sh"; FAILED=0; trap cleanup EXIT; cleanup
echo "image store: driver=$(docker info --format '{{.Driver}}') $(docker info --format '{{json .DriverStatus}}')"
docker tag $BB fwprep-k5/retag:1
docker run --name fwprep-k5-src $BB sh -c 'echo changed > /marker'
docker commit fwprep-k5-src fwprep-k5/commit:1 >/dev/null
docker export fwprep-k5-src | docker import - fwprep-k5/import:1 >/dev/null
docker tag fwprep-k5/commit:1 fwprep-registry.example.test/team/app:1.0 && TAGGED=fwprep-registry.example.test/team/app:1.0
show() { api "/images/$1/json" | python3 -c '
import json,sys
d = json.load(sys.stdin); de = d.get("Descriptor") or {}
rds = [r.split("@")[0] + "@" + r.split("@")[1][:19] for r in d["RepoDigests"]]
mt = de.get("mediaType", "-").replace("application/vnd.oci.", ""); dg = de.get("digest", "")[:19]
print("  " + sys.argv[1]); print("    Id=%s  RepoDigests=%s" % (d["Id"][:19], rds))
print("    Descriptor=%s %s  Identity=%s" % (mt, dg, json.dumps(d.get("Identity"))))' "$1"; }
for i in $BB fwprep-k5/retag:1 fwprep-k5/commit:1 fwprep-k5/import:1 $TAGGED; do show $i; done
id() { docker image inspect "$1" --format '{{.Id}}'; }
rd() { docker image inspect "$1" --format '{{len .RepoDigests}}'; }
[ "$(rd $BB)" -gt 0 ] && pass "pulled: RepoDigests set" || fail pulled
[ "$(rd fwprep-k5/retag:1)" -gt 0 ] && pass "retag of pulled image keeps RepoDigests" || fail retag
if [ "$(rd fwprep-k5/commit:1)" = 0 ] && [ "$(rd fwprep-k5/import:1)" = 0 ]; then
  pass "commit/import: RepoDigests empty (RepoDigests usable as a 'local' signal on this store)"
else
  pass "commit/import: RepoDigests NOT empty, one entry per local name (RepoDigests is not a 'local' signal on this store)"
fi
pid() { api "/images/$1/json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps((d.get("Identity") or {}).get("Pull")))'; }
[ "$(pid fwprep-k5/retag:1)" != null ] && [ "$(pid fwprep-k5/commit:1)" = null ] && [ "$(pid $TAGGED)" = null ] \
  && pass "Identity.Pull present only for pulled content, unaffected by tags" || fail identity
[ "$(id $BB)" = "$(docker image inspect $BB --format '{{.Descriptor.Digest}}')" ] && note "Id == Descriptor digest (top-level index/manifest digest) with this image store"
echo "== container side"
docker create --name fwprep-k5-c $BB true >/dev/null
docker inspect fwprep-k5-c --format '  container .Image={{.Image}}  .Config.Image={{.Config.Image}}'
echo "  ImageManifestDescriptor=$(docker inspect fwprep-k5-c --format '{{json .ImageManifestDescriptor}}' | python3 -c 'import json,sys; d=json.load(sys.stdin) or {}; print(d.get("mediaType"), d.get("digest"), d.get("platform"))')"
echo "  index digest      = $(id $BB)"
exit $FAILED
