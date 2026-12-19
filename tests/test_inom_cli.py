"""Offline behavioral tests for INOM's command line and API client."""

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib import error, request
from zoneinfo import ZoneInfoNotFoundError

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None

from inom_cli import __version__
from inom_cli.cli import dates, entries, execute, has_ticket_id, main, parser, resolve_catalog

from inom_cli.api import (AuthenticationError, InomClient, InomError, MAX_RESPONSE_BYTES,
                          _auth_error, _failed, _default_cache_path, _NoRedirectHandler, parse_json, redact)

from inom_cli.plates import normalize_other_plate, normalize_plate, parse_plate


class PlateTests(unittest.TestCase):
    def test_normalizes_foreign_plate_without_transliteration(self):
        self.assertEqual(normalize_other_plate(' de - 123- ab '), 'DE123AB')

    def test_normalizes_case_spacing_and_latin_lookalikes(self):
        self.assertEqual(normalize_plate(' a 123 bc-77 '), 'А123ВС77')
        self.assertEqual(normalize_plate('а123бв77'), 'А123БВ77')

    def test_parses_standard_plate_and_preserves_digits(self):
        self.assertEqual(parse_plate('А001ВС77'), {
            'seriaFirst': 'А', 'transport_number': '001',
            'seriaSecond': 'ВС', 'region': '77',
        })
        self.assertEqual(parse_plate('А001ВС777')['region'], '777')
        self.assertEqual(parse_plate('А123ВС77'), {
            'seriaFirst': 'А', 'transport_number': '123',
            'seriaSecond': 'ВС', 'region': '77',
        })
        self.assertEqual(parse_plate('A 001 BC 777'), {
            'seriaFirst': 'А', 'transport_number': '001',
            'seriaSecond': 'ВС', 'region': '777',
        })

    def test_other_formats_do_not_get_misparsed(self):
        for plate in ('А123ВС7', 'А123ВС7777', 'А12ВС77', '1234АВ77',
                      'А123БВ77', 'А123ВС77!', 'А123ВС77 extra', '', None):
            with self.subTest(plate=plate):
                self.assertIsNone(parse_plate(plate))


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        env = patch.dict(os.environ, {'HOME': str(self.home)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.cache = self.home / 'cache' / 'session.json'
        self.client = InomClient('9123456789', pass_entry='inom/account', cache_path=self.cache)

    def write_config(self, path, **settings):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(settings), encoding='utf-8')
        path.chmod(0o600)
        return path

    def test_config_paths_and_cli_override(self):
        self.write_config(self.home / '.config/inom/config.json', pass_entry='example/+79001234567')
        self.assertEqual(InomClient().login, '9001234567')
        os.environ['XDG_CONFIG_HOME'] = str(self.home / 'xdg')
        self.write_config(self.home / 'xdg/inom/config.json', login='9111111111')
        self.assertEqual(InomClient().login, '9111111111')
        os.environ['INOM_CONFIG'] = str(self.write_config(self.home / 'env.json', login='9222222222'))
        self.assertEqual(InomClient().login, '9222222222')
        config = self.write_config(self.home / 'cli.json', login='9333333333', cache_path=str(self.cache))
        with contextlib.redirect_stdout(io.StringIO()) as out, patch('inom_cli.api.subprocess.run') as run, \
                patch.object(InomClient, '_post') as post:
            self.assertEqual(main(['--config', str(config), 'auth', 'status', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['login'], '9333333333')
            run.assert_not_called()
            post.assert_not_called()

    def test_explicit_parameters_override_environment_then_config(self):
        config = self.write_config(self.home / 'config.json', login='9001234567', pass_entry='file/account',
                                   endpoint='https://example.invalid/api', cache_path=str(self.cache))
        client = InomClient(config_path=config)
        self.assertEqual((client.login, client.pass_entry), ('9001234567', 'file/account'))
        self.assertEqual((client.endpoint, client.cache_path), ('https://example.invalid/api', self.cache))
        os.environ.update(INOM_LOGIN='9111111111', INOM_PASS_ENTRY='env/account')
        client = InomClient(config_path=config)
        self.assertEqual((client.login, client.pass_entry), ('9111111111', 'env/account'))
        client = InomClient('9222222222', pass_entry='explicit/account', config_path=config)
        self.assertEqual((client.login, client.pass_entry), ('9222222222', 'explicit/account'))

    def test_config_rejects_insecure_mode_symlink_and_other_owner(self):
        config = self.write_config(self.home / 'config.json', login='9001234567')
        config.chmod(0o644)
        with self.assertRaisesRegex(InomError, 'chmod 600'):
            InomClient(config_path=config)
        config.chmod(0o600)
        link = self.home / 'link.json'
        link.symlink_to(config)
        with self.assertRaisesRegex(InomError, 'chmod 600'):
            InomClient(config_path=link)
        with patch('inom_cli.api.os.getuid', return_value=os.getuid() + 1):
            with self.assertRaisesRegex(InomError, 'chmod 600'):
                InomClient(config_path=config)

    def test_explicit_missing_or_invalid_config_does_not_fall_back_to_env(self):
        os.environ['INOM_LOGIN'] = '9001234567'
        config = self.home / 'custom.json'
        with self.assertRaises(InomError):
            InomClient(config_path=config)
        self.write_config(config)
        for contents in ('{', '[]', '{"login": 123}'):
            with self.subTest(contents=contents):
                config.write_text(contents, encoding='utf-8')
                with self.assertRaises(InomError):
                    InomClient(config_path=config)

    def test_unconfigured_login_and_missing_password_fail_before_network(self):
        with patch('inom_cli.api.subprocess.run') as run, patch.object(InomClient, '_post') as post:
            for entry in (None, 'example/123'):
                with self.subTest(entry=entry), self.assertRaisesRegex(InomError, 'INOM_LOGIN'):
                    InomClient(pass_entry=entry)
            client = InomClient('9001234567', cache_path=self.cache)
            with self.assertRaisesRegex(InomError, 'INOM_PASSWORD'):
                client.authenticate()
            run.assert_not_called()
            post.assert_not_called()

    def test_environment_password_skips_pass_and_is_not_cached_or_printed(self):
        os.environ['INOM_PASSWORD'] = 'env-password'
        client = InomClient('9001234567', pass_entry='example/account', cache_path=self.cache)
        with patch('inom_cli.api.subprocess.run') as run, patch.object(client, '_post', side_effect=[
            {'success': True, 'token': 'secret-token', 'account_id': 10001},
            {'data': 'echo env-password'},
        ]) as post:
            result = client.request('Example')
            self.assertEqual(post.call_args_list[0].args[0]['password'], 'env-password')
            run.assert_not_called()
        self.assertNotIn('env-password', self.cache.read_text())
        self.assertNotIn('env-password', json.dumps(result))
        self.assertEqual(InomClient('9001234567', password='explicit')._password(), 'explicit')

    def test_authentication_uses_pass_first_line_and_private_cache(self):
        with patch('inom_cli.api.subprocess.run') as run, patch.object(self.client, '_post', return_value={'success': True, 'token': 'secret-token', 'account_id': 123}) as post:
            run.return_value.stdout = 'password-value\nother: metadata\n'
            self.assertEqual(self.client.authenticate()['token'], 'secret-token')
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ['pass', 'show', '--', 'inom/account'])
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            post.assert_called_once_with({'action': 'GetTokenNew', 'login': '9123456789', 'password': 'password-value'})
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cache.parent.stat().st_mode & 0o777, 0o700)
        other = InomClient('9123456789', pass_entry='inom/account', cache_path=self.cache)
        with patch.object(other, '_post') as post, patch('inom_cli.api.subprocess.run') as run:
            self.assertEqual(other.authenticate()['token'], 'secret-token')
            post.assert_not_called()
            run.assert_not_called()

    def test_cache_rejects_mismatched_identity_insecure_mode_and_symlink(self):
        self.client._write_cache({'token': 'cached-token', 'account_id': 123})
        self.assertFalse(InomClient('9123456788', pass_entry='inom/account', cache_path=self.cache).status()['cached'])
        self.assertFalse(InomClient('9123456789', pass_entry='other', cache_path=self.cache).status()['cached'])
        os.chmod(self.cache, 0o644)
        self.assertFalse(self.client.status()['cached'])
        os.chmod(self.cache, 0o600)
        link = self.cache.parent / 'link.json'
        link.symlink_to(self.cache)
        self.assertFalse(InomClient('9123456789', pass_entry='inom/account', cache_path=link).status()['cached'])

    def test_rejected_token_is_refreshed_once_and_request_replayed(self):
        self.client._write_cache({'token': 'old-token', 'account_id': 123})
        self.client.password = 'password-value'
        with patch.object(self.client, '_post', side_effect=[
            {'error': 'token expired'}, {'success': True, 'token': 'new-token', 'account_id': 123}, {'success': True, 'data': [1]},
        ]) as post:
            self.assertEqual(self.client.request('Example', plate='A123BC77'), {'success': True, 'data': [1]})
        self.assertEqual(post.call_args_list[0].args[0], {'action': 'Example', 'token': 'old-token', 'plate': 'A123BC77', 'account_id': 123})
        self.assertEqual(post.call_args_list[2].args[0], {'action': 'Example', 'token': 'new-token', 'plate': 'A123BC77', 'account_id': 123})
        self.assertEqual(json.loads(self.cache.read_text())['token'], 'new-token')
        self.assertEqual(post.call_count, 3)

    def test_fresh_token_rejection_does_not_replay_action(self):
        for rejection in (AuthenticationError('HTTP 403'), {'error': 'token expired'}):
            with self.subTest(rejection=rejection):
                client = InomClient('9123456789', password='pw', cache_path=self.cache)
                self.cache.unlink(missing_ok=True)
                with patch.object(client, '_post', side_effect=[
                    {'success': True, 'token': 'fresh', 'account_id': 123}, rejection,
                ]) as post:
                    with self.assertRaises(AuthenticationError):
                        client.request('Example')
                self.assertEqual(post.call_count, 2)
                self.assertEqual([c.args[0]['action'] for c in post.call_args_list],
                                 ['GetTokenNew', 'Example'])

    def test_auth_error_requires_error_context_for_keywords(self):
        self.assertFalse(_auth_error(None))
        self.assertFalse(_auth_error([]))
        self.assertFalse(_auth_error({'success': True, 'error': 'token expired'}))
        self.assertFalse(_auth_error({'status': 'inf', 'message': 'token'}))
        self.assertFalse(_auth_error({'status': 200, 'message': 'Токен выдан'}))
        self.assertTrue(_auth_error({'error': 'token expired'}))
        self.assertTrue(_auth_error({'errors': ['token expired']}))
        self.assertTrue(_auth_error({'success': False, 'message': 'Ошибка авторизации'}))
        self.assertTrue(_auth_error({'status': 500, 'message': 'Ошибка авторизации'}))
        self.assertTrue(_auth_error({'code': 'invalid_token'}))

    def test_errors_list_is_failure_and_detail_is_redacted(self):
        self.assertTrue(_failed({'errors': ['bad']}))
        self.client._write_cache({'token': 'secret-value', 'account_id': 123})
        with patch.object(self.client, '_post', return_value={'errors': ['bad secret-value']}):
            with self.assertRaises(InomError) as raised:
                self.client.request('Example')
        self.assertIn('bad [REDACTED]', str(raised.exception))
        self.assertNotIn('secret-value', str(raised.exception))

    def test_login_normalizes_phone_prefix_and_uses_only_last_pass_segment(self):
        for login in ('+79001234567', '8 (900) 123-45-67'):
            with self.subTest(login=login):
                self.assertEqual(InomClient(login).login, '9001234567')
        with self.assertRaises(InomError):
            InomClient(pass_entry='inom/v2/123456789')

    def test_second_auth_failure_does_not_retry_forever(self):
        self.client._write_cache({'token': 'old-token', 'account_id': 123})
        self.client.password = 'password-value'
        with patch.object(self.client, '_post', side_effect=[AuthenticationError('expired'), {'success': True, 'token': 'new', 'account_id': 123}, AuthenticationError('expired')]) as post:
            with self.assertRaises(AuthenticationError):
                self.client.request('Example')
        self.assertEqual(post.call_count, 3)

    def test_network_post_encodes_fields_and_parses_notice(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'Notice: test\n{"success":true}'
        with patch('inom_cli.api._open_url', return_value=response) as urlopen:
            self.assertEqual(self.client._post({'method': 'Example', 'q': 'a b'}), {'success': True})
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(json.loads(req.data.decode()), {'info': {'method': 'Example', 'q': 'a b'}})
        response.__enter__.return_value.read.assert_called_once_with(MAX_RESPONSE_BYTES + 1)

    def test_endpoint_rejects_unsafe_urls(self):
        for endpoint in ('http://example.com', 'file:///tmp/file', '', '  ',
                         'https://example.com/a b', 'https://example.com/\npath'):
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(InomError, 'https://'):
                InomClient('9123456789', endpoint=endpoint)
        self.assertEqual(InomClient('9123456789', endpoint='  https://example.com  ').endpoint,
                         'https://example.com')

    def test_redirect_is_rejected_without_following(self):
        handler = _NoRedirectHandler()
        req = request.Request('https://example.invalid/api', data=b'{}', method='POST')
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                fp = io.BytesIO(b'redirect')
                with self.assertRaisesRegex(InomError, 'редиректы отключены'):
                    getattr(handler, f'http_error_{status}')(req, fp, status, 'Redirect', {'Location': 'https://other.invalid/'})
                self.assertTrue(fp.closed)
                opener = request.build_opener(_NoRedirectHandler)
                fp2 = io.BytesIO(b'redirect')
                with self.assertRaisesRegex(InomError, 'редиректы отключены'):
                    opener.error('http', req, fp2, status, 'Redirect', {'Location': 'https://other.invalid/'})
                self.assertTrue(fp2.closed)

    def test_http_error_closes_response_before_raising(self):
        fp = io.BytesIO(b'unauthorized')
        http_err = error.HTTPError('https://example.invalid/api', 401, 'Unauthorized', {}, fp)
        with patch('inom_cli.api._open_url', side_effect=http_err):
            with self.assertRaises(AuthenticationError):
                self.client._post({'action': 'test'})
        self.assertTrue(fp.closed)

    def test_post_handles_http_403_500_urlerror_and_timeout(self):
        fp_403 = io.BytesIO(b'forbidden')
        err_403 = error.HTTPError('https://example.invalid/api', 403, 'Forbidden', {}, fp_403)
        with patch('inom_cli.api._open_url', side_effect=err_403):
            with self.assertRaises(AuthenticationError):
                self.client._post({'action': 'test'})
        self.assertTrue(fp_403.closed)

        fp_500 = io.BytesIO(b'server error')
        err_500 = error.HTTPError('https://example.invalid/api', 500, 'Server Error', {}, fp_500)
        with patch('inom_cli.api._open_url', side_effect=err_500):
            with self.assertRaises(InomError) as raised:
                self.client._post({'action': 'test'})
        self.assertNotIsInstance(raised.exception, AuthenticationError)
        self.assertIn('500', str(raised.exception))
        self.assertTrue(fp_500.closed)

        for exc in (error.URLError('network down'), TimeoutError('timed out')):
            with self.subTest(exc=type(exc).__name__), patch('inom_cli.api._open_url', side_effect=exc):
                with self.assertRaises(InomError):
                    self.client._post({'action': 'test'})

    def test_write_cache_tightens_default_cache_dir_permissions(self):
        default_cache = _default_cache_path()
        default_cache.parent.mkdir(parents=True, exist_ok=True)
        default_cache.parent.chmod(0o755)
        client = InomClient('9123456789', pass_entry='inom/account')
        client._write_cache({'token': 'tok', 'account_id': 123})
        self.assertEqual(default_cache.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(default_cache.stat().st_mode & 0o777, 0o600)

    def test_oversized_response_is_rejected(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'x' * (MAX_RESPONSE_BYTES + 1)
        with patch('inom_cli.api._open_url', return_value=response):
            with self.assertRaisesRegex(InomError, 'превышает допустимый размер'):
                self.client._post({})

    def test_pass_rejects_directory_paths_and_tree_output(self):
        for entry in ('account/', 'inom/account/ ', '  '):
            with self.subTest(entry=entry), patch('inom_cli.api.subprocess.run') as run:
                self.client.pass_entry = entry
                with self.assertRaises(InomError):
                    self.client._password()
                run.assert_not_called()
        for entry in ('inom/account', ' inom/account '):
            with self.subTest(entry=entry):
                self.client.pass_entry = entry
                with patch('inom_cli.api.subprocess.run') as run:
                    run.return_value.stdout = 'inom/account\n└── child\n'
                    with self.assertRaisesRegex(InomError, 'каталогом'):
                        self.client._password()
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0], ['pass', 'show', '--', 'inom/account'])
                    self.assertEqual(run.call_args.kwargs.get('stdin'), subprocess.DEVNULL)

    def test_fifo_cache_returns_none(self):
        self.cache.parent.mkdir()
        os.mkfifo(self.cache, 0o600)
        self.cache.chmod(0o600)
        self.assertIsNone(self.client._read_cache())

    def test_xdg_paths_are_dynamic_and_absolute_only(self):
        self.assertEqual(_default_cache_path(), self.home / '.cache/inom/session.json')
        os.environ['XDG_CACHE_HOME'] = str(self.home / 'custom-cache')
        self.assertEqual(InomClient('9123456789').cache_path, self.home / 'custom-cache/inom/session.json')
        other_home = self.home / 'other'
        os.environ.update(HOME=str(other_home), XDG_CACHE_HOME='relative', XDG_CONFIG_HOME='relative')
        self.write_config(other_home / '.config/inom/config.json', login='9111111111')
        self.assertEqual(_default_cache_path(), other_home / '.cache/inom/session.json')
        self.assertEqual(InomClient().login, '9111111111')

    def test_config_string_values_are_stripped(self):
        config = self.write_config(self.home / 'config.json', login=' 9111111111 ',
                                   pass_entry=' entry ', endpoint=' https://example.invalid/ ',
                                   cache_path=f' {self.cache} ')
        client = InomClient(config_path=config)
        self.assertEqual((client.login, client.pass_entry, client.endpoint, client.cache_path),
                         ('9111111111', 'entry', 'https://example.invalid/', self.cache))

    def test_redacts_overlapping_secrets_and_json_in_strings(self):
        self.assertEqual(redact('abcdef abc', ['abc', 'abcdef']), '[REDACTED] [REDACTED]')
        self.assertEqual(redact('{"token": "abc", "password": "xyz"}'),
                         '{"token": "[REDACTED]", "password": "[REDACTED]"}')
        self.assertEqual(redact('{"token": "a\'b", "ok": 1}'),
                         '{"token": "[REDACTED]", "ok": 1}')
        self.assertEqual(redact('{"token": "abc\\"def", "ok": 1}'),
                         '{"token": "[REDACTED]", "ok": 1}')
        self.assertEqual(redact("token='a\"b'"), "token='[REDACTED]'")
        self.assertEqual(redact('{"access_token": "abc"}'), '{"access_token": "[REDACTED]"}')

    def test_refresh_updates_cache_timestamp(self):
        self.client.password = 'pw'
        self.client._write_cache({'token': 'old', 'updated_at': '2000-01-01T00:00:00Z'})
        with patch.object(self.client, '_post', return_value={'success': True, 'token': 'new', 'account_id': 123}):
            self.client.authenticate(force=True)
        cached = json.loads(self.cache.read_text())
        self.assertEqual(cached['token'], 'new')
        self.assertIn('updated_at', cached)
        self.assertNotEqual(cached['updated_at'], '2000-01-01T00:00:00Z')

    def test_request_redacts_known_token_in_arbitrary_response_strings(self):
        self.client._write_cache({'token': 'very-secret-token', 'account_id': 123})
        with patch.object(self.client, '_post', return_value={'data': ['prefix very-secret-token suffix']}):
            result = self.client.request('Example')
        self.assertNotIn('very-secret-token', json.dumps(result))
        self.assertIn('prefix', result['data'][0])

    def test_notice_json_and_redaction(self):
        self.assertEqual(parse_json(b'<b>Notice</b>: warning\n{"data": [1, 2]}'), {'data': [1, 2]})
        self.assertEqual(parse_json('Notice: test\n{"success":true}'), {'success': True})
        self.assertEqual(parse_json('<b>Notice</b>: warning<br />{"data": [1, 2]}'), {'data': [1, 2]})
        with self.assertRaises(InomError):
            parse_json('Notice: Undefined offset in /app.php on line 10 [0]')
        with self.assertRaises(InomError):
            parse_json('notice without JSON')
        result = redact({'token': 'sensitive', 'nested': [{'password': 'hidden', 'name': 'safe'}]})
        self.assertNotIn('sensitive', str(result))
        self.assertNotIn('hidden', str(result))
        self.assertEqual(result['nested'][0]['name'], 'safe')
        self.assertNotIn('secret-value', redact('token=secret-value'))
        self.assertNotIn('secret-value', redact('password: secret-value'))


class DateTests(unittest.TestCase):
    def test_invalid_durations(self):
        for hours in (float('inf'), float('-inf'), float('nan'), 0, -1):
            with self.subTest(hours=hours), self.assertRaisesRegex(ValueError, '--hours'):
                dates(hours=hours)
        with self.assertRaisesRegex(ValueError, 'Слишком большое значение --hours'):
            dates(hours=1e20)
        with self.assertRaisesRegex(ValueError, 'Конец пропуска должен быть позже начала'):
            dates(hours=0.001)

    def test_explicit_dates_are_trimmed_but_must_not_be_empty(self):
        for name in ('start', 'end'):
            for value in ('', '  '):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    dates(**{name: value})
        self.assertEqual(dates(' 2026-12-01 10:00 ', ' 01.12.2026 10:01 '),
                         ('01.12.2026 10:00', '01.12.2026 10:01'))
        self.assertEqual(dates('2026-12-01 10:00'), ('01.12.2026 10:00', '02.12.2026 10:00'))

    def test_moscow_without_timezone_database(self):
        spec = importlib.util.find_spec('inom_cli.cli')
        module = importlib.util.module_from_spec(spec)
        with patch('zoneinfo.ZoneInfo', side_effect=ZoneInfoNotFoundError('Europe/Moscow')):
            spec.loader.exec_module(module)
        date = module.parse_date('2026-12-01')
        self.assertEqual(date.utcoffset(), timedelta(hours=3))
        self.assertEqual(date.tzname(), 'MSK')


class CatalogTests(unittest.TestCase):
    def test_short_names_only_match_exactly(self):
        for name, query in (('До', 'Доставка'), ('MG', 'AMG'), ('Я', 'Яндекс')):
            with self.subTest(name=name):
                catalog = [{'id': 42, 'name': name}]
                self.assertIsNone(resolve_catalog(catalog, query))
                self.assertEqual(resolve_catalog(catalog, name), 42)
                self.assertIsNone(resolve_catalog([{'id': 1, 'name': query}], name))
        self.assertEqual(resolve_catalog([{'id': 7, 'name': 'Озон доставка'}], 'Озон'), 7)

    def test_wrappers_with_names_are_not_records(self):
        records = [{'id': 42, 'name': 'Озон'}]
        for key in ('data', 'items', 'result'):
            with self.subTest(key=key):
                wrapper = {'id': 7, 'name': 'Сервисы', key: records}
                self.assertEqual(list(entries(wrapper)), records)
                self.assertEqual(resolve_catalog(wrapper, 'Озон'), 42)


class CLITests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.session = {'token': 'secret', 'account_id': 123}

    def run_cli(self, *args):
        return execute(parser().parse_args(list(args)), self.client)

    def test_auth_status_never_authenticates_and_refresh_forces_auth(self):
        self.run_cli('auth', 'status')
        self.client.authenticate.assert_not_called()
        self.run_cli('auth', 'refresh')
        self.client.authenticate.assert_called_once_with(force=True)

    def test_json_flag_before_or_after_subcommand(self):
        for args in (['--json', 'profile'], ['profile', '--json']):
            with self.subTest(args=args), patch('inom_cli.cli.InomClient') as client, contextlib.redirect_stdout(io.StringIO()) as out:
                client.return_value.request.return_value = {'hello': 'world'}
                self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(out.getvalue()), {'hello': 'world'})

    def test_global_flags_at_each_level(self):
        flags = ['--json', '--config', 'config.json', '--login', '9001234567', '--pass-entry', 'example']
        for args in (flags + ['passes', 'list'], ['passes'] + flags + ['list'], ['passes', 'list'] + flags):
            with self.subTest(args=args), patch('inom_cli.cli.InomClient') as client, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                client.return_value.request.return_value = {'data': []}
                self.assertEqual(main(args), 0)
                client.assert_called_once_with(config_path='config.json', login='9001234567', pass_entry='example')
                self.assertEqual(json.loads(out.getvalue()), {'data': []})

    def test_json_as_literal_comment_is_independent_of_json_output(self):
        for command in (['create', '--type', 'car'], ['repeat', '123']):
            for flags in ([], ['--json']):
                with self.subTest(command=command, flags=flags), \
                        patch('inom_cli.cli.InomClient', return_value=self.client), \
                        patch('inom_cli.cli.display') as display:
                    self.client.request.return_value = {'data': {'comment': 'previous'}}
                    self.assertEqual(main(['passes', *command, '--comment', '--json', '--dry-run', *flags]), 0)
                    result, as_json = display.call_args.args
                    self.assertEqual(result['info']['data']['comment'], '--json')
                    self.assertEqual(as_json, bool(flags))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_info:
            parser().parse_args(['passes', 'show', '--', '--comment', '--json'])
        self.assertEqual(exit_info.exception.code, 2)

    def test_version_needs_no_client(self):
        with patch('inom_cli.cli.InomClient') as client, contextlib.redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as exit_info:
            main(['--version'])
        self.assertEqual(exit_info.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f'inom {__version__}')
        client.assert_not_called()

    def test_broken_pipe_is_silent(self):
        with patch('inom_cli.cli.InomClient', return_value=self.client), \
                patch('inom_cli.cli.display', side_effect=BrokenPipeError), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['profile']), 0)
        self.assertEqual(err.getvalue(), '')

    def test_closed_pipe_at_stdout_flush_is_silent(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, 'wb') as output:
            result = subprocess.run([sys.executable, '-m', 'inom_cli', '--version'],
                                    stdout=output, stderr=subprocess.PIPE, cwd=Path(__file__).resolve().parents[1])
        self.assertEqual((result.returncode, result.stderr), (0, b''))

    def test_invalid_create_fails_before_authentication_and_catalogs(self):
        self.client.session = None
        cases = [[], ['--type', 'unknown'], ['--type', '11'], ['--type', '  '],
                 ['--hours', '-5'], ['--start', ''], ['--end', ' ']]
        cases.extend([flag, '  '] for flag in ('--plate', '--fio', '--delivery', '--brand', '--truck-class'))
        for options in cases:
            with self.subTest(options=options):
                base = ['--delivery', 'ozon', '--brand', 'Ford'] if options else []
                with self.assertRaises(ValueError):
                    self.run_cli('passes', 'create', *base, *options)
                self.client.authenticate.assert_not_called()
                self.client.request.assert_not_called()

    def test_invalid_repeat_and_empty_ids_fail_before_requests(self):
        self.client.session = None
        for args in (['passes', 'repeat', '123', '--hours', '-1'],
                     ['passes', 'repeat', '123', '--plate', ' '],
                     ['passes', 'repeat', '123', '--end', ''],
                     ['passes', 'repeat', ''], ['passes', 'show', ' '], ['passes', 'cancel', ''],
                     ['visitors', 'remove', '  '], ['bills', 'detail', ''],
                     ['cars', 'show', ' '], ['cars', 'history', ' ']):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    self.run_cli(*args)
                self.client.authenticate.assert_not_called()
                self.client.request.assert_not_called()

    def test_create_dry_run_builds_pass_without_creating(self):
        result = self.run_cli('passes', 'create', '--plate', 'А123ВС777', '--fio', 'Иван',
                              '--start', '2026-12-01 10:00', '--hours', '2', '--multi', '--dry-run')
        self.client.request.assert_not_called()
        self.assertEqual(result['info']['action'], 'CreateTicketPass')
        self.assertNotIn('secret', json.dumps(result))
        data = result['info']['data']
        self.assertEqual((data['seriaFirst'], data['transport_number'], data['seriaSecond'], data['region']), ('А', '123', 'ВС', '777'))
        self.assertEqual((data['date_start'], data['date_end']), ('01.12.2026 10:00', '01.12.2026 12:00'))
        self.assertEqual(data['fio'], 'Иван')
        self.assertEqual(data['multi'], 1)

    def test_create_dry_run_with_real_client_and_mocked_auth(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'HOME': directory}, clear=True):
            client = InomClient('9123456789', password='pw', cache_path=Path(directory) / 'cache' / 'session.json')
            args = parser().parse_args(['passes', 'create', '--plate', 'А123ВС77', '--dry-run'])
            with patch.object(client, '_post', return_value={'success': True, 'token': 'secret', 'account_id': 123}) as post:
                result = execute(args, client)
            post.assert_called_once()
            self.assertEqual(result['info']['account_id'], 123)

    def test_delivery_resolves_catalog_and_creates_pass(self):
        self.client.request.side_effect = [{'data': [{'id': 42, 'name': 'Озон'}]}, {'success': True}, {'data': []}]
        result = self.run_cli('passes', 'create', '--delivery', 'ozon', '--comment', 'door', '--start', '2026-12-01', '--hours', '3')
        calls = self.client.request.call_args_list
        self.assertEqual(calls[0], call('getDeliveryTypes'))
        self.assertEqual(calls[1].args, ('CreateTicketPass',))
        self.assertEqual(calls[1].kwargs['data']['delivery'], 42)
        self.assertEqual(calls[1].kwargs['data']['comment'], 'door')
        self.assertEqual(result['created'], {'success': True})

    def test_nonstandard_plate_is_kept_as_free_text(self):
        result = self.run_cli('passes', 'create', '--plate', '1234 AA 77', '--dry-run')
        data = result['info']['data']
        self.assertEqual(data['car_number_other'], '1234 AA 77')
        self.assertEqual(data['transport_number'], '')

    def test_foreign_plate_and_trimmed_uppercase_type(self):
        result = self.run_cli('passes', 'create', '--type', ' CAR ', '--plate', ' DE-123-AB ',
                              '--fio', ' Guest ', '--dry-run')
        data = result['info']['data']
        self.assertEqual((data['type'], data['fio']), ('0', 'Guest'))
        self.assertEqual((data['car_number'], data['car_number_other']), ('DE123AB', 'DE-123-AB'))

    def test_non_ascii_digits_are_text_for_brand_and_truck_class(self):
        self.client.request.return_value = []
        result = self.run_cli('passes', 'create', '--type', 'truck', '--brand', '²',
                              '--truck-class', '²', '--dry-run')
        self.client.request.assert_called_once_with('getBrand2', transport_type=0, bool=False)
        data = result['info']['data']
        self.assertEqual((data['brand'], data['comment'], data['type_truck']), (0, '²', '²'))

    def test_explicit_truck_class_then_special_then_cargo(self):
        for options, expected in ((['--type', 'special', '--cargo', '--truck-class', ' 125 '], 125),
                                  (['--type', 'special', '--cargo'], 120),
                                  (['--type', 'car', '--cargo'], 118),
                                  (['--type', 'truck'], 118)):
            with self.subTest(options=options):
                result = self.run_cli('passes', 'create', *options, '--brand', ' 7 ', '--dry-run')
                data = result['info']['data']
                self.assertEqual((data['type_truck'], data['brand']), (expected, 7))
        self.client.request.assert_not_called()

    def test_nested_ticket_id_skips_lookup_but_invalid_ids_do_not(self):
        for key in ('ticket_id', 'ticket_number', 'number', 'id'):
            with self.subTest(key=key):
                self.assertTrue(has_ticket_id({'data': [{key: 55}]}))
                for value in (None, '', ' ', 0, '0', False, True, [], {}):
                    self.assertFalse(has_ticket_id({'data': [{key: value}]}))
        response = {'data': [{'id': 55}]}
        self.client.request.return_value = response
        self.assertEqual(self.run_cli('passes', 'create', '--fio', 'Guest'), {'created': response})
        self.assertEqual(self.client.request.call_count, 1)
        self.client.request.side_effect = [{'data': [{'id': '0'}]}, {'data': []}]
        result = self.run_cli('passes', 'create', '--fio', 'Guest')
        self.assertEqual(result['recent_passes'], {'data': []})
        self.client.request.assert_called_with('TicketsAllNew', page=1, type=1, boolListType=False)

    def test_post_create_only_recovers_from_api_and_io_errors(self):
        for failure in (InomError(), OSError()):
            with self.subTest(failure=failure):
                self.client.request.side_effect = [{'success': True}, failure]
                result = self.run_cli('passes', 'create', '--fio', 'Guest')
                self.assertIsNone(result['recent_passes'])
                self.assertEqual(result['created'], {'success': True})
        self.client.request.side_effect = [{'success': True}, TypeError()]
        with self.assertRaises(TypeError):
            self.run_cli('passes', 'create', '--fio', 'Guest')

    def test_repeat_preserves_visitor_fields_and_defaults_null_ticket_fields(self):
        self.client.request.return_value = {'data': [{
            'Ticket': {'ticket_type': None, 'lc_id': None},
            'Visitor': {'value': 'Courier', 'description': 'Guest', 'show_type_transport': 1},
        }]}
        result = self.run_cli('passes', 'repeat', '123', '--dry-run')
        data = result['info']['data']
        self.assertEqual((data['ticket_type'], data['lc_id']), ('1', 123))
        self.assertEqual((data['value'], data['description']), ('Courier', 'Guest'))
        self.assertIs(data['show_type_transport'], True)
        for falsy in ('0', 'false', 'FALSE'):
            with self.subTest(falsy=falsy):
                self.client.request.return_value = {'data': [{'Visitor': {'show_type_transport': falsy}}]}
                self.assertIs(self.run_cli('passes', 'repeat', '123', '--dry-run')['info']['data']['show_type_transport'], False)

    def test_repeat_overrides_fields_and_dry_run_never_writes(self):
        self.client.request.return_value = {'data': {'comment': 'old', 'fio': 'Guest'}}
        result = self.run_cli('passes', 'repeat', '123', '--comment', 'new', '--plate', 'А123ВС77', '--dry-run')
        self.client.request.assert_called_once_with('viewRepeatUpdateTicket', ticket_id='123')
        data = result['info']['data']
        self.assertEqual((data['fio'], data['comment'], data['region']), ('Guest', 'new', '77'))
        self.assertRegex(data['date_start'], r'^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}$')
        self.assertRegex(data['date_end'], r'^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}$')

    def test_visitor_validation_precedes_create(self):
        self.client.request.side_effect = [{'success': True}, {'success': True}]
        self.run_cli('visitors', 'add', '--data', '{"name":"Guest"}')
        self.assertEqual(self.client.request.call_args_list, [
            call('postVisitorsCheckData', data={'name': 'Guest'}),
            call('postVisitorsCreate', data={'name': 'Guest'}),
        ])

    def test_repeat_supports_nested_ticket_and_visitor(self):
        self.client.request.return_value = {
            'success': True,
            'data': [{
                'Ticket': {'id': 99001, 'lc_id': 10001, 'ticket_type': 1},
                'Visitor': {
                    'date_start': '12.12.2026', 'date_end': '13.12.2026',
                    'type': 0, 'brand': 0, 'car_number': 'М456ОР777', 'comment': 'orig',
                    'arrNumber': {'1': 'М', '2': '456', '3': 'ОР', '4': '777'}, 'multi': 0,
                },
            }],
        }
        result = self.run_cli('passes', 'repeat', '99001', '--hours', '4', '--dry-run')
        data = result['info']['data']
        self.assertEqual((data['seriaFirst'], data['transport_number'], data['seriaSecond'], data['region']),
                         ('М', '456', 'ОР', '777'))
        self.assertEqual(data['lc_id'], 10001)
        self.assertEqual(data['comment'], 'orig')

    def test_bills_and_meetings_forward_one_read_request(self):
        for args, expected in (
            (['bills', 'list'], call('Bills')),
            (['bills', 'detail', '99001'], call('GetBillDetail', bill_id='99001')),
            (['bills', 'payments'], call('GetPayments1')),
            (['meetings', 'list'], call('GetMeetingsNew')),
        ):
            with self.subTest(args=args):
                self.client.request.reset_mock()
                self.assertIs(self.run_cli(*args), self.client.request.return_value)
                self.assertEqual(self.client.request.call_args_list, [expected])

    def test_news_list_handles_nested_getdata_dict_and_unescapes_html(self):
        self.client.request.return_value = {
            'news': {'success': True, 'data': [{'Id': 1, 'Header': '&#1058;&#1077;&#1089;&#1090;', 'Text': 'A &amp; B'}]}
        }
        result = self.run_cli('news', 'list', '--limit', '1')
        self.assertEqual(result[0]['Header'], 'Тест')
        self.assertEqual(result[0]['Text'], 'A & B')

    def test_list_page_is_forwarded_and_invalid_page_rejected(self):
        self.run_cli('passes', 'list', '--page', '2')
        self.client.request.assert_called_once_with('TicketsAllNew', page=2, type=1, boolListType=False)
        with self.assertRaises(ValueError):
            self.run_cli('passes', 'list', '--page', '0')

    def test_passes_cancel_forwards_delete_ticket(self):
        self.assertIs(self.run_cli('passes', 'cancel', '12345'), self.client.request.return_value)
        self.client.request.assert_called_once_with('DeleteTicket', ticket_id='12345')

    def test_dict_commands_forward_all_kinds(self):
        for args, expected in (
            (['dict', 'delivery'], call('getDeliveryTypes')),
            (['dict', 'visitor-types'], call('getVisitorTypes')),
            (['dict', 'transport-types'], call('getTypesTransport')),
            (['dict', 'brands'], call('getBrand2', transport_type=0, bool=False)),
            (['dict', 'trucks', '--type', '1'], call('getTruck', type=1)),
            (['dict', 'trucks', '--type', '5'], call('getTruck', type=5)),
        ):
            with self.subTest(args=args):
                self.client.request.reset_mock()
                self.assertIs(self.run_cli(*args), self.client.request.return_value)
                self.assertEqual(self.client.request.call_args_list, [expected])

    def test_cars_and_visitors_commands_forward_requests(self):
        for args, expected in (
            (['cars', 'list'], call('getIndexCars')),
            (['cars', 'show', '12345'], call('getViewCars', id='12345')),
            (['visitors', 'list'], call('getVisitors')),
            (['visitors', 'quota'], call('getAllowVisitors')),
            (['visitors', 'history'], call('getHistoryVisitors')),
            (['visitors', 'remove', '12345'], call('deleteVisitors', guest_id='12345')),
        ):
            with self.subTest(args=args):
                self.client.request.reset_mock()
                self.assertIs(self.run_cli(*args), self.client.request.return_value)
                self.assertEqual(self.client.request.call_args_list, [expected])

    def test_cars_history_validation_fails_before_auth_and_requests(self):
        self.client.session = None
        for args in (
            ['cars', 'history', '12345', '--plate', 'А123ВС777'],
            ['cars', 'history', ' '],
            ['cars', 'history', '--plate', '   '],
            ['cars', 'history', '--plate=---'],
            ['cars', 'history', '--plate', '-'],
            ['cars', 'history', '--limit', '-1'],
            ['cars', 'history', '--from', ''],
            ['cars', 'history', '--to', '   '],
            ['cars', 'history', '--from', 'not-a-date'],
            ['cars', 'history', '--to', '2030-99-99'],
            ['cars', 'history', '--from', '2030-05-10', '--to', '2030-05-09'],
            ['cars', 'history', '--from', '2030-05-10 12:00', '--to', '2030-05-10 11:59'],
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    self.run_cli(*args)
                self.client.authenticate.assert_not_called()
                self.client.request.assert_not_called()

    def test_cars_history_by_id_normalizes_and_orders_entries(self):
        self.client.request.return_value = {
            'success': True,
            'data': [{
                'transportInfo': {'id': 12345, 'brand': 'TestBrand', 'modelName': 'ModelX', 'number': 'А123ВС777'},
                'transportEntriesHistory': [
                    {'date': '10.12.2030', 'time': '09:15', 'status': 'Покинул территорию'},
                    {'date': 'bad-date', 'time': '12:00', 'status': 'Неизвестно'},
                    {'date': '12.12.2030', 'time': '20:42', 'status': 'На территории'},
                    {'date': '', 'time': '', 'status': 'Без даты'},
                ],
            }],
        }
        result = self.run_cli('cars', 'history', '12345')
        self.client.request.assert_called_once_with('getViewCars', id='12345')
        self.assertEqual([item['date'] for item in result], ['12.12.2030', '10.12.2030', 'bad-date', ''])
        self.assertEqual(result[0], {
            'date': '12.12.2030',
            'time': '20:42',
            'timestamp': '2030-12-12T20:42:00+03:00',
            'status': 'На территории',
            'car_id': 12345,
            'number': 'А123ВС777',
            'car': 'TestBrand ModelX',
        })
        self.assertIsNone(result[2]['timestamp'])
        self.assertIsNone(result[3]['timestamp'])

    def test_cars_history_all_cars_merges_and_handles_empty_list(self):
        self.client.request.side_effect = [
            {'success': True, 'data': [
                {'id': 101, 'brand': 'BrandA', 'modelName': 'M1', 'number': 'А001ВС77'},
                {'id': 102, 'brand': 'BrandB', 'modelName': 'M2', 'number': 'Е002КМ777'},
            ]},
            {'success': True, 'data': [{
                'transportInfo': {'id': 101, 'brand': 'BrandA', 'modelName': 'M1', 'number': 'А001ВС77'},
                'transportEntriesHistory': [
                    {'date': '05.05.2030', 'time': '08:00', 'status': 'На территории'},
                    {'date': '01.05.2030', 'time': '10:00', 'status': 'Покинул территорию'},
                ],
            }]},
            {'success': True, 'data': [{
                'transportInfo': {'id': 102, 'brand': 'BrandB', 'modelName': 'M2', 'number': 'Е002КМ777'},
                'transportEntriesHistory': [
                    {'date': '05.05.2030', 'time': '12:30', 'status': 'На территории'},
                ],
            }]},
        ]
        result = self.run_cli('cars', 'history')
        self.assertEqual(self.client.request.call_args_list, [
            call('getIndexCars'),
            call('getViewCars', id=101),
            call('getViewCars', id=102),
        ])
        self.assertEqual([(r['car_id'], r['date'], r['time']) for r in result], [
            (102, '05.05.2030', '12:30'),
            (101, '05.05.2030', '08:00'),
            (101, '01.05.2030', '10:00'),
        ])

        self.client.request.side_effect = None
        self.client.request.return_value = {'success': True, 'data': []}
        self.assertEqual(self.run_cli('cars', 'history'), [])

    def test_cars_history_matches_plate_and_rejects_unknown(self):
        cars_response = {'success': True, 'data': [
            {'id': 201, 'brand': 'RuCar', 'modelName': 'One', 'number': 'А123ВС777'},
            {'id': 202, 'brand': 'Foreign', 'modelName': 'Two', 'number': 'DE123AB'},
        ]}
        self.client.request.side_effect = [
            cars_response,
            {'success': True, 'data': [{
                'transportInfo': {'id': 201, 'brand': 'RuCar', 'modelName': 'One', 'number': 'А123ВС777'},
                'transportEntriesHistory': [{'date': '01.05.2030', 'time': '10:00', 'status': 'На территории'}],
            }]},
        ]
        result = self.run_cli('cars', 'history', '--plate', 'a 123 bc-777')
        self.assertEqual(self.client.request.call_args_list, [call('getIndexCars'), call('getViewCars', id=201)])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['car_id'], 201)

        self.client.request.reset_mock()
        self.client.request.side_effect = [
            cars_response,
            {'success': True, 'data': [{
                'transportInfo': {'id': 202, 'brand': 'Foreign', 'modelName': 'Two', 'number': 'DE123AB'},
                'transportEntriesHistory': [{'date': '02.05.2030', 'time': '11:00', 'status': 'На территории'}],
            }]},
        ]
        result = self.run_cli('cars', 'history', '--plate', 'de - 123 - ab')
        self.assertEqual(self.client.request.call_args_list, [call('getIndexCars'), call('getViewCars', id=202)])
        self.assertEqual(result[0]['car_id'], 202)

        self.client.request.side_effect = None
        self.client.request.return_value = cars_response
        with self.assertRaisesRegex(ValueError, 'не найден'):
            self.run_cli('cars', 'history', '--plate', 'Х999УУ99')

    def test_cars_history_filters_dates_and_applies_limits(self):
        self.client.request.return_value = {
            'success': True,
            'data': [{
                'transportInfo': {'id': 301, 'brand': 'Test', 'modelName': 'Car', 'number': 'А123ВС77'},
                'transportEntriesHistory': [
                    {'date': '13.12.2026', 'time': '00:00', 'status': 'На территории'},
                    {'date': '12.12.2026', 'time': '23:59', 'status': 'На территории'},
                    {'date': '12.12.2026', 'time': '10:30', 'status': 'Покинул территорию'},
                    {'date': '11.12.2026', 'time': '23:59', 'status': 'На территории'},
                    {'date': 'invalid', 'time': '10:00', 'status': 'На территории'},
                ],
            }],
        }
        date_filtered = self.run_cli('cars', 'history', '301', '--from', '2026-12-12', '--to', '2026-12-12')
        self.assertEqual([(r['date'], r['time']) for r in date_filtered], [
            ('12.12.2026', '23:59'),
            ('12.12.2026', '10:30'),
        ])

        time_filtered = self.run_cli('cars', 'history', '301', '--from', '2026-12-12 10:30', '--to', '2026-12-12 23:00')
        self.assertEqual([(r['date'], r['time']) for r in time_filtered], [('12.12.2026', '10:30')])

        many_entries = [
            {'date': '01.05.2030', 'time': f'{i // 60:02d}:{i % 60:02d}', 'status': 'На территории'}
            for i in range(55)
        ]
        self.client.request.return_value = {
            'success': True,
            'data': [{'transportInfo': {'id': 301}, 'transportEntriesHistory': many_entries}],
        }
        self.assertEqual(len(self.run_cli('cars', 'history', '301')), 50)
        self.assertEqual(len(self.run_cli('cars', 'history', '301', '--limit', '2')), 2)
        self.assertEqual(self.run_cli('cars', 'history', '301', '--limit', '0'), [])

    def test_cars_history_rejects_malformed_index_and_view_responses(self):
        for bad_index in (None, {}, {'data': None}, {'data': 'bad'}):
            with self.subTest(bad_index=bad_index):
                self.client.request.return_value = bad_index
                with self.assertRaisesRegex(ValueError, 'Неожиданный ответ API'):
                    self.run_cli('cars', 'history')

        for bad_view in (None, {}, {'data': 'bad'}, {'data': ['bad']}):
            with self.subTest(bad_view=bad_view):
                self.client.request.return_value = bad_view
                with self.assertRaisesRegex(ValueError, 'Неожиданный ответ API'):
                    self.run_cli('cars', 'history', '12345')

        self.client.request.return_value = {'success': True, 'data': []}
        self.assertEqual(self.run_cli('cars', 'history', '12345'), [])

        self.client.request.return_value = {
            'success': True,
            'data': {
                'transportInfo': {'id': 12345, 'brand': 'OnlyBrand'},
                'transportEntriesHistory': [{'date': '05.05.2030', 'time': '09:00', 'status': 'На территории'}],
            },
        }
        result = self.run_cli('cars', 'history', '12345')
        self.assertEqual(result[0]['car'], 'OnlyBrand')

    def test_cars_history_skips_invalid_ids_and_deduplicates_cars(self):
        cars_response = {'success': True, 'data': [
            {'id': None, 'number': 'А123ВС777'},
            {'id': True, 'number': 'А123ВС777'},
            {'id': False, 'number': 'А123ВС777'},
            {'id': {}, 'number': 'А123ВС777'},
            {'id': [], 'number': 'А123ВС777'},
            {'id': 1.5, 'number': 'А123ВС777'},
            {'id': '  ', 'number': 'А123ВС777'},
            {'id': 201, 'brand': 'BrandA', 'modelName': 'M1', 'number': 'А123ВС777'},
            {'id': '201', 'brand': 'BrandA', 'modelName': 'M1', 'number': 'А123ВС777'},
            {'id': 202, 'number': 12345},
            {'id': 203, 'number': '   '},
            {'id': 204, 'brand': 'BrandB', 'modelName': 'M2', 'number': 'А123ВС777'},
        ]}
        view_201 = {'success': True, 'data': [{
            'transportInfo': {'id': 201, 'brand': 'BrandA', 'modelName': 'M1', 'number': 'А123ВС777'},
            'transportEntriesHistory': [{'date': '05.05.2030', 'time': '10:00', 'status': 'На территории'}],
        }]}
        view_202 = {'success': True, 'data': [{'transportEntriesHistory': 'not-a-list'}]}
        view_203 = {'success': True, 'data': [{
            'transportInfo': 'not-a-dict',
            'transportEntriesHistory': ['not-a-dict', {'date': '04.05.2030', 'time': '', 'status': 'На территории'}],
        }]}
        view_204 = {'success': True, 'data': [{
            'transportInfo': {'id': {}, 'modelName': 'OnlyModel'},
            'transportEntriesHistory': [{'date': '2030-05-06', 'time': '11:22:33', 'status': 'Покинул территорию'}],
        }]}

        self.client.request.side_effect = [cars_response, view_201, view_202, view_203, view_204]
        all_result = self.run_cli('cars', 'history')
        self.assertEqual(self.client.request.call_args_list, [
            call('getIndexCars'),
            call('getViewCars', id=201),
            call('getViewCars', id=202),
            call('getViewCars', id=203),
            call('getViewCars', id=204),
        ])
        self.assertEqual([r['car_id'] for r in all_result], [204, 201, 203])
        self.assertEqual(all_result[0]['car'], 'BrandB OnlyModel')
        self.assertEqual(all_result[0]['number'], 'А123ВС777')
        self.assertEqual(all_result[0]['timestamp'], '2030-05-06T11:22:33+03:00')
        self.assertEqual(all_result[2]['timestamp'], '2030-05-04T00:00:00+03:00')

        self.client.request.reset_mock()
        self.client.request.side_effect = [cars_response, view_201, view_204]
        plate_result = self.run_cli('cars', 'history', '--plate', 'А123ВС777')
        self.assertEqual(self.client.request.call_args_list, [
            call('getIndexCars'),
            call('getViewCars', id=201),
            call('getViewCars', id=204),
        ])
        self.assertEqual([r['car_id'] for r in plate_result], [204, 201])

    def test_cars_history_to_bound_includes_seconds_and_single_bounds_work(self):
        from inom_cli.cli import MOSCOW
        frozen_now = datetime(2026, 12, 12, 14, 30, 45, tzinfo=MOSCOW)

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen_now if tz is None else frozen_now.astimezone(tz)

        self.client.request.return_value = {
            'success': True,
            'data': [{
                'transportInfo': {'id': 301, 'number': 'А123ВС77'},
                'transportEntriesHistory': [
                    {'date': '12.12.2026', 'time': '23:59:59', 'status': 'На территории'},
                    {'date': '12.12.2026', 'time': '14:31:00', 'status': 'На территории'},
                    {'date': '12.12.2026', 'time': '14:30:45', 'status': 'На территории'},
                    {'date': '12.12.2026', 'time': '14:30:20', 'status': 'Покинул территорию'},
                    {'date': '11.12.2026', 'time': '08:00', 'status': 'На территории'},
                ],
            }],
        }
        with patch('inom_cli.cli.datetime', _FrozenDatetime):
            to_now = self.run_cli('cars', 'history', '301', '--to', 'now')
        self.assertEqual([r['time'] for r in to_now], ['14:30:45', '14:30:20', '08:00'])

        to_minute = self.run_cli('cars', 'history', '301', '--to', '2026-12-12 14:30')
        self.assertEqual([r['time'] for r in to_minute], ['14:30:45', '14:30:20', '08:00'])

        to_day = self.run_cli('cars', 'history', '301', '--to', '2026-12-12')
        self.assertEqual([r['time'] for r in to_day], ['23:59:59', '14:31:00', '14:30:45', '14:30:20', '08:00'])

        from_only = self.run_cli('cars', 'history', '301', '--from', '2026-12-12 14:31')
        self.assertEqual([r['time'] for r in from_only], ['23:59:59', '14:31:00'])

    def test_cars_history_end_to_end_display_output(self):
        self.client.request.return_value = {
            'success': True,
            'data': [{
                'transportInfo': {'id': 12345, 'brand': 'TestBrand', 'modelName': 'ModelX', 'number': 'А123ВС777'},
                'transportEntriesHistory': [
                    {'date': '12.12.2030', 'time': '20:42', 'status': 'На территории'},
                ],
            }],
        }
        with patch('inom_cli.cli.InomClient', return_value=self.client), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['cars', 'history', '12345', '--json']), 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]['car_id'], 12345)

        with patch('inom_cli.cli.InomClient', return_value=self.client), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['cars', 'history', '12345']), 0)
        parsed_text = json.loads(out.getvalue())
        self.assertEqual(parsed_text, parsed)

    def test_cars_commands_accept_global_json_flag_before_and_after(self):
        for argv in (
            ['--json', 'cars', 'show', '12345'],
            ['cars', 'show', '12345', '--json'],
            ['--json', 'cars', 'history', '12345'],
            ['cars', 'history', '12345', '--json'],
        ):
            with self.subTest(argv=argv):
                self.client.request.return_value = {'success': True, 'data': [{'transportInfo': {'id': 12345}, 'transportEntriesHistory': []}]}
                with patch('inom_cli.cli.InomClient', return_value=self.client), \
                        patch('inom_cli.cli.display') as display:
                    self.assertEqual(main(argv), 0)
                    self.assertTrue(display.call_args.args[1])

    def test_visitors_add_rejects_invalid_json_and_failed_check_blocks_create(self):
        for payload in ('{invalid', '[]'):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    self.run_cli('visitors', 'add', '--data', payload)
                self.client.request.assert_not_called()

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'HOME': directory}, clear=True):
            cache = Path(directory) / 'cache' / 'session.json'
            client = InomClient('9123456789', password='pw', cache_path=cache)
            client._write_cache({'token': 'secret-token', 'account_id': 123})
            with patch.object(client, '_post', return_value={'errors': ['invalid']}) as post:
                args = parser().parse_args(['visitors', 'add', '--data', '{"fio":"Guest"}'])
                with self.assertRaisesRegex(InomError, 'invalid'):
                    execute(args, client)
            post.assert_called_once()
            self.assertEqual(post.call_args.args[0]['action'], 'postVisitorsCheckData')

    def test_main_returns_exit_code_1_with_error_prefix_on_failures(self):
        with patch('inom_cli.cli.InomClient', return_value=self.client), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.client.request.side_effect = InomError('boom')
            self.assertEqual(main(['profile']), 1)
        self.assertIn('Ошибка: boom', err.getvalue())

        with patch('inom_cli.cli.InomClient', return_value=self.client), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['passes', 'list', '--page', '0']), 1)
        self.assertTrue(err.getvalue().startswith('Ошибка:'))


class PackagingTests(unittest.TestCase):
    def test_pyproject_references_dynamic_package_version(self):
        pyproject = Path(__file__).resolve().parents[1] / 'pyproject.toml'
        text = pyproject.read_text(encoding='utf-8')
        if tomllib is not None:
            data = tomllib.loads(text)
            self.assertIn('version', data['project']['dynamic'])
            self.assertEqual(data['tool']['setuptools']['dynamic']['version'],
                             {'attr': 'inom_cli.__version__'})
        else:
            self.assertRegex(text, r'(?m)^dynamic\s*=\s*\[\s*"version"\s*\]')
            self.assertRegex(text, r'(?m)^version\s*=\s*\{\s*attr\s*=\s*"inom_cli\.__version__"\s*\}')


if __name__ == '__main__':
    unittest.main()
