#!/usr/bin/env python3
"""Event-driven EOS spool picker. Local Moonraker Unix JSON-RPC, stdlib only."""
import argparse
import collections
import json
import logging
import math
import re
import socket
import time
import unicodedata
from pathlib import Path

LOG = logging.getLogger('eos-spoolman')
VERSION = '1.1.1'
REMOTE = 'eos_spoolman_request'
PAGE_SIZE = 5
LABEL_LIMIT = 32


def clean(value, limit=85):
    # Never allow inventory text to inject G-code, prompt delimiters or quotes.
    return re.sub(r'[^A-Za-z0-9 ._+/#():-]', ' ', str(value or '')).strip()[:limit] or 'Unknown'


def compact(value, limit):
    """Fit a label, retaining a visible indication of truncation."""
    text = ' '.join(clean(value, 200).split())
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 3)].rstrip() + '...'


def spool_label(spool, assigned):
    f = spool['filament']
    sid = int(spool['id'])
    weight = spool.get('remaining_weight')
    grams = f'{float(weight):.0f}g' if weight is not None else '?g'
    # Keep the physical ID and weight visible, and move full vendor/name to review.
    prefix = f'#{sid}{"*" if assigned else ""} '
    suffix = f' / {compact(material_key(spool), 7)} {grams}'
    name = f.get('name') or (f.get('vendor') or {}).get('name') or 'Unknown'
    # Prefer the full name; preserve distinguishing qualifiers when shortening.
    room = max(3, LABEL_LIMIT - len(prefix) - len(suffix))
    vendor = (f.get('vendor') or {}).get('name') or ''
    full = ' '.join((str(vendor) + ' ' + str(name)).split())
    short = ' '.join(str(name).replace('(', '').replace(')', '').split())
    if len(full) <= room:
        short = full
    elif len(short) + 4 <= room and vendor:
        short = compact(vendor, 3) + ' ' + short if len(vendor) <= 3 else clean(vendor, 3) + ' ' + short
    return prefix + compact(short, room) + suffix


def material_key(spool):
    return ' '.join(str(spool['filament'].get('material') or '').split()).upper() or 'UNSPECIFIED'


def filament_colors(filament):
    # Spoolman stores multicolor hexes as a comma-separated string.
    multi = filament.get('multi_color_hexes')
    values = multi.split(',') if isinstance(multi, str) else (multi if isinstance(multi, list) else [])
    colors = []
    for value in values or [filament.get('color_hex')]:
        if isinstance(value, str) and re.fullmatch(r'#?[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?', value.strip()):
            color = value.strip().lstrip('#').upper()
            if color not in colors:
                colors.append(color)
    return colors


def number(value, label, low, high):
    if isinstance(value, bool):
        raise ValueError(f'Invalid {label}')
    try:
        n = float(value)
    except (ValueError, TypeError):
        raise ValueError(f'Missing or invalid {label}') from None
    if not math.isfinite(n) or not low <= n <= high:
        raise ValueError(f'{label} must be {low} to {high}')
    return n


def extra(spool, key, default):
    for obj in (spool, spool['filament']):
        fields = obj.get('extra') or {}
        if key in fields and fields[key] is not None:
            v = fields[key]
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except json.JSONDecodeError:
                    pass  # also accept plain-text fields from older API clients
            if v is not None and v != '':
                return v
    return default


def nozzle_profile(spool):
    # Spoolman extra fields normally contain JSON text; tolerate bounded
    # additional JSON string encoding without accepting unknown nozzle labels.
    aliases = {'ANY': 'ANY', 'UNSPECIFIED': 'ANY', 'TFN': 'TFN_040',
               'TFN_040': 'TFN_040', 'HF': 'TFN_040', 'HIGH FLOW': 'TFN_040',
               'HD': 'HARDENED_040', 'HARDENED': 'HARDENED_040',
               'HARDENED STEEL': 'HARDENED_040', 'HARDENED_040': 'HARDENED_040'}
    for scope, obj in (('spool', spool), ('filament', spool['filament'])):
        raw = (obj.get('extra') or {}).get('nozzle_type')
        value = raw
        for _ in range(4):
            if not isinstance(value, str):
                break
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                break
            if decoded == value:
                break
            value = decoded
        if value is None or value == '':
            continue
        if isinstance(value, str):
            token = ' '.join(unicodedata.normalize('NFKC', value).strip().upper().split())
            if token in aliases:
                LOG.info('v%s spool %s nozzle_type source=%s raw=%r normalized=%s profile=%s',
                         VERSION, spool['id'], scope, raw, token, aliases[token])
                return aliases[token]
            if not token:
                continue
        LOG.warning('v%s spool %s unknown nozzle_type source=%s raw=%r decoded=%r',
                    VERSION, spool['id'], scope, raw, value)
        raise ValueError(f'v{VERSION} spool {int(spool["id"])} unknown nozzle_type ({scope}): {clean(repr(value), 70)}. Expected HF or HD; see service log for raw value')
    return 'ANY'


def profile(spool):
    if spool.get('archived'):
        raise ValueError('Spool is archived')
    if spool.get('remaining_weight') is not None and float(spool['remaining_weight']) <= 0:
        raise ValueError('Spool is empty')
    f = spool['filament']
    nozzle = nozzle_profile(spool)
    return dict(spool_id=int(spool['id']), name=clean(f"{(f.get('vendor') or {}).get('name', '')} {f.get('name', '')}"),
                material=clean(f.get('material'), 40), extruder=number(f.get('settings_extruder_temp'), 'nozzle temperature', 1, 500),
                bed=number(f.get('settings_bed_temp'), 'bed temperature', 0, 200),
                chamber=number(extra(spool, 'chamber_temp', 0), 'chamber temperature', 0, 60),
                flow=number(extra(spool, 'filament_max_volumetric_speed', 15), 'volumetric flow', 0.1, 100),
                nozzle_type=nozzle, diameter=number(f.get('diameter'), 'filament diameter', 0.5, 4),
                density=number(f.get('density'), 'density', 0.1, 20))


class RPC:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(path))
        self.buf = b''
        self.seq = 0
        self.events = collections.deque()

    def read(self):
        while b'\x03' not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError('Moonraker disconnected')
            self.buf += chunk
            if len(self.buf) > 32 * 1024 * 1024:
                raise ConnectionError('RPC frame too large')
        frame, self.buf = self.buf.split(b'\x03', 1)
        return json.loads(frame)

    def call(self, method, params=None, timeout=20):
        self.seq += 1
        ident = self.seq
        self.sock.settimeout(timeout)
        try:
            self.sock.sendall(json.dumps(dict(jsonrpc='2.0', id=ident, method=method, params=params or {})).encode() + b'\x03')
            deadline = time.monotonic() + timeout
            while True:
                self.sock.settimeout(max(0.01, deadline - time.monotonic()))
                msg = self.read()
                if msg.get('id') == ident:
                    if 'error' in msg:
                        raise ValueError(str(msg['error'].get('message', 'RPC error')))
                    return msg['result']
                if msg.get('method') == REMOTE:
                    self.events.append(msg)
                if time.monotonic() > deadline:
                    raise TimeoutError('Moonraker RPC deadline exceeded')
        finally:
            self.sock.settimeout(None)

    def event(self):
        while True:
            msg = self.events.popleft() if self.events else self.read()
            if msg.get('method') == REMOTE:
                return msg['params']

    def close(self):
        self.sock.close()


def prompt(title, text, buttons, footer):
    lines = ['RESPOND TYPE=command MSG="action:prompt_end"',
             f'RESPOND TYPE=command MSG="action:prompt_begin {title}"']
    for row in ([text] if isinstance(text, str) else text):
        lines.append(f'RESPOND TYPE=command MSG="action:prompt_text {row}"')
    for kind, items in [('button', buttons), ('footer_button', footer)]:
        for label, cmd, color in items:
            lines.append(f'RESPOND TYPE=command MSG="action:prompt_{kind} {label}|{cmd}|{color}"')
    return '\n'.join(lines + ['RESPOND TYPE=command MSG="action:prompt_show"'])


class Bridge:
    def __init__(self, rpc):
        self.rpc = rpc
        self.ticket = None
        self.mode = None
        self.inventory = []
        self.selected = None
        self.assigned_id = 0
        self.materials = []
        self.material_filter = None
        self.current_page = 0

    def script(self, text, timeout=20):
        return self.rpc.call('printer.gcode.script', {'script': text}, timeout)

    def proxy(self, path, query=None):
        result = self.rpc.call('server.spoolman.proxy', dict(request_method='GET', path=path, query=query, use_v2_response=True))
        if result.get('error'):
            raise ValueError('Spoolman request failed: ' + str(result['error']))
        return result['response']

    def guard(self, ticket):
        return f'_EOS_SPOOL_GUARD TICKET={ticket}'

    def visible_inventory(self):
        return [s for s in self.inventory if self.material_filter is None or material_key(s) == self.material_filter]

    def page(self, page):
        rows = self.visible_inventory()
        count = max(1, math.ceil(len(rows) / PAGE_SIZE))
        page = max(0, min(page, count - 1))
        self.current_page = page
        t = self.ticket
        buttons = []
        for s in rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            sid = int(s['id'])
            assigned = sid == self.assigned_id
            label = spool_label(s, assigned)
            buttons.append((label, f'SPOOL_PICK TICKET={t} ID={sid}', 'info' if assigned else 'primary'))
        if page:
            buttons.append(('Prev', f'SPOOL_PAGE TICKET={t} PAGE={page-1}', 'primary'))
        if page + 1 < count:
            buttons.append(('Next', f'SPOOL_PAGE TICKET={t} PAGE={page+1}', 'primary'))
        footer = [('Filter', f'SPOOL_FILTER TICKET={t}', 'primary'), ('Cancel', f'SPOOL_CANCEL TICKET={t}', 'error')]
        text = [f'{clean(self.material_filter or "All materials", 40)}: {len(rows)} spools - Page {page+1}/{count}']
        if self.assigned_id:
            text.append(f'Assigned: #{self.assigned_id} (* marks current spool)')
        if not rows:
            text.append('No usable spools found.')
        self.script(self.guard(t) + '\n' + prompt('Select Spool', text, buttons, footer))

    def filter_menu(self, page):
        t = self.ticket
        choices = [(0, 'All materials', len(self.inventory))] + [
            (i, material, sum(material_key(s) == material for s in self.inventory))
            for i, material in enumerate(self.materials, 1)]
        count = max(1, math.ceil(len(choices) / PAGE_SIZE))
        page = max(0, min(page, count - 1))
        buttons = []
        for i, label, n in choices[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            active = (i == 0 and self.material_filter is None) or (i > 0 and self.material_filter == label)
            buttons.append((f'{compact(label, 24)} ({n})', f'SPOOL_FILTER TICKET={t} ID={i}', 'info' if active else 'primary'))
        if page:
            buttons.append(('Previous', f'SPOOL_FILTER TICKET={t} PAGE={page-1}', 'primary'))
        if page + 1 < count:
            buttons.append(('Next', f'SPOOL_FILTER TICKET={t} PAGE={page+1}', 'primary'))
        self.script(self.guard(t) + '\n' + prompt('Filter by Material', f'Page {page+1}/{count}. Choose a material.', buttons,
                    [('Back', f'SPOOL_PAGE TICKET={t} PAGE={self.current_page}', 'primary'), ('Cancel', f'SPOOL_CANCEL TICKET={t}', 'error')]))

    def args(self, p):
        return ' '.join(f'{k.upper()}={p[k]}' for k in ('spool_id','extruder','bed','chamber','flow','nozzle_type','diameter','density'))

    def validate(self, p):
        self.script(self.guard(self.ticket) + '\n_EOS_SPOOL_VALIDATE ' + self.args(p))

    def confirm_prompt(self, p, colors=None):
        self.validate(p)
        self.selected = p
        t = self.ticket
        msg = [f"#{p['spool_id']} - {p['name']}",
               f"Material: {p['material']}  /  Type: {p['nozzle_type']}",
               f"Nozzle: {p['extruder']:g} C  /  Bed: {p['bed']:g} C",
               f"Chamber: {p['chamber']:g} C  /  Flow: {p['flow']:g} mm3/s"]
        if colors:
            msg.append('Color RGB: ' + ', '.join(colors[:3]) + (', more' if len(colors) > 3 else ''))
        if self.mode == 'LOAD':
            msg.extend(['Remove old filament if present.', 'Insert selected filament, then confirm to load.'])
        else:
            msg.append('Confirm spool is installed. No extrusion.')
        self.script(self.guard(t) + '\n' + prompt('Confirm Spool', msg, [('Load spool' if self.mode == 'LOAD' else 'Assign spool', f'SPOOL_CONFIRM TICKET={t} ID={p["spool_id"]}', 'primary')], [('Back', f'SPOOL_PAGE TICKET={t} PAGE={self.current_page}', 'primary'), ('Cancel', f'SPOOL_CANCEL TICKET={t}', 'error')]))

    def commit(self, p):
        self.validate(p)
        t = self.ticket
        # Activate tracking before extrusion. If activation fails, never load.
        self.script(self.guard(t) + '\n_EOS_SPOOL_LOCK')
        if self.mode == 'REFRESH':
            result = self.rpc.call('server.spoolman.get_spool_id')
        else:
            result = self.rpc.call('server.spoolman.post_spool_id', {'spool_id': p['spool_id']})
        if result.get('spool_id') != p['spool_id']:
            raise ValueError('Moonraker did not confirm active spool')
        # Names are sanitized above and only trusted numeric/profile fields enter G-code.
        cmd = f'_EOS_SPOOL_COMMIT TICKET={t} MODE={self.mode} {self.args(p)} NAME="{p["name"]}" MATERIAL="{p["material"]}"'
        self.script(cmd, timeout=600)
        self.ticket = self.selected = None

    def handle(self, e):
        op, t = e['op'], int(e['ticket'])
        if op == 'open':
            self.ticket, self.mode, self.selected = t, e['mode'], None
            if self.mode not in ('LOAD','ASSIGN','REFRESH'):
                raise ValueError('Unknown picker mode')
            self.script(self.guard(t))
            if self.mode == 'REFRESH':
                sid = int(e['spool_id'])
                if self.rpc.call('server.spoolman.get_spool_id').get('spool_id') != sid:
                    raise ValueError('Active spool differs from EOS cache; use SET_FILAMENT')
                self.commit(profile(self.proxy(f'/v1/spool/{sid}')))
                return
            rows = self.proxy('/v1/spool', 'allow_archived=false')
            self.inventory = sorted((s for s in rows if not s.get('archived') and (s.get('remaining_weight') is None or float(s['remaining_weight']) > 0)), key=lambda s: int(s['id']))
            # This is EOS's saved assignment, not a hardware presence sensor.
            self.assigned_id = int(e.get('assigned_id', 0))
            self.inventory.sort(key=lambda s: (int(s['id']) != self.assigned_id, int(s['id'])))
            self.materials = sorted({material_key(s) for s in self.inventory})
            self.material_filter = None
            self.page(0)
        elif t != self.ticket:
            return  # stale prompt from another interface or before a restart
        elif op == 'page':
            self.selected = None
            self.page(int(e['page']))
        elif op == 'filter':
            self.selected = None
            choice = int(e['spool_id'])
            if choice == -1:
                self.filter_menu(int(e['page']))
            elif 0 <= choice <= len(self.materials):
                self.material_filter = self.materials[choice - 1] if choice else None
                self.page(0)
            else:
                raise ValueError('Unknown material filter')
        elif op == 'pick':
            sid = int(e['spool_id'])
            if sid not in {int(s['id']) for s in self.inventory}:
                raise ValueError('Spool not in current inventory')
            spool = self.proxy(f'/v1/spool/{sid}')
            self.confirm_prompt(profile(spool), filament_colors(spool['filament']))
        elif op == 'confirm':
            sid = int(e['spool_id'])
            if not self.selected or self.selected['spool_id'] != sid:
                raise ValueError('Choose a spool again before confirming')
            spool = self.proxy(f'/v1/spool/{sid}')
            p = profile(spool)
            if p != self.selected:
                self.confirm_prompt(p, filament_colors(spool['filament']))  # require renewed confirmation if edited
            else:
                self.commit(p)

    def run(self):
        self.rpc.call('server.connection.identify', dict(client_name='eos-spoolman', version=VERSION, type='agent', url='https://github.com/RunningOffCaffeine/Eosv2.8789'))
        self.rpc.call('connection.register_remote_method', {'method_name': REMOTE})
        LOG.info('EOS Spoolman v%s registered %s; waiting for macros; script=%s', VERSION, REMOTE, Path(__file__).resolve())
        while True:
            event = self.rpc.event()
            try:
                self.handle(event)
            except ValueError as exc:
                LOG.warning('Request failed: %s', exc)
                t = int(event['ticket'])
                try:
                    self.script(f'_EOS_SPOOL_ERROR TICKET={t}\n' + prompt('Spoolman Error', clean(exc, 180) + '. No automatic retry. Check spool and tracking before retrying.', [], [('Close', f'SPOOL_CANCEL TICKET={t}', 'error')]))
                except ValueError:
                    LOG.info('Ignoring stale request or printer not ready')
                self.selected = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=f'EOS Spoolman {VERSION}')
    parser.add_argument('--socket', type=Path, default=Path.home() / 'printer_data/comms/moonraker.sock')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    while True:
        rpc = None
        try:
            rpc = RPC(args.socket)
            Bridge(rpc).run()
        except (OSError, ValueError, KeyError, TypeError, ConnectionError) as exc:
            LOG.warning('Connection/request interrupted: %s; reconnecting in 5s', exc)
        finally:
            if rpc:
                rpc.close()
        time.sleep(5)


if __name__ == '__main__':
    main()
