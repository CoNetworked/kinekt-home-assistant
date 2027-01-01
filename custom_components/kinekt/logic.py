"""Checks and plans shared with the standalone bridge (apps/home-bridge/bridge.py), without Home Assistant imports.

Kinekt's answers are checked again here; effects are allowlisted light and switch commands whose
original states are restored at a deadline. tests/home-assistant-logic.py runs the same cases
against both copies so they cannot drift.
"""
import datetime
import html
import re
import uuid
import zoneinfo

ENTITY = re.compile(r'[a-z][a-z0-9_]*\.[a-z0-9_]+')
COMMANDS = {'turn_on', 'turn_off'}
CONTROLLABLE = {'light', 'switch'}
# 1.7: TVs and streaming boxes (media players): on or off, the app on now, and the apps they can open.
CATALOG_DOMAINS = {'sensor', 'binary_sensor', 'light', 'fan', 'switch', 'lock', 'weather', 'sun', 'media_player'}
# 1.4: locks, only when the family turns on "Let Kinekt lock and unlock" in this integration's options.
LOCK_COMMANDS = {'lock', 'unlock'}


class BridgeError(Exception):
    pass


def now_iso(now=None):
    return (now or datetime.datetime.now(datetime.timezone.utc)).isoformat().replace('+00:00', 'Z')


def valid_entity(entity):
    return isinstance(entity, str) and len(entity) <= 160 and bool(ENTITY.fullmatch(entity))


MOTION_SWITCH = re.compile(r'^switch\.[a-z0-9_]*motion_detection(_\d+)?$')


def camera_health(entity_id, name, state, since, battery):
    """1.14 (#669): one motion camera's switch for Kinekt: reachable or not, since when, and its battery (0-100 or None)."""
    level = None
    if battery is not None:
        try:
            level = max(0, min(100, round(float(battery))))
        except (TypeError, ValueError):
            level = None
    return {'entityId': entity_id, 'name': (name or entity_id.split('.', 1)[1].replace('_', ' ')).strip()[:120] or entity_id,
            'available': state not in ('unavailable', 'unknown'), 'since': since, 'battery': level}


def shareable(entity):
    """Only the kinds of reading the device list offers ever leave Home Assistant, whatever Kinekt asks for
    (no people, locations or anything else)."""
    return valid_entity(entity) and entity.split('.')[0] in CATALOG_DOMAINS


# 1.16: was 30. Kinekt asks for more than 30 only once this integration says 'fans'.
MAX_SHARED = 100


def validate_selection(selection):
    """The selected entity IDs from /v1/home-bridge/config."""
    if not isinstance(selection, dict):
        raise BridgeError('Kinekt returned an invalid home selection.')
    selected = selection.get('entityIds')
    # 1.11 (#579): an empty selection is fine: paired with a name only, nothing shared until the owner picks devices.
    if not isinstance(selected, list) or not 0 <= len(selected) <= MAX_SHARED or len(set(selected)) != len(selected) or not all(valid_entity(e) for e in selected):
        raise BridgeError('Kinekt returned an invalid home entity selection.')
    return selected


def project_state(entity, state, attributes):
    """Only the state text and a measurement unit leave Home Assistant."""
    if not isinstance(state, str) or len(state) > 255:
        raise BridgeError('Invalid home state.')
    unit = attributes.get('unit_of_measurement') if isinstance(attributes, dict) else None
    if not isinstance(unit, str) or len(unit) > 40:
        unit = None
    return {'entityId': entity, 'state': state, 'unit': unit}


def catalog_entry(entity, attributes):
    """A supported entity's ID and friendly name for the owner's device list, or None."""
    if not valid_entity(entity) or entity.split('.')[0] not in CATALOG_DOMAINS:
        return None
    name = attributes.get('friendly_name') if isinstance(attributes, dict) else None
    if isinstance(name, str):
        name = name.strip()
    if not isinstance(name, str) or not 1 <= len(name) <= 80 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        name = entity[:80]
    return {'entityId': entity, 'name': name}


def catalog_request(pending, now=None):
    """The operation ID of a device list request that hasn't expired."""
    if not isinstance(pending, dict):
        raise BridgeError('Invalid device list request.')
    try:
        operation = str(uuid.UUID(pending['operationId']))
        expires = datetime.datetime.fromisoformat(pending['expiresAt'].replace('Z', '+00:00'))
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise BridgeError('Invalid device list request.') from error
    if expires.tzinfo is None or expires <= (now or datetime.datetime.now(datetime.timezone.utc)):
        raise BridgeError('Device list request expired.')
    return operation


def valid_action(action):
    if not isinstance(action, dict):
        return False
    entity = action.get('entityId')
    return valid_entity(entity) and entity.split('.', 1)[0] in CONTROLLABLE and action.get('command') in COMMANDS


# Up to 40 effects at once (a camera mute is one effect per camera); Kinekt sends 10 unless asked with ?max=.
MAX_EFFECTS = 40


def validate_desired(payload):
    effects = payload.get('effects') if isinstance(payload, dict) else None
    if not isinstance(effects, list) or len(effects) > MAX_EFFECTS:
        raise BridgeError('Kinekt returned an invalid home effect schedule.')
    cleaned = []
    seen = set()
    devices = set()
    for item in effects:
        if not isinstance(item, dict):
            raise BridgeError('Kinekt returned an invalid home effect schedule.')
        binding = item.get('bindingId')
        expires = item.get('expiresAt')
        actions = item.get('actions')
        if not isinstance(binding, str) or binding in seen or not isinstance(expires, str) or not isinstance(actions, list) or not 1 <= len(actions) <= 8 or any(not valid_action(action) for action in actions):
            raise BridgeError('Kinekt returned an invalid home effect schedule.')
        entities = [action['entityId'] for action in actions]
        if len(set(entities)) != len(entities) or any(entity in devices for entity in entities):
            raise BridgeError('Kinekt returned overlapping home effects.')
        seen.add(binding)
        devices.update(entities)
        try:
            deadline = datetime.datetime.fromisoformat(expires.replace('Z', '+00:00'))
        except ValueError as error:
            raise BridgeError('Kinekt returned an invalid home effect schedule.') from error
        if deadline.tzinfo is None:
            raise BridgeError('Kinekt returned an invalid home effect schedule.')
        cleaned.append({'bindingId': binding, 'expiresAt': now_iso(deadline.astimezone(datetime.timezone.utc)), 'actions': [{'entityId': action['entityId'], 'command': action['command']} for action in actions]})
    return cleaned


def restore_actions(prior):
    if not isinstance(prior, list) or not 1 <= len(prior) <= 8:
        raise BridgeError('Stored home effect restore is invalid.')
    actions = []
    for item in prior:
        if not isinstance(item, dict) or item.get('state') not in ('on', 'off') or not valid_action({'entityId': item.get('entityId'), 'command': 'turn_off'}):
            raise BridgeError('Stored home effect restore is invalid.')
        actions.append({'entityId': item['entityId'], 'command': 'turn_on' if item['state'] == 'on' else 'turn_off'})
    return actions


def plan_effect_steps(ledger, desired, now):
    """Decide apply and restore steps. desired is None when Kinekt cannot be reached; that only restores deadlines already stored."""
    applied = dict(ledger.get('applied') or {})
    steps = []
    wanted = None if desired is None else {item['bindingId']: item for item in desired}
    if wanted is not None:
        for binding, item in wanted.items():
            current = applied.get(binding)
            if current and not current.get('restored'):
                current = dict(current)
                current['expiresAt'] = item['expiresAt']
                applied[binding] = current
    for binding, current in list(applied.items()):
        if current.get('restored'):
            continue
        deadline = datetime.datetime.fromisoformat(current['expiresAt'].replace('Z', '+00:00'))
        cancelled = wanted is not None and binding not in wanted
        if cancelled or deadline <= now or current.get('applying'):
            steps.append({'phase': 'restore', 'bindingId': binding, 'expiresAt': current['expiresAt'], 'actions': restore_actions(current['prior'])})
    if wanted is not None:
        for binding, item in wanted.items():
            current = applied.get(binding)
            deadline = datetime.datetime.fromisoformat(item['expiresAt'].replace('Z', '+00:00'))
            if deadline <= now or (current and not current.get('restored')) or any(step['bindingId'] == binding for step in steps):
                continue
            steps.append({'phase': 'apply', 'bindingId': binding, 'expiresAt': item['expiresAt'], 'actions': item['actions']})
    return {**ledger, 'applied': applied}, steps


def pending(ledger):
    return any(not item.get('restored') for item in (ledger.get('applied') or {}).values())


# Lights from Kinekt (1.3; TK, Nov 18: "simple controls, schedules… Turn that light off now"). Grown-ups in Kinekt
# turn a shared light or switch on or off now, or on set days at a time or at sunset/sunrise. Schedules are kept here
# so they run with no connection; a light a trip or season is holding is left alone (TK: the trip wins).
MAX_COMMANDS = 20
MAX_ROUTINES = 30
# A schedule runs up to ten minutes late (Home Assistant restarting at 8:31 still turns the kitchen off), never later.
GRACE_MINUTES = 10
CLOCK = re.compile(r'([01]\d|2[0-3]):[0-5]\d')
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def _when(value):
    moment = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if moment.tzinfo is None:
        raise ValueError('naive')
    return moment


def _clean_kept(payload, valid, error):
    """What lights and fans share: the family's time zone, what's asked now, and the schedules, each checked with `valid`."""
    if not isinstance(payload, dict):
        raise error
    zone = payload.get('timezone')
    try:
        if not isinstance(zone, str) or len(zone) > 64:
            raise ValueError(zone)
        zoneinfo.ZoneInfo(zone)
    except (ValueError, zoneinfo.ZoneInfoNotFoundError) as problem:
        raise error from problem
    commands, routines = payload.get('commands'), payload.get('routines')
    if not isinstance(commands, list) or len(commands) > MAX_COMMANDS or not isinstance(routines, list) or len(routines) > MAX_ROUTINES:
        raise error
    clean_commands = []
    for item in commands:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']) or not valid(item) or not isinstance(item.get('expiresAt'), str):
            raise error
        try:
            expires = _when(item['expiresAt'])
        except ValueError as problem:
            raise error from problem
        clean_commands.append({'id': item['id'], 'entityId': item['entityId'], 'command': item['command'], 'expiresAt': now_iso(expires.astimezone(datetime.timezone.utc))})
    clean_routines = []
    for item in routines:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']) or item.get('command') == RESET_FILTER:
            raise error
        entities, days = item.get('entityIds'), item.get('days')
        if not isinstance(entities, list) or not 1 <= len(entities) <= 8 or len(set(entities)) != len(entities) or any(not valid({'entityId': e, 'command': item.get('command')}) for e in entities):
            raise error
        if not isinstance(days, list) or not 1 <= len(days) <= 7 or len(set(days)) != len(days) or any(type(d) is not int or not 1 <= d <= 7 for d in days):
            raise error
        clean_routines.append({'id': item['id'], 'entityIds': list(entities), 'command': item['command'], 'at': _clean_at(item.get('at'), error), 'days': sorted(days)})
    return {'timezone': zone, 'commands': clean_commands, 'routines': clean_routines}


def validate_lights(payload):
    """What Kinekt says to do with lights. None (a Kinekt before lights): nothing to do."""
    if payload is None:
        return {'timezone': None, 'commands': [], 'routines': [], 'autoOffs': []}
    error = BridgeError('Kinekt returned invalid light settings.')
    kept = _clean_kept(payload, valid_action, error)
    # 1.15 (#761): lights off after some minutes on. A Kinekt before it doesn't send any.
    auto_offs = payload.get('autoOffs', [])
    if not isinstance(auto_offs, list) or len(auto_offs) > MAX_AUTO_OFFS:
        raise error
    clean_offs = []
    for item in auto_offs:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']):
            raise error
        entities, minutes, window, hold = item.get('entityIds'), item.get('minutes'), item.get('window'), item.get('holdUntil')
        if not isinstance(entities, list) or not 1 <= len(entities) <= 8 or len(set(entities)) != len(entities) or any(not valid_action({'entityId': e, 'command': 'turn_off'}) for e in entities):
            raise error
        if type(minutes) is not int or not 5 <= minutes <= 720:
            raise error
        if window is not None:
            days = window.get('days') if isinstance(window, dict) else None
            if not isinstance(days, list) or not 1 <= len(days) <= 7 or len(set(days)) != len(days) or any(type(d) is not int or not 1 <= d <= 7 for d in days):
                raise error
            if any(not isinstance(window.get(key), str) or not CLOCK.fullmatch(window[key]) for key in ('from', 'until')) or window['from'] == window['until']:
                raise error
            window = {'from': window['from'], 'until': window['until'], 'days': sorted(days)}
        try:
            since = now_iso(_when(item.get('countsFrom')).astimezone(datetime.timezone.utc))
            hold = None if hold is None else now_iso(_when(hold).astimezone(datetime.timezone.utc))
        except (AttributeError, TypeError, ValueError) as problem:
            raise error from problem
        clean_offs.append({'id': item['id'], 'entityIds': list(entities), 'minutes': minutes, 'window': window, 'holdUntil': hold, 'countsFrom': since})
    return {**kept, 'autoOffs': clean_offs}


# 1.16 (#792): air purifiers and fans, run like the lights with the ways each can run. A level is Home Assistant's own
# preset (sleep, auto) or a share of its speeds (low, medium, high).
FAN_LEVELS = ('sleep', 'auto', 'low', 'medium', 'high')
FAN_PRESETS = {'sleep': ('sleep', 'night', 'sleep mode', 'night mode'), 'auto': ('auto', 'smart', 'automatic', 'auto mode')}
RESET_FILTER = 'reset_filter'


def valid_fan_action(action):
    """One fan, on, off, at a level, or its filter's count started over: never anything else, whatever Kinekt sends."""
    return (isinstance(action, dict) and valid_entity(action.get('entityId')) and action['entityId'].startswith('fan.')
            and action.get('command') in COMMANDS | set(FAN_LEVELS) | {RESET_FILTER})


def validate_fans(payload):
    """What Kinekt says to do with air purifiers and fans. None (a Kinekt before 1.16): nothing to do."""
    if payload is None:
        return {'timezone': None, 'commands': [], 'routines': []}
    return _clean_kept(payload, valid_fan_action, BridgeError('Kinekt returned invalid fan settings.'))


def _fan_speeds(attributes):
    """How many speeds it has (Home Assistant gives the size of a step), 0 when it can't be set."""
    try:
        step, features = float(attributes.get('percentage_step') or 0), int(attributes.get('supported_features') or 0)
    except (TypeError, ValueError):
        return 0
    return round(100 / step) if step > 0 and features & 1 else 0


def _fan_preset(level, attributes):
    """The fan's own name for sleep or auto, or None when it has no such mode."""
    return next((mode for mode in attributes.get('preset_modes') or [] if isinstance(mode, str) and mode.lower() in FAN_PRESETS[level]), None)


def _fan_steps(attributes):
    """low, medium and high as percentages. Up to ten speeds: the lowest, the middle and the highest; more: thirds."""
    count = _fan_speeds(attributes)
    if count < 2:
        return {}
    if count > 10:
        return {'low': 33, 'medium': 66, 'high': 100}
    steps = {'low': 100 // count, 'high': 100}
    if count > 2:
        steps['medium'] = (count // 2 + 1) * 100 // count
    return steps


def fan_levels(attributes):
    steps = _fan_steps(attributes)
    return [level for level in FAN_LEVELS if level in steps or (level in FAN_PRESETS and _fan_preset(level, attributes))]


def fan_level(state, attributes):
    """How it's running now: one of its levels, or None (off, or a speed or mode that isn't one of them)."""
    if state != 'on':
        return None
    mode = attributes.get('preset_mode')
    if mode:
        return next((level for level in FAN_PRESETS if _fan_preset(level, attributes) == mode), None)
    steps, percentage = _fan_steps(attributes), attributes.get('percentage')
    if not steps or not isinstance(percentage, (int, float)) or percentage <= 0:
        return None
    count = _fan_speeds(attributes)
    if count > 10:
        return 'low' if percentage <= 40 else 'medium' if percentage <= 75 else 'high'
    # The nearest of its speeds: 33 of three is the first.
    nth = lambda value: round(value * count / 100)
    return next((level for level, value in steps.items() if nth(value) == nth(percentage)), None)


def fan_service(command, attributes):
    """(service, its data) for a command, or None when this fan can't do it."""
    if command in COMMANDS:
        return command, {}
    if command in FAN_PRESETS:
        mode = _fan_preset(command, attributes)
        return ('set_preset_mode', {'preset_mode': mode}) if mode else None
    percentage = _fan_steps(attributes).get(command)
    return ('set_percentage', {'percentage': percentage}) if percentage else None


def fan_is(command, state, attributes):
    return state == wanted_state(command) if command in COMMANDS else fan_level(state, attributes) == command


FILTER_LIFE = re.compile(r'filter.*(life|lifetime|remaining|left|level)')
FILTER_RESET = re.compile(r'(reset.*filter|filter.*reset)')


def fan_report(entity, state, attributes, model, filter_left, can_reset):
    """One shared fan for Kinekt: what it can do, how it's set, its model, and what's left of its filter (0-100 or None)."""
    left = None
    try:
        left = max(0, min(100, round(float(filter_left))))
    except (TypeError, ValueError, OverflowError):
        pass
    name = ' '.join(model.split())[:60].strip() if isinstance(model, str) else ''
    return {'entityId': entity, 'levels': fan_levels(attributes), 'level': fan_level(state, attributes), 'model': name or None, 'filter': left, 'canReset': bool(can_reset)}


# 1.15 (#761): Kinekt hears a light is about to go off this long before; one that won't go off is tried again each
# minute for this many minutes, then its rule's maker is told.
MAX_AUTO_OFFS = 20
AUTO_OFF_SOON_MINUTES = 5


def auto_off_span(window, now, zone):
    """The hours `now` is in, in UTC (start, end), or None outside them. Hours that end at or before their start end the
    next morning; `days` are the days they start on."""
    today = now.astimezone(zoneinfo.ZoneInfo(zone)).date()
    for day in (today, today - datetime.timedelta(days=1)):
        if day.isoweekday() not in window['days']:
            continue
        end_day = day if window['until'] > window['from'] else day + datetime.timedelta(days=1)
        # In UTC before any arithmetic: a night the clocks change is an hour longer or shorter.
        start = routine_time({'at': {'kind': 'time', 'time': window['from']}}, day, zone, None).astimezone(datetime.timezone.utc)
        end = routine_time({'at': {'kind': 'time', 'time': window['until']}}, end_day, zone, None).astimezone(datetime.timezone.utc)
        if start <= now < end:
            return start, end
    return None


def auto_offs(rules, states, now, zone, held):
    """Lights that are on and when each goes off. `states`: entity -> (state, when it changed). It counts from the latest
    of: when the light came on, when the hours started, and when the rule was made (`countsFrom`); never before a Keep on
    ends (`holdUntil`). One that would go off after the hours end stays on. Devices in `held` (a trip or season holding
    them) are left alone. Two rules for one light: the earlier wins. Returns [{'autoOffId', 'entityId', 'offAt'}]."""
    if not zone:
        return []
    soonest = {}
    for rule in rules:
        span = None
        if rule['window'] is not None:
            span = auto_off_span(rule['window'], now, zone)
            if span is None:
                continue
        for entity in rule['entityIds']:
            state, changed = states.get(entity) or (None, None)
            if state != 'on' or entity in held:
                continue
            since = max([changed, _when(rule['countsFrom'])] + ([span[0]] if span else []))
            off_at = since + datetime.timedelta(minutes=rule['minutes'])
            if rule['holdUntil']:
                off_at = max(off_at, _when(rule['holdUntil']))
            if span and off_at >= span[1]:
                continue
            if entity not in soonest or off_at < soonest[entity]['offAt']:
                soonest[entity] = {'autoOffId': rule['id'], 'entityId': entity, 'offAt': off_at}
    return list(soonest.values())


def valid_lock_action(action):
    """A lock or unlock of one lock: never anything else, whatever Kinekt sends."""
    return (isinstance(action, dict) and valid_entity(action.get('entityId')) and action['entityId'].startswith('lock.')
            and action.get('command') in LOCK_COMMANDS)


# 1.5: how Kinekt puts a door code on a lock, by the lock's integration: (set, clear) services.
CODE_SERVICES = {'kkhome': ('set_code', 'clear_code'), 'zwave_js': ('set_lock_usercode', 'clear_lock_usercode'),
                 'zha': ('set_lock_user_code', 'clear_lock_user_code')}
MAX_LOCK_TIMERS = 20
MAX_CODES = 20
DIGITS = re.compile(r'\d{4,10}')
# 1.5: a code a lock refused is tried again after this long; one that won't come off, this many times before giving up.
CODE_RETRY_MINUTES = 10
CLEAR_TRIES = 6


def _clean_at(at, error):
    if not isinstance(at, dict):
        raise error
    if at.get('kind') == 'time' and isinstance(at.get('time'), str) and CLOCK.fullmatch(at['time']):
        return {'kind': 'time', 'time': at['time']}
    if at.get('kind') in ('sunset', 'sunrise') and type(at.get('offsetMinutes')) is int and -180 <= at['offsetMinutes'] <= 180:
        return {'kind': at['kind'], 'offsetMinutes': at['offsetMinutes']}
    raise error


def _lock_ids(entities):
    return (isinstance(entities, list) and 1 <= len(entities) <= 10 and len(set(entities)) == len(entities)
            and all(valid_entity(e) and e.startswith('lock.') for e in entities))


def validate_locks(payload):
    """What Kinekt says to do with locks. None (a Kinekt before locks): nothing to do. 1.5: the timers (they only
    lock) and the door codes to have on the locks; `codes` None (a Kinekt before codes) leaves codes alone."""
    if payload is None:
        return {'commands': [], 'timezone': None, 'timers': [], 'codes': None}
    error = BridgeError('Kinekt returned invalid lock settings.')
    if not isinstance(payload, dict):
        raise error
    commands = payload.get('commands')
    if not isinstance(commands, list) or len(commands) > MAX_COMMANDS:
        raise error
    clean = []
    for item in commands:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']) or not valid_lock_action(item) or not isinstance(item.get('expiresAt'), str):
            raise error
        try:
            expires = _when(item['expiresAt'])
        except ValueError as problem:
            raise error from problem
        clean.append({'id': item['id'], 'entityId': item['entityId'], 'command': item['command'], 'expiresAt': now_iso(expires.astimezone(datetime.timezone.utc))})
    zone = payload.get('timezone')
    if zone is not None:
        try:
            if not isinstance(zone, str) or len(zone) > 64:
                raise ValueError(zone)
            zoneinfo.ZoneInfo(zone)
        except (ValueError, zoneinfo.ZoneInfoNotFoundError) as problem:
            raise error from problem
    timers = payload.get('timers', [])
    if not isinstance(timers, list) or len(timers) > MAX_LOCK_TIMERS:
        raise error
    clean_timers = []
    for item in timers:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']) or not _lock_ids(item.get('entityIds')):
            raise error
        if item.get('kind') == 'after' and type(item.get('minutes')) is int and 1 <= item['minutes'] <= 240:
            clean_timers.append({'id': item['id'], 'kind': 'after', 'entityIds': list(item['entityIds']), 'minutes': item['minutes']})
            continue
        days = item.get('days')
        if item.get('kind') not in ('at', 'open') or not isinstance(days, list) or not 1 <= len(days) <= 7 or len(set(days)) != len(days) or any(type(d) is not int or not 1 <= d <= 7 for d in days):
            raise error
        timer = {'id': item['id'], 'kind': item['kind'], 'entityIds': list(item['entityIds']), 'at': _clean_at(item.get('at'), error), 'days': sorted(days)}
        if item['kind'] == 'open':
            timer['until'] = _clean_at(item.get('until'), error)
        clean_timers.append(timer)
    codes = payload.get('codes')
    clean_codes = None
    if codes is not None:
        if not isinstance(codes, list) or len(codes) > MAX_CODES:
            raise error
        clean_codes = []
        for item in codes:
            if (not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']) or not _lock_ids(item.get('entityIds'))
                    or not isinstance(item.get('code'), str) or not DIGITS.fullmatch(item['code'])
                    or not isinstance(item.get('name'), str) or not 1 <= len(item['name']) <= 40):
                raise error
            try:
                starts, ends = _when(item.get('startsAt')), _when(item.get('endsAt'))
            except (TypeError, ValueError) as problem:
                raise error from problem
            if ends <= starts:
                raise error
            clean_codes.append({'id': item['id'], 'name': item['name'], 'code': item['code'], 'entityIds': list(item['entityIds']),
                                'startsAt': now_iso(starts.astimezone(datetime.timezone.utc)), 'endsAt': now_iso(ends.astimezone(datetime.timezone.utc))})
    return {'commands': clean, 'timezone': zone, 'timers': clean_timers, 'codes': clean_codes}


def due_lock_timers(timers, ran, now, zone, sun):
    """'at' timers whose time has come today (as light schedules: within GRACE_MINUTES, once a day)."""
    routines = [{'id': t['id'], 'entityIds': t['entityIds'], 'command': 'lock', 'at': t['at'], 'days': t['days']} for t in timers if t['kind'] == 'at']
    return due_routines(routines, ran, now, zone, sun, set())


def relock_due(timers, states, done, now, keep_open=frozenset()):
    """'after' timers: a lock unlocked at least `minutes` ago and not locked again for that unlock yet. `states`:
    entity → (state, when it changed); `done`: 'timer:entity' → the change already acted on. Each unlock is acted on
    once, so a lock that won't lock (or is meant to stay open) isn't asked again and again. Locks in `keep_open` (an
    unlock window is open, 1.6) are left alone."""
    out, seen = [], set()
    for timer in timers:
        if timer['kind'] != 'after':
            continue
        for entity in timer['entityIds']:
            current = states.get(entity)
            if not current or current[0] != 'unlocked' or entity in seen or entity in keep_open:
                continue
            key, stamp = f"{timer['id']}:{entity}", current[1].isoformat()
            if done.get(key) != stamp and now - current[1] >= datetime.timedelta(minutes=timer['minutes']):
                out.append({'key': key, 'entityId': entity, 'changed': stamp})
                seen.add(entity)
    return out


# 1.6: a window that couldn't lock a door at its end checks again this long after, this many times, then tells Kinekt.
CLOSE_CHECK_SECONDS = 90
CLOSE_TRIES = 2


def window_span(timer, day, zone, sun):
    """An unlock window starting on `day`: (start, end), the end on the next day when it comes at or before the start
    (9 PM to 6 AM); None when Home Assistant doesn't know the sun's times."""
    start = routine_time(timer, day, zone, sun)
    end = routine_time({'at': timer['until']}, day, zone, sun)
    if start is None or end is None:
        return None
    if end <= start:
        end = routine_time({'at': timer['until']}, day + datetime.timedelta(days=1), zone, sun)
        if end is None:
            return None
    return start, end


def window_steps(timers, opened, ran, now, zone, sun, allowed):
    """Unlock windows (1.6) to open or close now. `opened`: window ID → {'day', 'ends', 'entityIds', 'passage'} for
    windows this add-on opened; `ran`: window ID → the day it last opened. A window opens within GRACE_MINUTES of its
    start on one of its days (never late: a house that comes back online mid-window stays locked), once that day. It
    closes at its end, or as soon as Kinekt drops it (removed or paused) or the family turns locks from Kinekt off:
    whatever this add-on unlocked, it locks again. Returns [{'op': 'open'|'close', 'timerId', ...}]."""
    steps, live = [], {t['id']: t for t in timers if t['kind'] == 'open'}
    for timer_id, info in opened.items():
        if not allowed or timer_id not in live or now >= _when(info['ends']):
            steps.append({'op': 'close', 'timerId': timer_id, 'entityIds': list(info.get('entityIds') or []), 'passage': list(info.get('passage') or [])})
    if not allowed or not zone:
        return steps
    today = now.astimezone(zoneinfo.ZoneInfo(zone)).date()
    for timer in live.values():
        if timer['id'] in opened:
            continue
        for day in (today, today - datetime.timedelta(days=1)):
            if day.isoweekday() not in timer['days'] or ran.get(timer['id']) == day.isoformat():
                continue
            span = window_span(timer, day, zone, sun)
            if span and span[0] <= now < min(span[0] + datetime.timedelta(minutes=GRACE_MINUTES), span[1]):
                steps.append({'op': 'open', 'timerId': timer['id'], 'day': day.isoformat(), 'ends': now_iso(span[1].astimezone(datetime.timezone.utc)),
                              'entityIds': list(timer['entityIds'])})
                break
    return steps


def parse_slots(text):
    """The code slots a family gives Kinekt on Z-Wave and Zigbee locks: '20-25' or '20, 21, 30'; '' is none."""
    slots = set()
    for part in (text or '').replace(' ', '').split(','):
        if not part:
            continue
        low, _, high = part.partition('-')
        if not low.isdigit() or (high and not high.isdigit()):
            raise ValueError(part)
        low_n, high_n = int(low), int(high or low)
        if not 1 <= low_n <= high_n <= 250 or high_n - low_n > 50:
            raise ValueError(part)
        slots.update(range(low_n, high_n + 1))
    if len(slots) > 50:
        raise ValueError(text)
    return sorted(slots)


def code_steps(desired, have, retry, now):
    """What to do about door codes now. `desired`: Kinekt's codes (None: a Kinekt before codes, change nothing).
    `have`: codes this add-on put on locks, {codeId: {entity: {'driver', 'slot', 'tries'?}}}. `retry`: 'code:entity' →
    when a refused code may be tried again. A KK Home lock keeps the code's window itself, so its code goes on at
    once; on other locks a code goes on at its start. Every code comes off at its end, or when Kinekt drops it.
    Returns [{'op': 'set'|'clear'|'state', 'codeId', 'entityId', ...}]; 'set' needs the lock's driver (`drivers`
    are checked by the caller)."""
    steps = []
    if desired is None:
        return steps
    want = {}
    for code in desired:
        starts, ends = _when(code['startsAt']), _when(code['endsAt'])
        if now >= ends:
            continue
        for entity in code['entityIds']:
            want[(code['id'], entity)] = (code, starts)
    for code_id, locks in have.items():
        for entity, info in locks.items():
            wanted = want.get((code_id, entity))
            early = wanted is not None and info.get('driver') != 'kkhome' and now < wanted[1]
            if wanted is None or early:
                waiting = info.get('next')
                if waiting and _when(waiting) > now:
                    continue
                steps.append({'op': 'clear', 'codeId': code_id, 'entityId': entity, 'driver': info.get('driver'), 'slot': info.get('slot')})
    for (code_id, entity), (code, starts) in want.items():
        if entity in have.get(code_id, {}):
            steps.append({'op': 'state', 'codeId': code_id, 'entityId': entity, 'state': 'on' if now >= starts else 'scheduled'})
            continue
        later = retry.get(f'{code_id}:{entity}')
        if later and _when(later) > now:
            continue
        steps.append({'op': 'set', 'codeId': code_id, 'entityId': entity, 'code': code, 'starts': starts})
    return steps


RETRY_SECONDS = 20
# 1.13 (#666): a schedule's on or off Home Assistant took is checked this long after: did the device really change?
CHECK_SECONDS = 60


def wanted_state(command):
    """The state an on or off leaves a light or switch in."""
    return 'on' if command == 'turn_on' else 'off'


def retry_after(now=None):
    """When an on or off that didn't take is tried again at the soonest (1.12, #655): not at once, while the device is
    still dropping off."""
    return ((now or datetime.datetime.now(datetime.timezone.utc)) + datetime.timedelta(seconds=RETRY_SECONDS)).isoformat()


def due_commands(commands, done, now):
    """On/off-now requests not done yet and not expired (an old tap never flips a light much later)."""
    return [c for c in commands if c['id'] not in done and _when(c['expiresAt']) > now]


def routine_time(routine, day, zone, sun):
    """When a schedule runs on `day` (a date in the family's time zone): its clock time there, or that day's sunset or
    sunrise (`sun(kind, day)` gives an aware datetime, or None when Home Assistant doesn't know) with its offset."""
    at = routine['at']
    if at['kind'] == 'time':
        hour, minute = (int(part) for part in at['time'].split(':'))
        return datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zoneinfo.ZoneInfo(zone))
    moment = sun(at['kind'], day)
    return None if moment is None else moment + datetime.timedelta(minutes=at['offsetMinutes'])


def due_routines(routines, ran, now, zone, sun, held):
    """Schedules to run now: today is one of their days, their time came within GRACE_MINUTES, and they haven't run
    today. `ran`: routine ID → the last day it ran. Devices in `held` (a trip or season holding them) are left alone.
    Returns [{'routineId', 'day', 'actions'}]; a schedule whose devices are all held still counts as run."""
    if not zone:
        return []
    today = now.astimezone(zoneinfo.ZoneInfo(zone)).date()
    out = []
    for routine in routines:
        if today.isoweekday() not in routine['days'] or ran.get(routine['id']) == today.isoformat():
            continue
        moment = routine_time(routine, today, zone, sun)
        if moment is None or not moment <= now < moment + datetime.timedelta(minutes=GRACE_MINUTES):
            continue
        out.append({'routineId': routine['id'], 'day': today.isoformat(),
                    'actions': [{'entityId': e, 'command': routine['command']} for e in routine['entityIds'] if e not in held]})
    return out


def held_devices(ledger):
    """Devices a running effect (a trip, a season, a camera mute) is holding."""
    out = set()
    for item in (ledger.get('applied') or {}).values():
        if not item.get('restored'):
            out.update(prior.get('entityId') for prior in item.get('prior') or [] if isinstance(prior, dict))
    return out


# 1.7 (#436): TVs. A TV is a streaming box (a Roku: on, apps, keys, search) and the TV itself (volume, off), both
# shared media players. Presses run once and only within 20 seconds; bedtimes run from the ledger, connection or not.
TV_ACTIONS = {'on', 'off', 'volume_up', 'volume_down', 'mute', 'play_pause', 'key', 'app', 'watch', 'text'}
# 1.9.0 (#504): ⌫ and Enter, with typing.
TV_KEYS = {'up', 'down', 'left', 'right', 'select', 'back', 'home', 'play', 'reverse', 'forward', 'info', 'replay', 'backspace', 'enter'}
# The remote's keys by the TV's integration (Roku's names are Kinekt's). Others: no keys from Kinekt.
REMOTE_KEYS = {
    'roku': {k: k for k in TV_KEYS},
    'samsungtv': {'up': 'KEY_UP', 'down': 'KEY_DOWN', 'left': 'KEY_LEFT', 'right': 'KEY_RIGHT', 'select': 'KEY_ENTER', 'back': 'KEY_RETURN',
                  'home': 'KEY_HOME', 'play': 'KEY_PLAY', 'reverse': 'KEY_REWIND', 'forward': 'KEY_FF', 'info': 'KEY_INFO'},
    # 1.8.0 (#503): Android TV and Google TV, through Home Assistant's Android TV Remote (Android's key names).
    'androidtv_remote': {'up': 'DPAD_UP', 'down': 'DPAD_DOWN', 'left': 'DPAD_LEFT', 'right': 'DPAD_RIGHT', 'select': 'DPAD_CENTER',
                         'back': 'BACK', 'home': 'HOME', 'play': 'MEDIA_PLAY_PAUSE', 'reverse': 'MEDIA_REWIND',
                         'forward': 'MEDIA_FAST_FORWARD', 'info': 'INFO', 'replay': 'MEDIA_PREVIOUS', 'backspace': 'DEL', 'enter': 'ENTER'},
}
# 1.8.0 (#503; TK's Philips, Dec 4): an Android TV opens an app, and a show, by a web address the app owns. (Opening by
# package asks for market://launch, which only newer Play Stores handle: on the Philips nothing opened.) It doesn't tell
# Home Assistant which apps it has, so Kinekt offers the common ones by name (one it doesn't have just doesn't open).
# Each: (its package, to name the app on now; the address that opens it, checked on the Philips where installed).
ANDROID_TV = {'androidtv_remote'}
ANDROID_APPS = {
    'Netflix': ('com.netflix.ninja', 'https://www.netflix.com/browse'),
    'YouTube': ('com.google.android.youtube.tv', 'https://www.youtube.com/'),
    'Prime Video': ('com.amazon.amazonvideo.livingroom', 'https://app.primevideo.com/'),
    'HBO Max': ('com.wbd.stream', 'https://play.hbomax.com/'),
    'Peacock': ('com.peacocktv.peacockandroid', 'https://www.peacocktv.com/deeplink'),
    'Paramount+': ('com.cbs.ott', 'https://www.paramountplus.com/'),
    'Disney+': ('com.disney.disneyplus', 'https://www.disneyplus.com/'),
    'Hulu': ('com.hulu.livingroomplus', 'https://www.hulu.com/'),
    'Apple TV': ('com.apple.atve.androidtv.appletv', 'https://tv.apple.com/'),
    'YouTube TV': ('com.google.android.youtube.tvunplugged', 'https://tv.youtube.com/'),
    'Spotify': ('com.spotify.tv.android', 'https://open.spotify.com/'),
    'Plex': ('com.plexapp.android', 'https://app.plex.tv/'),
}
ANDROID_APP_NAMES = {package: name for name, (package, _link) in ANDROID_APPS.items()}
# What ▶ Watch may hand an Android TV as the show's link: https, only to these apps' own sites (the same as Kinekt's
# database allows), printable and short. The TV opens it in the app that owns the address.
TV_LINK = re.compile(r'https://(?:www\.netflix\.com|watch\.amazon\.com|tv\.apple\.com|www\.paramountplus\.com|play\.hbomax\.com|www\.peacocktv\.com)/[!-~]{1,560}')
MAX_TVS = 6
MAX_BEDTIMES = 36
# A TV kept off (kids' rules) that someone turns on goes off again; at most once a minute, so nothing fights a TV.
KEEP_OFF_SECONDS = 60
OFF_STATES = {'off', 'standby'}
# 1.7.1: media players that only play what's cast to them (a Samsung's DLNA twin): not offered as TVs.
CAST_ONLY = {'dlna_dmr', 'dlna_dms'}


def _media(entity):
    return valid_entity(entity) and entity.startswith('media_player.')


def validate_tvs(payload):
    """What Kinekt says about TVs: presses waiting, and the TVs with their bedtimes. None (a Kinekt before TVs): nothing."""
    if payload is None:
        return {'timezone': None, 'commands': [], 'tvs': None}
    error = BridgeError('Kinekt returned invalid TV settings.')
    if not isinstance(payload, dict):
        raise error
    zone = payload.get('timezone')
    try:
        if not isinstance(zone, str) or len(zone) > 64:
            raise ValueError(zone)
        zoneinfo.ZoneInfo(zone)
    except (ValueError, zoneinfo.ZoneInfoNotFoundError) as problem:
        raise error from problem
    commands, tvs = payload.get('commands'), payload.get('tvs')
    if not isinstance(commands, list) or len(commands) > MAX_COMMANDS or not isinstance(tvs, list) or len(tvs) > MAX_TVS:
        raise error
    clean_tvs, ids, bedtime_count = [], set(), 0
    for tv in tvs:
        if not isinstance(tv, dict) or not isinstance(tv.get('id'), str) or not UUID.fullmatch(tv['id']) or tv['id'] in ids:
            raise error
        box, screen, rules, bedtimes = tv.get('box'), tv.get('screen'), tv.get('kidsRules'), tv.get('bedtimes')
        if (box is not None and not _media(box)) or (screen is not None and not _media(screen)) or (box is None and screen is None) or box == screen:
            raise error
        if type(rules) is not bool or not isinstance(bedtimes, list):
            raise error
        clean_bedtimes = []
        for b in bedtimes:
            if not isinstance(b, dict) or not isinstance(b.get('id'), str) or not UUID.fullmatch(b['id']):
                raise error
            off, until, days, paused = b.get('off'), b.get('until'), b.get('days'), b.get('pausedOn')
            if not isinstance(off, str) or not CLOCK.fullmatch(off) or not isinstance(until, str) or not CLOCK.fullmatch(until) or off == until:
                raise error
            if not isinstance(days, list) or not 1 <= len(days) <= 7 or len(set(days)) != len(days) or any(type(d) is not int or not 1 <= d <= 7 for d in days):
                raise error
            if paused is not None:
                try:
                    datetime.date.fromisoformat(paused)
                except (TypeError, ValueError) as problem:
                    raise error from problem
            clean_bedtimes.append({'id': b['id'], 'off': off, 'until': until, 'days': sorted(days), 'pausedOn': paused})
        bedtime_count += len(clean_bedtimes)
        ids.add(tv['id'])
        clean_tvs.append({'id': tv['id'], 'box': box, 'screen': screen, 'kidsRules': rules, 'bedtimes': clean_bedtimes})
    if bedtime_count > MAX_BEDTIMES:
        raise error
    clean_commands = []
    for item in commands:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']) or item.get('tvId') not in ids:
            raise error
        action = item.get('action')
        if action not in TV_ACTIONS or not isinstance(item.get('expiresAt'), str):
            raise error
        clean = {'id': item['id'], 'tvId': item['tvId'], 'action': action}
        if action == 'key':
            if item.get('key') not in TV_KEYS:
                raise error
            clean['key'] = item['key']
        for field in ('app', 'search'):
            value = item.get(field)
            if value is not None:
                if not isinstance(value, str) or not 1 <= len(value) <= 80 or any(ord(c) < 32 or ord(c) == 127 for c in value):
                    raise error
                clean[field] = value
        if (action == 'app' and 'app' not in clean) or (action == 'watch' and 'search' not in clean):
            raise error
        # 1.9.0 (#504): what to type, as typed (it may be a password: never logged).
        text = item.get('text')
        if (action == 'text') != (text is not None):
            raise error
        if text is not None:
            if not isinstance(text, str) or not 1 <= len(text) <= 80 or any(ord(c) < 32 or ord(c) == 127 for c in text):
                raise error
            clean['text'] = text
        # 1.7.5 (#496): ▶ Watch's show id in its app, when Kinekt knows it: Netflix's (digits); 1.7.6 (#501) also
        # Amazon's for Prime Video (B0…) and the show's tv.apple.com address for the Apple TV app; 1.7.7 (#502) any
        # plain id (CONTENT_ID).
        content = item.get('contentId')
        if content is not None:
            if action != 'watch' or 'app' not in clean or not isinstance(content, str) or not CONTENT_ID.fullmatch(content):
                raise error
            clean['contentId'] = content
        # 1.8.0 (#503): ▶ Watch's show link for an Android TV.
        link = item.get('link')
        if link is not None:
            if action != 'watch' or not isinstance(link, str) or not TV_LINK.fullmatch(link):
                raise error
            clean['link'] = link
        try:
            clean['expiresAt'] = now_iso(_when(item['expiresAt']).astimezone(datetime.timezone.utc))
        except ValueError as problem:
            raise error from problem
        clean_commands.append(clean)
    return {'timezone': zone, 'commands': clean_commands, 'tvs': clean_tvs}


# What ▶ Watch may hand a Roku app as the show's id (#496, #501): nothing else goes in the deep link. 1.7.7 (#502): any
# plain id (letters, digits, _ - . : /, no ".."; Paramount+'s and Peacock's episode ids, and the next app's), so a new
# app needs only Kinekt, not a new add-on. It only ever goes to the Roku's own deep link, as one query value.
CONTENT_ID = re.compile(r'(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9_.:/-]{4,199}')


def project_media(entity, state, attributes, platform):
    """What a shared TV or streaming box is doing, for Kinekt's TV card and Remote Mode: the app on now and the apps it
    can open (names only), and whether it can search (a Roku). Nothing else about it leaves Home Assistant."""
    attributes = attributes if isinstance(attributes, dict) else {}
    android = platform in ANDROID_TV
    app = attributes.get('app_name') or attributes.get('source')
    if android:
        # Android names the app by its package: the name Kinekt knows, or none (a package says nothing to a family).
        app = ANDROID_APP_NAMES.get(attributes.get('app_id'), app if isinstance(app, str) and '.' not in app else None)
    if not isinstance(app, str) or not 1 <= len(app) <= 80 or state in OFF_STATES:
        app = None
    apps = list(ANDROID_APPS) if android else [a for a in (attributes.get('source_list') or []) if isinstance(a, str) and 1 <= len(a) <= 80][:60]
    out = {'entityId': entity, 'app': app, 'apps': apps, 'search': platform == 'roku'}
    if android:
        out['links'] = True
    return out


def roku_host(value):
    """A Roku's address from its Home Assistant integration (an IP or a name), or None: nothing else goes in a URL."""
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]{0,252}', value):
        return None
    return value


def roku_channel(apps_xml, app):
    """The Roku channel id for an app by its name (Netflix: 12), from the Roku's /query/apps, or None."""
    if not isinstance(apps_xml, str) or not isinstance(app, str):
        return None
    found = {}
    for channel, name in re.findall(r'<app\s+id="(\d{1,12})"[^>]*>([^<]{1,120})</app>', apps_xml):
        name = html.unescape(name).strip()
        found.setdefault(name, channel)
        found.setdefault(name.casefold(), channel)
    return found.get(app.strip()) or found.get(app.strip().casefold())


def tv_is_on(state):
    """On (playing, idle, paused…), off (off, standby), or None (unavailable, unknown, missing)."""
    if not isinstance(state, str) or state in ('unavailable', 'unknown'):
        return None
    return state not in OFF_STATES


def _clock(day, hhmm, zone):
    hour, minute = (int(part) for part in hhmm.split(':'))
    return datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zoneinfo.ZoneInfo(zone))


def bedtime_night(bedtime, day, zone):
    """One bedtime night on `day` (the off time's date): (night, off at, kept off until), or None on another day.
    The same rule as Kinekt's (packages/domain/src/home-tvs.ts)."""
    if day.isoweekday() not in bedtime['days']:
        return None
    off = _clock(day, bedtime['off'], zone)
    until = _clock(day, bedtime['until'], zone)
    if until <= off:
        until = _clock(day + datetime.timedelta(days=1), bedtime['until'], zone)
    return day.isoformat(), off, until


def due_bedtimes(tvs, ran, now, zone):
    """Bedtimes whose time came within GRACE_MINUTES and haven't run that night, paused nights left out (a paused
    night counts as run). `ran`: bedtime ID → the night it last ran. Returns [{'tvId', 'bedtimeId', 'night', 'run'}]."""
    if not zone:
        return []
    today = now.astimezone(zoneinfo.ZoneInfo(zone)).date()
    out = []
    for tv in tvs:
        for bedtime in tv['bedtimes']:
            for day in (today, today - datetime.timedelta(days=1)):
                found = bedtime_night(bedtime, day, zone)
                if not found or ran.get(bedtime['id']) == found[0]:
                    continue
                night, off, _until = found
                if off <= now < off + datetime.timedelta(minutes=GRACE_MINUTES):
                    out.append({'tvId': tv['id'], 'bedtimeId': bedtime['id'], 'night': night, 'run': bedtime.get('pausedOn') != night})
    return out


def kept_off(tv, now, zone):
    """With the TV's kids' rules on: the end of the kept-off hours it's in now (a night not paused), or None."""
    if not zone or not tv.get('kidsRules'):
        return None
    today = now.astimezone(zoneinfo.ZoneInfo(zone)).date()
    best = None
    for bedtime in tv['bedtimes']:
        for day in (today, today - datetime.timedelta(days=1)):
            found = bedtime_night(bedtime, day, zone)
            if found and found[1] <= now < found[2] and bedtime.get('pausedOn') != found[0] and (best is None or found[2] > best):
                best = found[2]
    return best


def validate_reconnects(config, selected):
    """#543: the stuck appliances Kinekt asks to reconnect: [{'id', 'entityId'}], at most 5, each a shared sensor."""
    items = config.get('reconnects') if isinstance(config, dict) else None
    if items is None:
        return []
    error = BridgeError('Kinekt returned invalid reconnects.')
    if not isinstance(items, list) or len(items) > 5:
        raise error
    out = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not UUID.fullmatch(item['id']):
            raise error
        entity = item.get('entityId')
        if not valid_entity(entity) or entity.split('.', 1)[0] not in ('sensor', 'binary_sensor') or entity not in selected:
            raise error
        out.append({'id': item['id'], 'entityId': entity})
    return out
