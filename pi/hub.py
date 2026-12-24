#!/usr/bin/env python3
"""Room hub: a small lights API for the iPad.

Plugs   -> MQTT, using Tasmota's own topics (cmnd/<id>/POWER, stat/<id>/POWER, tele/<id>/LWT)
Govee   -> its LAN API over UDP, also bridged to MQTT so the ESP32 panel only has to speak MQTT:
           publish ON, OFF, TOGGLE or 1-100 to room/govee/set, state comes back on stat/govee/POWER
To-dos  -> a list kept on this Pi: the morning feed's to-dos, plus whatever is added on the iPad
Browser -> HTTP on localhost only. Caddy sits in front and adds HTTPS.
"""
import hmac, json, os, secrets, socket, struct, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import paho.mqtt.client as mqtt

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = json.load(open(os.environ.get('HUB_CONFIG', '/etc/room-hub/config.json')))
DEVICES = json.load(open(os.environ.get('HUB_DEVICES', os.path.join(HERE, 'devices.json'))))
PLUGS = {d['id'] for d in DEVICES if d['type'] == 'plug'}
GOVEE = next((d for d in DEVICES if d['type'] == 'govee'), None)

changed = threading.Condition()
rev = int(time.time())          # goes up on every change, so a browser can wait for the next one
state = {d['id']: {'on': None, 'online': False} for d in DEVICES}


def update(dev, **new):
    global rev
    with changed:
        if any(state[dev].get(k) != v for k, v in new.items()):
            state[dev].update(new)
            rev += 1
            changed.notify_all()


def snapshot():
    return {'rev': rev, 'lights': [{'id': d['id'], 'name': d['name'], 'type': d['type'], 'art': d.get('art'),
                                    'all_off': bool(d.get('all_off')), **state[d['id']]} for d in DEVICES], 'todos': visible_todos()}


# ---- To-dos ----
STATE = os.environ.get('HUB_STATE', '/var/lib/room-hub')
FEED = os.environ.get('HUB_FEED', 'https://api.github.com/repos/hisheeem/room-feed/contents/today.json')
todos, feed = [], None          # a to-do: id, text, done (when, or None), feed (True if the morning feed sent it)


def load(name, default):
    try:
        with open(os.path.join(STATE, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def keep(name, value):
    path = os.path.join(STATE, name)
    with open(path + '.new', 'w') as f:
        json.dump(value, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + '.new', path)     # never half a file, even if the power goes


def visible_todos():
    now = time.time()
    shown = [t for t in todos if not t['done'] or now - t['done'] < 12 * 3600]
    return [{'id': t['id'], 'text': t['text'], 'done': bool(t['done'])} for t in sorted(shown, key=lambda t: bool(t['done']))]


def todos_changed():
    """Call with `changed` held."""
    global rev
    keep('todos.json', todos)
    rev += 1
    changed.notify_all()


def same(a, b):
    return a.strip().lower() == b.strip().lower()


def add_todo(text):
    with changed:
        if not any(same(t['text'], text) and not t['done'] for t in todos):
            todos.insert(0, {'id': secrets.token_hex(6), 'text': text, 'done': None, 'feed': False})
            todos_changed()


def check_todo(tid, done):
    with changed:
        for t in todos:
            if t['id'] == tid:
                t['done'] = time.time() if done else None
                todos_changed()
                return True
    return False


def merge_feed(texts):
    """The feed is rebuilt from the Weekly To-Do app. Something ticked off here stays ticked while the app still lists it, for a week."""
    global todos
    now = time.time()
    with changed:
        old = json.dumps(todos)
        new = [t for t in todos if (any(same(t['text'], x) for x in texts) and (not t['done'] or now - t['done'] < 7 * 86400) if t['feed']
                                    else not t['done'] or now - t['done'] < 86400)]
        for x in texts:
            if not any(same(t['text'], x) for t in new):
                new.append({'id': secrets.token_hex(6), 'text': x, 'done': None, 'feed': True})
        todos = new
        if json.dumps(todos) != old:
            todos_changed()


def feed_watch():
    global feed
    connected = False
    while True:
        try:
            req = urllib.request.Request(FEED, headers={'Authorization': 'Bearer ' + CONFIG['feed_token'], 'Accept': 'application/vnd.github.raw+json', 'User-Agent': 'room-hub'})
            with urllib.request.urlopen(req, timeout=20) as r:
                fresh = json.load(r)
            if not connected:
                connected = True
                print('Morning feed connected', flush=True)
            feed = fresh
            keep('feed.json', feed)
            merge_feed([x.strip() for x in feed.get('todos') or [] if isinstance(x, str) and x.strip()])
        except urllib.error.HTTPError as e:
            print('Morning feed refused:', e.code, '(check the token)' if e.code in (401, 403, 404) else '', flush=True)
        except (OSError, ValueError, AttributeError) as e:
            print('Morning feed failed:', e, flush=True)
        time.sleep(600)


# ---- MQTT ----
def on_connect(client, _userdata, _flags, rc, *_):
    if rc != 0:
        print('MQTT login failed:', rc, flush=True)
        return
    print('MQTT connected', flush=True)
    client.subscribe([('stat/+/POWER', 0), ('tele/+/LWT', 0), ('room/govee/set', 0)])
    for p in PLUGS:
        client.publish(f'cmnd/{p}/POWER', '')     # an empty command asks a plug for its state


def on_disconnect(*_):
    for p in PLUGS:
        update(p, online=False)


def on_message(client, _userdata, msg):
    text = msg.payload.decode('utf-8', 'replace').strip()
    if msg.topic == 'room/govee/set':
        return govee_text(text)
    kind, dev, leaf = msg.topic.split('/')
    if dev not in PLUGS:
        return
    if leaf == 'POWER' and text in ('ON', 'OFF'):
        # A retained message is only the last known state. LWT says whether the plug is really there.
        update(dev, on=text == 'ON', **({} if msg.retain else {'online': True}))
    elif leaf == 'LWT':
        update(dev, online=text == 'Online')
        if text == 'Online':
            client.publish(f'cmnd/{dev}/POWER', '')


broker = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2) if hasattr(mqtt, 'CallbackAPIVersion') else mqtt.Client()
broker.username_pw_set(CONFIG['mqtt_user'], CONFIG['mqtt_password'])
broker.on_connect, broker.on_disconnect, broker.on_message = on_connect, on_disconnect, on_message


# ---- Govee LAN API: ask on 4001 (multicast), hear on 4002, command on 4003 ----
govee_ip, govee_seen = None, 0
udp = None


def govee_send(cmd, data, addr=None):
    addr = addr or (govee_ip and (govee_ip, 4003))
    if udp and addr:
        try:
            udp.sendto(json.dumps({'msg': {'cmd': cmd, 'data': data}}).encode(), addr)
        except OSError as e:
            print('Govee send failed:', e, flush=True)


def govee_power(on):
    govee_send('turn', {'value': int(on)})
    threading.Timer(.4, govee_send, ('devStatus', {})).start()


def govee_brightness(value):
    govee_send('turn', {'value': 1})
    govee_send('brightness', {'value': value})
    threading.Timer(.4, govee_send, ('devStatus', {})).start()


def govee_text(text):
    if not GOVEE:
        return
    word = text.upper()
    if word in ('ON', 'OFF'):
        govee_power(word == 'ON')
    elif word == 'TOGGLE':
        govee_power(not state[GOVEE['id']]['on'])
    elif text.isdigit() and 1 <= int(text) <= 100:
        govee_brightness(int(text))


def govee_listen():
    global govee_ip, govee_seen
    while True:
        try:
            raw, (ip, _port) = udp.recvfrom(4096)
            msg = json.loads(raw)['msg']
            data = msg['data']
            if msg['cmd'] == 'scan' and data.get('sku') == GOVEE['sku']:
                govee_ip, govee_seen = ip, time.time()
            elif msg['cmd'] == 'devStatus' and ip == govee_ip:
                govee_seen = time.time()
                on = bool(data['onOff'])
                if on != state[GOVEE['id']]['on']:
                    broker.publish(f"stat/{GOVEE['id']}/POWER", 'ON' if on else 'OFF', retain=True)
                c = data.get('color') or {}
                rgb = [int(c.get(k, 0)) for k in 'rgb']
                # A colour temperature means plain white light, which the page draws in its own warm tone.
                update(GOVEE['id'], on=on, online=True, brightness=int(data['brightness']), color=rgb if any(rgb) and not data.get('colorTemInKelvin') else None)
        except (ValueError, KeyError, TypeError):
            pass
        except OSError as e:
            print('Govee listen failed:', e, flush=True)
            time.sleep(5)


def govee_watch():
    while True:
        if time.time() - govee_seen > 25:
            update(GOVEE['id'], online=False)
            govee_send('scan', {'account_topic': 'reserve'}, ('239.255.255.250', 4001))
            time.sleep(1)
        govee_send('devStatus', {})
        time.sleep(5)


# ---- HTTP ----
def switch(dev, on):
    if dev in PLUGS:
        broker.publish(f'cmnd/{dev}/POWER', 'ON' if on else 'OFF')
    else:
        govee_power(on)


class Api(BaseHTTPRequestHandler):
    timeout = 40

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        for k, v in (('Content-Type', 'application/json'), ('Content-Length', len(raw)), ('Cache-Control', 'no-store')):
            self.send_header(k, str(v))
        try:
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True    # The iPad stopped waiting. It asks again by itself.

    def allowed(self):
        given = self.headers.get('Authorization', '').encode()
        if hmac.compare_digest(given, f"Bearer {CONFIG['code']}".encode()):
            return True
        time.sleep(1)
        self.reply(401, {'error': 'wrong code'})
        return False

    def do_GET(self):
        url = urlparse(self.path)
        if url.path not in ('/api/lights', '/api/feed'):
            return self.reply(404, {'error': 'not found'})
        if not self.allowed():
            return
        if url.path == '/api/feed':
            return self.reply(200, feed) if feed else self.reply(404, {'error': 'no feed yet'})
        since = parse_qs(url.query).get('since', [''])[0]
        with changed:
            changed.wait_for(lambda: str(rev) != since, timeout=25)
            body = snapshot()
        self.reply(200, body)

    def do_POST(self):
        try:
            size = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(size) or b'{}') if 0 <= size <= 4000 else None
        except ValueError:
            body = None
        if not self.allowed():
            return
        if self.path == '/api/off':
            for d in DEVICES:
                if d.get('all_off'):
                    switch(d['id'], False)
            return self.reply(202, {'ok': True})
        if self.path.startswith('/api/todos'):
            if not isinstance(body, dict):
                return self.reply(400, {'error': 'bad request'})
            if self.path == '/api/todos':
                text = body.get('text')
                if not isinstance(text, str) or not text.strip() or len(text) > 200:
                    return self.reply(400, {'error': 'bad request'})
                add_todo(' '.join(text.split()))
            elif not isinstance(body.get('done'), bool):
                return self.reply(400, {'error': 'bad request'})
            elif not check_todo(self.path.removeprefix('/api/todos/'), body['done']):
                return self.reply(404, {'error': 'not found'})
            return self.reply(200, {'ok': True})
        dev = self.path.removeprefix('/api/lights/')
        if dev not in state:
            return self.reply(404, {'error': 'not found'})
        if not isinstance(body, dict):
            return self.reply(400, {'error': 'bad request'})
        if not state[dev]['online']:
            return self.reply(409, {'error': 'not responding'})
        level = body.get('brightness')
        if isinstance(body.get('on'), bool):
            switch(dev, body['on'])
        elif type(level) is int and 1 <= level <= 100 and dev not in PLUGS:
            govee_brightness(level)
        else:
            return self.reply(400, {'error': 'bad request'})
        self.reply(202, {'ok': True})

    def log_message(self, *_):
        pass


if __name__ == '__main__':
    todos, feed = load('todos.json', []), load('feed.json', None)
    if CONFIG.get('feed_token'):
        threading.Thread(target=feed_watch, daemon=True).start()
    broker.connect_async(CONFIG.get('mqtt_host', '127.0.0.1'), 1883, 30)
    broker.loop_start()
    if GOVEE:
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack('b', 2))
        udp.bind(('', 4002))
        threading.Thread(target=govee_listen, daemon=True).start()
        threading.Thread(target=govee_watch, daemon=True).start()
    server = ThreadingHTTPServer(('127.0.0.1', 8790), Api)
    server.daemon_threads = True
    server.serve_forever()
