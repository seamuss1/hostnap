# shellcheck shell=sh
# Shared by debian/preinst, which gets it when the package is built, and install.sh.
#
# A database only ever moves on to newer formats. An older hostnapd refuses one that is ahead of it,
# so it must not take the place of a version that works: while the host sleeps, nobody would wake it.

# Prints the format of the database here, or nothing if there is none that can be read. It looks as
# the user of the service, because a file that root made beside the database could shut the service out.
saved_format() {      # the Python to use
    runuser -u hostnap -- "$1" -I -c '
import pathlib, sqlite3, tomllib
try:
    settings = tomllib.loads(pathlib.Path("/etc/hostnap/hostnap.toml").read_text("utf-8"))
    folder = settings["controller"]["state_dir"]
except (OSError, ValueError, KeyError):
    folder = "/var/lib/hostnap"
database = pathlib.Path(folder, "hostnap.sqlite3")
if database.exists():
    link = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=20)
    print(link.execute("PRAGMA user_version").fetchone()[0])' 2> /dev/null || true
}

stop_if_database_is_newer() {     # the Python to use, the newest format that the version to install can read
    found=$(saved_format "$1")
    if [ "${found:-0}" -gt "$2" ]; then
        {
            echo 'hostnap: The records on this machine were written by a newer version of hostnap, and this'
            echo 'hostnap: one cannot read them. Nothing was changed. Install the newer version instead.'
            echo 'hostnap: To start afresh with this one, wake the host, run "sudo systemctl stop hostnapd",'
            echo 'hostnap: move the folder with the records away (/var/lib/hostnap, or your state_dir) and try again.'
        } >&2
        exit 1
    fi
}
