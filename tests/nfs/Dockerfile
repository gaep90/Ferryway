# A real Linux NFS server for ./dev nfs-test: Debian's kernel server in an emulated machine, so it
# needs no privilege and no module of the host. Slow, but the real thing.
FROM debian:trixie-slim AS guest
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      nfs-kernel-server rpcbind iproute2 kmod netbase linux-image-amd64 initramfs-tools >/dev/null 2>&1 \
 && rm -rf /var/cache/apt /var/lib/apt/lists/*
COPY exports /etc/exports
COPY init.sh /init.sh
RUN chmod 0755 /init.sh && mkdir -p /srv

FROM debian:trixie-slim
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends qemu-system-x86 e2fsprogs >/dev/null
COPY --from=guest / /guest
RUN mv /guest/boot/vmlinuz-* /vmlinuz && mv /guest/boot/initrd.img-* /initrd \
 && mkdir -p /guest/proc /guest/sys /guest/run /guest/dev /guest/tmp \
 && mke2fs -q -t ext4 -d /guest /root.img 3G && rm -rf /guest
CMD ["qemu-system-x86_64", "-accel", "tcg", "-m", "450", "-smp", "1", "-nographic", "-no-reboot", \
     "-kernel", "/vmlinuz", "-initrd", "/initrd", \
     "-append", "console=ttyS0 quiet root=/dev/vda rw init=/init.sh panic=-1 net.ifnames=0", \
     "-drive", "file=/root.img,format=raw,if=virtio,snapshot=on", \
     "-netdev", "user,id=n,hostfwd=tcp::2049-:2049,hostfwd=tcp::20048-:20048,hostfwd=tcp::111-:111", \
     "-device", "virtio-net-pci,netdev=n"]
