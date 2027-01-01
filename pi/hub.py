#!/usr/bin/env python3
"""Room hub: a small lights API for the iPad.

Plugs   -> MQTT, using Tasmota's own topics (cmnd/<id>/POWER, stat/<id>/POWER, tele/<id>/LWT)
Govee   -> its LAN API over UDP, also bridged to MQTT so the ESP32 panel only has to speak MQTT:
           publish ON, OFF, TOGGLE or 1-100 to room/govee/set, state comes back on stat/govee/POWER
To-dos  -> a list kept on this Pi. Changes go to hub.json in the private room-feed repo, and a scheduled task
           copies them to and from the Weekly To-Do app (see sync.py there)
Browser -> HTTP on localhost only. Caddy sits in front and adds HTTPS.
"""
import base64, datetime, hmac, json, os, re, secrets, socket, struct, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import paho.mqtt.client as mqtt

try:
    from jarvis import Jarvis, Trouble
except Exception as e:      # the lights must work even if this part is broken
    print(f'Jarvis is off: {e}', flush=True)
    Jarvis, Trouble = None, RuntimeError

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = json.load(open(os.environ.get('HUB_CONFIG', '/etc/room-hub/config.json')))
DEVICES = json.load(open(os.environ.get('HUB_DEVICES', os.path.join(HERE, 'devices.json'))))
SCENES = json.load(open(os.environ.get('HUB_SCENES', os.path.join(HERE, 'scenes.json'))))
MANUAL = {d['id'] for d in DEVICES if d.get('manual')}     # has its own power button: the plug can cut it, but not start it
PLUGS = {d['id'] for d in DEVICES if d['type'] == 'plug'}
GOVEE = next((d for d in DEVICES if d['type'] == 'govee'), None)

jarvis = None      # the voice assistant, if it has its keys (see jarvis.py)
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
                                    'all_off': bool(d.get('all_off')), 'manual': d['id'] in MANUAL, **state[d['id']]} for d in DEVICES], 'version': version, 'update': update_state, 'todos': visible_todos(), 'jarvis': bool(jarvis and jarvis.ready), 'synced': synced, 'scenes': SCENES,
            'sleep_left': max(0, round(sleep_until - time.time())) if sleep_until else 0}


# ---- Files ----
STATE = os.environ.get('HUB_STATE', '/var/lib/room-hub')
REPO = os.environ.get('HUB_REPO', 'https://api.github.com/repos/hisheeem/room-feed/contents/')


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


def bump():
    """Tell every waiting page. Call with `changed` held."""
    global rev
    rev += 1
    changed.notify_all()


# ---- To-dos ----
# id, text, done (when, in ms, or None), at (when it last changed here, in ms; 0 if it came from the app).
# A change newer than `ack` has not reached the app yet, so it wins over whatever the app says.
todos, ack, synced, feed = [], 0, None, None
unsent = threading.Event()


def ms():
    return int(time.time() * 1000)


def visible_todos():
    shown = [t for t in todos if not t['done'] or ms() - t['done'] < 12 * 3600e3]
    return [{'id': t['id'], 'text': t['text'], 'done': bool(t['done'])} for t in sorted(shown, key=lambda t: bool(t['done']))]


def keep_todos():
    keep('todos.json', {'items': todos, 'ack': ack, 'synced': synced})
    bump()


def load_todos():
    global todos, ack, synced
    saved = load('todos.json', {})
    if isinstance(saved, list):     # the first version of this file
        saved = {'items': [{'id': 'hub-' + t['id'], 'text': t['text'], 'done': t['done'] and int(t['done'] * 1000), 'at': ms()} for t in saved if not t['feed']]}
    todos, ack, synced = saved.get('items', []), saved.get('ack', 0), saved.get('synced')
    if any(t['at'] > ack for t in todos):
        unsent.set()


def add_todo(text):
    with changed:
        if not any(t['text'].lower() == text.lower() and not t['done'] for t in todos):
            todos.insert(0, {'id': 'hub-' + secrets.token_hex(6), 'text': text, 'done': None, 'at': ms()})
            keep_todos()
            unsent.set()


def check_todo(tid, done):
    with changed:
        for t in todos:
            if t['id'] == tid:
                if bool(t['done']) != done:
                    t['done'] = ms() if done else None
                    t['at'] = ms()
                    keep_todos()
                    unsent.set()
                return True
    return False


def merge(app):
    global todos, ack, synced
    with changed:
        before = json.dumps([todos, ack, synced])
        ack, synced = max(ack, app['ack']), app.get('synced')
        mine = {t['id']: t for t in todos}
        listed = {x['id'] for x in app['items']}
        extra = [t for t in todos if t['id'] not in listed and (t['at'] > ack or t['done'] and ms() - t['done'] < 12 * 3600e3)]
        todos = extra + [mine[x['id']] if x['id'] in mine and mine[x['id']]['at'] > ack else {'id': x['id'], 'text': x['text'], 'done': None, 'at': 0} for x in app['items']]
        if json.dumps([todos, ack, synced]) != before:
            keep_todos()


# ---- The private room-feed repo on GitHub ----
def github(name, put=None, raw=True):
    req = urllib.request.Request(REPO + name, method='PUT' if put else 'GET', data=json.dumps(put).encode() if put else None, headers={
        'Authorization': 'Bearer ' + CONFIG['feed_token'], 'User-Agent': 'room-hub', 'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def attempt(what, job):
    try:
        return job() or True
    except urllib.error.HTTPError as e:
        print(what, 'refused:', e.code, '(check the token)' if e.code in (401, 403, 404) else '', flush=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(what, 'failed:', repr(e), flush=True)


album = None         # today's record, picked by the "Daily album pick" task


def read_album():
    global album
    try:
        new = github('album.json')
    except urllib.error.HTTPError as e:
        if e.code == 404:       # no pick yet
            return
        raise
    if new != album:
        with changed:
            album = new
            keep('album.json', album)
            bump()


def good_records(records):
    def ok(x):
        return (isinstance(x, dict) and set(x) <= {'uri', 'name', 'by', 'art', 'n'} and isinstance(x.get('uri'), str)
                and re.fullmatch(r'spotify:(playlist|album):[A-Za-z0-9]{22}', x['uri']) and isinstance(x.get('n', 0), int)
                and all(isinstance(x.get(k, ''), str) and len(x.get(k, '')) <= 400 for k in ('name', 'by', 'art'))
                and (not x.get('art') or x['art'].startswith('https://')))
    return isinstance(records, list) and len(records) <= 6 and all(ok(x) for x in records)


def read_records():         # a new set of records sent from Claude. Each one is used once, so later swaps on the iPad stay.
    try:
        new = github('records.json')
    except urllib.error.HTTPError as e:
        if e.code == 404:       # never sent any
            return
        raise
    if new['rev'] == load('records-rev.json', None):
        return
    if good_records(new['records']):
        keep('records.json', new['records'])
    else:
        print('Records in the feed are not valid, skipped', flush=True)
    keep('records-rev.json', new['rev'])


def read_feed():
    global feed
    feed = github('today.json')
    keep('feed.json', feed)


def feed_watch():
    said = False
    while True:
        ok = attempt('Morning feed', read_feed)
        attempt('To-do list', lambda: merge(github('todos.json')))
        attempt('Album pick', read_album)
        attempt('Records', read_records)
        if ok and not said:
            said = True
            print('Morning feed connected', flush=True)
        time.sleep(300)


def send_todos():
    with changed:
        out = [t for t in todos if t['at'] > ack]
        body = {'v': 1, 'seq': max([t['at'] for t in out], default=ack), 'items': out}
    put = {'message': 'To-dos from the hub', 'content': base64.b64encode(json.dumps(body, ensure_ascii=False, indent=1).encode()).decode()}
    try:
        put['sha'] = github('hub.json', raw=False)['sha']
    except urllib.error.HTTPError as e:
        if e.code != 404:       # 404: the file isn't there yet
            raise
    github('hub.json', put)


def send_watch():
    while True:
        unsent.wait()
        time.sleep(float(os.environ.get('HUB_SEND_WAIT', 45)))      # several taps in a row make one commit
        unsent.clear()
        if not attempt('To-do sync', send_todos):
            time.sleep(120)
            unsent.set()


# ---- Updates. This program can't install anything itself: it leaves a request, and a root service does the rest (update.sh). ----
VERSION_URL = os.environ.get('HUB_VERSION_URL', 'https://api.github.com/repos/hisheeem/room-radio/commits/pi-hub')
updating, update_state = 0, None      # update_state: None, 'ready', 'running' or 'failed'


def local(name):
    try:
        with open(os.path.join(HERE, name)) as f:
            return f.read().strip()
    except OSError:
        return ''


version = local('VERSION')


def set_update(new):
    global update_state
    with changed:
        if update_state != new:
            update_state = new
            bump()


def ask_update():
    global updating
    updating = time.time()
    set_update('running')
    with open(os.path.join(STATE, 'update-request'), 'w'):
        pass


def newest():
    req = urllib.request.Request(VERSION_URL, headers={'Accept': 'application/vnd.github.sha', 'User-Agent': 'room-hub'})
    with urllib.request.urlopen(req, timeout=20) as r:
        sha = r.read(100).decode().strip()
    if len(sha) == 40:
        if sha == version:
            set_update(None)
        elif update_state != 'failed':
            set_update('ready')


def update_watch():
    global updating
    try:        # a failed update puts this version back and starts it again
        last = json.loads(local('update-status.json'))
        if not last['ok'] and time.time() - last['at'] < 120:
            set_update('failed')
    except (ValueError, KeyError, TypeError):
        pass
    checked = 0
    while True:
        if updating:
            try:
                last = json.loads(local('update-status.json'))
            except ValueError:
                last = {}
            if last.get('at', 0) >= int(updating) and not last.get('ok') or time.time() - updating > 600:
                updating = 0
                set_update('failed')
        elif time.time() - checked > 300:
            checked = time.time()
            attempt('Update check', newest)
        time.sleep(2)


# ---- Scenes and the sleep timer ----
sleep_until = 0


def set_sleep(minutes):
    global sleep_until
    with changed:
        sleep_until = time.time() + minutes * 60 if minutes else 0
        keep('sleep.json', sleep_until)
        bump()


def all_off():
    for d in DEVICES:
        if d.get('all_off'):
            switch(d['id'], False)


def run_scene(scene):
    for dev, want in scene['set'].items():
        if dev not in state or not state[dev]['online'] or dev in MANUAL and want:
            continue
        if type(want) is int and dev not in PLUGS:
            govee_brightness(want)
        else:
            switch(dev, bool(want))
    set_sleep(scene.get('off_in', 0))


def sleep_watch():
    while True:
        time.sleep(1)
        if sleep_until and time.time() >= sleep_until:
            print('Sleep timer: lights off', flush=True)
            all_off()
            set_sleep(0)


def power_watch():
    """Ask a plug how much its device is really using. A warmer waiting for its own button uses almost nothing."""
    while True:
        for p in MANUAL & PLUGS:
            if state[p]['online'] and state[p]['on']:
                broker.publish(f'cmnd/{p}/Status', '10')
        time.sleep(4)


# ---- MQTT ----
def on_connect(client, _userdata, _flags, rc, *_):
    if rc != 0:
        print('MQTT login failed:', rc, flush=True)
        return
    print('MQTT connected', flush=True)
    client.subscribe([('stat/+/POWER', 0), ('stat/+/STATUS10', 0), ('tele/+/LWT', 0), ('room/govee/set', 0), ('room/health', 0)])
    client.publish('room/health', 'ON')
    for p in PLUGS:
        client.publish(f'cmnd/{p}/POWER', '')     # an empty command asks a plug for its state


def on_disconnect(*_):
    for p in PLUGS:
        update(p, online=False)


heard = False       # a message went all the way through, so the light code works


def on_message(client, userdata, msg):
    global heard
    handle_message(client, userdata, msg)
    heard = True


def handle_message(client, _userdata, msg):
    text = msg.payload.decode('utf-8', 'replace').strip()
    if msg.topic == 'room/govee/set':
        return govee_text(text)
    if msg.topic == 'room/health':       # our own hello, run through the same code as a plug's
        return update(DEVICES[0]['id'])
    kind, dev, leaf = msg.topic.split('/')
    if dev not in PLUGS:
        return
    if leaf == 'STATUS10':
        try:
            update(dev, working=float(json.loads(text)['StatusSNS']['ENERGY']['Power']) > 4)
        except (ValueError, KeyError, TypeError):
            pass        # this plug has no power meter
    elif leaf == 'POWER' and text in ('ON', 'OFF'):
        # A retained message is only the last known state. LWT says whether the plug is really there.
        update(dev, on=text == 'ON', **({'working': None} if dev in MANUAL and state[dev]['on'] is not (text == 'ON') else {}), **({} if msg.retain else {'online': True}))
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


# ---- Planes near Uptown, for the big window view ----
# Positions come from adsb.fi (personal use, at most 1 request a second), routes from adsbdb.com.
# Nothing is fetched unless a page is asking, and pages share one answer for a few seconds.
SKY_URL = os.environ.get('HUB_SKY', 'https://opendata.adsb.fi/api/v3/lat/35.215/lon/-80.843/dist/20')
ROUTE_URL = os.environ.get('HUB_ROUTES', 'https://api.adsbdb.com/v0/callsign/')
sky_lock = threading.Lock()
sky = {'at': 0.0, 'planes': [], 'wait': 0.0}
routes = {}          # callsign: (when, route or None). Only kept in memory.
wanted = []


def fetch(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'room-hub (personal display)', 'Accept': 'application/json'}), timeout=6) as r:
        return json.load(r)


def number(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def tidy_plane(a, now):
    alt, lat, lon = number(a.get('alt_baro')), number(a.get('lat')), number(a.get('lon'))
    age = number(a.get('seen_pos')) or 0
    if alt is None or lat is None or lon is None or alt < 250 or age > 30:      # "ground", no position, or an old one
        return None
    rate = number(a.get('baro_rate'))
    call = str(a.get('flight') or '').strip()
    return {'id': str(a.get('hex')), 'call': call if re.fullmatch(r'[A-Z0-9]{2,8}', call) else '', 'reg': str(a.get('r') or '')[:10], 'type': str(a.get('t') or '')[:4], 'desc': str(a.get('desc') or '')[:60],
            'kind': str(a.get('category') or '')[:2], 'lat': lat, 'lon': lon, 'alt': alt, 'gs': number(a.get('gs')) or 0, 'track': number(a.get('track')) or 0,
            'rate': rate if rate is not None else number(a.get('geom_rate')) or 0, 'seen': now - age}


def planes_now():
    with sky_lock:       # Two iPads asking at once still make one request.
        now = time.time()
        if now - sky['at'] > 6 and now > sky['wait']:
            try:
                got = fetch(SKY_URL)
                sky['planes'] = [p for p in (tidy_plane(a, now) for a in got.get('ac') or got.get('aircraft') or []) if p]
                sky['at'] = now
            except (OSError, ValueError, AttributeError, TypeError) as e:
                sky['wait'] = now + 60 if isinstance(e, urllib.error.HTTPError) else now + 15       # Back off instead of hammering a free service.
                print('Planes failed:', repr(e), flush=True)
        now, fresh = time.time(), time.time() - sky['at'] < 45
        out = []
        for p in sky['planes'] if fresh else []:
            known = routes.get(p['call'])
            if re.fullmatch(r'[A-Z]{3}\d\w*', p['call']) and (not known or now - known[0] > 6 * 3600) and p['call'] not in wanted and len(wanted) < 60:
                wanted.append(p['call'])
            out.append({**{k: v for k, v in p.items() if k != 'seen'}, 'age': round(now - p['seen'], 1), 'route': known[1] if known else None})
        return {'ok': fresh, 'planes': out}


def route_watch():
    """Looks up one route at a time, and not more than about one a second."""
    while True:
        time.sleep(1.2)
        if not wanted:
            continue
        call = wanted[0]
        route, when = None, time.time()
        try:
            f = fetch(ROUTE_URL + call)['response']['flightroute']
            end = lambda a: {'code': a['iata_code'], 'city': a['municipality'], 'lat': a['latitude'], 'lon': a['longitude']}
            route = {'from': end(f['origin']), 'to': end(f['destination']), 'airline': (f.get('airline') or {}).get('name')}
        except urllib.error.HTTPError as e:
            if e.code != 404:
                when -= 6 * 3600 - 600      # try this one again in ten minutes
                time.sleep(20)
        except (OSError, ValueError, KeyError, TypeError):
            when -= 6 * 3600 - 600
        if len(routes) > 2000:
            routes.clear()
        routes[call] = (when, route)
        wanted.remove(call)


# ---- HTTP ----
def switch(dev, on):
    if dev in PLUGS:
        broker.publish(f'cmnd/{dev}/POWER', 'ON' if on else 'OFF')
    else:
        govee_power(on)


# ---- What the voice assistant can see and do ----
CALLED = {'floor': ', the floor lamp', 'table': ', the nightstand lamp'}


def agenda():
    """Calendar events and work shifts from the morning feed. Each line has its date, so an old feed can't pass for today."""
    if not isinstance(feed, dict) or not feed.get('date'):
        return 'Calendar: not available right now. Say so if he asks about his day.'
    day = datetime.date.fromisoformat(feed['date'])

    def line(day, events):
        said = [f"{e.get('title', '')}" + (f" at {datetime.datetime.fromisoformat(e['start']):%I:%M %p}".replace(' 0', ' ') if e.get('start') else ' (all day)') for e in events or []]
        return f'{day:%A, %B %d} ({day}): ' + ('; '.join(said) or 'nothing')
    return ('Calendar and work shifts, made at ' + str(feed.get('generated', ''))[:16].replace('T', ' ') + '. It only covers these two dates, and work shifts only show for the first one:\n'
            + line(day, feed.get('events')) + '\n' + line(day + datetime.timedelta(1), feed.get('tomorrow')))


def safe_agenda():
    try:
        return agenda()
    except (KeyError, TypeError, ValueError, AttributeError):
        return 'Calendar: not readable right now.'


def room_now():
    lights = [f"{d['id']} ({d['name']}{CALLED.get(d.get('art'), '')}): " + ('not responding' if not state[d['id']]['online'] else 'on' if state[d['id']]['on'] else 'off') + (', can dim' if d['id'] not in PLUGS else '')
              + (', has its own power button, so it can only be turned off from here' if d['id'] in MANUAL else '') for d in DEVICES]
    return ('Lights: ' + '; '.join(lights) + '.\nScenes: ' + ', '.join(f"{s['id']} ({s['name']})" for s in SCENES)
            + '.\nTo-do list: ' + ('; '.join(f"{t['id']}: {t['text']}" + (' (done)' if t['done'] else '') for t in visible_todos()) or 'empty') + '.\n' + safe_agenda())


def room_do(name, given, page):
    if name == 'set_light':
        dev, level = given['id'], given.get('brightness')
        if dev not in state:
            return 'No such light.'
        if not state[dev]['online']:
            return 'That light is not responding.'
        if dev in MANUAL and given['on']:
            return 'That one has its own power button. He has to press it himself.'
        if given['on'] and type(level) is int and dev not in PLUGS:
            govee_brightness(min(100, max(1, level)))
        else:
            switch(dev, bool(given['on']))
        return 'Done.'
    if name == 'all_lights_off':
        all_off()
        set_sleep(0)
        return 'Done.'
    if name == 'run_scene':
        scene = next((x for x in SCENES if x['id'] == given['id']), None)
        if not scene:
            return 'No such scene.'
        run_scene(scene)
        if scene.get('dim'):
            page.append({'night': True})
        return 'Done.' + (f" The lights go off in {scene['off_in']} minutes." if scene.get('off_in') else '')
    if name == 'lights_off_later':
        if type(given['minutes']) is not int or not 0 <= given['minutes'] <= 240:
            return 'It only goes up to 240 minutes.'
        set_sleep(given['minutes'])
        return 'Done.'
    if name == 'add_todo':
        text = ' '.join(str(given['text']).split())[:200]
        if not text:
            return 'There was nothing to add.'
        add_todo(text)
        return 'Done.'
    if name == 'check_todo':
        return 'Done.' if check_todo(given['id'], bool(given['done'])) else 'No such to-do.'
    return 'No such tool.'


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
        if url.path == '/api/health':       # update.sh asks this before it keeps a new version
            alive = heard and broker.is_connected() and broker._thread is not None and broker._thread.is_alive()
            return self.reply(200 if alive else 503, {'ok': bool(alive)})
        if url.path not in ('/api/lights', '/api/feed', '/api/records', '/api/planes'):
            return self.reply(404, {'error': 'not found'})
        if not self.allowed():
            return
        if url.path == '/api/records':
            return self.reply(200, {'records': load('records.json', []), 'album': album})
        if url.path == '/api/planes':
            return self.reply(200, planes_now())
        if url.path == '/api/feed':
            return self.reply(200, feed) if feed else self.reply(404, {'error': 'no feed yet'})
        since = parse_qs(url.query).get('since', [''])[0]
        with changed:
            changed.wait_for(lambda: str(rev) != since, timeout=25)
            body = snapshot()
        self.reply(200, body)

    def ask(self):
        """A question for the assistant: a recording, or {"text": "..."}."""
        if not self.allowed():
            return
        if not jarvis or not jarvis.ready:
            return self.reply(503, {'error': 'Jarvis has no keys yet.'})
        try:
            size, kind = int(self.headers.get('Content-Length') or 0), self.headers.get('Content-Type') or ''
            if not 0 < size <= 4_000_000:
                return self.reply(400, {'error': 'That was too long.'})
            raw = self.rfile.read(size)
            text = jarvis.hear(raw, kind) if kind.startswith('audio/') else str(json.loads(raw)['text']).strip()[:2000]
            self.reply(200, jarvis.ask(text, unquote(self.headers.get('X-Room') or '')) if text else {'heard': '', 'said': '', 'do': []})
        except Trouble as e:
            self.reply(502, {'error': str(e)})
        except (KeyError, TypeError, ValueError):
            self.reply(400, {'error': 'That did not work. Try again.'})
        except OSError as e:
            print(f'Jarvis: {type(e).__name__}', flush=True)
            self.reply(502, {'error': 'No answer from the internet.'})

    def do_POST(self):
        if self.path == '/api/ask':
            return self.ask()
        try:
            size = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(size) or b'{}') if 0 <= size <= 12000 else None
        except ValueError:
            body = None
        if not self.allowed():
            return
        if self.path == '/api/off':
            all_off()
            set_sleep(0)
            return self.reply(202, {'ok': True})
        if self.path == '/api/records':
            records = body.get('records') if isinstance(body, dict) else None
            if not good_records(records):
                return self.reply(400, {'error': 'bad request'})
            keep('records.json', records)
            return self.reply(200, {'ok': True})
        if self.path == '/api/update':
            if update_state != 'running':
                ask_update()
            return self.reply(202, {'ok': True})
        if self.path == '/api/sleep':
            minutes = body.get('minutes') if isinstance(body, dict) else None
            if type(minutes) is not int or not 0 <= minutes <= 240:
                return self.reply(400, {'error': 'bad request'})
            set_sleep(minutes)
            return self.reply(200, {'ok': True})
        if self.path.startswith('/api/scenes/'):
            scene = next((x for x in SCENES if x['id'] == self.path.removeprefix('/api/scenes/')), None)
            if not scene:
                return self.reply(404, {'error': 'not found'})
            run_scene(scene)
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
    load_todos()
    album = load('album.json', None)
    feed, sleep_until = load('feed.json', None), load('sleep.json', 0)
    if sleep_until and time.time() - sleep_until > 1800:
        sleep_until = 0      # the Pi was off when it ran out: don't surprise anyone hours later
    for job in (sleep_watch, power_watch, update_watch, route_watch):
        threading.Thread(target=job, daemon=True).start()
    if CONFIG.get('feed_token'):
        for job in (feed_watch, send_watch):
            threading.Thread(target=job, daemon=True).start()
    if Jarvis and CONFIG.get('claude_key'):
        try:
            jarvis = Jarvis(CONFIG, STATE, room_do, room_now)
            if CONFIG.get('vault_token'):
                threading.Thread(target=jarvis.watch, daemon=True).start()
        except Exception as e:
            print(f'Jarvis is off: {e}', flush=True)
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
