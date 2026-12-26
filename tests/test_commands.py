"""Entrypoint checks with no real credentials or listeners."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
import sys
import unittest
from unittest.mock import patch

from hse_api import __main__ as cli


class Commands(unittest.TestCase):
    def invoke(self, *args, **env):
        with patch.object(sys, 'argv', ['hse_api', *args]), patch.dict(os.environ, env, clear=True), \
                patch.object(cli, 'load_dotenv') as dotenv, patch.object(cli.web, 'run_app') as serve, \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as output:
            result = cli.main()
        return result, output.getvalue(), serve, dotenv

    def test_key_does_not_read_environment_or_listen(self):
        with patch.object(cli.secrets, 'token_urlsafe', return_value='sample-key'):
            result, output, serve, dotenv = self.invoke('key')
        self.assertEqual((result, output), (0, 'sample-key\n'))
        serve.assert_not_called()
        dotenv.assert_not_called()

    def test_defaults_bind_only_to_loopback(self):
        with patch.object(cli.Credentials, 'configured', return_value='fixture'), \
                patch.object(cli, 'create_app', return_value='app') as factory:
            result, output, serve, dotenv = self.invoke('serve', '--env-file', 'dummy', HSE_API_TOKEN='test-token')
        self.assertEqual((result, output), (0, ''))
        dotenv.assert_called_once_with(cli.Path('dummy'), interpolate=False)
        factory.assert_called_once_with('fixture', 'test-token', ttl=1800)
        serve.assert_called_once_with('app', host='127.0.0.1', port=8083, access_log=None)

    def test_invalid_settings_are_command_errors(self):
        for env in ({'HSE_API_PORT': '0'}, {'HSE_API_PORT': '65536'}, {'HSE_API_TTL': 'tomorrow'}, {}):
            with self.subTest(env=env), self.assertRaises(SystemExit) as caught:
                self.invoke('serve', **env)
            self.assertEqual(caught.exception.code, 2)
