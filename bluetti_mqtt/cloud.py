"""Account authentication and download-only firmware access; no device transport.

Account sign-in follows the official web SsoUtil.getLogin flow. Account passwords, password-derived
material and session tokens must never be logged, persisted in manifests or sent
to MQTT.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from bluetti_mqtt.reports import private_write

APP_KEY = '1783AF460D4D0615365940C9D3A'
GATEWAY_CREDENTIAL = (
    'osUZ8ygqt1s/awsURLTwupGKN/CH8sRRODw/lZLlrv49jdBtu7UuRqxUkYHH6jWswlLPyb'
    'PJ2WShH/r928K10amSgY0pWE2+eeijxYovV9DIcRgwZhBbSQ=='
)
BASE = 'https://gw.bluettipower.com'
LOGIN = 'https://gwpry.bluettipower.com/accessToken'
LOOKUP = '/api/blusmartprod/device/firmware/v3/latest/firmwareVerList/batch'
MAX_PACKAGE_BYTES = 32 * 1024 * 1024


class CloudError(Exception):
    """Only fixed, non-sensitive error codes cross the cloud boundary."""


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        raise CloudError('unexpected_redirect')


def login_form(username, password):
    # Official web login uses two multipart fields, without Android encryptedpwd.
    boundary = '----BluettiLogin' + uuid.uuid4().hex
    if '@' in username:
        username = username.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ',
                                                    'abcdefghijklmnopqrstuvwxyz'))
    if '\r' in username or '\n' in username:
        raise CloudError('invalid_username')
    fields = {'username': username,
              'password': hashlib.sha256(password.encode('utf-8')).hexdigest().upper()}
    body = b''.join((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                     f'\r\n\r\n{value}\r\n').encode('utf-8') for name, value in fields.items())
    body += f'--{boundary}--\r\n'.encode('ascii')
    return body, f'multipart/form-data; boundary={boundary}'


def display_version(raw):
    raw = int(raw)
    return f'{raw // 100}.{raw % 100:02}'


class FirmwareConfig:
    def __init__(self, data):
        for name in ('bluetti_username', 'bluetti_password', 'bluetti_country', 'firmware_original_serial'):
            if not isinstance(data.get(name, ''), str):
                raise CloudError('invalid_configuration')
        self.username = data.get('bluetti_username', '').strip()
        self.password = data.get('bluetti_password', '')
        self.country = data.get('bluetti_country', '').strip().upper()
        self.original_serial = data.get('firmware_original_serial', '').strip()
        self.directory = Path(data.get('firmware_download_directory', '/data/firmware'))
        if self.original_serial and not re.fullmatch(r'AC60\d{8,20}', self.original_serial):
            raise CloudError('invalid_original_serial')
        if self.country and not re.fullmatch(r'[A-Z]{2}', self.country):
            raise CloudError('invalid_country')
        if not self.directory.is_absolute():
            raise CloudError('invalid_download_directory')

    @classmethod
    def load(cls, path):
        try:
            with open(path, encoding='utf-8') as stream:
                value = json.load(stream)
            if not isinstance(value, dict):
                raise CloudError('invalid_configuration')
            value.setdefault('firmware_download_directory', str(Path(path).resolve().parent / 'firmware'))
            for key, env in (('bluetti_username', 'BLUETTI_CLOUD_USERNAME'),
                             ('bluetti_password', 'BLUETTI_CLOUD_PASSWORD'),
                             ('bluetti_country', 'BLUETTI_CLOUD_COUNTRY')):
                if os.environ.get(env):
                    value[key] = os.environ[env]
            if 'BLUETTI_FIRMWARE_ORIGINAL_SERIAL' in os.environ:
                # An explicitly empty override selects the station's reported serial.
                value['firmware_original_serial'] = os.environ['BLUETTI_FIRMWARE_ORIGINAL_SERIAL']
            return cls(value)
        except (OSError, ValueError, TypeError):
            raise CloudError('invalid_configuration') from None

    @property
    def configured(self):
        return bool(self.username and self.password)


class BluettiCloud:
    def __init__(self, config, request=None):
        self.config = config
        self._request = request or self._http
        self._token = None
        self._device_id = str(uuid.uuid4())

    @staticmethod
    def _http(method, url, headers, body=None, limit=1024*1024):
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.build_opener(NoRedirects()).open(request, timeout=30) as response:
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise CloudError('response_too_large')
                return raw, dict(response.headers.items())
        except urllib.error.HTTPError as error:
            raise CloudError(f'http_{error.code}') from None
        except (urllib.error.URLError, OSError, TimeoutError):
            raise CloudError('connection_failed') from None

    def _headers(self):
        return {'Accept': 'application/json', 'User-Agent': 'okhttp/4.12.0',
                'x-app-key': APP_KEY, 'x-app-ver': '3.2.1', 'x-os': 'android',
                'x-os-ver': '3131', 'x-device-id': self._device_id,
                'Accept-Language': 'en-US'}

    @staticmethod
    def _json(raw):
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, UnicodeError):
            raise CloudError('invalid_server_response') from None

    def login(self):
        if not self.config.configured:
            raise CloudError('not_configured')
        body, content_type = login_form(self.config.username, self.config.password)
        headers = {**self._headers(), 'Content-Type': content_type}
        raw, _ = self._request('POST', LOGIN, headers, body)
        value = self._json(raw)
        token = (value.get('data') or {}).get('token') if isinstance(value.get('data'), dict) else None
        if value.get('code', value.get('msgCode')) != 0 or not isinstance(token, str) or not token:
            # Do not reflect server messages: they may contain account identifiers.
            raise CloudError('authentication_failed')
        self._token = token

    def check(self, serial, versions):
        return self.check_targets([{'sn': serial, 'model': 'AC60', 'firmwareVers': [
            {'firmwareId': module, 'ver': v} for module, v in sorted(versions.items())]}])[0]['versions']

    def check_targets(self, targets):
        if not targets or len(targets) > 3:
            raise CloudError('invalid_firmware_targets')
        expected = {}
        for target in targets:
            model, serial = target.get('model'), target.get('sn')
            modules = {1, 2, 3} if model == 'AC60' else {7} if model == 'B80' else set()
            if not modules or not isinstance(serial, str) or not re.fullmatch(model + r'\d{8,20}', serial):
                raise CloudError('invalid_device_serial')
            versions = target.get('firmwareVers', [])
            if ({v.get('firmwareId') for v in versions} != modules or len(versions) != len(modules)
                    or any(type(v.get('ver')) is not int or v['ver'] <= 0 for v in versions)):
                raise CloudError('waiting_for_firmware_versions')
            if model == 'B80' and target.get('masterDeviceModel') != 'AC60':
                raise CloudError('invalid_master_model')
            key = (model, serial)
            if key in expected:
                raise CloudError('duplicate_firmware_target')
            expected[key] = target
        if not self._token:
            self.login()
        url = BASE + LOOKUP + '?' + urllib.parse.urlencode({'gwcredentials': GATEWAY_CREDENTIAL})
        for attempt in range(2):
            headers = {**self._headers(), 'Authorization': self._token, 'Content-Type': 'application/json'}
            try:
                raw, _ = self._request('POST', url, headers, json.dumps(targets).encode())
                value = self._json(raw)
            except CloudError as error:
                if str(error) != 'http_401' or attempt:
                    raise
                value = {'code': 801}
            code = value.get('code', value.get('msgCode'))
            if code == 801 and not attempt:
                self._token = None
                self.login()
                continue
            if code != 0:
                raise CloudError('firmware_lookup_failed')
            data = value.get('data')
            if not isinstance(data, list) or len(data) != len(expected):
                raise CloudError('invalid_firmware_catalog')
            found = {}
            for item in data:
                if not isinstance(item, dict):
                    raise CloudError('invalid_firmware_catalog')
                key = (item.get('model'), item.get('sn'))
                if key not in expected or key in found or not isinstance(item.get('versions'), list):
                    raise CloudError('firmware_identity_mismatch')
                for package in item['versions']:
                    if (not isinstance(package, dict)
                            or package.get('sn') not in (None, key[1])
                            or package.get('model') not in (None, key[0])):
                        raise CloudError('firmware_identity_mismatch')
                found[key] = item
            return [found[key] for key in expected]
        raise CloudError('authentication_failed')

    def download(self, package, *, model='AC60', serial=None, current_version=None):
        try:
            version = str(package['version'])
            size = int(package['fileSize'])
            digest = package['fileMd5'].lower()
            module = ({1: 'ARM', 2: 'DSP', 3: 'BMS'} if model == 'AC60'
                      else {7: 'BMS'} if model == 'B80' else {}).get(package['firmwareType'])
            if current_version is None:
                compatible = model == 'AC60' and module == 'DSP' and re.fullmatch(r'2070\d{2}', version)
            else:
                compatible = (type(current_version) is int and current_version > 0
                              and version.isdigit() and len(version) == 6
                              and int(version) // 100 == current_version // 100
                              and int(version) > current_version)
            if (type(package['firmwareType']) is not int or not module or not compatible
                    or package.get('encrypted') or not 0 < size <= MAX_PACKAGE_BYTES
                    or not re.fullmatch(r'[a-f0-9]{32}', digest)):
                raise CloudError('unsupported_firmware_package')
            if serial is not None and not re.fullmatch(model + r'\d{8,20}', serial):
                raise CloudError('invalid_device_serial')
            if package.get('model') not in (None, model) or package.get('sn') not in (None, serial):
                raise CloudError('firmware_identity_mismatch')
            if model == 'B80' and serial is None:
                raise CloudError('invalid_device_serial')
            url = package['downloadUrl']
            parsed = urllib.parse.urlsplit(url)
            if (parsed.scheme != 'https' or parsed.hostname != 'oss.bluettipower.com'
                    or parsed.port not in (None, 443) or parsed.username):
                raise CloudError('unsupported_download_source')
        except (KeyError, ValueError, TypeError, AttributeError):
            raise CloudError('invalid_firmware_package') from None
        # File requests never receive account tokens or application credentials.
        raw, _ = self._request('GET', url, {'Accept': 'application/octet-stream'}, limit=MAX_PACKAGE_BYTES)
        if len(raw) != size or hashlib.md5(raw).hexdigest() != digest:
            raise CloudError('firmware_integrity_failed')
        sha = hashlib.sha256(raw).hexdigest()
        folder = self.config.directory
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        suffix = '_' + serial if model == 'B80' else ''
        name = f'{model}_{module}_{display_version(version)}{suffix}_{sha[:12]}.bin'
        target = folder / name
        manifest = {'model': model, 'module': module, 'version': display_version(version),
                    'firmware_id': package.get('firmwareId'), 'filename': name,
                    'bytes': size, 'md5': digest, 'sha256': sha,
                    'integrity_verified': True, 'installation_validated': False}
        if serial is not None:
            manifest['target_serial'] = serial
        for path, data in ((target, raw),
                           (target.with_suffix('.json'), json.dumps(manifest, indent=2).encode())):
            private_write(path, data)
        return manifest
