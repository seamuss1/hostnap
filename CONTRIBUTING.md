# Contributing

You do not have to write code to help.

## Without code

- Run the drill on your hardware and [tell us how it went](docs/hardware.md), also if it failed.
- Say where the manual lost you. A sentence that you had to read twice is a mistake of ours.
- Report bugs with the form. `hostnap support-bundle` collects what we need, without your names,
  addresses and secrets.

Questions and ideas are welcome as issues too. Please look first whether there is one already.

## With code

For anything larger than a small repair, open an issue first, so that nobody works for nothing. The
[questions and answers](docs/faq.md) say what hostnap does not want to be.

You need Docker, and no Proxmox. The tests run against simulated machines:

```sh
docker build -f tests/dev.Dockerfile -t hostnap-dev .
docker run --rm -v "$PWD:/repo:ro" hostnap-dev python -m unittest tests.test_engine
docker run --rm -v "$PWD:/repo:ro" hostnap-dev sh -c "python -m unittest tests/test_*.py"
docker run --rm -v "$PWD:/repo:ro" hostnap-dev sh -c "ruff check --no-cache . && mypy --cache-dir=/tmp/m"
```

The second line runs one file, the third all of them. That takes some minutes. To run them on Python
3.11 as well, build a second image with `--build-arg PYTHON=3.11`.

By default the power is cut at a sample of all moments. If you change the engine, the claims, the backup
window or the store, try every one of them, with one process for each processor:

```sh
docker run --rm --shm-size=1g -v "$PWD:/repo:ro" hostnap-dev sh tests/all_cuts.sh
```

That takes two or three hours with 16 processors. A failure names its case and the variable that repeats
it alone. GitHub does the same once a week.

Three more kinds of tests need Docker and some patience, and run for every pull request:

- [tests/acceptance](tests/acceptance/README.md) installs the package on clean systems and lets nights,
  backups and power cuts happen, with simulated Proxmox machines.
- [tests/contract](tests/contract/README.md) asks a real systemd, a real SSH server and a real terminal
  whether they still behave as hostnap and its simulator believe.
- `packaging/test/run.sh` installs, upgrades and removes the package and the script.

[How hostnap is built](docs/DESIGN.md) is the contract between the parts. If your change needs another
rule there, change it in the same pull request and say why.

## What we look at

- The promises hold. Nothing may force a guest or the host off, or change something outside before
  the intention is saved. Every rule that protects somebody has a test that fails without it.
- A crash at any line is harmless. The simulator can cut the power at every step.
- Python 3.11, standard library only. No package from elsewhere at run time.
- Only the parts named in the design touch the outside: network, files, processes, clock.
- Messages are for tired people at night. Short sentences, everyday words, what to do next. No jokes
  in an error.
- Examples belong to nobody: addresses from 192.0.2.0/24 or 198.51.100.0/24, network cards that begin
  with 00:00:5E:00:53, invented names such as titan.
- No secret anywhere: not in arguments, logs, events or test data.

## The manual

Change it together with the code. `tests/test_docs.py` looks whether the commands exist, the
configurations load, the links work, and the answers of the HTTP interface are real.

- `docs/configuration.md` is made from `src/hostnap/config.py`:
  `PYTHONPATH=src python3 docs/generate_configuration.py`
- The output in the README comes from `python -m tests.test_docs`.
- Copy what a command prints from a real run. The simulator is enough: `hostnap simulate --serve`.

## Licence

Your contribution is under the same licence as hostnap, [Apache-2.0](LICENSE). Bring only what you may
give: your own work, or code whose licence allows it. Some similar projects are under the GPL, so please
copy nothing from them.

And be kind: [how we treat each other](CODE_OF_CONDUCT.md).
