"""Durable signed desk state. Preview state is persisted in isolated namespaces."""
import json
from datetime import datetime, timedelta, timezone
from tr_site import SiteError, form_encode


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


class DeskClient:
    def __init__(self, site, dry=False):
        self.site, self.dry = site, dry

    def _ns(self, ns):
        return ('dry:' if self.dry else '') + ns

    def _response(self, response, what):
        self.site._check(response, what)
        if response.status_code != 200:
            raise SiteError(f'{what}: HTTP {response.status_code}', response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise SiteError(f'{what}: invalid JSON') from exc

    def get(self, ns, key, default=None):
        path = '/api/trends/desk?' + form_encode([('ns', self._ns(ns)), ('key', key)])
        response = self.site._send('GET', path)
        if response.status_code == 404:
            return default
        data = self._response(response, 'desk read')
        if 'value' not in data:
            raise SiteError('desk read: no value')
        return data['value']

    def list(self, ns):
        path = '/api/trends/desk?' + form_encode([('ns', self._ns(ns))])
        data = self._response(self.site._send('GET', path), 'desk list')
        if not isinstance(data.get('items'), list):
            raise SiteError('desk list: no items')
        return data['items']

    def put(self, ns, key, value, expires_at=None):
        body = json.dumps({'ns': self._ns(ns), 'key': key, 'value': value,
                           'expiresAt': expires_at}, ensure_ascii=False).encode()
        return self._response(self.site._send('PUT', '/api/trends/desk', body, 'application/json'), 'desk write')

    def delete(self, ns, key):
        path = '/api/trends/desk?' + form_encode([('ns', self._ns(ns)), ('key', key)])
        return self._response(self.site._send('DELETE', path), 'desk delete')

    def due(self, name, interval_hours, now):
        last = self.get('lastrun', name)
        return not last or now - datetime.fromisoformat(last.replace('Z', '+00:00')) >= timedelta(hours=interval_hours)

    def mark_success(self, name, now):
        self.put('lastrun', name, iso(now))
