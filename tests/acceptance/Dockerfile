# The machines of the acceptance test: see README.md.
ARG IMAGE=debian:13

# A clean Debian with systemd. Debian installs iproute2 everywhere, only its container image lacks it.
# The image forbids packages to start services (policy-rc.d) and throws away what apt has loaded.
# The journal survives a power cut, and the messages of the real kernel below do not belong into it.
FROM ${IMAGE} AS machine
RUN export DEBIAN_FRONTEND=noninteractive \
 && rm -f /usr/sbin/policy-rc.d /etc/apt/apt.conf.d/docker-clean \
 && apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends dbus iproute2 sudo systemd systemd-sysv >/dev/null \
 && mkdir -p /var/log/journal /etc/systemd/journald.conf.d \
 && printf '[Journal]\nReadKMsg=no\n' > /etc/systemd/journald.conf.d/lab.conf
# Its fixed address in the network of the lab. There is no way out of that network.
COPY lab-network.service /etc/systemd/system/
RUN systemctl enable --quiet lab-network.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]

# Where hostnap is going to be installed. Its package lies there, and what it depends on is in the
# cache of apt, because the lab has no internet. Nothing of hostnap is installed yet.
FROM machine AS controller
COPY hostnap.deb /root/hostnap.deb
RUN apt-get install -y -qq --download-only /root/hostnap.deb >/dev/null

# Another computer in the house: it takes backups over SSH, and a person sits in front of it.
FROM machine AS desk
RUN DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      curl iputils-ping openssh-server >/dev/null \
 && useradd --create-home --shell /bin/sh jobs \
 && install -d -m 0700 -o jobs -g jobs /home/jobs/.ssh \
 && echo 'jobs ALL=(root) NOPASSWD: /usr/bin/systemd-run, /usr/bin/systemctl' > /etc/sudoers.d/hostnap
COPY desk/save-photos desk/check-photos desk/save-database /usr/local/bin/
COPY desk/save-database.service /etc/systemd/system/
RUN chmod 0755 /usr/local/bin/*

# The simulated machines, from the package as well, so that nothing comes from the source.
FROM ${IMAGE} AS cluster
COPY hostnap.deb /root/hostnap.deb
RUN export DEBIAN_FRONTEND=noninteractive \
 && apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends iproute2 openssl /root/hostnap.deb >/dev/null
COPY cluster.py /lab/
ENV PYTHONPATH=/usr/share/hostnap PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["python3", "/lab/cluster.py"]
