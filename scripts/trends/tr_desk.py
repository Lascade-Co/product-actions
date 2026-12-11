"""Durable signed desk state. Preview state is persisted in isolated namespaces."""
import json
from datetime import datetime, timedelta, timezone
from tr_site import SiteError, form_encode

# Dispatches arrive every 30 minutes and GitHub's fallback schedule can run late; a stage whose interval
# has nearly passed is treated as due rather than waiting a whole extra cycle.
DUE_TOLERANCE = timedelta(minutes=30)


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

    def _last(self, name):
        last = self.get('lastrun', name)
        return datetime.fromisoformat(last.replace('Z', '+00:00')) if last else None

    def due(self, name, interval_hours, now):
        """Due once the interval has passed, less DUE_TOLERANCE, so dispatch jitter (a late run followed by
        an on-time one) does not skip a whole cycle."""
        last = self._last(name)
        return not last or now - last >= timedelta(hours=interval_hours) - DUE_TOLERANCE

    def mark_success(self, name, now, interval_hours=None):
        """Record a run. With `interval_hours`, a run that came early within the tolerance records the
        scheduled time (previous + interval), so the stage never runs more often than once per interval."""
        stamp = now
        if interval_hours is not None:
            last = self._last(name)
            if last and now < last + timedelta(hours=interval_hours):
                stamp = last + timedelta(hours=interval_hours)
        self.put('lastrun', name, iso(stamp))
        return stamp
