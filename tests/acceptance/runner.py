"""Builds the images, runs the labs side by side and says how it went. Started by run.sh."""
from __future__ import annotations

import argparse
import concurrent.futures
import secrets
import shutil
import signal
import sys
import tempfile
import time
import traceback
from pathlib import Path

import labs
from labs import HERE, LABEL, Failed, Images, Interrupted, Lab, docker_must, remove_all, tidy
from scenarios import LABS, Plan, verdict

DEBIAN = ('12', '13')


def main(argv: list[str]) -> int:
    chosen = _choices(argv)
    if chosen.list:
        print('\n'.join(f'{name:<19}{plan.shows}' for name, plan in LABS.items()))
        return 0
    if chosen.clean:
        remove_all(LABEL)
        return 0
    package = Path(chosen.package)
    if not package.is_file():
        print(f'There is no package {package}. Build one with packaging/build-deb.sh.', file=sys.stderr)
        return 2
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    began, run_id = time.monotonic(), secrets.token_hex(3)
    logs = Path(tempfile.mkdtemp(prefix='hostnap-acceptance-'))
    try:
        with tidy(run_id):
            images = {debian: build(debian, package, run_id) for debian in chosen.debian or DEBIAN}
            results = run_all(images, chosen.only or list(LABS), run_id, logs)
    except KeyboardInterrupt:
        print('\nStopped. Containers, networks and images are removed.', file=sys.stderr)
        return 130
    except Failed as problem:
        print(f'FAILED: {problem}', file=sys.stderr)
        return 1
    print(f'\nAfter {(time.monotonic() - began) / 60:.1f} minutes:')
    for title, wrong, seconds in results:
        print(f'  {"FAILED" if wrong else "passed"}  {title:<28}{seconds / 60:5.1f} min  {wrong}'.rstrip())
    if any(wrong for _, wrong, _ in results):
        print(f'The logs are in {logs}')
        return 1
    shutil.rmtree(logs, ignore_errors=True)
    return 0


def _choices(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='tests/acceptance/run.sh', description='The proof that a clean '
                                     'installation of hostnap works.')
    parser.add_argument('package', nargs='?', default='', metavar='FILE.deb')
    parser.add_argument('debian', nargs='*', help=f'versions of Debian (default: {" ".join(DEBIAN)})')
    parser.add_argument('--only', action='append', choices=tuple(LABS), metavar='LAB', help='only this lab')
    parser.add_argument('--list', action='store_true', help='list the labs')
    parser.add_argument('--clean', action='store_true', help='remove what all runs have left behind')
    return parser.parse_args(argv)


def build(debian: str, package: Path, run_id: str) -> Images:
    """The images of one version. Their names belong to this run alone: another one at the same time may
    test another package. Docker keeps what it has built in its cache, so the next run is still faster."""
    print(f'Building the machines with Debian {debian} ...', flush=True)
    with tempfile.TemporaryDirectory(prefix='hostnap-acceptance-') as folder:
        context = Path(folder)
        shutil.copy(package, context / 'hostnap.deb')
        for name in ('Dockerfile', 'lab-network.service', 'cluster.py'):
            shutil.copy(HERE / name, context / name)
        shutil.copytree(HERE / 'desk', context / 'desk')
        tags = {}
        for target in ('controller', 'cluster', 'desk'):
            tags[target] = f'{LABEL}-{target}:debian-{debian}-{run_id}'
            docker_must('build', '--quiet', '--build-arg', f'IMAGE=debian:{debian}', '--target', target,
                        '--label', f'{LABEL}={run_id}', '--tag', tags[target], str(context))
    return Images(**tags)


Result = tuple[str, str, float]


def run_all(images: dict[str, Images], names: list[str], run_id: str, logs: Path) -> list[Result]:
    todo = [(Lab(name, run_id, debian, made, logs, cluster_options=LABS[name].cluster_options), LABS[name])
            for debian, made in images.items() for name in names]
    pool = concurrent.futures.ThreadPoolExecutor(len(todo))
    running = [pool.submit(run_lab, lab, plan) for lab, plan in todo]
    try:
        # With a time limit, because Windows delivers Ctrl-C only between two waits.
        while concurrent.futures.wait(running, timeout=1).not_done:
            pass
        return [one.result() for one in running]
    except BaseException:
        labs.stopping.set()
        remove_all(f'{LABEL}={run_id}')     # ends every wait inside a container
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def run_lab(lab: Lab, plan: Plan) -> Result:
    began, problem = time.monotonic(), ''
    try:
        lab.start()
        plan.run(lab)
        verdict(lab)
        lab.say('PASSED')
    except Interrupted:
        return lab.title, 'stopped', time.monotonic() - began
    except Exception as error:
        if labs.stopping.is_set():
            return lab.title, 'stopped', time.monotonic() - began
        problem = str(error).splitlines()[0][:200] if str(error) else type(error).__name__
        lab.say(f'FAILED: {error}' if isinstance(error, Failed) else traceback.format_exc())
        lab.keep_logs()
    lab.remove()
    return lab.title, problem, time.monotonic() - began


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
