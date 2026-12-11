#!/usr/bin/env bash
# K11: Portainer over HTTPS (Q5). Usage: k11-portainer-https.sh <portainer version>
# Portainer CE on the private fw-s4-net (port 9443, its generated self-signed certificate), probed
# from the central's runtime image; then restart, recreate on the same data volume, and a run with a
# certificate from an invented CA (--sslcert/--sslkey). Nothing is published on the host.
PFX=fw-s4; source "$(dirname "$0")/lib.sh"; FAILED=0; trap 'rm -f "$HERE"/out/k11-*-cert.pem "$HERE"/out/k11-*-pin.pem "$HERE"/out/k11-*-fp.txt; cleanup' EXIT; cleanup
V=${1:?version}; P=$PFX-k11-portainer; O=$HERE/out/k11-$V; OSSL=alpine/openssl:3.5.4
start() { docker run -d --name $P --network $PFX-net -v $P-data:/data "$@" portainer/portainer-ce:$V "${ARGS[@]}" >/dev/null; }
rm -f "$O-pin.pem" "$O-fp.txt"; net; ARGS=(); start
SETUP_TOKEN=$(setup_token $P) pyrun "$HERE/k11_portainer_https.py" init $P "$O" || FAILED=1
echo "== first start"; pyrun "$HERE/k11_portainer_https.py" probe $P "$O" || FAILED=1
docker run --rm --name $PFX-k11-ossl -v "$HERE/out:/o:ro" $OSSL x509 -in /o/k11-$V-cert.pem -noout -text \
  | grep -E "Signature Algorithm|Issuer:|Subject:|Not (Before|After)|Public Key Algorithm|Public-Key|CA:|X509v3 (Basic|Key Usage|Extended|Subject Alt)|DNS:|IP Address:|Digital|TLS Web" \
  | sort -u | sed 's/^ */  openssl: /'
docker run --rm --name $PFX-k11-ls -v $P-data:/data:ro $BB sh -c 'ls /data/certs 2>/dev/null | sed "s/^/  in \/data\/certs: /"'
echo "== after docker restart"; docker restart $P >/dev/null; pyrun "$HERE/k11_portainer_https.py" probe $P "$O" || FAILED=1
echo "== after recreate on the same data volume"; docker rm -f $P >/dev/null; start; pyrun "$HERE/k11_portainer_https.py" probe $P "$O" || FAILED=1
echo "== with a certificate from an invented CA (SAN = container name)"
docker rm -f $P >/dev/null; mkdir -p "$WORK/certs"
docker run --rm --name $PFX-k11-gen -u "$(id -u):$(id -g)" -v "$WORK/certs:/c" --entrypoint sh $OSSL -c "
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 -subj /CN=fw-s4-test-ca \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign -keyout /c/ca.key -out /c/ca.pem 2>/dev/null
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=$P -keyout /c/leaf.key -out /c/leaf.csr 2>/dev/null
  printf 'subjectAltName=DNS:$P\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\n' > /c/ext
  openssl x509 -req -in /c/leaf.csr -CA /c/ca.pem -CAkey /c/ca.key -CAcreateserial -days 1 -extfile /c/ext -out /c/leaf.pem 2>/dev/null
  chmod 0644 /c/*"
ARGS=(--sslcert /certs/leaf.pem --sslkey /certs/leaf.key); start -v "$WORK/certs:/certs:ro"
docker run --rm --name $PFX-k11-ca -v "$WORK/certs:/c:ro" -v "$HERE/out:/o" $BB cp /c/ca.pem /o/k11-$V-ca-cert.pem
CA_FILE=$HERE/out/k11-$V-ca-cert.pem pyrun "$HERE/k11_portainer_https.py" probe $P "$O" || FAILED=1
rm -f "$HERE/out/k11-$V-ca-cert.pem"
exit $FAILED
