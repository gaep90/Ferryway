#!/usr/bin/env bash
# B4: "single logical copy". The node writes the data snapshot (append-only); the central then
# writes, in the same repository, a metadata snapshot (manifest + definition) linked by the
# operation tag. Find, list, dump and restore both by tag; manifest counts versus restic's own
# numbers versus a restored tree; parent selection kept apart; definition not readable in the
# raw repository files; data snapshot without metadata snapshot detected.
source "$(dirname "$0")/lib.sh"; set +e; FAILED=0; trap cleanup EXIT; cleanup
PY_IMG=python:3.13-alpine
repo_up
R=b4; central_restic $R init -q
NODE=node-example; STACK=0190aaaa-0000-7000-8000-00000000b4b4
VA=$PFX-b4-app; VB=$PFX-b4-db; BD="$WORK/b4/srv/app-config"
vol_fill $VA 'mkdir -p docs/empty uploads; echo hello > docs/a.txt; ln docs/a.txt docs/hard.txt; ln -s a.txt docs/link;
  : > docs/zero; mkfifo docs/pipe; head -c 300000 /dev/urandom > uploads/u1; head -c 70000 /dev/urandom > uploads/u2'
vol_fill $VB 'head -c 1000000 /dev/urandom > pg.dat; mkdir wal; echo 1 > wal/0001'
mkdir -p "$BD"; echo "listen: 8080" > "$BD/app.yaml"
MOUNTS=("vol:$VA" "vol:$VB" "bind:$BD")
# stats <file of restic ls --json lines>: per top-level item under /data, as the central computes it
STATS_PY='import json,sys,collections
roots=json.loads(sys.argv[2]); out={r:collections.Counter() for r in roots}
for line in open(sys.argv[1]):
    n=json.loads(line)
    if n.get("struct_type")!="node": continue
    p=n["path"]; r=next((r for r in roots if p==r or p.startswith(r+"/")), None)
    if r is None: continue
    t=n["type"]
    if p==r and t=="dir": continue   # the mount point itself is not counted
    out[r][t+"_count"]+=1
    if t=="file": out[r]["file_bytes"]+=n.get("size",0)
print(json.dumps({r:dict(c) for r,c in out.items()}, sort_keys=True))'
ROOTS="[\"/data/volumes/$VA\",\"/data/volumes/$VB\",\"/data/binds$BD\"]"

backup_data() { # backup_data <op> -> data snapshot id
  local n=$PFX-b4-svc-$1
  svc_create $n $R DAC_READ_SEARCH "${MOUNTS[@]}" -- backup --json --host $NODE \
    --tag "fw-stack=$STACK,fw-op=$1,fw-kind=data,fw-node=$NODE" /data >/dev/null
  svc_start $n > $WORK/b4-$1.out 2>$WORK/b4-$1.err; svc_rm $n
  pyj $WORK/b4-$1.out 'print([x for x in L if x.get("message_type")=="summary"][0]["snapshot_id"])'
}
# write_meta <op> <data snapshot id>: what the central does after the node reports success
write_meta() {
  local op=$1 sid=$2
  central_restic $R ls --json "$sid" > $WORK/b4-ls-$op.json
  python3 -c "$STATS_PY" $WORK/b4-ls-$op.json "$ROOTS" > $WORK/b4-stats-$op.json
  python3 - "$op" "$sid" $WORK/b4-stats-$op.json $WORK/b4-$op.out "$NODE" "$STACK" "$VA" "$VB" "$BD" > $WORK/b4-manifest-$op.json <<'PY'
import json,sys
op,sid,statsf,outf,node,stack,va,vb,bd=sys.argv[1:]
st=json.load(open(statsf)); summ=[json.loads(l) for l in open(outf) if '"summary"' in l][0]
def item(kind,name,path):
    s=st[path]; return {"kind":kind,"name":name,"path_in_snapshot":path,"regular_files":s.get("file_count",0),
        "regular_file_bytes":s.get("file_bytes",0),"dirs":s.get("dir_count",0),"symlinks":s.get("symlink_count",0),
        "other_nodes":sum(v for k,v in s.items() if k.endswith("_count") and k not in ("file_count","dir_count","symlink_count"))}
print(json.dumps({"format":1,"ferryway_version":"0.0.0-example","restic_version":"0.20.0","stack_id":stack,
  "node_id":node,"operation_id":op,"created_at":summ["backup_end"],"data_snapshot_id":sid,
  "items":[item("volume",va,"/data/volumes/"+va),item("volume",vb,"/data/volumes/"+vb),item("bind",bd,"/data/binds"+bd)],
  "restic_summary":{k:summ[k] for k in ("total_files_processed","total_bytes_processed","data_added","data_added_packed")},
  "complete":True,"unreadable":[],"definition":{"source":"compose","sha256":"<hash>"}},indent=1))
PY
}
# write_meta_dir <op>: manifest.json + definition files as one snapshot of /ferryway. The tree is
# built in a tmpfs inside the central's restic container, never on a disk.
write_meta_dir() {
  local op=$1
  docker run --rm -i --name $PFX-b4-meta-$op --network $NET --read-only --tmpfs /ferryway --tmpfs /tmp \
    -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY="$(CENTRAL_REPO $R)" -e RESTIC_CACHE_DIR=/tmp/cache \
    --entrypoint sh $RESTIC_IMG -c '
      mkdir -p /ferryway/definition && cat > /ferryway/manifest.json
      printf "services:\n  app:\n    image: example.test/app:1\n" > /ferryway/definition/compose.yaml
      printf "APP_SECRET=marker-%s\n" "$1" > /ferryway/definition/.env
      echo "{\"containers\":[]}" > /ferryway/docker-description.json
      exec restic backup --json --host "$2" --tag "fw-stack=$3,fw-op=$1,fw-kind=meta" /ferryway' sh "$op" "$NODE" "$STACK" \
    < $WORK/b4-manifest-$op.json > $WORK/b4-meta-$op.out 2>&1
  pyj $WORK/b4-meta-$op.out 'print([x for x in L if x.get("message_type")=="summary"][0]["snapshot_id"])'
}

echo "== 1. node writes the data snapshot (append-only), central writes the metadata snapshot"
D1=$(backup_data op-1); echo "  data snapshot ${D1:0:8}"
write_meta op-1 "$D1"
M1=$(write_meta_dir op-1); echo "  meta snapshot ${M1:0:8}"
[ -n "$D1" ] && [ -n "$M1" ] && pass "both snapshots written in the same repository" || fail "missing snapshot"
central_restic $R snapshots --json > $WORK/b4-snaps.json
python3 -c 'import json,sys
for x in json.load(open(sys.argv[1])):
    print("  %s host=%s paths=%s tags=%s parent=%s" % (x["short_id"], x["hostname"], x["paths"], ",".join(x.get("tags",[])), (x.get("parent") or "-")[:8]))' $WORK/b4-snaps.json

echo "== 2. find both by the shared operation tag"
central_restic $R snapshots --json --tag fw-op=op-1 | python3 -c 'import json,sys; s=json.load(sys.stdin); print("  --tag fw-op=op-1 ->", sorted(t for x in s for t in x["tags"] if t.startswith("fw-kind")))'
[ "$(central_restic $R snapshots --json --tag fw-op=op-1 | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" = 2 ] && pass "fw-op tag returns data + meta" || fail "tag lookup"
central_restic $R find --tag fw-op=op-1 manifest.json 2>/dev/null | sed 's/^/  find: /' | mask | head -4
central_restic $R ls --tag fw-kind=meta,fw-op=op-1 latest 2>/dev/null | sed 's/^/  ls meta: /' | head -8
central_restic $R dump --tag fw-kind=meta,fw-op=op-1 latest /ferryway/manifest.json > $WORK/b4-dumped.json 2>/dev/null
cmp -s $WORK/b4-dumped.json $WORK/b4-manifest-op-1.json && pass "dump --tag ... latest /ferryway/manifest.json returns the manifest" || fail "dump"
for k in data meta; do
  docker run --rm --name $PFX-b4-rt-$k --network $NET -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY="$(CENTRAL_REPO $R)" \
    -e RESTIC_CACHE_DIR=/tmp/cache --tmpfs /t $RESTIC_IMG --no-lock restore latest --tag fw-kind=$k,fw-op=op-1 --target /t 2>&1 \
    | tail -1 | tee $WORK/b4-rt-$k.txt | sed "s/^/  restore latest --tag fw-kind=$k,fw-op=op-1: /"
done
grep -q 'Restored' $WORK/b4-rt-data.txt && grep -q 'Restored' $WORK/b4-rt-meta.txt && pass "restore latest --tag ... works for both snapshots" || fail "restore by tag"
echo "  manifest (op-1):"; mask < $WORK/b4-manifest-op-1.json | sed 's/^/    /'

echo "== 3. numbers: restic summary vs restic stats vs manifest (ls) vs restored tree"
central_restic $R stats --json --mode restore-size "$D1" > $WORK/b4-stats-rs.json 2>/dev/null
central_restic $R stats --json --mode files-by-contents "$D1" > $WORK/b4-stats-fc.json 2>/dev/null
echo "  summary:          $(pyj $WORK/b4-op-1.out 's=[x for x in L if x.get("message_type")=="summary"][0]; print("total_files_processed=%(total_files_processed)s total_bytes_processed=%(total_bytes_processed)s" % s)')"
echo "  stats restore-size:      $(cat $WORK/b4-stats-rs.json)"
echo "  stats files-by-contents: $(cat $WORK/b4-stats-fc.json)"
python3 -c 'import json,sys; m=json.load(open(sys.argv[1]))
print("  manifest (ls): regular files %d, bytes %d, dirs %d, symlinks %d, other %d" % tuple(sum(i[k] for i in m["items"]) for k in ("regular_files","regular_file_bytes","dirs","symlinks","other_nodes")))' $WORK/b4-manifest-op-1.json
# restore test (phase 3 shape): restore the data snapshot into a scratch volume and count
docker volume create $PFX-b4-restore >/dev/null
docker run --rm --name $PFX-b4-rst --network $NET -e RESTIC_PASSWORD=$TEST_PW -e RESTIC_REPOSITORY="$(NODE_REPO $R)" \
  -e RESTIC_CACHE_DIR=/tmp/cache -v $PFX-b4-restore:/target $RESTIC_IMG --no-lock restore "$D1" --target /target --verify 2>&1 | tail -2 | sed 's/^/  restore: /'
docker run --rm --name $PFX-b4-count -v $PFX-b4-restore:/target:ro $PY_IMG python3 -c '
import os,sys,json,stat
roots=json.loads(sys.argv[1]); res={}
for r in roots:
    c={"regular_files":0,"regular_file_bytes":0,"dirs":0,"symlinks":0,"other_nodes":0}
    base="/target"+r
    for dp,dn,fn in os.walk(base):
        for n in dn+fn:
            st=os.lstat(os.path.join(dp,n))
            if stat.S_ISREG(st.st_mode): c["regular_files"]+=1; c["regular_file_bytes"]+=st.st_size
            elif stat.S_ISDIR(st.st_mode): c["dirs"]+=1
            elif stat.S_ISLNK(st.st_mode): c["symlinks"]+=1
            else: c["other_nodes"]+=1
    if os.path.isfile(base): c["regular_files"]=1; c["regular_file_bytes"]=os.path.getsize(base)
    res[r]=c
print(json.dumps(res))' "$ROOTS" > $WORK/b4-restored.json
python3 - $WORK/b4-manifest-op-1.json $WORK/b4-restored.json <<'PY'
import json,sys
m=json.load(open(sys.argv[1])); r=json.load(open(sys.argv[2])); ok=True
for i in m["items"]:
    got=r[i["path_in_snapshot"]]
    same=all(got[k]==i[k] for k in ("regular_files","regular_file_bytes","dirs","symlinks","other_nodes"))
    print("  %-6s %-32s manifest files=%d bytes=%d | restored files=%d bytes=%d dirs(manifest/restored)=%d/%d %s" % (
        i["kind"], i["name"].rsplit("/",1)[-1], i["regular_files"], i["regular_file_bytes"], got["regular_files"], got["regular_file_bytes"],
        i["dirs"], got["dirs"], "same" if same else "DIFFERENT"))
    ok &= same
print("RESULT", ok)
PY
grep -q 'RESULT True' <(python3 - $WORK/b4-manifest-op-1.json $WORK/b4-restored.json <<'PY'
import json,sys
m=json.load(open(sys.argv[1])); r=json.load(open(sys.argv[2]))
print("RESULT", all(all(r[i["path_in_snapshot"]][k]==i[k] for k in ("regular_files","regular_file_bytes")) for i in m["items"]))
PY
) && pass "restore test: regular file count and bytes per item match the manifest" || fail "restore counts differ"

echo "== 4. parent selection keeps data and meta apart (same --host, different paths)"
echo change >> "$BD/app.yaml"
D2=$(backup_data op-2); write_meta op-2 "$D2"; M2=$(write_meta_dir op-2)
central_restic $R snapshots --json > $WORK/b4-snaps2.json
python3 - $WORK/b4-snaps2.json "$D1" "$M1" "$D2" "$M2" <<'PY' | tee $WORK/b4-parents.txt
import json,sys
s={x["id"]:x for x in json.load(open(sys.argv[1]))}; d1,m1,d2,m2=sys.argv[2:]
print("  data op-2 parent = %s (data op-1 %s)" % (s[d2].get("parent","")[:8], d1[:8]))
print("  meta op-2 parent = %s (meta op-1 %s)" % (s[m2].get("parent","")[:8], m1[:8]))
print("OK" if s[d2].get("parent")==d1 and s[m2].get("parent")==m1 else "BAD")
PY
grep -q '^OK' $WORK/b4-parents.txt && pass "data parent is the previous data snapshot, meta parent the previous meta" || fail "parents mixed"

echo "== 5. the definition is encrypted by restic: marker not readable in the raw repository files"
hits=$(docker run --rm --name $PFX-b4-grep -v $PFX-dest:/dest:ro $BB sh -c 'grep -r -l "marker-op-" /dest | wc -l')
[ "$hits" = 0 ] && pass "no raw repository file contains the .env marker" || fail "marker found in $hits files"

echo "== 6. data snapshot without metadata snapshot (central down between the two writes)"
D3=$(backup_data op-3)   # no write_meta: the central "crashed"
central_restic $R snapshots --json --tag fw-stack=$STACK > $WORK/b4-snaps3.json
python3 - $WORK/b4-snaps3.json <<'PY' | tee $WORK/b4-orphans.txt
import json,sys,collections
ops=collections.defaultdict(set)
for x in json.load(open(sys.argv[1])):
    t=dict(s.split("=",1) for s in x.get("tags",[]) if "=" in s); ops[t["fw-op"]].add(t["fw-kind"])
print("  kinds per operation:", {k:sorted(v) for k,v in sorted(ops.items())})
print("ORPHANS", sorted(k for k,v in ops.items() if v=={"data"}))
PY
grep -q "ORPHANS \['op-3'\]" $WORK/b4-orphans.txt && pass "a data snapshot with no meta sibling is found from tags alone" || fail "orphan detection"
write_meta op-3 "$D3"; M3=$(write_meta_dir op-3)
[ -n "$M3" ] && pass "the central can write the metadata snapshot later (after a restart)" || fail "late meta"
exit $FAILED
