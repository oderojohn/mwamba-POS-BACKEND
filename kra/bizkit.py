"""Minimal Bizkit Fiscal Invoicing API client (stdlib only).

Configuration comes from environment variables (never the database):
  BIZKIT_BASE_URL   e.g. https://etims-sandbox.biznesskit.co.ke/v1  (no trailing slash)
  BIZKIT_TOKEN      Bearer token
  KRA_PIN           business KRA PIN (sent as the Kra-Pin header)
"""
import json
import os
import time
import urllib.error
import urllib.request

TIMEOUT_SECONDS = 15


class BizkitError(Exception):
    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


def setting(name, default=''):
    return os.environ.get(name, default).strip()


def is_configured():
    return bool(setting('BIZKIT_BASE_URL') and setting('BIZKIT_TOKEN') and setting('KRA_PIN'))


def post(path, payload, *, invoice=None, action=None):
    """POST JSON to Bizkit and record the exchange in KraLog. Returns the JSON body; raises BizkitError."""
    started = time.monotonic()
    status, body, error = None, None, None
    try:
        status, body = _post(path, payload)
        return body
    except BizkitError as e:
        status, body, error = e.status, e.body, e
        raise
    finally:
        _log_call(path, payload, invoice, action, status, body, error,
                  int((time.monotonic() - started) * 1000))


def _log_call(path, payload, invoice, action, status, body, error, duration_ms):
    try:
        from .models import KraLog
        KraLog.objects.create(
            kind=KraLog.REQUEST, action=action or path.strip('/').split('/')[0],
            invoice=invoice, invoice_number=getattr(invoice, 'invoice_number', None),
            endpoint=f"POST {setting('BIZKIT_BASE_URL').rstrip('/')}/{path.lstrip('/')}"[:300],
            http_status=status, success=error is None, duration_ms=duration_ms,
            message=str(error) if error else 'OK',
            request={'headers': {'Authorization': 'Bearer ***', 'Kra-Pin': setting('KRA_PIN')}, 'body': payload},
            response=body if isinstance(body, (dict, list)) else None,
        )
    except Exception:  # noqa: BLE001  logging must never break a sale
        import logging
        logging.getLogger(__name__).exception('Could not write KRA log')


def _post(path, payload):
    if not is_configured():
        raise BizkitError('Bizkit is not configured (BIZKIT_BASE_URL, BIZKIT_TOKEN, KRA_PIN)')
    url = setting('BIZKIT_BASE_URL').rstrip('/') + '/' + path.lstrip('/')
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, default=str).encode('utf-8'),
        method='POST',
        headers={
            'Authorization': f"Bearer {setting('BIZKIT_TOKEN')}",
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Kra-Pin': setting('KRA_PIN'),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            status = resp.status
            body = _decode(resp.read())
    except urllib.error.HTTPError as e:
        body = _decode(e.read())
        msg = body.get('message') if isinstance(body, dict) else None
        raise BizkitError(msg or f'Bizkit returned HTTP {e.code}', status=e.code, body=body)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise BizkitError(f'Could not reach Bizkit: {getattr(e, "reason", e)}')
    if isinstance(body, dict) and body.get('success') is False:
        raise BizkitError(body.get('message') or 'Bizkit rejected the request', status=status, body=body)
    # Bizkit can relay KRA's raw answer with HTTP 200: resultCd other than 000/001 is a rejection
    if isinstance(body, dict) and body.get('resultCd') not in (None, '000', '001'):
        raise BizkitError(f"KRA eTIMS {body.get('resultCd')}: {body.get('resultMsg') or 'rejected'}",
                          status=status, body=body)
    return status, body


def _decode(raw):
    try:
        return json.loads(raw.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return {'raw': raw[:500].decode('utf-8', 'replace')}
