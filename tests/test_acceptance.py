"""Two parts of the acceptance test that it cannot check itself: whether it tests the package that it was
given, and whether its search for secrets would find one. They need no Docker.
"""
from __future__ import annotations

import base64
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / 'acceptance'))

import runner
from scenarios import leaks
from setting_up import forms


class TheImages(unittest.TestCase):
    def test_a_run_never_starts_the_package_of_another_one_at_the_same_time(self) -> None:
        docker: dict[str, str] = {}         # tag -> what is in it; a later build may take a tag over

        def build(*words: str) -> str:
            docker[words[words.index('--tag') + 1]] = Path(words[-1], 'hostnap.deb').read_text()
            return ''

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(runner, 'docker_must', build), \
                redirect_stdout(StringIO()):
            mine, theirs = Path(folder, 'mine.deb'), Path(folder, 'theirs.deb')
            mine.write_text('mine')
            theirs.write_text('theirs')
            images = [runner.build(debian, mine, 'aaaaaa') for debian in ('12', '13')]
            runner.build('12', theirs, 'bbbbbb')
        for one in images:
            self.assertEqual({docker[tag] for tag in vars(one).values()}, {'mine'})
        self.assertEqual(len(docker), 9)


class TheSearchForSecrets(unittest.TestCase):
    def setUp(self) -> None:
        self.secrets = dict.fromkeys(forms('horse battery', 'root'), 'the password of the BMC')

    def test_it_finds_a_password_as_it_is(self) -> None:
        self.assertEqual(leaks(self.secrets, {'the journal': 'refused: horse battery'}),
                         ['the password of the BMC in the journal'])

    def test_it_finds_the_login_that_a_program_makes_of_it(self) -> None:
        login = base64.b64encode(b'root:horse battery').decode()
        self.assertEqual(leaks(self.secrets, {'the journal': f'sent Authorization: Basic {login}'}),
                         ['the password of the BMC in the journal'])

    def test_it_is_content_with_everything_else(self) -> None:
        self.assertEqual(leaks(self.secrets, {'the journal': 'the BMC refused the login of root'}), [])


if __name__ == '__main__':
    unittest.main()
