"""Local stand-in for the Bizkit API, for development only.

    python kra/mock_bizkit.py --port 8099 --webhook http://127.0.0.1:8001/api/kra/webhooks/<secret>/

Point the backend at it with BIZKIT_BASE_URL=http://127.0.0.1:8099/v1. It checks the
Authorization and Kra-Pin headers, answers /save-item and /save-transaction-sale like
Bizkit, and ~2 s later posts a webhook with test eTIMS data (signature, CU numbers),
so the full flow (pending -> sent -> confirmed -> QR code) can be tried locally.
Set MOCK_BIZKIT_FAIL=1 to make every call fail (to try retries).
"""
import argparse
import hashlib
import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get('BIZKIT_TOKEN', 'local-dev-token')
counter = {'receipt': 100}


def send_webhook(url, data):
    time.sleep(2)
    body = json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, method='POST', headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            print(f'  webhook -> {r.status} {r.read()[:200]!r}', flush=True)
    except Exception as e:  # noqa: BLE001
        print(f'  webhook failed: {e}', flush=True)


class Handler(BaseHTTPRequestHandler):
    webhook_url = None

    def _reply(self, code, payload):
        out = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get('Content-Length') or 0)
        try:
            data = json.loads(self.rfile.read(length) or b'{}')
        except ValueError:
            return self._reply(400, {'success': False, 'error_code': 'VALIDATION_ERROR', 'message': 'Invalid JSON'})
        print(f'{datetime.now():%H:%M:%S} POST {self.path}', flush=True)
        if self.headers.get('Authorization') != f'Bearer {TOKEN}':
            return self._reply(401, {'success': False, 'error_code': 'UNAUTHORIZED', 'message': 'Invalid API token'})
        pin = self.headers.get('Kra-Pin', '')
        if not pin:
            return self._reply(400, {'success': False, 'error_code': 'VALIDATION_ERROR', 'message': 'Kra-Pin header missing'})
        if os.environ.get('MOCK_BIZKIT_FAIL') == '1':
            return self._reply(503, {'success': False, 'error_code': 'ETIMS_UNAVAILABLE', 'message': 'eTIMS is unavailable'})

        if '/save-item/' in self.path:
            return self._reply(200, {'success': True, 'message': 'Item saved successfully.'})

        if '/save-transaction-sale/' in self.path:
            missing = [k for k in ('invoice_number', 'item_list', 'total_amount') if k not in data]
            if missing or not data.get('item_list'):
                return self._reply(422, {'success': False, 'error_code': 'VALIDATION_ERROR',
                                         'message': f'Missing fields: {missing or ["item_list"]}'})
            counter['receipt'] += 1
            n = counter['receipt']
            sig = hashlib.sha1(f"{pin}{data['invoice_number']}".encode()).hexdigest()[:16].upper()
            sig = '-'.join(sig[i:i + 4] for i in range(0, 16, 4))
            if self.webhook_url:
                threading.Thread(target=send_webhook, daemon=True, args=(self.webhook_url, {
                    'message': 'Transaction successfully transmitted to eTIMS',
                    'tax_pin': pin,
                    'transaction_type': 'CREDIT_NOTE' if data.get('original_invoice_number') else 'TAX_INVOICE',
                    'invoice_number': str(data['invoice_number']),
                    'transaction_tracking_number': data.get('tracking_number'),
                    'received_at': datetime.now(timezone.utc).isoformat(),
                    'transmitted_at': datetime.now(timezone.utc).isoformat(),
                    'etims_total_receipt_number': str(n),
                    'etims_current_receipt_number': str(n),
                    'etims_receipt_signature': sig,
                    'etims_internal_data': f'TE68-SLA2-{n:04d}-EAV3-N569-88LJ-Q7',
                    'etims_control_unit_serial_number': 'KRACU0100000001',
                    'etims_control_unit_invoice_number': str(n),
                    'etims_control_unit_date_time': datetime.now(timezone.utc).isoformat(),
                })).start()
            return self._reply(200, {'success': True, 'message': 'Sales transaction submitted successfully.',
                                     'etims_reference': f'SBX-{n}'})

        return self._reply(404, {'success': False, 'error_code': 'NOT_FOUND', 'message': f'No route {self.path}'})

    def log_message(self, *args):  # quiet default logging
        pass


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8099)
    ap.add_argument('--webhook', default=None)
    args = ap.parse_args()
    Handler.webhook_url = args.webhook
    print(f'Mock Bizkit on http://127.0.0.1:{args.port}/v1  (webhook -> {args.webhook})', flush=True)
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
