"""The home bridge inside Home Assistant: the same outbound reports and effects as Kinekt's standalone bridge.

Since 1.2.0: a report when a shared device changes (Home Assistant's own state events, gathered for two seconds) and
a check-in every 10 minutes; Kinekt's changes on one request that waits (/v1/home-bridge/wait). Nothing connects into
the house: every request is outbound, as before.

Home Assistant reads its own states and runs its own services here, so there is no Home Assistant
token or local address to configure. Only selected state text and a unit leave the house; logs
name connection status only, never states, devices or credentials.
"""
import asyncio
import datetime
import hashlib
import json
import logging
import urllib.parse
import uuid

import aiohttp
import voluptuous as vol
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date

from . import logic
from .logic import BridgeError
from . import const
from .const import DEBOUNCE_SECONDS, HEARTBEAT_SECONDS, INTERVAL_SECONDS, WAIT_SECONDS

_LOGGER = logging.getLogger(__name__)
LIMIT = 262144


class KinektAuthError(Exception):
    """Kinekt refused the pairing credential: disconnected in the app, or the owner changed."""


class KinektHTTPError(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


class KinektUnreachable(Exception):
    pass


async def kinekt_request(session, api_url, credential, path, payload=None, seconds=8):
    """One bounded request to Kinekt. Redirects are refused so the credential never follows one. A 304 ("nothing new")
    is None."""
    try:
        async with session.request('GET' if payload is None else 'POST', api_url + path, json=payload,
                                   headers={'Authorization': 'Bearer ' + credential}, allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=seconds)) as response:
            if response.status in (401, 403):
                raise KinektAuthError()
            if response.status == 304:
                return None
            if response.status >= 300:
                raise KinektHTTPError(response.status)
            # 1.7.3 (Nov 26): read to the end. One read returns what has arrived so far, so an answer that came in
            # pieces was cut short ("invalid JSON"), and presses waited until they ran out of time.
            data, content = b'', response.content
            while len(data) <= LIMIT:
                chunk = await content.read(LIMIT + 1 - len(data))
                if not chunk:
                    break
                data += chunk
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        raise KinektUnreachable() from error
    if len(data) > LIMIT:
        raise BridgeError('Kinekt response exceeded the bridge limit.')
    try:
        return json.loads(data)
    except (ValueError, RecursionError, UnicodeError) as error:
        raise BridgeError('Kinekt returned invalid JSON.') from error


class KinektBridge:
    def __init__(self, hass: HomeAssistant, entry_id, api_url, credential):
        self.hass = hass
        self.api_url = api_url
        self.credential = credential
        self.session = async_get_clientsession(hass)
        # Saved atomically in Home Assistant's private storage, like the standalone ledger file.
        self.store = Store(hass, 1, f'kinekt.{entry_id}.effects', private=True, atomic_writes=True)
        self.ledger = {'applied': {}}
        self.lock = asyncio.Lock()
        self.revoked = False
        self.status = None
        self.on_revoked = None
        # 1.2.0: what's shared (and watched), the last answer from /wait, and a report waiting to go.
        self.selected = []
        self.etag = ''
        self.unwatch = None
        self.pending = None
        # True against a server without /wait: every 30 seconds, as 1.1.0 did.
        self.legacy = False
        self.recovering = False
        # 1.3: lights from Kinekt (on/off now, and schedules kept in the ledger so they run with no connection).
        self.lights = {'timezone': None, 'commands': [], 'routines': [], 'autoOffs': []}
        # 1.4: locks from Kinekt, only when the family turned on "Let Kinekt lock and unlock" (the options).
        self.allow_locks = False
        # 1.5: the code slots the family gives Kinekt on Z-Wave and Zigbee locks (the options); none, no codes there.
        self.code_slots = []
        # 1.7: TVs from Kinekt (presses now; the TVs and bedtimes are kept in the ledger, so bedtimes run offline).
        self.tvs = {'timezone': None, 'commands': [], 'tvs': None}
        # 1.7.2: presses wait their turn here and run beside everything else, so a TV taking its time to wake never holds
        # up the next answer from Kinekt, a light or a lock.
        self.tv_queue = []
        self.tv_queued = set()
        self.tv_task = None
        self.last_listen_problem = None

    async def async_load(self):
        stored = await self.store.async_load()
        if isinstance(stored, dict) and isinstance(stored.get('applied'), dict):
            self.ledger = stored

    async def save(self):
        await self.store.async_save(self.ledger)

    def request(self, path, payload=None, seconds=8):
        return kinekt_request(self.session, self.api_url, self.credential, path, payload, seconds)

    async def send(self, path, payload):
        """Retry this exact report once after an ambiguous connection failure."""
        try:
            return await self.request(path, payload)
        except KinektUnreachable:
            return await self.request(path, payload)

    def observe(self, selected):
        states, missing = [], False
        for entity in selected:
            # Not a kind of reading Home Assistant shares: missing, never read.
            current = self.hass.states.get(entity) if logic.shareable(entity) else None
            if current is None:
                missing = True
                continue
            states.append(logic.project_state(entity, current.state, dict(current.attributes)))
        return ('entity_missing' if missing else 'connected'), states

    def watch(self, selected):
        """Hear Home Assistant's own state changes for the shared devices (and nothing else)."""
        if selected == self.selected and (self.unwatch or self.legacy):
            return
        self.selected = selected
        self.stop_watching()
        if not self.legacy:
            self.unwatch = async_track_state_change_event(self.hass, [e for e in selected if logic.shareable(e)] + [f['life'] for f in map(self.fan_parts, self.shared_fans(selected)) if f['life']], self.changed)

    def stop_watching(self):
        if self.unwatch:
            self.unwatch()
            self.unwatch = None
        if self.pending:
            self.pending()
            self.pending = None

    @callback
    def changed(self, _event):
        """A shared device changed: report it in two seconds, with whatever else changed meanwhile. A callback, so it
        runs on Home Assistant's event loop: newer Home Assistant runs a plain function on a worker thread, where
        scheduling the report isn't safe (1.4; caught by the tests on 2026.10)."""
        if self.pending is None and not self.revoked:
            self.pending = async_call_later(self.hass, DEBOUNCE_SECONDS, self.send_changes)

    async def send_changes(self, _now=None):
        self.pending = None
        await self.check_in(fetch=False)

    async def report(self, selected):
        status, states = self.observe(selected)
        report = {'operationId': str(uuid.uuid4()), 'observedAt': logic.now_iso(), 'status': status, 'states': states}
        if not self.legacy:
            report['heartbeatSeconds'] = HEARTBEAT_SECONDS
            # 1.3: Kinekt can show the Lights card's switches and schedules. 1.4: and lock buttons, once allowed here.
            # 1.5: lock timers, and which shared locks can take a door code. 1.6: unlock windows.
            # 1.7: TVs (Remote Mode, ▶ Watch, bedtimes), and what each shared TV or streaming box is doing.
            # 1.10: reconnecting a washer or dryer whose readings have stopped (#543).
            # 1.11: an empty selection is fine (#579), so Kinekt lets the owner share nothing.
            # 1.15: lights that turn themselves off (#761).
            report['features'] = (['lights', 'locks', 'lock-timers', 'unlock-windows'] if self.allow_locks else ['lights']) + ['tvs', 'app-links', 'show-links', 'android-tv', 'tv-text', 'reconnect', 'empty-selection', 'cameras', 'auto-off', 'fans']
            report['codeLocks'] = [e for e in selected if self.code_driver(e)]
            report['media'] = self.media(selected)
            # 1.14 (#669): each motion camera's health, so Kinekt can tell the owners one is offline or low on battery.
            report['cameras'] = self.cameras()
            # 1.16 (#792): each shared air purifier or fan: what it can do, how it's set, and its filter.
            report['fans'] = self.fans(selected)
        await self.send('/v1/home-bridge/report', report)
        return status

    async def cycle(self):
        selection = await self.request('/v1/home-bridge/config')
        selected = logic.validate_selection(selection)
        self.watch(selected)
        status = await self.report(selected)
        if selection.get('catalogRequest'):
            try:
                await self.share_catalog(selection['catalogRequest'])
            except KinektAuthError:
                raise
            except KinektHTTPError:
                _LOGGER.info('Home device list: Kinekt could not accept the result.')
            except (KinektUnreachable, BridgeError):
                _LOGGER.info('Home device list: the request will wait for another connection.')
        return status

    async def share_catalog(self, pending):
        operation = logic.catalog_request(pending)
        entities, seen = [], set()
        for current in self.hass.states.async_all():
            entry = logic.catalog_entry(current.entity_id, dict(current.attributes))
            # 1.7.1: a cast-only twin of a TV (DLNA, "[TV] Samsung…") can't turn on, change volume or open apps.
            if entry and current.entity_id.startswith('media_player.') and self.platform_of(current.entity_id) in logic.CAST_ONLY:
                continue
            if entry and entry['entityId'] not in seen:
                seen.add(entry['entityId'])
                entities.append(entry)
        entities.sort(key=lambda item: item['entityId'])
        await self.send('/v1/home-bridge/catalog', {'operationId': operation, 'observedAt': logic.now_iso(), 'status': 'ready', 'entities': entities[:2000]})
        _LOGGER.info('Home device list: ready')

    def switch_state(self, entity):
        current = self.hass.states.get(entity)
        if current is None or current.state not in ('on', 'off'):
            raise BridgeError('Home effect skipped because the device state is not on or off.')
        return current.state

    async def reconnect(self, items):
        """#543 (TK, Dec 5: "Anyway to figure out when it's broken and reload it automagically?"): an appliance whose
        readings haven't changed in three days gets its integration reloaded here, once for each request, and Kinekt
        is told. One that can't be reloaded counts too: Kinekt then tells the family where to look."""
        done = list(self.ledger.get('reconnectsDone') or [])
        fresh = [item for item in items if item['id'] not in done]
        # Still asked after it was done: Kinekt didn't hear, so say it again (no second reload).
        again = [item['id'] for item in items if item['id'] in done]
        if not fresh and not again:
            return
        for item in fresh:
            try:
                await self.hass.services.async_call('homeassistant', 'reload_config_entry', {'entity_id': item['entityId']}, blocking=True)
                _LOGGER.info('Kinekt reconnected %s: its readings had stopped changing.', item['entityId'])
            except Exception:  # noqa: BLE001 - any integration's own error; Kinekt tells the family either way
                _LOGGER.info('Kinekt could not reconnect %s.', item['entityId'])
            done.append(item['id'])
        if fresh:
            self.ledger['reconnectsDone'] = done[-50:]
            await self.save()
        try:
            await self.send('/v1/home-bridge/reconnected', {'ids': [item['id'] for item in fresh] + again})
        except KinektHTTPError:
            _LOGGER.info('Kinekt: the reconnect could not be reported; it says so again next time.')

    async def call_service(self, action):
        if not logic.valid_action(action):
            raise BridgeError('Refusing a home effect outside the light and switch allowlist.')
        domain = action['entityId'].split('.', 1)[0]
        await self.hass.services.async_call(domain, action['command'], {'entity_id': action['entityId']}, blocking=True)

    async def run_action(self, action):
        """A light's or plug's on or off, or what a fan is asked (1.16, #792)."""
        if not str(action.get('entityId')).startswith('fan.'):
            await self.call_service(action)
            return
        if not logic.valid_fan_action(action):
            raise BridgeError('Refusing a fan command outside the allowlist.')
        entity = action['entityId']
        if action['command'] == logic.RESET_FILTER:
            button = self.fan_parts(entity)['reset']
            if not button:
                raise BridgeError("This one's filter can't be started over from here.")
            await self.hass.services.async_call('button', 'press', {'entity_id': button}, blocking=True)
            return
        current = self.hass.states.get(entity)
        service = logic.fan_service(action['command'], dict(current.attributes)) if current is not None else None
        if service is None:
            raise BridgeError("This fan can't do that, or isn't answering.")
        await self.hass.services.async_call('fan', service[0], {'entity_id': entity, **service[1]}, blocking=True)

    @staticmethod
    def shared_fans(selected):
        return [e for e in selected if e.startswith('fan.') and logic.shareable(e)]

    def fan_parts(self, entity):
        """What's on the same device as a shared fan: its filter's reading, the button that starts it over, its model."""
        found = {'life': None, 'reset': None, 'model': None}
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity)
        if not entry or not entry.device_id:
            return found
        device = dr.async_get(self.hass).async_get(entry.device_id)
        found['model'] = device.model if device else None
        for other in er.async_entries_for_device(registry, entry.device_id):
            if other.domain == 'sensor' and not found['life'] and logic.FILTER_LIFE.search(other.entity_id):
                reading = self.hass.states.get(other.entity_id)
                if reading is not None and reading.attributes.get('unit_of_measurement') == '%':
                    found['life'] = other.entity_id
            elif other.domain == 'button' and not found['reset'] and logic.FILTER_RESET.search(other.entity_id):
                found['reset'] = other.entity_id
        return found

    def fans(self, selected):
        out = []
        for entity in self.shared_fans(selected):
            current = self.hass.states.get(entity)
            if current is None:
                continue
            parts = self.fan_parts(entity)
            life = self.hass.states.get(parts['life']) if parts['life'] else None
            out.append(logic.fan_report(entity, current.state, dict(current.attributes), parts['model'], life.state if life else None, parts['reset']))
        return out[:logic.MAX_SHARED]

    async def effects_cycle(self, now=None, revoked=False, drain=False, desired=None, local=False):
        """Apply and restore effects. Returns True once nothing is left to restore after revoking or draining.
        `desired`: already read (from /wait). `local`: no connection at all, only deadlines (every 30 seconds)."""
        ledger = self.ledger
        scope = hashlib.sha256((self.api_url + '|' + self.credential).encode()).hexdigest()
        changed = ledger.get('scope', scope) != scope
        if revoked or changed or drain:
            desired = []
        reachable = not revoked and not local
        if desired is None and not local:
            try:
                desired = logic.validate_desired(await self.request(f'/v1/home-bridge/effects?max={logic.MAX_EFFECTS}'))
            except KinektAuthError:
                reachable, revoked, desired = False, True, []
            except (KinektHTTPError, KinektUnreachable, BridgeError):
                # Offline: only deadlines already stored are restored.
                reachable = False
        if changed:
            # Old-household reports must never be forwarded with a new credential.
            reachable = False
            ledger['reports'] = []
        else:
            ledger['scope'] = scope
        ledger, steps = logic.plan_effect_steps(ledger, desired, now or datetime.datetime.now(datetime.timezone.utc))
        self.ledger = ledger
        await self.save()
        for step in steps:
            capture = step['phase'] == 'apply'
            try:
                if capture:
                    # Write ahead: a crash or failed service call must leave enough to restore every attempted device.
                    prior = [{'entityId': action['entityId'], 'state': self.switch_state(action['entityId'])} for action in step['actions']]
                    slot = {'expiresAt': step['expiresAt'], 'prior': prior, 'restored': False, 'applying': True}
                    ledger['applied'][step['bindingId']] = slot
                    await self.save()
                else:
                    slot = ledger['applied'][step['bindingId']]
                for action in step['actions']:
                    await self.call_service(action)
            except (HomeAssistantError, BridgeError, ValueError):
                # An applying entry is restored on the next cycle. Never capture a changed state.
                _LOGGER.warning('Home effects: a scheduled change did not complete; recovery is pending.')
                continue
            slot['applying'] = False
            slot['restored'] = not capture
            ledger.setdefault('reports', []).append({'bindingId': step['bindingId'], 'phase': step['phase'], 'operationId': str(uuid.uuid4()), 'expiresAt': step['expiresAt'], 'status': 'applied' if capture else 'restored', 'prior': slot['prior']})
            await self.save()
        if reachable:
            for report in list(ledger.get('reports', [])):
                try:
                    await self.request('/v1/home-bridge/effects/report', report)
                except (KinektAuthError, KinektHTTPError, KinektUnreachable, BridgeError):
                    _LOGGER.info('Home effects: the local change is saved and its report will retry.')
                    break
                ledger['reports'].remove(report)
                await self.save()
        if changed and not logic.pending(ledger):
            self.ledger = {'applied': {}, 'reports': [], 'scope': scope}
            await self.save()
        if steps:
            _LOGGER.info('Home effects: %s change(s).', len(steps))
        return not logic.pending(self.ledger) if revoked or drain else False

    def sun(self, kind, day):
        """That day's sunset or sunrise where this Home Assistant is (its own location), or None."""
        return get_astral_event_date(self.hass, kind, day)

    async def take_lights(self, lights):
        """Kinekt's lights: keep the schedules (they run from the ledger, connection or not), then run what's asked now."""
        self.lights = lights
        if lights['timezone']:
            self.ledger['lights'] = {'timezone': lights['timezone'], 'routines': lights['routines'], 'autoOffs': lights['autoOffs']}
            await self.save()
        await self.run_commands(lights['commands'])
        await self.run_routines()
        await self.run_auto_offs()

    async def take_fans(self, fans):
        """1.16 (#792): air purifiers and fans, the same way: schedules kept in the ledger, then what's asked now."""
        if fans['timezone']:
            self.ledger['fans'] = {'timezone': fans['timezone'], 'routines': fans['routines']}
            await self.save()
        await self.run_commands(fans['commands'])
        await self.run_routines()

    async def run_commands(self, commands):
        """On or off now. Each request runs once; how it went goes back to Kinekt (and retries if that fails). One that
        fails (1.12, #655: a Wi-Fi plug off Matter for a minute) is tried again until it expires; see retry_lights."""
        done = list(self.ledger.get('commandsDone') or [])
        for command in logic.due_commands(commands, set(done), datetime.datetime.now(datetime.timezone.utc)):
            self.drop_light_retries(command['entityId'])
            try:
                await self.run_action(command)
                status = 'done'
            except (HomeAssistantError, BridgeError) as error:
                status = None
                self.ledger.setdefault('lightRetries', []).append({'entityId': command['entityId'], 'command': command['command'], 'until': command['expiresAt'], 'commandId': command['id'], 'after': logic.retry_after()})
                _LOGGER.info('Home lights: %s did not change (%s); trying again when it answers.', command['entityId'], type(error).__name__)
            done = (done + [command['id']])[-100:]
            self.ledger['commandsDone'] = done
            if status:
                self.ledger.setdefault('lightReports', []).append({'commandId': command['id'], 'status': status})
            await self.save()
        await self.flush_light_reports()

    def drop_light_retries(self, entity):
        """A newer tap or schedule for a device wins over trying an older one again; an older tap is then said failed."""
        kept = []
        for item in self.ledger.get('lightRetries') or []:
            if item.get('entityId') != entity:
                kept.append(item)
            elif item.get('commandId'):
                self.ledger.setdefault('lightReports', []).append({'commandId': item['commandId'], 'status': 'failed'})
        self.ledger['lightRetries'] = kept

    async def retry_lights(self, now=None):
        """1.12 (#655): an on or off that didn't take, tried again once Home Assistant has the device back, until the tap
        expires (a schedule's: its 10 minutes). Run with the schedules, every 30 seconds."""
        retries = list(self.ledger.get('lightRetries') or [])
        if not retries:
            return
        now = now or datetime.datetime.now(datetime.timezone.utc)
        kept = []
        for item in retries:
            try:
                until, after = logic._when(item['until']), logic._when(item.get('after') or item['until'])
                action = {'entityId': item['entityId'], 'command': item['command']}
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            status = None
            if item.get('routineId'):
                if await self.retry_scheduled(item, now, until, after):
                    kept.append(item)
                continue
            if until <= now:
                status = 'failed'
                _LOGGER.warning('Home lights: %s did not change; it did not answer in time.', item['entityId'])
            elif now >= after or not item.get('after'):
                state = self.hass.states.get(item['entityId'])
                if state is not None and state.state not in ('unavailable', 'unknown'):
                    try:
                        await self.run_action(action)
                        status = 'done'
                        _LOGGER.info('Home lights: %s changed on a second try.', item['entityId'])
                    except (HomeAssistantError, BridgeError):
                        pass
            if status is None:
                kept.append(item)
            elif item.get('commandId'):
                self.ledger.setdefault('lightReports', []).append({'commandId': item['commandId'], 'status': status})
        self.ledger['lightRetries'] = kept
        await self.save()
        await self.flush_light_reports()
        await self.flush_light_misses()

    def light_is(self, action):
        state = self.hass.states.get(action['entityId'])
        if state is not None and action['entityId'].startswith('fan.'):
            return logic.fan_is(action['command'], state.state, dict(state.attributes))
        return state is not None and state.state == logic.wanted_state(action['command'])

    def set_to(self, entity):
        """How a fan is set now, to tell a hand on it from one that hasn't changed yet: its level changes, not its state."""
        state = self.hass.states.get(entity)
        return None if state is None or not entity.startswith('fan.') else f'{state.state} {state.attributes.get("preset_mode")} {state.attributes.get("percentage")}'

    async def retry_scheduled(self, item, now, until, after):
        """1.13 (#666): a schedule's on or off until the device really is on or off. True: keep trying. After a call Home
        Assistant took, a change since to something else is someone's hand, and wins (after a call that failed, a change
        is just the device coming back). Still not changed when the schedule's 10 minutes end: a miss, told to Kinekt,
        whose maker hears about it."""
        action = {'entityId': item['entityId'], 'command': item['command']}
        state = self.hass.states.get(item['entityId'])
        if self.light_is(action):
            return False
        called = logic._when(item.get('calledAt') or item['at'])
        moved = self.set_to(item['entityId']) != item.get('was') if item['entityId'].startswith('fan.') else state is not None and state.last_changed > called
        if item.get('took') and state is not None and state.state not in ('unavailable', 'unknown') and moved:
            _LOGGER.info('Home lights: %s was changed by hand after its schedule; left as it is.', item['entityId'])
            return False
        if until <= now:
            _LOGGER.warning('Home lights: %s did not do its schedule (%s); it did not answer in time.', item['entityId'], item['command'])
            self.ledger.setdefault('lightMisses', []).append({'routineId': item['routineId'], 'entityId': item['entityId'], 'command': item['command'], 'at': item['at']})
            return False
        if now >= after and state is not None and state.state not in ('unavailable', 'unknown'):
            try:
                item['calledAt'], item['took'] = logic.now_iso(), False
                await self.run_action(action)
                if self.light_is(action):
                    _LOGGER.info('Home lights: %s changed on a second try.', item['entityId'])
                    return False
                item['took'], item['was'] = True, self.set_to(item['entityId'])
            except (HomeAssistantError, BridgeError):
                pass
            item['after'] = logic.retry_after(now)
        return True

    async def flush_light_misses(self):
        """1.13 (#666). A Kinekt from before 1.13 answers 404: the miss is dropped, not kept for ever."""
        for miss in list(self.ledger.get('lightMisses') or []):
            try:
                await self.request('/v1/home-bridge/lights/missed', miss)
            except KinektHTTPError as error:
                if error.status not in (400, 404):
                    break
            except (KinektAuthError, KinektUnreachable, BridgeError):
                break
            self.ledger['lightMisses'].remove(miss)
            await self.save()

    async def flush_light_reports(self):
        for report in list(self.ledger.get('lightReports') or []):
            try:
                await self.request('/v1/home-bridge/lights/report', report)
            except (KinektAuthError, KinektHTTPError, KinektUnreachable, BridgeError):
                break
            self.ledger['lightReports'].remove(report)
            await self.save()

    async def run_lock_commands(self, commands):
        """Lock or unlock now. Each request runs once, and only if the family allows it here; how it went goes back to
        Kinekt (and retries if that fails)."""
        done = list(self.ledger.get('lockCommandsDone') or [])
        for command in logic.due_commands(commands, set(done), datetime.datetime.now(datetime.timezone.utc)):
            status = 'failed'
            if not self.allow_locks:
                _LOGGER.warning('Home locks: Kinekt asked to %s a lock, but "Let Kinekt lock and unlock" is off.', command['command'])
            elif not logic.valid_lock_action(command):
                _LOGGER.warning('Home locks: refused a request that is not a lock or unlock.')
            else:
                try:
                    await self.hass.services.async_call('lock', command['command'], {'entity_id': command['entityId']}, blocking=True)
                    status = 'done'
                except HomeAssistantError:
                    _LOGGER.warning('Home locks: a lock did not %s.', command['command'])
            done = (done + [command['id']])[-100:]
            self.ledger['lockCommandsDone'] = done
            self.ledger.setdefault('lockReports', []).append({'commandId': command['id'], 'status': status})
            await self.save()
        for report in list(self.ledger.get('lockReports') or []):
            try:
                await self.request('/v1/home-bridge/locks/report', report)
            except (KinektAuthError, KinektHTTPError, KinektUnreachable, BridgeError):
                break
            self.ledger['lockReports'].remove(report)
            await self.save()

    async def take_locks(self, locks):
        """Kinekt's locks: lock or unlock now (1.4); keep the timers and the door codes (1.5) in the ledger, so they run
        with no connection, then run what's due."""
        if locks['timezone']:
            self.ledger['lockTimers'] = {'timezone': locks['timezone'], 'timers': locks['timers']}
        if locks['codes'] is not None:
            self.ledger['lockCodes'] = locks['codes']
        await self.save()
        await self.run_lock_commands(locks['commands'])
        await self.run_windows()
        await self.run_lock_timers()
        await self.run_codes()
        await self.flush_code_reports()
        await self.flush_window_reports()

    async def lock_now(self, entity, why):
        try:
            await self.hass.services.async_call('lock', 'lock', {'entity_id': entity}, blocking=True)
        except (HomeAssistantError, vol.Invalid):
            _LOGGER.warning('Home locks: %s did not lock a lock.', why)

    async def run_lock_timers(self, now=None):
        """Lock timers (1.5): at their time on their days, or some minutes after a lock is unlocked. They only lock,
        and only while the family allows Kinekt to lock here."""
        kept = self.ledger.get('lockTimers') or {}
        timers = [t for t in kept.get('timers') or [] if t['kind'] != 'open']
        if not timers or not self.allow_locks:
            return
        now = now or datetime.datetime.now(datetime.timezone.utc)
        states = {}
        for timer in timers:
            for entity in timer['entityIds']:
                current = self.hass.states.get(entity)
                if current is not None:
                    states[entity] = (current.state, current.last_changed)
        ran = dict(self.ledger.get('lockTimerRuns') or {})
        relocked = dict(self.ledger.get('relocked') or {})
        due = logic.due_lock_timers(timers, ran, now, kept.get('timezone'), self.sun)
        keep_open = {e for info in (self.ledger.get('windowsOpen') or {}).values() for e in info.get('entityIds') or []}
        again = logic.relock_due(timers, states, relocked, now, keep_open)
        for item in due:
            for action in item['actions']:
                if states.get(action['entityId'], ('',))[0] != 'locked':
                    await self.lock_now(action['entityId'], 'A lock timer')
            ran[item['routineId']] = item['day']
        for item in again:
            await self.lock_now(item['entityId'], 'Lock again after unlocking')
            relocked[item['key']] = item['changed']
        if due or again:
            ids = {timer['id'] for timer in timers}
            self.ledger['lockTimerRuns'] = {key: day for key, day in ran.items() if key in ids}
            self.ledger['relocked'] = {key: when for key, when in relocked.items() if key.split(':')[0] in ids}
            await self.save()
            _LOGGER.info('Home locks: %s timer(s) ran.', len(due) + len(again))

    def passage_capable(self, entity):
        """1.6: a KK Home lock (kkhome 0.3 or newer) stays unlocked through Passage Mode; others are unlocked once."""
        entry = er.async_get(self.hass).async_get(entity)
        return bool(entry and entry.platform == 'kkhome' and self.hass.services.has_service('kkhome', 'set_passage_mode'))

    def window_told(self, timer_id, event, entities, now):
        self.ledger.setdefault('windowReports', []).append({'operationId': str(uuid.uuid4()), 'timerId': timer_id, 'event': event,
                                                            'entityIds': entities, 'at': logic.now_iso(now)})
        self.ledger['windowReports'] = self.ledger['windowReports'][-20:]

    async def run_windows(self, now=None):
        """Unlock windows (1.6): unlock at the start (Passage Mode on a KK Home lock, which locks itself seconds after an
        unlock otherwise), lock at the end. Whatever a window unlocked is locked again when it ends, when Kinekt drops it
        (removed or paused), or when the family turns locks from Kinekt off here. A door that doesn't lock is tried
        again, then Kinekt tells the family's owners."""
        kept = self.ledger.get('lockTimers') or {}
        opened = self.ledger.setdefault('windowsOpen', {})
        closing = self.ledger.setdefault('windowsClosing', {})
        timers = kept.get('timers') or []
        if not opened and not closing and not any(t['kind'] == 'open' for t in timers):
            return
        now = now or datetime.datetime.now(datetime.timezone.utc)
        ran = self.ledger.setdefault('windowRuns', {})
        changed = False
        for step in logic.window_steps(timers, opened, ran, now, kept.get('timezone'), self.sun, self.allow_locks):
            changed = True
            if step['op'] == 'open':
                done, passage = [], []
                for entity in step['entityIds']:
                    try:
                        if self.passage_capable(entity):
                            await self.hass.services.async_call('kkhome', 'set_passage_mode', {'entity_id': entity, 'on': True}, blocking=True)
                            passage.append(entity)
                        else:
                            await self.hass.services.async_call('lock', 'unlock', {'entity_id': entity}, blocking=True)
                        done.append(entity)
                    except (HomeAssistantError, vol.Invalid):
                        _LOGGER.warning('Home locks: an unlock window did not unlock a lock.')
                ran[step['timerId']] = step['day']
                opened[step['timerId']] = {'day': step['day'], 'ends': step['ends'], 'entityIds': step['entityIds'], 'passage': passage}
                if done:
                    self.window_told(step['timerId'], 'opened', done, now)
            else:
                await self.close_window(step['entityIds'], step['passage'])
                del opened[step['timerId']]
                closing[step['timerId']] = {'entityIds': step['entityIds'], 'passage': step['passage'], 'at': logic.now_iso(now), 'tries': 1}
        # A door the window locked: check it locked; try again, then tell Kinekt.
        for timer_id, info in list(closing.items()):
            if now - logic._when(info['at']) < datetime.timedelta(seconds=logic.CLOSE_CHECK_SECONDS):
                continue
            changed = True
            stuck = [e for e in info['entityIds'] if getattr(self.hass.states.get(e), 'state', None) != 'locked']
            if stuck and info['tries'] < logic.CLOSE_TRIES:
                await self.close_window(stuck, [e for e in info['passage'] if e in stuck])
                closing[timer_id] = {**info, 'entityIds': stuck, 'at': logic.now_iso(now), 'tries': info['tries'] + 1}
                continue
            del closing[timer_id]
            if stuck:
                _LOGGER.warning('Home locks: an unlock window ended, but %s lock(s) did not lock.', len(stuck))
                self.window_told(timer_id, 'not_locked', stuck, now)
        if changed:
            # Kept two days even for a window Kinekt dropped, so one paused and resumed doesn't open twice that day.
            since = (now - datetime.timedelta(days=2)).date().isoformat()
            self.ledger['windowRuns'] = {k: v for k, v in ran.items() if v >= since}
            await self.save()

    async def close_window(self, entities, passage):
        for entity in entities:
            try:
                if entity in passage:
                    await self.hass.services.async_call('kkhome', 'set_passage_mode', {'entity_id': entity, 'on': False}, blocking=True)
            except (HomeAssistantError, vol.Invalid):
                _LOGGER.warning('Home locks: Passage Mode did not turn off.')
            await self.lock_now(entity, 'An unlock window ending')

    async def flush_window_reports(self):
        for report in list(self.ledger.get('windowReports') or []):
            try:
                await self.request('/v1/home-bridge/locks/windows/report', report)
            except KinektHTTPError:
                pass  # Kinekt has no such window any more: nothing to tell.
            except (KinektAuthError, KinektUnreachable, BridgeError):
                break
            self.ledger['windowReports'].remove(report)
            await self.save()

    def code_driver(self, entity):
        """How Kinekt can put a door code on this lock (1.5), or None: KK Home (kkhome 0.2 or newer), or Z-Wave JS and
        ZHA once the family gives Kinekt code slots in the options. Never while locks from Kinekt are off."""
        if not self.allow_locks or not isinstance(entity, str) or not entity.startswith('lock.'):
            return None
        entry = er.async_get(self.hass).async_get(entity)
        platform = entry.platform if entry else None
        services = logic.CODE_SERVICES.get(platform)
        if not services or not self.hass.services.has_service(platform, services[0]):
            return None
        if platform != 'kkhome' and not self.code_slots:
            return None
        return platform

    async def set_code(self, driver, entity, code, slot):
        """Put a code on a lock; the slot it's in. KK Home keeps the window itself and chooses the slot."""
        if driver == 'kkhome':
            answer = await self.hass.services.async_call('kkhome', 'set_code', {'entity_id': entity, 'code': code['code'], 'name': code['name'][:20],
                                                                               'starts': code['startsAt'], 'ends': code['endsAt']}, blocking=True, return_response=True)
            return int(answer[entity]['slot'])
        field = 'usercode' if driver == 'zwave_js' else 'user_code'
        await self.hass.services.async_call(driver, logic.CODE_SERVICES[driver][0], {'entity_id': entity, 'code_slot': slot, field: code['code']}, blocking=True)
        return slot

    async def clear_code(self, driver, entity, slot):
        if driver == 'kkhome':
            await self.hass.services.async_call('kkhome', 'clear_code', {'entity_id': entity, 'slot': slot}, blocking=True)
        else:
            await self.hass.services.async_call(driver, logic.CODE_SERVICES[driver][1], {'entity_id': entity, 'code_slot': slot}, blocking=True)

    def code_state(self, code_id, entity, state, message=None):
        """Tell Kinekt where a code stands on a lock, once per change."""
        key, said = f'{code_id}:{entity}', f'{state}|{message or ""}'
        told = self.ledger.setdefault('codeTold', {})
        if told.get(key) == said:
            return
        told[key] = said
        report = {'codeId': code_id, 'entityId': entity, 'state': state}
        if message:
            report['message'] = message[:200]
        self.ledger.setdefault('codeReports', []).append(report)

    async def run_codes(self, now=None):
        """Door codes (1.5): on at once on a KK Home lock (it keeps the window), at the start on others; off at the
        end, when Kinekt drops one, or when the family turns locks from Kinekt off here."""
        have = self.ledger.setdefault('codesOn', {})
        desired = self.ledger.get('lockCodes')
        if not self.allow_locks:
            desired = []
        if desired is None or (not desired and not have):
            return
        now = now or datetime.datetime.now(datetime.timezone.utc)
        retry = self.ledger.setdefault('codeRetry', {})
        later = logic.now_iso(now + datetime.timedelta(minutes=logic.CODE_RETRY_MINUTES))
        for step in logic.code_steps(desired, have, retry, now):
            code_id, entity, key = step['codeId'], step['entityId'], f"{step['codeId']}:{step['entityId']}"
            if step['op'] == 'state':
                self.code_state(code_id, entity, step['state'])
            elif step['op'] == 'clear':
                info, done = have[code_id][entity], True
                try:
                    await self.clear_code(step['driver'], entity, step['slot'])
                except (HomeAssistantError, vol.Invalid, KeyError, ValueError, TypeError):
                    _LOGGER.warning('Home locks: a door code did not come off a lock; trying again later.')
                    info['tries'] = info.get('tries', 0) + 1
                    info['next'] = later
                    done = False
                if done or info['tries'] >= logic.CLEAR_TRIES:
                    del have[code_id][entity]
                    if not have[code_id]:
                        del have[code_id]
                    self.code_state(code_id, entity, 'off' if done else 'failed', None if done else "Kinekt couldn't take this code off. Remove it on the lock.")
            else:
                driver = self.code_driver(entity)
                if not driver:
                    self.code_state(code_id, entity, 'unsupported', "This lock can't take a code from Kinekt.")
                    continue
                if driver != 'kkhome' and now < step['starts']:
                    self.code_state(code_id, entity, 'scheduled')
                    continue
                slot = None
                if driver != 'kkhome':
                    used = {info.get('slot') for locks in have.values() for other, info in locks.items() if other == entity}
                    slot = next((n for n in self.code_slots if n not in used), None)
                    if slot is None:
                        retry[key] = later
                        self.code_state(code_id, entity, 'failed', 'No free code slot. Give Kinekt more code slots in its options in Home Assistant.')
                        continue
                try:
                    slot = await self.set_code(driver, entity, step['code'], slot)
                except (HomeAssistantError, vol.Invalid, KeyError, ValueError, TypeError) as error:
                    _LOGGER.warning('Home locks: a lock did not take a door code; trying again later.')
                    retry[key] = later
                    self.code_state(code_id, entity, 'failed', str(error) or 'The lock refused the code.')
                    continue
                retry.pop(key, None)
                have.setdefault(code_id, {})[entity] = {'driver': driver, 'slot': slot}
                self.code_state(code_id, entity, 'on' if now >= step['starts'] else 'scheduled')
        # Forget what's done with: retries and answers for codes Kinekt no longer has and no lock holds.
        live = {code['id'] for code in desired} | set(have)
        self.ledger['codeRetry'] = {k: v for k, v in retry.items() if k.split(':')[0] in live}
        self.ledger['codeTold'] = {k: v for k, v in (self.ledger.get('codeTold') or {}).items() if k.split(':')[0] in live}
        await self.save()

    async def flush_code_reports(self):
        for report in list(self.ledger.get('codeReports') or []):
            try:
                await self.request('/v1/home-bridge/locks/codes/report', report)
            except KinektHTTPError:
                # Kinekt has no such code any more (removed, or an older Kinekt): nothing to tell.
                pass
            except (KinektAuthError, KinektUnreachable, BridgeError):
                break
            self.ledger['codeReports'].remove(report)
            await self.save()

    async def run_routines(self, now=None):
        """Schedules whose time has come, from the ledger; a light a trip is holding is left alone. 1.16: fans' too."""
        await self.run_kept('lights', 'routineRuns', now)
        await self.run_kept('fans', 'fanRuns', now)

    async def run_kept(self, kind, runs, now):
        kept = self.ledger.get(kind) or {}
        routines = kept.get('routines') or []
        if not routines:
            return
        ran = dict(self.ledger.get(runs) or {})
        due = logic.due_routines(routines, ran, now or datetime.datetime.now(datetime.timezone.utc), kept.get('timezone'), self.sun, logic.held_devices(self.ledger))
        moment = now or datetime.datetime.now(datetime.timezone.utc)
        until = (moment + datetime.timedelta(minutes=logic.GRACE_MINUTES)).isoformat()
        for item in due:
            for action in item['actions']:
                self.drop_light_retries(action['entityId'])
                # 1.13 (#666): which schedule and when, so one that never happens can be told to its maker.
                retry = {'entityId': action['entityId'], 'command': action['command'], 'until': until, 'routineId': item['routineId'], 'at': moment.isoformat()}
                try:
                    await self.run_action(action)
                    if not self.light_is(action):
                        # Home Assistant took it, but the device hasn't changed (yet): checked again in a minute.
                        retry.update(after=(moment + datetime.timedelta(seconds=logic.CHECK_SECONDS)).isoformat(), calledAt=logic.now_iso(), took=True, was=self.set_to(action['entityId']))
                        self.ledger.setdefault('lightRetries', []).append(retry)
                except (HomeAssistantError, BridgeError):
                    # 1.12 (#655): tried again for the schedule's 10 minutes, so the tree lights still come on at sunset.
                    retry.update(after=logic.retry_after(now), calledAt=logic.now_iso())
                    self.ledger.setdefault('lightRetries', []).append(retry)
                    _LOGGER.info('Home %s: a scheduled one did not change; trying again when it answers.', kind)
            ran[item['routineId']] = item['day']
        if due:
            # Only schedules Kinekt still has are remembered.
            ids = {routine['id'] for routine in routines}
            self.ledger[runs] = {key: day for key, day in ran.items() if key in ids}
            await self.save()
            _LOGGER.info('Home %s: %s schedule(s) ran.', kind, len(due))

    async def run_auto_offs(self, now=None):
        """1.15 (#761): a light on for its rule's minutes goes off, from the ledger (connection or not), every 30 seconds.
        Kinekt hears 5 minutes before. One that doesn't go off is tried again each minute for 10 minutes, then its maker
        is told. Turned off and on by hand, it counts again: its time is a new one."""
        kept = self.ledger.get('lights') or {}
        rules = kept.get('autoOffs') or []
        before = self.ledger.get('autoOff') or {}
        if not rules and not before:
            return
        now = now or datetime.datetime.now(datetime.timezone.utc)
        states = {}
        for entity in {e for rule in rules for e in rule['entityIds']}:
            current = self.hass.states.get(entity)
            if current is not None:
                states[entity] = (current.state, current.last_changed)
        after, turned = {}, 0
        for item in logic.auto_offs(rules, states, now, kept.get('timezone'), logic.held_devices(self.ledger)):
            entity, off_at = item['entityId'], item['offAt'].isoformat()
            known = before.get(entity) or {}
            known = dict(known) if known.get('offAt') == off_at and known.get('autoOffId') == item['autoOffId'] else {'autoOffId': item['autoOffId'], 'offAt': off_at}
            after[entity] = known
            if now < item['offAt']:
                if not known.get('said') and item['offAt'] - now <= datetime.timedelta(minutes=logic.AUTO_OFF_SOON_MINUTES):
                    known['said'] = True
                    self.ledger.setdefault('autoOffReports', []).append({'autoOffId': item['autoOffId'], 'entityId': entity, 'offAt': off_at})
                continue
            if known.get('gaveUp') or known.get('triedAt') and now - logic._when(known['triedAt']) < datetime.timedelta(seconds=logic.CHECK_SECONDS):
                continue
            known.setdefault('firstAt', now.isoformat())
            if now - logic._when(known['firstAt']) >= datetime.timedelta(minutes=logic.GRACE_MINUTES):
                known['gaveUp'] = True
                _LOGGER.warning('Home lights: %s did not turn off by itself; it did not answer in time.', entity)
                self.ledger.setdefault('lightMisses', []).append({'autoOffId': item['autoOffId'], 'entityId': entity, 'command': 'turn_off', 'at': off_at})
                continue
            known['triedAt'] = now.isoformat()
            try:
                await self.call_service({'entityId': entity, 'command': 'turn_off'})
                turned += 1
            except (HomeAssistantError, BridgeError):
                _LOGGER.info('Home lights: %s did not turn off by itself; trying again in a minute.', entity)
        if after != before:
            self.ledger['autoOff'] = after
            await self.save()
        if turned:
            _LOGGER.info('Home lights: %s turned off after being left on.', turned)

    async def flush_auto_off_reports(self):
        """"Goes off at 10:15 PM" for Kinekt. One whose time has passed, or a Kinekt that doesn't want it, is dropped."""
        for report in list(self.ledger.get('autoOffReports') or []):
            if logic._when(report['offAt']) > datetime.datetime.now(datetime.timezone.utc):
                try:
                    await self.request('/v1/home-bridge/lights/auto-off', report)
                except KinektHTTPError as error:
                    if error.status not in (400, 404):
                        break
                except (KinektAuthError, KinektUnreachable, BridgeError):
                    break
            self.ledger['autoOffReports'].remove(report)
            await self.save()

    # 1.7 (#436): TVs.
    def platform_of(self, entity):
        entry = er.async_get(self.hass).async_get(entity)
        return entry.platform if entry else None

    def remote_of(self, entity):
        """The remote entity on the same device as a shared TV or streaming box (Roku and Samsung make one), with its
        integration: Kinekt's keys go there."""
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity)
        if not entry or not entry.device_id:
            return None, None
        for other in er.async_entries_for_device(registry, entry.device_id):
            if other.domain == 'remote':
                return other.entity_id, other.platform
        return None, None

    def cameras(self):
        """Every motion camera's switch (the ones Mute cameras uses), and the battery on the same device, if any."""
        registry = er.async_get(self.hass)
        out = []
        for current in self.hass.states.async_all('switch'):
            if not logic.MOTION_SWITCH.match(current.entity_id):
                continue
            battery = None
            entry = registry.async_get(current.entity_id)
            if entry and entry.device_id:
                for other in er.async_entries_for_device(registry, entry.device_id):
                    reading = self.hass.states.get(other.entity_id) if other.domain == 'sensor' else None
                    if reading and reading.attributes.get('device_class') == 'battery' and reading.state not in ('unavailable', 'unknown'):
                        battery = reading.state
                        break
            out.append(logic.camera_health(current.entity_id, current.attributes.get('friendly_name'), current.state,
                                           current.last_changed.isoformat(), battery))
        out.sort(key=lambda item: item['entityId'])
        return out[:30]

    def media(self, selected):
        """What each shared TV or streaming box is doing: the app on now, the apps it can open, whether it searches."""
        out = []
        for entity in selected:
            if not entity.startswith('media_player.') or not logic.shareable(entity):
                continue
            current = self.hass.states.get(entity)
            if current is not None:
                out.append(logic.project_media(entity, current.state, dict(current.attributes), self.platform_of(entity)))
        return out[:logic.MAX_SHARED]

    def tv_on(self, tv):
        """Whether the TV is on: the TV's own state, else the box's (None: can't tell)."""
        entity = tv['screen'] or tv['box']
        current = self.hass.states.get(entity)
        return logic.tv_is_on(current.state if current else None)

    async def media_call(self, service, entity, data=None):
        await self.hass.services.async_call('media_player', service, {'entity_id': entity, **(data or {})}, blocking=True)

    async def tv_action(self, tv, command):
        """One press, ▶ Watch or an app, on shared devices only. On through the box (a Roku wakes the TV over HDMI);
        off and volume through the TV (it passes volume to a soundbar); apps, keys and search through the box."""
        selected = set(self.selected)
        box = tv['box'] if tv['box'] in selected else None
        screen = tv['screen'] if tv['screen'] in selected else None
        if not box and not screen:
            raise BridgeError('That TV is not shared.')
        player, sound = box or screen, screen or box
        action = command['action']
        if action in ('on', 'watch'):
            if self.tv_on(tv) is not True:
                await self.media_call('turn_on', player)
        elif action == 'off':
            await self.media_call('turn_off', screen or box)
        elif action in ('volume_up', 'volume_down'):
            await self.media_call(action, sound)
        elif action == 'mute':
            current = self.hass.states.get(sound)
            muted = bool(current and current.attributes.get('is_volume_muted'))
            await self.media_call('volume_mute', sound, {'is_volume_muted': not muted})
        elif action == 'play_pause':
            await self.media_call('media_play_pause', player)
        elif action == 'key':
            remote, platform = self.remote_of(player)
            key = logic.REMOTE_KEYS.get(platform, {}).get(command['key'])
            if not remote or not key:
                raise BridgeError('This TV has no remote keys Kinekt knows.')
            await self.hass.services.async_call('remote', 'send_command', {'entity_id': remote, 'command': [key]}, blocking=True)
        elif action == 'app':
            await self.open_app(player, command['app'])
        elif action == 'text':
            await self.type_text(player, command['text'])
        if action == 'watch':
            # The TV takes a few seconds to wake; then a Roku opens the show itself when Kinekt knows its id in the app
            # (1.7.5 Netflix; 1.7.6 Prime Video and Apple TV too, 'app-links'; 1.7.7 any app, 'show-links'); otherwise the app opens. Roku's search only when no app is known: since Roku OS 12.5 it can't
            # launch anything, it just shows its search screen (TK, Dec 2: "watch still brings up search in roku").
            for _ in range(16):
                if self.tv_on(tv) is True:
                    break
                await asyncio.sleep(0.5)
            platform = self.platform_of(player)
            if platform in logic.ANDROID_TV:
                # 1.8.0 (#503): an Android TV opens the show by its link (the app that owns the address opens it);
                # without one, the app.
                if command.get('link'):
                    await self.media_call('play_media', player, {'media_content_type': 'url', 'media_content_id': command['link']})
                    return
            elif platform == 'roku':
                if command.get('contentId') and await self.roku_open_show(player, command['contentId'], command['app']):
                    return
                current = self.hass.states.get(player)
                has_app = bool(command.get('app')) and command['app'] in ((current.attributes.get('source_list') if current else None) or [])
                if not has_app and self.hass.services.has_service('roku', 'search'):
                    await self.hass.services.async_call('roku', 'search', {'entity_id': player, 'keyword': command['search']}, blocking=True)
                    return
            if command.get('app'):
                await self.open_app(player, command['app'])

    async def roku_open_show(self, player, content, app):
        """1.7.5 (#496): the show itself, by its id in the app (Netflix's title id; 1.7.6, #501: Amazon's for Prime Video, the
        show's tv.apple.com address for the Apple TV app; tried on TK's Roku, Dec 3): the app's
        deep link (ECP launch/<channel> with contentId and mediaType=series), on the Roku's address from its Home
        Assistant integration. False when that isn't known or the Roku says no: then the app opens.
        1.7.2 and 1.7.4 asked Roku's search to launch the show (search/browse with provider-id and launch=true), but Roku
        OS 12.5 and later ignore that and only show the search screen."""
        host = self.roku_address(player)
        if not host:
            return False
        timeout = aiohttp.ClientTimeout(total=6)
        try:
            async with self.session.get(f'http://{host}:8060/query/apps', timeout=timeout) as response:
                if response.status != 200:
                    return False
                apps = (await response.content.read(LIMIT)).decode('utf-8', 'replace')
            channel = logic.roku_channel(apps, app)
            if not channel:
                return False
            async with self.session.post(f'http://{host}:8060/launch/{channel}', timeout=timeout,
                                         params={'contentId': content, 'mediaType': 'series'}) as response:
                return response.status in (200, 204)
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError):
            return False

    def owner_of(self, player):
        """The Home Assistant integration entry a TV or streaming box belongs to, or None."""
        entry = er.async_get(self.hass).async_get(player)
        return self.hass.config_entries.async_get_entry(entry.config_entry_id) if entry and entry.config_entry_id else None

    def roku_address(self, player):
        owner = self.owner_of(player)
        return logic.roku_host((owner.data or {}).get('host') if owner else None)

    async def type_text(self, player, text):
        """1.9.0 (#504): type into the TV's open text box. A Roku types each letter (its ECP keypress Lit_); an Android TV
        takes the words at once through the Android TV Remote connection Home Assistant already has (it has no service
        for text, so the integration's own connection is used). The text is never logged: it may be a password."""
        platform = self.platform_of(player)
        if platform == 'roku':
            host = self.roku_address(player)
            if not host:
                raise BridgeError('Kinekt can’t find this Roku’s address in Home Assistant.')
            timeout = aiohttp.ClientTimeout(total=4)
            try:
                for letter in text:
                    async with self.session.post(f'http://{host}:8060/keypress/Lit_{urllib.parse.quote(letter, safe="")}', timeout=timeout) as response:
                        if response.status not in (200, 202, 204):
                            raise BridgeError('The Roku didn’t take the typing.')
            except (aiohttp.ClientError, asyncio.TimeoutError) as problem:
                raise BridgeError('The Roku didn’t take the typing.') from problem
            return
        if platform in logic.ANDROID_TV:
            owner = self.owner_of(player)
            api = getattr(owner, 'runtime_data', None) if owner else None
            if api is None or not hasattr(api, 'send_text'):
                raise BridgeError('Home Assistant’s Android TV connection isn’t ready.')
            try:
                api.send_text(text)
            except Exception as problem:  # the library's ConnectionClosed, or anything it changes to
                raise BridgeError('The TV didn’t take the typing.') from problem
            return
        raise BridgeError('This TV can’t be typed on from Kinekt.')

    async def open_app(self, player, app):
        if self.platform_of(player) in logic.ANDROID_TV:
            # 1.8.0 (#503): by an address the app owns (Android TV doesn't list its apps, so any Kinekt knows).
            known = logic.ANDROID_APPS.get(app)
            if not known:
                raise BridgeError('That app is not on this TV.')
            await self.media_call('play_media', player, {'media_content_type': 'url', 'media_content_id': known[1]})
            return
        current = self.hass.states.get(player)
        if not current or app not in (current.attributes.get('source_list') or []):
            raise BridgeError('That app is not on this TV.')
        await self.media_call('select_source', player, {'source': app})

    async def take_tvs(self, tvs):
        """Kinekt's TVs: keep them and their bedtimes (they run from the ledger, connection or not), then run what's
        asked now."""
        self.tvs = tvs
        if tvs['tvs'] is not None:
            self.ledger['tvs'] = {'timezone': tvs['timezone'], 'tvs': tvs['tvs']}
            await self.save()
        self.queue_tv_commands(tvs['commands'])
        await self.run_tv_bedtimes()
        await self.flush_tv_reports()

    def queue_tv_commands(self, commands):
        """Each press once, taken only within its 20 seconds, then run in order beside everything else (1.7.2: before,
        a TV waking held up the next answer from Kinekt, and presses behind it ran out of time)."""
        skip = set(self.ledger.get('tvCommandsDone') or []) | self.tv_queued
        for command in logic.due_commands(commands, skip, datetime.datetime.now(datetime.timezone.utc)):
            self.tv_queue.append(command)
            self.tv_queued.add(command['id'])
        if self.tv_queue and (self.tv_task is None or self.tv_task.done()):
            self.tv_task = self.hass.async_create_background_task(self.run_tv_queue(), 'Kinekt TV presses')

    async def tv_presses_done(self):
        """Until every press taken so far has run (tests, and a check-in that wants the reports)."""
        while self.tv_task is not None and not self.tv_task.done():
            await asyncio.shield(self.tv_task)

    async def run_tv_queue(self):
        while self.tv_queue:
            await self.run_tv_command(self.tv_queue.pop(0))
            if self.status != 'unreachable':
                await self.flush_tv_reports()

    async def run_tv_command(self, command):
        """One press, at most TV_PRESS_SECONDS; how it went goes back to Kinekt."""
        tvs = {tv['id']: tv for tv in (self.ledger.get('tvs') or {}).get('tvs') or []}
        status = 'failed'
        tv = tvs.get(command['tvId'])
        if tv:
            try:
                await asyncio.wait_for(self.tv_action(tv, command), const.TV_PRESS_SECONDS)
                status = 'done'
            except asyncio.TimeoutError:
                _LOGGER.warning('Home TVs: a TV took too long to do what Kinekt asked.')
            except (HomeAssistantError, BridgeError, vol.Invalid, aiohttp.ClientError):
                _LOGGER.warning('Home TVs: a TV did not do what Kinekt asked.')
            except Exception:  # pylint: disable=broad-except
                # Whatever a TV's integration raises, this press failed and the ones behind it still run.
                _LOGGER.exception('Home TVs: a TV raised an error Kinekt did not expect.')
        self.ledger['tvCommandsDone'] = (list(self.ledger.get('tvCommandsDone') or []) + [command['id']])[-100:]
        self.ledger.setdefault('tvReports', []).append({'commandId': command['id'], 'status': status})
        self.tv_queued.discard(command['id'])
        await self.save()

    async def flush_tv_reports(self):
        for report in list(self.ledger.get('tvReports') or []):
            try:
                await self.request('/v1/home-bridge/tvs/report', report)
            except KinektHTTPError as error:
                # 1.7.2: Kinekt restarting (a deploy) or busy: kept for the next try, not dropped.
                if error.status == 404 or error.status == 429 or error.status >= 500:
                    break
            except (KinektAuthError, KinektUnreachable, BridgeError):
                break
            if report in self.ledger.get('tvReports', []):
                self.ledger['tvReports'].remove(report)
                await self.save()

    async def turn_tv_off(self, tv, why):
        entity = tv['screen'] if tv['screen'] in self.selected else tv['box'] if tv['box'] in self.selected else None
        if not entity:
            return
        try:
            await self.media_call('turn_off', entity)
        except (HomeAssistantError, vol.Invalid):
            _LOGGER.warning('Home TVs: %s did not turn a TV off.', why)

    async def run_tv_bedtimes(self, now=None):
        """Bedtimes from the ledger: off at the time (once a night; a paused night is skipped); with kids' rules, a TV
        turned on in its kept-off hours goes off again, at most once a minute."""
        kept = self.ledger.get('tvs') or {}
        tvs, zone = kept.get('tvs') or [], kept.get('timezone')
        if not tvs or not zone:
            return
        now = now or datetime.datetime.now(datetime.timezone.utc)
        ran = dict(self.ledger.get('tvBedtimeRuns') or {})
        by_id = {tv['id']: tv for tv in tvs}
        due = logic.due_bedtimes(tvs, ran, now, zone)
        for item in due:
            tv = by_id[item['tvId']]
            if item['run'] and self.tv_on(tv) is not False:
                await self.turn_tv_off(tv, 'A bedtime')
            ran[item['bedtimeId']] = item['night']
        last = dict(self.ledger.get('tvKeptOff') or {})
        for tv in tvs:
            if logic.kept_off(tv, now, zone) and self.tv_on(tv) is True:
                then = last.get(tv['id'])
                if then and now - logic._when(then) < datetime.timedelta(seconds=logic.KEEP_OFF_SECONDS):
                    continue
                await self.turn_tv_off(tv, 'Kids\' rules')
                last[tv['id']] = logic.now_iso(now)
        ids = {b['id'] for tv in tvs for b in tv['bedtimes']}
        if due or last != (self.ledger.get('tvKeptOff') or {}):
            self.ledger['tvBedtimeRuns'] = {k: v for k, v in ran.items() if k in ids}
            self.ledger['tvKeptOff'] = {k: v for k, v in last.items() if k in by_id}
            await self.save()

    async def revoke(self):
        """Disconnected in Kinekt: put every device back and ask the owner to pair again."""
        self.stop_watching()
        try:
            await self.effects_cycle(revoked=True)
        except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
            _LOGGER.warning('Home effects: the schedule or local recovery is unavailable.')
        if not self.revoked:
            self.revoked = True
            _LOGGER.warning('Kinekt home bridge: this connection was disconnected in Kinekt; pair it again.')
            if self.on_revoked:
                self.on_revoked()

    async def check_in(self, fetch=True):
        """A report (a change, or the 10-minute check-in); with `fetch`, effects' reports go too."""
        if self.revoked or self.legacy:
            return
        async with self.lock:
            try:
                status = await self.report(self.selected) if self.selected else None
                if status and status != self.status:
                    _LOGGER.info('Kinekt home bridge: %s', status)
                    self.status = status
                if fetch:
                    await self.effects_cycle()
            except KinektAuthError:
                await self.revoke()
            except KinektHTTPError as error:
                _LOGGER.warning('Kinekt home bridge: Kinekt rejected the connection (HTTP %s).', error.status)
            except (KinektUnreachable, BridgeError):
                if self.status != 'unreachable':
                    _LOGGER.warning('Kinekt home bridge: Kinekt is unreachable or returned an invalid response.')
                self.status = 'unreachable'
            except (HomeAssistantError, ValueError, KeyError, TypeError):
                _LOGGER.warning('Home effects: the schedule or local recovery is unavailable.')

    async def heartbeat(self, *_):
        await self.check_in(fetch=True)

    async def local_tick(self, *_):
        """Deadlines with no connection: an effect ends on time even when Kinekt can't be reached."""
        if self.legacy or self.revoked or self.lock.locked():
            return
        async with self.lock:
            try:
                await self.effects_cycle(local=True)
            except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
                _LOGGER.warning('Home effects: the schedule or local recovery is unavailable.')
            try:
                await self.run_routines()
                await self.retry_lights()
            except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
                _LOGGER.warning('Home lights: a schedule could not run.')
            try:
                # 1.15 (#761): lights left on too long; what Kinekt should hear goes when it can be reached.
                await self.run_auto_offs()
                if self.ledger.get('autoOffReports') and self.status != 'unreachable':
                    await self.flush_auto_off_reports()
                if self.ledger.get('lightMisses') and self.status != 'unreachable':
                    await self.flush_light_misses()
            except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
                _LOGGER.warning('Home lights: a light left on could not be checked.')
            try:
                # 1.5: lock timers and door codes starting or ending, from the ledger; what happened goes to Kinekt
                # when it can be reached.
                await self.run_windows()
                await self.run_lock_timers()
                await self.run_codes()
                if self.ledger.get('codeReports') and self.status != 'unreachable':
                    await self.flush_code_reports()
                if self.ledger.get('windowReports') and self.status != 'unreachable':
                    await self.flush_window_reports()
            except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
                _LOGGER.warning('Home locks: a timer or door code could not run.')
            try:
                # 1.7: TV bedtimes, from the ledger.
                await self.run_tv_bedtimes()
                if self.ledger.get('tvReports') and self.status != 'unreachable':
                    await self.flush_tv_reports()
            except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
                _LOGGER.warning('Home TVs: a bedtime could not run.')

    async def apply(self, answer):
        """What /wait said: what to share, a device-list request, and the effects to have on."""
        config = answer.get('config') if isinstance(answer, dict) else None
        selected = logic.validate_selection(config)
        desired = logic.validate_desired({'effects': answer.get('effects')})
        lights = logic.validate_lights(answer.get('lights'))
        fans = logic.validate_fans(answer.get('fans'))
        locks = logic.validate_locks(answer.get('locks'))
        tvs = logic.validate_tvs(answer.get('tvs'))
        etag = answer.get('etag')
        if not isinstance(etag, str) or len(etag) > 80:
            raise BridgeError('Kinekt returned an invalid answer.')
        async with self.lock:
            if selected != self.selected:
                self.watch(selected)
                await self.report(selected)
            if config.get('catalogRequest'):
                try:
                    await self.share_catalog(config['catalogRequest'])
                except KinektHTTPError:
                    _LOGGER.info('Home device list: Kinekt could not accept the result.')
            await self.reconnect(logic.validate_reconnects(config, selected))
            await self.effects_cycle(desired=desired)
            await self.take_lights(lights)
            await self.take_fans(fans)
            await self.take_locks(locks)
            await self.take_tvs(tvs)
            self.etag = etag

    async def listen(self):
        """Wait on Kinekt for changes, one request at a time. A server without /wait: back to every 30 seconds."""
        pause = 5
        not_found = 0
        loop = asyncio.get_running_loop()
        while not self.revoked:
            try:
                started, before = loop.time(), self.etag
                answer = await self.request(f'/v1/home-bridge/wait?wait={WAIT_SECONDS}&max={logic.MAX_EFFECTS}&etag={self.etag}', seconds=WAIT_SECONDS + 15)
                if answer is not None:
                    await self.apply(answer)
                    # Back from the 30-second check-ins (1.3.1): watch the shared devices again, and report now, so
                    # Kinekt shows the lights' switches without waiting for the 10-minute check-in.
                    if self.recovering:
                        self.recovering = False
                        if self.selected:
                            self.watch(list(self.selected))
                        await self.check_in(fetch=False)
                pause = 5
                not_found = 0
                # Kinekt answers "nothing new" only after waiting; one that answers at once (a proxy, an older
                # Kinekt) is asked again after a pause, never in a tight loop.
                if self.etag == before and loop.time() - started < 5:
                    await asyncio.sleep(5)
            except KinektAuthError:
                await self.revoke()
                return
            except KinektHTTPError as error:
                if error.status == 404:
                    # A Kinekt restarting (a deploy) answers "not found" for a moment, like one from before /wait.
                    not_found += 1
                    if not_found < const.NOT_FOUND_TIMES:
                        await asyncio.sleep(const.NOT_FOUND_RETRY_SECONDS)
                        continue
                    _LOGGER.info('Kinekt home bridge: this Kinekt checks in every 30 seconds.')
                    self.legacy = True
                    self.stop_watching()
                    return
                await asyncio.sleep(pause)
                pause = min(pause * 2, 300)
            except (KinektUnreachable, BridgeError, HomeAssistantError, ValueError, KeyError, TypeError) as problem:
                # 1.7.3: said once per kind of problem, so a stuck answer shows in the log (Nov 26: the remote stopped
                # with nothing logged).
                said = f'{type(problem).__name__}: {problem}'[:200]
                if said != self.last_listen_problem:
                    self.last_listen_problem = said
                    if isinstance(problem, KinektUnreachable):
                        _LOGGER.info('Kinekt home bridge: waiting on Kinekt failed (%s).', said)
                    else:
                        _LOGGER.warning('Kinekt home bridge: an answer from Kinekt could not be used.', exc_info=problem)
                await asyncio.sleep(pause)
                pause = min(pause * 2, 300)

    async def run(self):
        """The first check-in, then waiting on Kinekt; against an older Kinekt, the 30-second cycle, trying the waiting
        request again every so often (1.3.1), so a Kinekt that was only restarting gets the add-on back."""
        await self.tick()
        loop = asyncio.get_running_loop()
        while not self.revoked:
            await self.listen()
            if self.revoked or not self.legacy:
                return
            until = loop.time() + const.RETRY_WAIT_SECONDS
            while self.legacy and not self.revoked and loop.time() < until:
                await asyncio.sleep(INTERVAL_SECONDS)
                await self.tick()
            if self.revoked:
                return
            self.legacy = False
            self.recovering = True

    async def tick(self, *_):
        """One full cycle: the first check-in, and every 30 seconds against an older Kinekt. Local restoration always
        runs, even when Kinekt can't be reached."""
        if self.lock.locked():
            return
        async with self.lock:
            revoked = self.revoked
            if not revoked:
                try:
                    status = await self.cycle()
                    if status != self.status:
                        _LOGGER.info('Kinekt home bridge: %s', status)
                    self.status = status
                except KinektAuthError:
                    revoked = True
                except KinektHTTPError as error:
                    _LOGGER.warning('Kinekt home bridge: Kinekt rejected the connection (HTTP %s).', error.status)
                except (KinektUnreachable, BridgeError):
                    if self.status != 'unreachable':
                        _LOGGER.warning('Kinekt home bridge: Kinekt is unreachable or returned an invalid response.')
                    self.status = 'unreachable'
            try:
                await self.effects_cycle(revoked=revoked)
            except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
                _LOGGER.warning('Home effects: the schedule or local recovery is unavailable.')
            if revoked and not self.revoked:
                self.revoked = True
                _LOGGER.warning('Kinekt home bridge: this connection was disconnected in Kinekt; pair it again.')
                if self.on_revoked:
                    self.on_revoked()
            return revoked

    async def drain(self):
        """Removing the integration: put every device back the way it was."""
        async with self.lock:
            try:
                return await self.effects_cycle(drain=True)
            except (HomeAssistantError, BridgeError, ValueError, KeyError, TypeError):
                return False
