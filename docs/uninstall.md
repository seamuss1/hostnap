# Uninstall

Wake the host first. Without hostnap nobody wakes it any more, and nobody starts guests again that
hostnap has shut down.

```sh
hostnap wake --wait
```

## The package

```sh
sudo apt remove hostnap
```

If the host is off at this moment, the removal asks before it goes on. The configuration, the secrets
and the records stay, so you can come back. To delete them as well:

```sh
sudo apt purge hostnap
```

## Installed with the script

In the folder that you installed from:

```sh
sudo packaging/install.sh --uninstall
```

It says how to delete the configuration too.

## Without hostnap on the Proxmox side

Nothing was installed there. Take the user away again, in a root shell of a Proxmox machine:

```text
pveum user token remove hostnap@pve controller
pveum user delete hostnap@pve
pveum role delete HostnapRead
pveum role delete HostnapNode
pveum role delete HostnapGuest
```

If you used backups by Proxmox, there are two roles more: `pveum role delete HostnapBackup` and
`pveum role delete HostnapStore`.

Also think of:

- the user for hostnap on the management controller,
- its key in `authorized_keys` and its line in `/etc/sudoers.d` on the machines with backup jobs,
- the backup schedules and timers that you had switched off,
- programs that pointed at a wake front: they need the real address again,
- the claim interface and `/etc/sysctl.d/60-hostnap-answer.conf`, if hostnap answered for the
  addresses of sleeping machines.

## Only for a while

You do not have to remove hostnap to be rid of it for some time:

| Command | What it does |
| --- | --- |
| `hostnap pause --until-resumed` | The host stays on, and hostnap reminds you once a day. |
| `hostnap disarm` | hostnap only watches. It still wakes the host and still makes backups. |
| `sudo systemctl disable --now hostnapd` | Nothing at all happens. Nothing wakes the host either. |
