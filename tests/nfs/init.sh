#!/bin/sh
# First process of the emulated machine: the exports of /etc/exports, NFS 3 and 4.
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
mount -t proc proc /proc; mount -t sysfs sys /sys; mount -t tmpfs run /run; mount -t tmpfs t /tmp
for m in virtio_net nfsd; do modprobe $m; done
ip link set lo up; ip link set eth0 up; ip addr add 10.0.2.15/24 dev eth0; ip route add default via 10.0.2.2
echo "10.0.2.2 gw" >> /etc/hosts; : > /etc/resolv.conf
for d in open secure squash ro other denied; do mkdir -p /srv/$d; chmod 700 /srv/$d; done
chown 10001:10001 /srv/open /srv/secure /srv/ro; chown 1024:100 /srv/squash; chown 1500:1500 /srv/other
mount -t nfsd nfsd /proc/fs/nfsd; mkdir -p /run/rpcbind /var/lib/nfs/v4recovery; rpcbind -w
mount -t rpc_pipefs rpc /var/lib/nfs/rpc_pipefs 2>/dev/null
echo 10 > /proc/fs/nfsd/nfsv4gracetime
exportfs -ra; rpc.nfsd -V 3 -V 4 4; rpc.mountd -p 20048
echo NFS-READY
while sleep 60; do :; done
