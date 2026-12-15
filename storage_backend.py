"""Private persistent object storage abstraction (local dev folder or Supabase Storage)."""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


_VALID_KEY_RE = re.compile(r'^(?:orders/\d+/)?[a-f0-9]{32}\.pdf$', re.IGNORECASE)


def active_storage_provider(is_production=False):
    """Return 'supabase' or 'local', disallowing local ephemeral disk in production."""
    explicit = (os.getenv('STORAGE_PROVIDER') or '').strip().lower()
    supabase_url = (os.getenv('SUPABASE_URL') or '').strip()
    supabase_key = (os.getenv('SUPABASE_SERVICE_ROLE_KEY') or '').strip()

    if explicit == 'supabase':
        if not supabase_url or not supabase_key:
            raise RuntimeError('STORAGE_PROVIDER=supabase requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.')
        return 'supabase'
    if explicit == 'local':
        if is_production:
            raise RuntimeError('STORAGE_PROVIDER=local is forbidden in production. Configure private Supabase Storage.')
        return 'local'
    if supabase_url and supabase_key:
        return 'supabase'
    if is_production:
        raise RuntimeError(
            'Production requires private object storage (STORAGE_PROVIDER=supabase with SUPABASE_URL and '
            'SUPABASE_SERVICE_ROLE_KEY). Local disk uploads are ephemeral on Vercel.'
        )
    return 'local'


def validate_object_key(object_key):
    """Validate and return a safe unpredictable PDF object key, or None if invalid."""
    if not object_key or not isinstance(object_key, str):
        return None
    cleaned = object_key.strip().replace('\\', '/')
    if '..' in cleaned or cleaned.startswith('/') or not _VALID_KEY_RE.fullmatch(cleaned):
        return None
    return cleaned


class LocalPDFStorage:
    """Local filesystem storage inside the private non-static UPLOAD folder."""

    provider_name = 'local'
    supports_direct_upload = False

    def __init__(self, upload_dir):
        self.upload_dir = Path(upload_dir)

    def resolve_path(self, object_key):
        valid = validate_object_key(object_key)
        if not valid:
            return None
        name = Path(valid).name
        if name != valid:
            return None
        root = self.upload_dir.resolve()
        candidate = root / name
        try:
            if candidate.is_symlink():
                return None
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved.parent != root:
            return None
        return resolved

    def put_bytes(self, object_key, data):
        valid = validate_object_key(object_key)
        if not valid:
            raise ValueError('Invalid PDF object key.')
        self.upload_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        dst = self.upload_dir.resolve() / Path(valid).name
        dst.write_bytes(data)
        return valid

    def get_bytes(self, object_key, max_bytes):
        path = self.resolve_path(object_key)
        if not path or not path.is_file():
            return None
        data = path.read_bytes()
        if len(data) > max_bytes:
            raise ValueError('PDF exceeds configured maximum upload size.')
        return data

    def exists(self, object_key):
        path = self.resolve_path(object_key)
        return bool(path and path.is_file())

    def copy(self, src_key, dst_key):
        src = self.resolve_path(src_key)
        if not src or not src.is_file():
            raise FileNotFoundError('Source PDF missing from storage.')
        return self.put_bytes(dst_key, src.read_bytes())

    def delete(self, object_key):
        path = self.resolve_path(object_key)
        if path and path.is_file():
            path.unlink(missing_ok=True)
            return True
        return False

    def health_check(self):
        return self.upload_dir.is_dir() and os.access(self.upload_dir, os.W_OK)


class SupabasePDFStorage:
    """Private Supabase Storage REST client using stdlib urllib (zero extra SDK weight)."""

    provider_name = 'supabase'
    supports_direct_upload = True

    def __init__(self, base_url, service_key, bucket='campusprint-pdfs', signed_ttl=60, timeout=15):
        self.base_url = (base_url or '').strip().rstrip('/')
        self.service_key = (service_key or '').strip()
        self.bucket = (bucket or 'campusprint-pdfs').strip()
        self.signed_ttl = max(15, min(600, int(signed_ttl or 60)))
        self.timeout = max(5, int(timeout or 15))
        if not self.base_url.startswith(('https://', 'http://')) or not self.service_key or not self.bucket:
            raise RuntimeError('Invalid Supabase Storage configuration.')

    def _headers(self, content_type='application/json'):
        headers = {
            'apikey': self.service_key,
            'Authorization': f'Bearer {self.service_key}',
        }
        if content_type:
            headers['Content-Type'] = content_type
        return headers

    def _encode_key(self, object_key):
        valid = validate_object_key(object_key)
        if not valid:
            raise ValueError('Invalid PDF object key.')
        return '/'.join(urllib.parse.quote(part, safe='') for part in valid.split('/'))

    def _full_storage_url(self, relative_or_abs):
        val = (relative_or_abs or '').strip()
        if val.startswith(('https://', 'http://')):
            return val
        if val.startswith('/storage/v1/'):
            return f'{self.base_url}{val}'
        if val.startswith('/'):
            return f'{self.base_url}/storage/v1{val}'
        return f'{self.base_url}/storage/v1/{val}'

    def _json_request(self, method, path, payload=None):
        body = json.dumps(payload).encode('utf-8') if payload is not None else None
        req = urllib.request.Request(
            f'{self.base_url}/storage/v1{path}',
            data=body,
            headers=self._headers('application/json' if body is not None else None),
            method=method,
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode('utf-8') or '{}'
            return json.loads(raw)

    def create_signed_upload_url(self, object_key, expires_in=120):
        encoded = self._encode_key(object_key)
        data = self._json_request(
            'POST',
            f'/object/upload/sign/{urllib.parse.quote(self.bucket, safe="")}/{encoded}',
            {'expiresIn': max(30, min(600, int(expires_in or 120)))},
        )
        raw_url = data.get('url') or data.get('signedURL') or ''
        if not raw_url:
            raise RuntimeError('Supabase Storage did not return a signed upload URL.')
        return self._full_storage_url(raw_url)

    def create_signed_download_url(self, object_key, expires_in=None, download_name=None):
        encoded = self._encode_key(object_key)
        ttl = max(15, min(600, int(expires_in or self.signed_ttl)))
        data = self._json_request(
            'POST',
            f'/object/sign/{urllib.parse.quote(self.bucket, safe="")}/{encoded}',
            {'expiresIn': ttl},
        )
        raw_url = data.get('signedURL') or data.get('url') or ''
        if not raw_url:
            raise RuntimeError('Supabase Storage did not return a signed download URL.')
        signed = self._full_storage_url(raw_url)
        if download_name:
            sep = '&' if '?' in signed else '?'
            signed = f'{signed}{sep}download={urllib.parse.quote(download_name, safe="")}'
        return signed

    def put_bytes(self, object_key, data):
        encoded = self._encode_key(object_key)
        req = urllib.request.Request(
            f'{self.base_url}/storage/v1/object/{urllib.parse.quote(self.bucket, safe="")}/{encoded}',
            data=data,
            headers={**self._headers('application/pdf'), 'x-upsert': 'true'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            resp.read()
        return validate_object_key(object_key)

    def get_bytes(self, object_key, max_bytes):
        encoded = self._encode_key(object_key)
        req = urllib.request.Request(
            f'{self.base_url}/storage/v1/object/authenticated/{urllib.parse.quote(self.bucket, safe="")}/{encoded}',
            headers=self._headers(None),
            method='GET',
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                chunks = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError('PDF exceeds configured maximum upload size.')
                    chunks.append(chunk)
                return b''.join(chunks)
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404):
                return None
            raise

    def exists(self, object_key):
        encoded = self._encode_key(object_key)
        req = urllib.request.Request(
            f'{self.base_url}/storage/v1/object/info/authenticated/{urllib.parse.quote(self.bucket, safe="")}/{encoded}',
            headers=self._headers(None),
            method='GET',
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status == 200
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404):
                return False
            raise

    def copy(self, src_key, dst_key):
        src_valid = validate_object_key(src_key)
        dst_valid = validate_object_key(dst_key)
        if not src_valid or not dst_valid:
            raise ValueError('Invalid source or destination object key.')
        self._json_request(
            'POST',
            '/object/copy',
            {
                'bucketId': self.bucket,
                'sourceKey': src_valid,
                'destinationKey': dst_valid,
            },
        )
        return dst_valid

    def delete(self, object_key):
        encoded = self._encode_key(object_key)
        req = urllib.request.Request(
            f'{self.base_url}/storage/v1/object/{urllib.parse.quote(self.bucket, safe="")}/{encoded}',
            headers=self._headers(None),
            method='DELETE',
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
                return True
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404):
                return False
            raise

    def health_check(self):
        try:
            data = self._json_request('GET', f'/bucket/{urllib.parse.quote(self.bucket, safe="")}')
            return bool(data and data.get('name') == self.bucket)
        except Exception:
            return False


def get_storage_backend(local_upload_dir, is_production=False):
    """Build the active storage backend from environment configuration."""
    provider = active_storage_provider(is_production=is_production)
    if provider == 'supabase':
        return SupabasePDFStorage(
            base_url=os.getenv('SUPABASE_URL', ''),
            service_key=os.getenv('SUPABASE_SERVICE_ROLE_KEY', ''),
            bucket=os.getenv('SUPABASE_STORAGE_BUCKET', 'campusprint-pdfs'),
            signed_ttl=int(os.getenv('SUPABASE_SIGNED_URL_TTL', '60')),
        )
    return LocalPDFStorage(local_upload_dir)
