# A machine with a real systemd and a real SSH server, and all that the controller needs: see run.sh.
ARG IMAGE=debian:13
FROM ${IMAGE}
RUN export DEBIAN_FRONTEND=noninteractive \
 && apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends \
      dbus openssh-client openssh-server procps python3 sudo systemd systemd-sysv tzdata >/dev/null \
 && rm -rf /etc/ssh/ssh_host_* /var/lib/apt/lists/* \
 && useradd --create-home --shell /bin/bash backup1 \
 && echo 'backup1 ALL=(root) NOPASSWD: /usr/bin/systemd-run, /usr/bin/systemctl' > /etc/sudoers.d/backup1
# A container shows the boot id of the kernel that it shares. A machine has a new one after each start,
# so this gets one as well. The SSH key of the machine is also made at the start, not in the image.
RUN printf '%s\n' '#!/bin/sh' 'set -e' \
      'cat /proc/sys/kernel/random/uuid > /var/lib/boot-id' \
      'mount --bind /var/lib/boot-id /proc/sys/kernel/random/boot_id' \
      'ssh-keygen -q -A' \
      'exec /sbin/init' > /usr/local/sbin/start \
 && chmod 0755 /usr/local/sbin/start
STOPSIGNAL SIGRTMIN+3
CMD ["/usr/local/sbin/start"]
