# A clean system with systemd, in which the package is installed and removed: see run.sh.
ARG IMAGE=debian:13
FROM ${IMAGE}
# The images forbid packages to start services (policy-rc.d), and that is what is to be seen here.
RUN export DEBIAN_FRONTEND=noninteractive \
 && apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends \
      dbus iproute2 iputils-ping openssh-client procps python3 sudo systemd systemd-sysv tzdata >/dev/null \
 && rm -f /usr/sbin/policy-rc.d
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
