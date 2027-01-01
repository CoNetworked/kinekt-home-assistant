"""Kinekt inside a real Home Assistant core, against a fake Kinekt (synthetic only).

Run: scripts/test-home-assistant.sh
"""
import datetime
import json
import re

import aiohttp
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import asyncio
import pytest

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.kinekt import logic
from custom_components.kinekt.const import CONF_ALLOW_LOCKS, CONF_API_URL, CONF_CODE_SLOTS, CONF_CREDENTIAL, DOMAIN
import zoneinfo
from unittest.mock import AsyncMock, patch

API = 'https://kinekt.test'
CODE = 'a' * 64
NEW_CODE = 'b' * 64
BINDING = '7d2b8f3c-0000-4000-8000-000000000001'


def iso(delta):
    return (datetime.datetime.now(datetime.timezone.utc) + delta).isoformat().replace('+00:00', 'Z')


def kinekt(mock, config=None, effects=None, status=200, exc=None, wait=None):
    """The fake Kinekt's answers; later calls replace earlier ones. `wait`: what /wait answers; without it, a
    Kinekt from before /wait (404), so the plugin checks in every 30 seconds as 1.1.0 did."""
    mock.clear_requests()
    if exc:
        for path in ('config', 'effects', 'wait'):
            mock.get(f'{API}/v1/home-bridge/{path}', exc=exc)
        for path in ('report', 'catalog', 'effects/report'):
            mock.post(f'{API}/v1/home-bridge/{path}', exc=exc)
        return
    mock.get(f'{API}/v1/home-bridge/config', status=status, json=config or {'entityIds': ['sun.sun', 'sensor.kitchen']})
    mock.get(f'{API}/v1/home-bridge/effects', status=status, json={'effects': effects or []})
    if wait is not None:
        mock.get(f'{API}/v1/home-bridge/wait', status=status, json=wait)
    else:
        mock.get(f'{API}/v1/home-bridge/wait', status=404 if status == 200 else status, json={})
    for path in ('report', 'catalog', 'effects/report', 'lights/report', 'lights/missed', 'locks/report', 'locks/codes/report', 'locks/windows/report', 'tvs/report'):
        mock.post(f'{API}/v1/home-bridge/{path}', status=status, json={'ok': True})


def sent(mock, path):
    return [call[2] for call in mock.mock_calls if call[0] == 'POST' and str(call[1]).endswith(path)]


def light_service(hass, light):
    """A real light service in this Home Assistant that changes the state it reports."""
    calls = []

    async def handle(call):
        calls.append(call.service)
        hass.states.async_set(light, 'on' if call.service == 'turn_on' else 'off', {'friendly_name': 'Porch light'})
    hass.services.async_register('light', 'turn_on', handle)
    hass.services.async_register('light', 'turn_off', handle)
    return calls


async def setup(hass, mock):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_API_URL: API, CONF_CREDENTIAL: CODE}, unique_id='synthetic')
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_pastes_the_code_and_checks_it(hass: HomeAssistant, aioclient_mock):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={'source': config_entries.SOURCE_USER})
    assert result['type'] is FlowResultType.FORM
    # A partial code and a non-HTTPS server are caught before anything is sent.
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {CONF_CREDENTIAL: 'abc', CONF_API_URL: API})
    assert result['errors'] == {CONF_CREDENTIAL: 'bad_code'}
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {CONF_CREDENTIAL: CODE, CONF_API_URL: 'http://kinekt.test/path'})
    assert result['errors'] == {CONF_API_URL: 'bad_server'}
    assert aioclient_mock.call_count == 0
    kinekt(aioclient_mock, status=401)
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {CONF_CREDENTIAL: CODE, CONF_API_URL: API})
    assert result['errors'] == {'base': 'invalid_code'}
    kinekt(aioclient_mock, exc=aiohttp.ClientError())
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {CONF_CREDENTIAL: CODE, CONF_API_URL: API})
    assert result['errors'] == {'base': 'cannot_connect'}
    kinekt(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(result['flow_id'], {CONF_CREDENTIAL: ' ' + CODE.upper() + ' ', CONF_API_URL: API + '/'})
    assert result['type'] is FlowResultType.CREATE_ENTRY
    assert result['data'] == {CONF_API_URL: API, CONF_CREDENTIAL: CODE}
    assert aioclient_mock.mock_calls[-1][3]['Authorization'] == 'Bearer ' + CODE
    # The same pairing twice is refused.
    await hass.async_block_till_done()
    again = await hass.config_entries.flow.async_init(DOMAIN, context={'source': config_entries.SOURCE_USER})
    again = await hass.config_entries.flow.async_configure(again['flow_id'], {CONF_CREDENTIAL: CODE, CONF_API_URL: API})
    assert again['type'] is FlowResultType.ABORT and again['reason'] == 'already_configured'


async def test_reports_only_selected_states_and_units(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon', {'latitude': 39.7, 'friendly_name': 'Sun'})
    hass.states.async_set('sensor.kitchen', '21', {'unit_of_measurement': '°C', 'friendly_name': 'Kitchen'})
    hass.states.async_set('person.alex', 'home', {'latitude': 39.7})
    kinekt(aioclient_mock)
    await setup(hass, aioclient_mock)
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert report['status'] == 'connected'
    assert report['states'] == [{'entityId': 'sun.sun', 'state': 'above_horizon', 'unit': None}, {'entityId': 'sensor.kitchen', 'state': '21', 'unit': '°C'}]
    assert 'latitude' not in json.dumps(report) and 'person' not in json.dumps(report)
    # A selected entity that's gone is reported honestly.
    hass.states.async_remove('sensor.kitchen')
    kinekt(aioclient_mock)
    await hass.config_entries.async_entries(DOMAIN)[0].runtime_data.tick()
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert report['status'] == 'entity_missing' and [s['entityId'] for s in report['states']] == ['sun.sun']


async def test_kinekt_asking_for_a_person_or_location_gets_nothing(hass: HomeAssistant, aioclient_mock):
    """Only the kinds of reading the device list offers are read or reported, whatever Kinekt's selection says."""
    hass.states.async_set('sun.sun', 'above_horizon', {'friendly_name': 'Sun'})
    hass.states.async_set('person.alex', 'home', {'latitude': 39.7})
    hass.states.async_set('device_tracker.phone', 'home', {'latitude': 39.7})
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'person.alex', 'device_tracker.phone']})
    await setup(hass, aioclient_mock)
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert report['status'] == 'entity_missing'
    assert report['states'] == [{'entityId': 'sun.sun', 'state': 'above_horizon', 'unit': None}]
    # And a change to them is never heard.
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'person.alex', 'device_tracker.phone']})
    hass.states.async_set('person.alex', 'not_home', {'latitude': 40.1})
    await hass.async_block_till_done()
    assert 'person' not in json.dumps(sent(aioclient_mock, '/v1/home-bridge/report')) and '40.1' not in json.dumps(sent(aioclient_mock, '/v1/home-bridge/report'))


async def test_device_list_has_names_and_ids_only(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('sensor.kitchen', '21')
    hass.states.async_set('light.porch', 'off', {'friendly_name': ' Porch light ', 'brightness': 3})
    hass.states.async_set('person.alex', 'home', {'friendly_name': 'Alex'})
    hass.states.async_set('camera.door', 'idle', {'friendly_name': 'Door'})
    request = {'operationId': '7d2b8f3c-0000-4000-8000-0000000000aa', 'expiresAt': iso(datetime.timedelta(minutes=10))}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun'], 'catalogRequest': request})
    await setup(hass, aioclient_mock)
    [catalog] = sent(aioclient_mock, '/v1/home-bridge/catalog')
    assert catalog['operationId'] == request['operationId'] and catalog['status'] == 'ready'
    assert catalog['entities'] == [{'entityId': 'light.porch', 'name': 'Porch light'}, {'entityId': 'sensor.kitchen', 'name': 'sensor.kitchen'}, {'entityId': 'sun.sun', 'name': 'sun.sun'}]


async def test_paired_with_nothing_shared_yet_checks_in_and_shares_the_device_list(hass: HomeAssistant, aioclient_mock):
    """1.11 (#579): paired with a name only, nothing is shared until the owner picks devices: it checks in, says it copes
    with an empty selection, and still answers Kinekt's ask for the device list."""
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('sensor.kitchen', '21', {'friendly_name': 'Kitchen'})
    request = {'operationId': '7d2b8f3c-0000-4000-8000-0000000000bb', 'expiresAt': iso(datetime.timedelta(minutes=10))}
    kinekt(aioclient_mock, config={'entityIds': [], 'catalogRequest': request})
    await setup(hass, aioclient_mock)
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert report['status'] == 'connected' and report['states'] == [] and 'empty-selection' in report['features']
    [catalog] = sent(aioclient_mock, '/v1/home-bridge/catalog')
    assert catalog['status'] == 'ready' and {'entityId': 'sensor.kitchen', 'name': 'Kitchen'} in catalog['entities']


async def test_effect_turns_on_then_restores_at_the_deadline_even_offline(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'off', {'friendly_name': 'Porch light'})
    calls = light_service(hass, 'light.porch')
    effect = {'bindingId': BINDING, 'expiresAt': iso(datetime.timedelta(hours=2)), 'actions': [{'entityId': 'light.porch', 'command': 'turn_on'}]}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, effects=[effect])
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert calls == ['turn_on'] and hass.states.get('light.porch').state == 'on'
    [applied] = sent(aioclient_mock, '/v1/home-bridge/effects/report')
    assert applied['phase'] == 'apply' and applied['status'] == 'applied' and applied['prior'] == [{'entityId': 'light.porch', 'state': 'off'}]
    # Next check-in: already on, nothing more happens.
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, effects=[effect])
    await bridge.tick()
    assert calls == ['turn_on']
    # Restarting Home Assistant doesn't flip the light; the saved ledger carries on.
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.states.get('light.porch').state == 'on'
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert calls == ['turn_on']
    # Kinekt goes offline; the deadline passes; the light goes back off anyway.
    kinekt(aioclient_mock, exc=aiohttp.ClientError())
    await entry.runtime_data.effects_cycle(now=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3))
    assert calls == ['turn_on', 'turn_off'] and hass.states.get('light.porch').state == 'off'
    # Back online: the saved restore report goes through.
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']})
    await entry.runtime_data.tick()
    [restored] = sent(aioclient_mock, '/v1/home-bridge/effects/report')
    assert restored['phase'] == 'restore' and restored['status'] == 'restored'


async def test_an_effect_on_a_light_that_was_already_on_leaves_it_on(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'on')
    calls = light_service(hass, 'light.porch')
    effect = {'bindingId': BINDING, 'expiresAt': iso(datetime.timedelta(hours=2)), 'actions': [{'entityId': 'light.porch', 'command': 'turn_off'}]}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, effects=[effect])
    entry = await setup(hass, aioclient_mock)
    assert hass.states.get('light.porch').state == 'off'
    # Cancelled in Kinekt: restored right away, to on.
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, effects=[])
    await entry.runtime_data.tick()
    assert calls == ['turn_off', 'turn_on'] and hass.states.get('light.porch').state == 'on'


async def test_only_lights_and_switches_are_ever_controlled(hass: HomeAssistant, aioclient_mock):
    # A fan reads on/off like a light, so only the allowlist stops it.
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('fan.attic', 'off')
    fan = async_mock_service(hass, 'fan', 'turn_on')
    effect = {'bindingId': BINDING, 'expiresAt': iso(datetime.timedelta(hours=2)), 'actions': [{'entityId': 'fan.attic', 'command': 'turn_on'}]}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, effects=[effect])
    entry = await setup(hass, aioclient_mock)
    assert fan == [] and entry.runtime_data.ledger['applied'] == {}


async def test_disconnected_in_kinekt_restores_then_asks_to_pair_again(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'off')
    calls = light_service(hass, 'light.porch')
    effect = {'bindingId': BINDING, 'expiresAt': iso(datetime.timedelta(hours=2)), 'actions': [{'entityId': 'light.porch', 'command': 'turn_on'}]}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, effects=[effect])
    entry = await setup(hass, aioclient_mock)
    assert hass.states.get('light.porch').state == 'on'
    kinekt(aioclient_mock, status=401)
    await entry.runtime_data.tick()
    await hass.async_block_till_done()
    assert calls == ['turn_on', 'turn_off'] and hass.states.get('light.porch').state == 'off'
    [flow] = hass.config_entries.flow.async_progress()
    assert flow['context']['source'] == config_entries.SOURCE_REAUTH
    # Revoked: it stops calling Kinekt with the old code.
    aioclient_mock.clear_requests()
    kinekt(aioclient_mock, status=401)
    await entry.runtime_data.tick()
    assert aioclient_mock.call_count == 0
    # Paste the new code: the entry reloads with it.
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']})
    result = await hass.config_entries.flow.async_configure(flow['flow_id'], {CONF_CREDENTIAL: NEW_CODE})
    assert result['type'] is FlowResultType.ABORT and result['reason'] == 'reauth_successful'
    await hass.async_block_till_done()
    assert entry.data[CONF_CREDENTIAL] == NEW_CODE
    assert aioclient_mock.mock_calls[-1][3]['Authorization'] == 'Bearer ' + NEW_CODE


async def test_removing_the_integration_puts_devices_back(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'off')
    calls = light_service(hass, 'light.porch')
    effect = {'bindingId': BINDING, 'expiresAt': iso(datetime.timedelta(hours=2)), 'actions': [{'entityId': 'light.porch', 'command': 'turn_on'}]}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, effects=[effect])
    entry = await setup(hass, aioclient_mock)
    assert hass.states.get('light.porch').state == 'on'
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert calls == ['turn_on', 'turn_off'] and hass.states.get('light.porch').state == 'off'


async def test_redirects_are_not_followed(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    aioclient_mock.get(f'{API}/v1/home-bridge/config', status=302, headers={'Location': 'https://elsewhere.test/'})
    aioclient_mock.get(f'{API}/v1/home-bridge/effects', status=302, headers={'Location': 'https://elsewhere.test/'})
    aioclient_mock.get(f'{API}/v1/home-bridge/wait', status=302, headers={'Location': 'https://elsewhere.test/'})
    entry = await setup(hass, aioclient_mock)
    assert entry.runtime_data.status is None
    assert all('elsewhere' not in str(call[1]) for call in aioclient_mock.mock_calls)
    assert all(call[0] == 'GET' for call in aioclient_mock.mock_calls), 'no report without a selection'


async def until(check, seconds=3):
    """The bridge works in the background: wait for it, briefly."""
    for _ in range(int(seconds / 0.05)):
        if check():
            return True
        await asyncio.sleep(0.05)
    return check()


async def test_waits_on_kinekt_and_applies_what_changed(hass: HomeAssistant, aioclient_mock):
    """Kinekt's news (here a mute switching a light on) arrives on the waiting request, not a 30-second poll."""
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'off', {'friendly_name': 'Porch light'})
    calls = light_service(hass, 'light.porch')
    effect = {'bindingId': BINDING, 'expiresAt': iso(datetime.timedelta(hours=2)), 'actions': [{'entityId': 'light.porch', 'command': 'turn_on'}]}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [effect], 'checkInSeconds': 600})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: calls == ['turn_on'])
    assert bridge.etag == 'e1' and not bridge.legacy
    waits = [str(call[1]) for call in aioclient_mock.mock_calls if '/wait' in str(call[1])]
    assert waits and 'wait=90' in waits[0] and 'max=40' in waits[0]
    assert await until(lambda: sent(aioclient_mock, '/v1/home-bridge/effects/report'))
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert report['heartbeatSeconds'] == 600, 'it tells Kinekt it checks in every 10 minutes'


async def test_a_change_is_reported_when_home_assistant_sees_it(hass: HomeAssistant, aioclient_mock):
    """A shared device changing goes out within seconds; nothing else does."""
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('sensor.kitchen', '21', {'unit_of_measurement': '°C'})
    hass.states.async_set('sensor.garage', '9')
    answer = {'etag': 'e1', 'config': {'entityIds': ['sun.sun', 'sensor.kitchen']}, 'effects': [], 'checkInSeconds': 600}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'sensor.kitchen']}, wait=answer)
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'sensor.kitchen']}, wait=answer)
    # A device nobody shared changes: nothing goes to Kinekt.
    hass.states.async_set('sensor.garage', '10')
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=3))
    await hass.async_block_till_done()
    assert sent(aioclient_mock, '/v1/home-bridge/report') == []
    # Two changes to shared devices within two seconds: one report, with both.
    hass.states.async_set('sensor.kitchen', '22', {'unit_of_measurement': '°C'})
    hass.states.async_set('sun.sun', 'below_horizon')
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=3))
    await hass.async_block_till_done()
    assert await until(lambda: sent(aioclient_mock, '/v1/home-bridge/report'))
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert report['states'] == [{'entityId': 'sun.sun', 'state': 'below_horizon', 'unit': None}, {'entityId': 'sensor.kitchen', 'state': '22', 'unit': '°C'}]
    assert report['heartbeatSeconds'] == 600


@pytest.fixture(autouse=True)
def quick_not_found(monkeypatch):
    """1.3.1's waits between "not found" answers, made short for the tests."""
    from custom_components.kinekt import const
    monkeypatch.setattr(const, 'NOT_FOUND_RETRY_SECONDS', 0.05)


async def test_an_older_kinekt_gets_the_30_second_check_ins(hass: HomeAssistant, aioclient_mock):
    """A Kinekt without /wait (404, three times): the plugin checks in every 30 seconds, as 1.1.0 did, and doesn't
    watch states."""
    hass.states.async_set('sun.sun', 'above_horizon')
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.legacy)
    assert bridge.unwatch is None
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']})
    await bridge.tick()
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert 'heartbeatSeconds' not in report


COMMAND = '7d2b8f3c-0000-4000-8000-0000000000c1'
ROUTINE = '7d2b8f3c-0000-4000-8000-0000000000d1'


def lights(commands=(), routines=(), timezone='America/Denver'):
    return {'timezone': timezone, 'commands': list(commands), 'routines': list(routines)}


async def keep_schedule(bridge, routine):
    """Kinekt's schedule, saved without the real clock running it: a 20:30 one failed its test at 8:32 PM."""
    with patch.object(bridge, 'run_routines', AsyncMock()):
        await bridge.take_lights(logic.validate_lights(lights(routines=[routine])))


async def test_a_light_turned_off_now_from_kinekt(hass: HomeAssistant, aioclient_mock):
    """TK, Nov 18: "I forgot to turn the basement off. Turn that light off now." Once, and Kinekt hears how it went."""
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'on', {'friendly_name': 'Porch light'})
    calls = light_service(hass, 'light.porch')
    off = {'id': COMMAND, 'entityId': 'light.porch', 'command': 'turn_off', 'expiresAt': iso(datetime.timedelta(minutes=2))}
    answer = {'etag': 'e1', 'config': {'entityIds': ['sun.sun', 'light.porch']}, 'effects': [], 'lights': lights([off]), 'checkInSeconds': 600}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'light.porch']}, wait=answer)
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: calls == ['turn_off'])
    assert hass.states.get('light.porch').state == 'off'
    assert await until(lambda: sent(aioclient_mock, '/v1/home-bridge/lights/report'))
    assert sent(aioclient_mock, '/v1/home-bridge/lights/report')[0] == {'commandId': COMMAND, 'status': 'done'}
    assert sent(aioclient_mock, '/v1/home-bridge/report')[0]['features'] == ['lights', 'tvs', 'app-links', 'show-links', 'android-tv', 'tv-text', 'reconnect', 'empty-selection', 'cameras', 'auto-off', 'fans']
    # The same request again (Kinekt hasn't heard yet): it doesn't run twice.
    await bridge.take_lights(logic.validate_lights(lights([off])))
    assert calls == ['turn_off']
    # An old request (the add-on was away): never.
    stale = dict(off, id='7d2b8f3c-0000-4000-8000-0000000000c2', command='turn_on', expiresAt=iso(datetime.timedelta(seconds=-1)))
    await bridge.take_lights(logic.validate_lights(lights([stale])))
    assert calls == ['turn_off']


async def test_a_plug_that_dropped_off_gets_its_tap_when_it_is_back(hass: HomeAssistant, aioclient_mock):
    """TK, Dec 19 (#655): Tapo plug 1 dropped off Matter for two minutes and "on" was lost. Now it's tried again once
    Home Assistant has it back, Kinekt hears "done" then; a tap that never gets through is "failed" when it expires."""
    from homeassistant.exceptions import HomeAssistantError
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('switch.tree_plug', 'off')
    calls, down = [], {'now': True}

    async def handle(call):
        calls.append(call.service)
        if down['now']:
            raise HomeAssistantError('peer-ack-missing')
        hass.states.async_set('switch.tree_plug', 'on' if call.service == 'turn_on' else 'off')
    hass.services.async_register('switch', 'turn_on', handle)
    hass.services.async_register('switch', 'turn_off', handle)
    on = {'id': COMMAND, 'entityId': 'switch.tree_plug', 'command': 'turn_on', 'expiresAt': iso(datetime.timedelta(minutes=5))}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [], 'checkInSeconds': 600})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    bridge.revoked = True
    await bridge.take_lights(logic.validate_lights(lights([on])))
    assert calls == ['turn_on']
    assert not sent(aioclient_mock, '/v1/home-bridge/lights/report'), 'not failed yet'
    now = datetime.datetime.now(datetime.timezone.utc)
    await bridge.retry_lights(now + datetime.timedelta(seconds=5))
    assert calls == ['turn_on'], 'not again at once'
    hass.states.async_set('switch.tree_plug', 'unavailable')
    await bridge.retry_lights(now + datetime.timedelta(seconds=40))
    assert calls == ['turn_on'], 'not while Home Assistant has lost it'
    hass.states.async_set('switch.tree_plug', 'off')
    down['now'] = False
    await bridge.retry_lights(now + datetime.timedelta(seconds=70))
    assert calls == ['turn_on', 'turn_on'] and hass.states.get('switch.tree_plug').state == 'on'
    assert sent(aioclient_mock, '/v1/home-bridge/lights/report')[-1] == {'commandId': COMMAND, 'status': 'done'}
    assert bridge.ledger['lightRetries'] == []
    # One that never gets through: "failed" once it expires, and not tried after.
    down['now'] = True
    off = dict(on, id='7d2b8f3c-0000-4000-8000-0000000000c3', command='turn_off')
    await bridge.take_lights(logic.validate_lights(lights([off])))
    await bridge.retry_lights(now + datetime.timedelta(minutes=6))
    assert sent(aioclient_mock, '/v1/home-bridge/lights/report')[-1] == {'commandId': off['id'], 'status': 'failed'}
    assert bridge.ledger['lightRetries'] == [] and calls == ['turn_on', 'turn_on', 'turn_off']
    # A newer tap wins: the older one is said failed and isn't tried again.
    first = dict(on, id='7d2b8f3c-0000-4000-8000-0000000000c4')
    await bridge.take_lights(logic.validate_lights(lights([first])))
    down['now'] = False
    second = dict(on, id='7d2b8f3c-0000-4000-8000-0000000000c5', command='turn_off')
    await bridge.take_lights(logic.validate_lights(lights([second])))
    reports = sent(aioclient_mock, '/v1/home-bridge/lights/report')
    assert {'commandId': first['id'], 'status': 'failed'} in reports and reports[-1] == {'commandId': second['id'], 'status': 'done'}
    assert bridge.ledger['lightRetries'] == []


async def test_a_schedule_tries_again_for_its_ten_minutes(hass: HomeAssistant, aioclient_mock):
    """The tree lights on at sunset with the plug off Matter for a few minutes: on when it's back, within 10 minutes."""
    from homeassistant.exceptions import HomeAssistantError
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('switch.tree_plug', 'off')
    calls, down = [], {'now': True}

    async def handle(call):
        calls.append(call.service)
        if down['now']:
            raise HomeAssistantError('peer-ack-missing')
        hass.states.async_set('switch.tree_plug', 'on')
    hass.services.async_register('switch', 'turn_on', handle)
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [], 'checkInSeconds': 600})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    bridge.revoked = True
    routine = {'id': ROUTINE, 'entityIds': ['switch.tree_plug'], 'command': 'turn_on', 'at': {'kind': 'time', 'time': '17:00'}, 'days': [1, 2, 3, 4, 5, 6, 7]}
    await keep_schedule(bridge, routine)
    at = datetime.datetime(2026, 12, 19, 17, 0, 30, tzinfo=zoneinfo.ZoneInfo('America/Denver'))
    await bridge.run_routines(at)
    assert calls == ['turn_on'] and len(bridge.ledger['lightRetries']) == 1
    down['now'] = False
    await bridge.retry_lights(at + datetime.timedelta(minutes=3))
    assert calls == ['turn_on', 'turn_on'] and hass.states.get('switch.tree_plug').state == 'on'
    assert bridge.ledger['lightRetries'] == []


async def feeder_plug(hass, aioclient_mock, takes, changes):
    """Plug 3 runs a cat feeder: off at 4:30 AM. `takes`: Home Assistant accepts the call; `changes`: the plug obeys."""
    from homeassistant.exceptions import HomeAssistantError
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('switch.feeder_plug', 'on')
    calls = []

    async def handle(call):
        calls.append(call.service)
        if not takes['now']:
            raise HomeAssistantError('peer-ack-missing')
        if changes['now']:
            hass.states.async_set('switch.feeder_plug', 'off')
    hass.services.async_register('switch', 'turn_off', handle)
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [], 'checkInSeconds': 600})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    bridge.revoked = True
    routine = {'id': ROUTINE, 'entityIds': ['switch.feeder_plug'], 'command': 'turn_off', 'at': {'kind': 'time', 'time': '04:30'}, 'days': [1, 2, 3, 4, 5, 6, 7]}
    await keep_schedule(bridge, routine)
    return bridge, calls, datetime.datetime(2026, 12, 21, 4, 30, 20, tzinfo=zoneinfo.ZoneInfo('America/Denver'))


async def test_a_schedule_that_never_happens_is_told_to_kinekt(hass: HomeAssistant, aioclient_mock):
    """TK, Dec 21 (#666): "Plug 3 didn't turn off." The plug is off Matter for the schedule's whole 10 minutes: Kinekt
    hears which schedule, which device and when, once; nothing is tried after."""
    takes = {'now': False}
    bridge, calls, at = await feeder_plug(hass, aioclient_mock, takes, {'now': True})
    await bridge.run_routines(at)
    hass.states.async_set('switch.feeder_plug', 'unavailable')
    await bridge.retry_lights(at + datetime.timedelta(minutes=4))
    assert not sent(aioclient_mock, '/v1/home-bridge/lights/missed'), 'not missed yet'
    hass.states.async_set('switch.feeder_plug', 'on')
    await bridge.retry_lights(at + datetime.timedelta(minutes=11))
    assert sent(aioclient_mock, '/v1/home-bridge/lights/missed') == [{'routineId': ROUTINE, 'entityId': 'switch.feeder_plug', 'command': 'turn_off', 'at': at.isoformat()}]
    assert bridge.ledger['lightRetries'] == [] and bridge.ledger['lightMisses'] == []
    tried = len(calls)
    await bridge.retry_lights(at + datetime.timedelta(minutes=12))
    assert len(calls) == tried and len(sent(aioclient_mock, '/v1/home-bridge/lights/missed')) == 1


async def test_a_schedule_home_assistant_took_but_the_plug_ignored_is_checked(hass: HomeAssistant, aioclient_mock):
    """Home Assistant says done, the plug stays on: a minute later it's tried again; still on at the end is a miss.
    The plug obeying the second time is not."""
    changes = {'now': False}
    bridge, calls, at = await feeder_plug(hass, aioclient_mock, {'now': True}, changes)
    await bridge.run_routines(at)
    assert calls == ['turn_off'] and len(bridge.ledger['lightRetries']) == 1
    await bridge.retry_lights(at + datetime.timedelta(seconds=30))
    assert calls == ['turn_off'], 'checked after a minute, not before'
    await bridge.retry_lights(at + datetime.timedelta(seconds=65))
    assert calls == ['turn_off', 'turn_off']
    await bridge.retry_lights(at + datetime.timedelta(minutes=11))
    assert len(sent(aioclient_mock, '/v1/home-bridge/lights/missed')) == 1
    # The next day it obeys on the second try: no miss.
    hass.states.async_set('switch.feeder_plug', 'on')
    bridge.ledger['routineRuns'] = {}
    nxt = at + datetime.timedelta(days=1)
    await bridge.run_routines(nxt)
    changes['now'] = True
    await bridge.retry_lights(nxt + datetime.timedelta(seconds=65))
    assert hass.states.get('switch.feeder_plug').state == 'off' and bridge.ledger['lightRetries'] == []
    await bridge.retry_lights(nxt + datetime.timedelta(minutes=11))
    assert len(sent(aioclient_mock, '/v1/home-bridge/lights/missed')) == 1


async def test_a_hand_after_the_schedule_wins(hass: HomeAssistant, aioclient_mock):
    """Home Assistant took the off; before the check someone turns the plug on by hand: left on, no miss."""
    bridge, calls, at = await feeder_plug(hass, aioclient_mock, {'now': True}, {'now': False})
    await bridge.run_routines(at)
    await asyncio.sleep(0.01)
    hass.states.async_set('switch.feeder_plug', 'off')
    hass.states.async_set('switch.feeder_plug', 'on')
    await bridge.retry_lights(at + datetime.timedelta(seconds=65))
    assert calls == ['turn_off'] and bridge.ledger['lightRetries'] == []
    await bridge.retry_lights(at + datetime.timedelta(minutes=11))
    assert not sent(aioclient_mock, '/v1/home-bridge/lights/missed')


async def test_a_kinekt_without_misses_drops_them(hass: HomeAssistant, aioclient_mock):
    """A Kinekt from before 1.13 answers 404: the miss isn't kept for ever."""
    bridge, calls, at = await feeder_plug(hass, aioclient_mock, {'now': False}, {'now': True})
    aioclient_mock.post(f'{API}/v1/home-bridge/lights/missed', status=404, json={})
    await bridge.run_routines(at)
    await bridge.retry_lights(at + datetime.timedelta(minutes=11))
    assert bridge.ledger['lightMisses'] == []


async def test_a_schedule_runs_once_at_its_time_and_a_trip_wins(hass: HomeAssistant, aioclient_mock):
    """Kitchen off at 8:30 PM every day: once that evening, not again; a light a trip is holding is left alone."""
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'on', {'friendly_name': 'Porch light'})
    calls = light_service(hass, 'light.porch')
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [], 'checkInSeconds': 600})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    bridge.revoked = True  # quiet the waiting loop; schedules run from the ledger regardless
    routine = {'id': ROUTINE, 'entityIds': ['light.porch'], 'command': 'turn_off', 'at': {'kind': 'time', 'time': '20:30'}, 'days': [1, 2, 3, 4, 5, 6, 7]}
    await keep_schedule(bridge, routine)
    zone = zoneinfo.ZoneInfo('America/Denver')
    before = datetime.datetime(2026, 11, 18, 20, 29, tzinfo=zone)
    await bridge.run_routines(before)
    assert calls == []
    await bridge.run_routines(before + datetime.timedelta(minutes=2))
    assert calls == ['turn_off']
    await bridge.run_routines(before + datetime.timedelta(minutes=5))
    assert calls == ['turn_off'], 'once a day'
    # Saved: after a restart, it remembers it ran and still has the schedule with no connection.
    assert bridge.ledger['lights']['routines'][0]['id'] == ROUTINE
    # The next evening a trip holds the porch light: the schedule leaves it be.
    bridge.ledger['applied'] = {BINDING: {'expiresAt': iso(datetime.timedelta(days=3)), 'prior': [{'entityId': 'light.porch', 'state': 'on'}], 'restored': False}}
    hass.states.async_set('light.porch', 'on')
    await bridge.run_routines(before + datetime.timedelta(days=1, minutes=2))
    assert calls == ['turn_off']
    # Ten minutes late is the most: Home Assistant back at 9 PM doesn't turn it off then.
    bridge.ledger['applied'] = {}
    await bridge.run_routines(before + datetime.timedelta(days=2, minutes=31))
    assert calls == ['turn_off']


async def test_a_schedule_at_sunset_uses_home_assistants_sunset(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.porch', 'off', {'friendly_name': 'Porch light'})
    calls = light_service(hass, 'light.porch')
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [], 'checkInSeconds': 600})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    bridge.revoked = True
    sunset = datetime.datetime(2026, 11, 18, 23, 40, tzinfo=datetime.timezone.utc)
    bridge.sun = lambda kind, day: sunset if kind == 'sunset' else None
    routine = {'id': ROUTINE, 'entityIds': ['light.porch'], 'command': 'turn_on', 'at': {'kind': 'sunset', 'offsetMinutes': 30}, 'days': [3]}
    await keep_schedule(bridge, routine)
    await bridge.run_routines(sunset + datetime.timedelta(minutes=29))
    assert calls == []
    await bridge.run_routines(sunset + datetime.timedelta(minutes=31))
    assert calls == ['turn_on']


def test_kinekt_light_settings_are_checked():
    """Only lights and switches, real IDs and times; anything else is refused whole."""
    good = lights([{'id': COMMAND, 'entityId': 'light.porch', 'command': 'turn_on', 'expiresAt': iso(datetime.timedelta(minutes=2))}],
                  [{'id': ROUTINE, 'entityIds': ['switch.coffee'], 'command': 'turn_off', 'at': {'kind': 'sunrise', 'offsetMinutes': -30}, 'days': [1]}])
    assert logic.validate_lights(good)['routines'][0]['at'] == {'kind': 'sunrise', 'offsetMinutes': -30}
    assert logic.validate_lights(None) == {'timezone': None, 'commands': [], 'routines': [], 'autoOffs': []}
    assert logic.validate_lights(good)['autoOffs'] == [], 'a Kinekt before auto-off'
    for bad in (
        lights([{'id': COMMAND, 'entityId': 'lock.front_door', 'command': 'turn_off', 'expiresAt': iso(datetime.timedelta(minutes=2))}]),
        lights(routines=[{'id': ROUTINE, 'entityIds': ['light.porch'], 'command': 'toggle', 'at': {'kind': 'time', 'time': '20:30'}, 'days': [1]}]),
        lights(routines=[{'id': ROUTINE, 'entityIds': ['light.porch'], 'command': 'turn_on', 'at': {'kind': 'time', 'time': '25:00'}, 'days': [1]}]),
        lights(routines=[{'id': ROUTINE, 'entityIds': ['light.porch'], 'command': 'turn_on', 'at': {'kind': 'time', 'time': '20:00'}, 'days': [8]}]),
        lights(timezone='Mars/Olympus'),
    ):
        try:
            logic.validate_lights(bad)
        except logic.BridgeError:
            continue
        raise AssertionError(f'accepted {bad}')


# 1.15: lights that turn themselves off (#761; TK, Dec 27: "if the garage light is on for more than 15 minutes after 10 pm").
AUTO_OFF = '7d2b8f3c-0000-4000-8000-0000000000f1'
DENVER = zoneinfo.ZoneInfo('America/Denver')


def auto_off(**changes):
    return {'id': AUTO_OFF, 'entityIds': ['light.garage'], 'minutes': 15, 'window': {'from': '22:00', 'until': '05:00', 'days': [1, 2, 3, 4, 5, 6, 7]},
            'holdUntil': None, 'countsFrom': '2026-12-01T00:00:00.000Z', **changes}


def goes_off(rule, on_since, now, state='on', held=()):
    """When the garage light goes off, in Denver ("22:15"), or None: stays on."""
    rules = logic.validate_lights({**lights(), 'autoOffs': [rule]})['autoOffs']
    out = logic.auto_offs(rules, {'light.garage': (state, on_since)}, now, 'America/Denver', set(held))
    return out[0]['offAt'].astimezone(DENVER).strftime('%H:%M') if out else None


def test_when_a_light_left_on_goes_off():
    def at(hour, minute=0, day=28):
        return datetime.datetime(2026, 12, day, hour, minute, tzinfo=DENVER).astimezone(datetime.timezone.utc)
    rule = auto_off()
    assert goes_off(rule, at(18), at(21, 59)) is None, 'before the hours, it stays on'
    assert goes_off(rule, at(18), at(22)) == '22:15', 'on since 6 PM: 15 minutes from 10 PM'
    assert goes_off(rule, at(23, 30), at(23, 31)) == '23:45', 'turned on at 11:30'
    assert goes_off(rule, at(1, 10, 29), at(1, 11, 29)) == '01:25', 'after midnight, still last night'
    assert goes_off(rule, at(18), at(22), state='off') is None and goes_off(rule, at(18), at(22), state='unavailable') is None
    assert goes_off(rule, at(18), at(22), held=['light.garage']) is None, 'a trip holds it'
    assert goes_off(rule, at(4, 50, 29), at(4, 51, 29)) is None, 'the hours end first'
    # Made at 11 PM with the light on since 6: its 15 minutes start then, not off at once.
    assert goes_off(auto_off(countsFrom=at(23).isoformat()), at(18), at(23, 1)) == '23:15'
    # Keep on tonight: until 5 AM, so not tonight; tomorrow night as before.
    kept = auto_off(holdUntil=at(5, 0, 29).isoformat())
    assert goes_off(kept, at(18), at(22, 5)) is None and goes_off(kept, at(18, 0, 29), at(22, 5, 29)) == '22:15'
    # Monday nights only (Dec 28 is a Monday): 1 AM Tuesday is Monday night, 11 PM Tuesday isn't.
    monday = auto_off(window={'from': '22:00', 'until': '05:00', 'days': [1]})
    assert goes_off(monday, at(18), at(1, 0, 29)) == '22:15' and goes_off(monday, at(18), at(23, 0, 29)) is None
    # Any time: from when it came on; kept on for 3 hours, off when they end.
    always = auto_off(window=None, minutes=120)
    assert goes_off(always, at(9), at(9, 30)) == '11:00'
    assert goes_off({**always, 'holdUntil': at(13, 50).isoformat()}, at(9), at(10, 50)) == '13:50'
    # The night the clocks go back (Nov 1, 2026): 15 real minutes, in the hour that comes twice.
    fall = datetime.datetime(2026, 11, 1, 7, 50, tzinfo=datetime.timezone.utc)
    rules = logic.validate_lights({**lights(), 'autoOffs': [auto_off(countsFrom='2026-10-01T00:00:00Z')]})['autoOffs']
    assert logic.auto_offs(rules, {'light.garage': ('on', fall)}, fall, 'America/Denver', set())[0]['offAt'] == fall + datetime.timedelta(minutes=15)
    # Two rules for one light: the earlier.
    both = logic.validate_lights({**lights(), 'autoOffs': [auto_off(minutes=60), auto_off(id=ROUTINE)]})['autoOffs']
    assert [o['autoOffId'] for o in logic.auto_offs(both, {'light.garage': ('on', at(18))}, at(22), 'America/Denver', set())] == [ROUTINE]


def test_auto_off_settings_are_checked():
    for bad in (auto_off(entityIds=['lock.garage']), auto_off(entityIds=[]), auto_off(minutes=1), auto_off(minutes='15'), auto_off(minutes=True), auto_off(id='x'), auto_off(countsFrom=None),
                auto_off(countsFrom='soon'), auto_off(holdUntil='later'), auto_off(window='night'), auto_off(window={'from': '22:00', 'until': '22:00', 'days': [1]}),
                auto_off(window={'from': '22:00', 'until': '5', 'days': [1]}), auto_off(window={'from': '22:00', 'until': '05:00', 'days': [0]})):
        try:
            logic.validate_lights({**lights(), 'autoOffs': [bad]})
        except logic.BridgeError:
            continue
        raise AssertionError(f'accepted {bad}')


async def garage(hass, aioclient_mock, changes):
    """The garage light, on now, with an any-time 15-minute rule. `changes['now']`: whether it obeys."""
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('light.garage', 'on')
    calls = []

    async def handle(call):
        calls.append(call.service)
        if changes['now']:
            hass.states.async_set('light.garage', 'on' if call.service == 'turn_on' else 'off')
    hass.services.async_register('light', 'turn_off', handle)
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [], 'checkInSeconds': 600})
    entry = await setup(hass, aioclient_mock)
    for path in ('auto-off', 'missed'):
        aioclient_mock.post(f'{API}/v1/home-bridge/lights/{path}', json={'ok': True})
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    bridge.revoked = True
    await bridge.take_lights(logic.validate_lights({**lights(), 'autoOffs': [auto_off(window=None)]}))
    return bridge, calls, hass.states.get('light.garage').last_changed


async def test_a_light_left_on_turns_itself_off(hass: HomeAssistant, aioclient_mock):
    """Kinekt hears once, 5 minutes before; it goes off at its time; on again by hand starts its minutes over."""
    minute = datetime.timedelta(minutes=1)
    bridge, calls, on = await garage(hass, aioclient_mock, {'now': True})
    await bridge.run_auto_offs(on + 9 * minute)
    assert calls == [] and not bridge.ledger.get('autoOffReports')
    await bridge.run_auto_offs(on + 10 * minute)
    await bridge.run_auto_offs(on + 11 * minute)
    assert calls == [] and [r['offAt'] for r in bridge.ledger['autoOffReports']] == [(on + 15 * minute).isoformat()]
    await bridge.flush_auto_off_reports()
    assert sent(aioclient_mock, '/v1/home-bridge/lights/auto-off') == [{'autoOffId': AUTO_OFF, 'entityId': 'light.garage', 'offAt': (on + 15 * minute).isoformat()}]
    assert bridge.ledger['autoOffReports'] == []
    await bridge.run_auto_offs(on + 15 * minute)
    assert calls == ['turn_off'] and hass.states.get('light.garage').state == 'off'
    await bridge.run_auto_offs(on + 16 * minute)
    assert calls == ['turn_off'] and bridge.ledger['autoOff'] == {}
    # On again by hand: 15 minutes from then, not off at once.
    hass.states.async_set('light.garage', 'on')
    again = hass.states.get('light.garage').last_changed
    await bridge.run_auto_offs(again + 14 * minute)
    assert calls == ['turn_off']
    await bridge.run_auto_offs(again + 15 * minute)
    assert calls == ['turn_off', 'turn_off']


async def test_a_light_that_wont_go_off_is_tried_for_ten_minutes_then_told(hass: HomeAssistant, aioclient_mock):
    minute = datetime.timedelta(minutes=1)
    bridge, calls, on = await garage(hass, aioclient_mock, {'now': False})
    off = on + 15 * minute
    await bridge.run_auto_offs(off)
    await bridge.run_auto_offs(off + minute / 2)
    assert len(calls) == 1, 'a minute between tries'
    for i in range(1, 14):
        await bridge.run_auto_offs(off + i * minute)
    assert len(calls) == 10 and bridge.ledger['autoOff']['light.garage']['gaveUp']
    await bridge.flush_light_misses()
    assert sent(aioclient_mock, '/v1/home-bridge/lights/missed') == [{'autoOffId': AUTO_OFF, 'entityId': 'light.garage', 'command': 'turn_off', 'at': off.isoformat()}]


async def test_auto_off_runs_on_the_half_minute_check_with_no_connection(hass: HomeAssistant, aioclient_mock):
    """The 30-second check runs it from what's saved; a report for a time gone by, or for an older Kinekt, is dropped."""
    bridge, calls, on = await garage(hass, aioclient_mock, {'now': True})
    old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=20)).isoformat()
    bridge.ledger['lights']['autoOffs'][0]['minutes'] = 0  # due now
    bridge.ledger['autoOffReports'] = [{'autoOffId': AUTO_OFF, 'entityId': 'light.garage', 'offAt': old}]
    bridge.revoked, bridge.status = False, 'unreachable'
    await bridge.local_tick()
    assert calls == ['turn_off'] and len(bridge.ledger['autoOffReports']) == 1, 'nothing sent while Kinekt is away'
    await bridge.flush_auto_off_reports()
    assert bridge.ledger['autoOffReports'] == [] and not sent(aioclient_mock, '/v1/home-bridge/lights/auto-off')
    bridge.revoked = True


async def test_a_kinekt_restarting_is_not_an_older_kinekt(hass: HomeAssistant, aioclient_mock, monkeypatch):
    """1.3.1 (TK, Nov 19: after a Kinekt deploy the Lights card said "update to 1.3"): one "not found" while Kinekt
    restarts doesn't switch to the 30-second check-ins; and from those, the waiting request is tried again, so lights
    come back by themselves."""
    from custom_components.kinekt import bridge as bridge_module, const
    monkeypatch.setattr(const, 'RETRY_WAIT_SECONDS', 0.2)
    monkeypatch.setattr(bridge_module, 'INTERVAL_SECONDS', 0.05)
    hass.states.async_set('sun.sun', 'above_horizon')
    # A Kinekt that answers "not found" for now (restarting, or old): after three, the 30-second check-ins.
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.legacy)
    # Kinekt is back: within the retry, the waiting request works again and the report says lights.
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun']}, wait={'etag': 'e1', 'config': {'entityIds': ['sun.sun']}, 'effects': [], 'checkInSeconds': 600})
    assert await until(lambda: not bridge.legacy and bridge.unwatch is not None, seconds=5)
    await bridge.check_in(fetch=False)
    reports = sent(aioclient_mock, '/v1/home-bridge/report')
    assert reports and reports[-1].get('features') == ['lights', 'tvs', 'app-links', 'show-links', 'android-tv', 'tv-text', 'reconnect', 'empty-selection', 'cameras', 'auto-off', 'fans']



# 1.4: locks (#425). Off until the family turns on "Let Kinekt lock and unlock" in the options.
LOCK_COMMAND = '7d2b8f3c-0000-4000-8000-0000000000e1'


def lock_service(hass, lock):
    """A real lock service in this Home Assistant that changes the state it reports."""
    calls = []

    async def handle(call):
        calls.append(call.service)
        hass.states.async_set(lock, 'locked' if call.service == 'lock' else 'unlocked', {'friendly_name': 'Garage door'})
    hass.services.async_register('lock', 'lock', handle)
    hass.services.async_register('lock', 'unlock', handle)
    return calls


def lock_answer(commands, etag='l1'):
    return {'etag': etag, 'config': {'entityIds': ['sun.sun', 'lock.garage_door']}, 'effects': [], 'lights': lights(), 'locks': {'commands': list(commands)}, 'checkInSeconds': 600}


async def test_kinekt_cannot_move_a_lock_until_the_family_allows_it(hass: HomeAssistant, aioclient_mock):
    """Kinekt's servers alone can never open a door: with the option off, an unlock is refused and Kinekt hears so."""
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('lock.garage_door', 'locked', {'friendly_name': 'Garage door'})
    calls = lock_service(hass, 'lock.garage_door')
    unlock = {'id': LOCK_COMMAND, 'entityId': 'lock.garage_door', 'command': 'unlock', 'expiresAt': iso(datetime.timedelta(minutes=2))}
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'lock.garage_door']}, wait=lock_answer([unlock]))
    await setup(hass, aioclient_mock)
    assert await until(lambda: sent(aioclient_mock, '/v1/home-bridge/locks/report'))
    assert calls == []
    assert hass.states.get('lock.garage_door').state == 'locked'
    assert sent(aioclient_mock, '/v1/home-bridge/locks/report')[0] == {'commandId': LOCK_COMMAND, 'status': 'failed'}
    report = sent(aioclient_mock, '/v1/home-bridge/report')[0]
    assert report['features'] == ['lights', 'tvs', 'app-links', 'show-links', 'android-tv', 'tv-text', 'reconnect', 'empty-selection', 'cameras', 'auto-off', 'fans']
    # The lock's state is shared like any reading (only its state, no attributes).
    assert {'entityId': 'lock.garage_door', 'state': 'locked', 'unit': None} in report['states']


async def test_with_the_option_on_kinekt_locks_and_unlocks_once(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('lock.garage_door', 'locked', {'friendly_name': 'Garage door'})
    calls = lock_service(hass, 'lock.garage_door')
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'lock.garage_door']}, wait=lock_answer([]))
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    assert bridge.allow_locks is False

    # The family turns it on in the integration's options; Kinekt hears it on the next report.
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow['type'] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(flow['flow_id'], {CONF_ALLOW_LOCKS: True})
    assert result['type'] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_ALLOW_LOCKS] is True and bridge.allow_locks is True
    assert await until(lambda: any(r.get('features') == ['lights', 'locks', 'lock-timers', 'unlock-windows', 'tvs', 'app-links', 'show-links', 'android-tv', 'tv-text', 'reconnect', 'empty-selection', 'cameras', 'auto-off', 'fans'] for r in sent(aioclient_mock, '/v1/home-bridge/report')))

    unlock = {'id': LOCK_COMMAND, 'entityId': 'lock.garage_door', 'command': 'unlock', 'expiresAt': iso(datetime.timedelta(minutes=2))}
    await bridge.run_lock_commands(logic.validate_locks({'commands': [unlock]})['commands'])
    assert calls == ['unlock'] and hass.states.get('lock.garage_door').state == 'unlocked'
    assert {'commandId': LOCK_COMMAND, 'status': 'done'} in sent(aioclient_mock, '/v1/home-bridge/locks/report')
    # The same request again (Kinekt hasn't heard yet): it doesn't run twice. An old one: never.
    await bridge.run_lock_commands(logic.validate_locks({'commands': [unlock]})['commands'])
    stale = dict(unlock, id='7d2b8f3c-0000-4000-8000-0000000000e2', command='lock', expiresAt=iso(datetime.timedelta(seconds=-1)))
    await bridge.run_lock_commands(logic.validate_locks({'commands': [stale]})['commands'])
    assert calls == ['unlock']

    # Turned off again: refused at once.
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow['flow_id'], {CONF_ALLOW_LOCKS: False})
    await hass.async_block_till_done()
    again = dict(unlock, id='7d2b8f3c-0000-4000-8000-0000000000e3', command='lock')
    await bridge.run_lock_commands(logic.validate_locks({'commands': [again]})['commands'])
    assert calls == ['unlock']
    assert {'commandId': again['id'], 'status': 'failed'} in sent(aioclient_mock, '/v1/home-bridge/locks/report')


async def test_a_lock_that_refuses_is_reported_failed(hass: HomeAssistant, aioclient_mock):
    """A lock that wants a code, or is jammed: Home Assistant raises, Kinekt hears 'failed'."""
    from homeassistant.exceptions import HomeAssistantError
    hass.states.async_set('lock.garage_door', 'locked')

    async def refuse(call):
        raise HomeAssistantError('needs a code')
    hass.services.async_register('lock', 'unlock', refuse)
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'lock.garage_door']}, wait=lock_answer([]))
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    bridge.allow_locks = True
    unlock = {'id': LOCK_COMMAND, 'entityId': 'lock.garage_door', 'command': 'unlock', 'expiresAt': iso(datetime.timedelta(minutes=2))}
    await bridge.run_lock_commands(logic.validate_locks({'commands': [unlock]})['commands'])
    assert {'commandId': LOCK_COMMAND, 'status': 'failed'} in sent(aioclient_mock, '/v1/home-bridge/locks/report')


def test_kinekt_lock_settings_are_checked():
    """Only locks, lock or unlock, real IDs and times; anything else is refused whole."""
    good = {'commands': [{'id': LOCK_COMMAND, 'entityId': 'lock.front_door', 'command': 'lock', 'expiresAt': iso(datetime.timedelta(minutes=2))}]}
    assert logic.validate_locks(good)['commands'][0]['entityId'] == 'lock.front_door'
    assert logic.validate_locks(None) == {'commands': [], 'timezone': None, 'timers': [], 'codes': None}
    for bad in [
        {'commands': [{'id': LOCK_COMMAND, 'entityId': 'light.porch', 'command': 'lock', 'expiresAt': iso(datetime.timedelta(minutes=2))}]},
        {'commands': [{'id': LOCK_COMMAND, 'entityId': 'lock.front_door', 'command': 'open', 'expiresAt': iso(datetime.timedelta(minutes=2))}]},
        {'commands': [{'id': LOCK_COMMAND, 'entityId': 'lock.front_door', 'command': 'turn_off', 'expiresAt': iso(datetime.timedelta(minutes=2))}]},
        {'commands': [{'id': 'not-a-uuid', 'entityId': 'lock.front_door', 'command': 'lock', 'expiresAt': iso(datetime.timedelta(minutes=2))}]},
        {'commands': [{'id': LOCK_COMMAND, 'entityId': 'lock.front_door', 'command': 'lock', 'expiresAt': '2026-11-21T20:00:00'}]},
        {'commands': 'everything'},
        'locks',
    ]:
        with pytest.raises(logic.BridgeError):
            logic.validate_locks(bad)


async def test_device_list_includes_locks(hass: HomeAssistant, aioclient_mock):
    hass.states.async_set('lock.front_door', 'locked', {'friendly_name': 'Front door', 'code_format': '^\\d{4}$'})
    hass.states.async_set('person.todd', 'home')
    kinekt(aioclient_mock)
    entry = await setup(hass, aioclient_mock)
    await entry.runtime_data.share_catalog({'operationId': '7d2b8f3c-0000-4000-8000-0000000000f1', 'expiresAt': iso(datetime.timedelta(minutes=5))})
    entities = sent(aioclient_mock, '/v1/home-bridge/catalog')[-1]['entities']
    assert {'entityId': 'lock.front_door', 'name': 'Front door'} in entities
    assert not any(e['entityId'].startswith('person.') for e in entities)


# 1.5 (#428): lock timers and door codes.
TIMER_AT = '7d2b8f3c-0000-4000-8000-0000000000a1'
TIMER_AFTER = '7d2b8f3c-0000-4000-8000-0000000000a2'
DOOR_CODE = '7d2b8f3c-0000-4000-8000-0000000000c1'
DENVER = zoneinfo.ZoneInfo('America/Denver')


async def lock_bridge(hass, aioclient_mock, platform='kkhome'):
    """A shared garage lock from `platform`, and the family allowing Kinekt to lock."""
    from homeassistant.helpers import entity_registry as er
    er.async_get(hass).async_get_or_create('lock', platform, 'garage-1', suggested_object_id='garage_door')
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('lock.garage_door', 'locked', {'friendly_name': 'Garage door'})
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', 'lock.garage_door']}, wait=lock_answer([]))
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    bridge.allow_locks = True
    return entry, bridge


def code_service(hass, domain, set_name, clear_name, slot=7):
    """A lock integration's code services; KK Home answers with the slot it chose."""
    from homeassistant.core import SupportsResponse
    calls = []

    async def put(call):
        calls.append(('set', dict(call.data)))
        return {'lock.garage_door': {'slot': slot}} if domain == 'kkhome' else None

    async def take(call):
        calls.append(('clear', dict(call.data)))
    hass.services.async_register(domain, set_name, put, supports_response=SupportsResponse.OPTIONAL if domain == 'kkhome' else SupportsResponse.NONE)
    hass.services.async_register(domain, clear_name, take)
    return calls


def a_code(starts, ends, entities=('lock.garage_door',)):
    return {'id': DOOR_CODE, 'name': 'Sitter', 'code': '482915', 'entityIds': list(entities),
            'startsAt': starts.isoformat().replace('+00:00', 'Z'), 'endsAt': ends.isoformat().replace('+00:00', 'Z')}


async def test_lock_timers_lock_at_their_time_and_again_after_an_unlock(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await lock_bridge(hass, aioclient_mock)
    calls = lock_service(hass, 'lock.garage_door')
    now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
    local = now.astimezone(DENVER)
    timers = [{'id': TIMER_AT, 'kind': 'at', 'entityIds': ['lock.garage_door'], 'at': {'kind': 'time', 'time': local.strftime('%H:%M')}, 'days': [1, 2, 3, 4, 5, 6, 7]},
              {'id': TIMER_AFTER, 'kind': 'after', 'entityIds': ['lock.garage_door'], 'minutes': 10}]
    hass.states.async_set('lock.garage_door', 'unlocked', {'friendly_name': 'Garage door'})
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': timers, 'codes': []}))
    # The time came: locked, once that day.
    assert calls == ['lock']
    await bridge.run_lock_timers(now + datetime.timedelta(minutes=1))
    assert calls == ['lock']

    # Unlocked again: ten minutes later it locks again, once for that unlock.
    hass.states.async_set('lock.garage_door', 'unlocked', {'friendly_name': 'Garage door'})
    unlocked = hass.states.get('lock.garage_door').last_changed
    await bridge.run_lock_timers(unlocked + datetime.timedelta(minutes=9))
    assert calls == ['lock']
    await bridge.run_lock_timers(unlocked + datetime.timedelta(minutes=10, seconds=5))
    assert calls == ['lock', 'lock']
    # A lock that stays open (Passage Mode, say): asked once for that unlock, not every 30 seconds.
    ignored = []

    async def stays_open(call):
        ignored.append(call.service)
    hass.services.async_register('lock', 'lock', stays_open)
    hass.states.async_set('lock.garage_door', 'unlocked', {'friendly_name': 'Garage door'})
    unlocked = hass.states.get('lock.garage_door').last_changed
    await bridge.run_lock_timers(unlocked + datetime.timedelta(minutes=11))
    await bridge.run_lock_timers(unlocked + datetime.timedelta(minutes=20))
    assert ignored == ['lock'], 'the same unlock is acted on once'

    # The family turns locks from Kinekt off: timers stop.
    bridge.allow_locks = False
    hass.states.async_set('lock.garage_door', 'locked', {'friendly_name': 'Garage door'})
    hass.states.async_set('lock.garage_door', 'unlocked', {'friendly_name': 'Garage door'})
    await bridge.run_lock_timers(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1))
    assert calls == ['lock', 'lock'] and ignored == ['lock']


async def test_a_door_code_on_a_kk_home_lock(hass: HomeAssistant, aioclient_mock):
    """KK Home keeps the window itself: the code goes on at once, says scheduled, then on; it comes off when Kinekt
    drops it."""
    calls = code_service(hass, 'kkhome', 'set_code', 'clear_code')
    entry, bridge = await lock_bridge(hass, aioclient_mock)
    await bridge.check_in(fetch=False)
    assert sent(aioclient_mock, '/v1/home-bridge/report')[-1]['codeLocks'] == ['lock.garage_door']
    now = datetime.datetime.now(datetime.timezone.utc)
    code = a_code(now + datetime.timedelta(hours=1), now + datetime.timedelta(hours=6))
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [], 'codes': [code]}))
    assert calls == [('set', {'entity_id': 'lock.garage_door', 'code': '482915', 'name': 'Sitter', 'starts': code['startsAt'], 'ends': code['endsAt']})]
    assert sent(aioclient_mock, '/v1/home-bridge/locks/codes/report') == [{'codeId': DOOR_CODE, 'entityId': 'lock.garage_door', 'state': 'scheduled'}]
    # Its start: on. Nothing is sent to the lock again.
    await bridge.run_codes(now + datetime.timedelta(hours=1, minutes=1))
    await bridge.flush_code_reports()
    assert sent(aioclient_mock, '/v1/home-bridge/locks/codes/report')[-1] == {'codeId': DOOR_CODE, 'entityId': 'lock.garage_door', 'state': 'on'}
    assert len(calls) == 1
    # Removed in Kinekt: off the lock, by its slot.
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [], 'codes': []}))
    assert calls[-1] == ('clear', {'entity_id': 'lock.garage_door', 'slot': 7})
    assert sent(aioclient_mock, '/v1/home-bridge/locks/codes/report')[-1] == {'codeId': DOOR_CODE, 'entityId': 'lock.garage_door', 'state': 'off'}
    assert bridge.ledger['codesOn'] == {}


async def test_a_door_code_on_a_z_wave_lock_uses_the_slots_given(hass: HomeAssistant, aioclient_mock):
    calls = code_service(hass, 'zwave_js', 'set_lock_usercode', 'clear_lock_usercode')
    entry, bridge = await lock_bridge(hass, aioclient_mock, platform='zwave_js')
    now = datetime.datetime.now(datetime.timezone.utc)
    code = a_code(now + datetime.timedelta(hours=1), now + datetime.timedelta(hours=3))
    # No slots given: this lock can't take a code from Kinekt, and nothing touches it.
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [], 'codes': [code]}))
    assert calls == []
    assert sent(aioclient_mock, '/v1/home-bridge/locks/codes/report')[-1]['state'] == 'unsupported'

    # The family gives Kinekt slots 20 to 21 in the options.
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    bad = await hass.config_entries.options.async_configure(flow['flow_id'], {CONF_ALLOW_LOCKS: True, CONF_CODE_SLOTS: '0-900'})
    assert bad['errors'] == {CONF_CODE_SLOTS: 'bad_slots'}
    await hass.config_entries.options.async_configure(bad['flow_id'], {CONF_ALLOW_LOCKS: True, CONF_CODE_SLOTS: '20-21'})
    await hass.async_block_till_done()
    assert bridge.code_slots == [20, 21]
    # Before its start: scheduled, not on the lock.
    await bridge.run_codes(now + datetime.timedelta(minutes=30))
    assert calls == []
    assert bridge.ledger['codeReports'][-1]['state'] == 'scheduled' or sent(aioclient_mock, '/v1/home-bridge/locks/codes/report')[-1]['state'] == 'scheduled'
    # At its start: in the first slot given. At its end: off again.
    await bridge.run_codes(now + datetime.timedelta(hours=1, seconds=5))
    assert calls == [('set', {'entity_id': 'lock.garage_door', 'code_slot': 20, 'usercode': '482915'})]
    await bridge.run_codes(now + datetime.timedelta(hours=3, seconds=5))
    assert calls[-1] == ('clear', {'entity_id': 'lock.garage_door', 'code_slot': 20})


async def test_locks_from_kinekt_turned_off_take_its_codes_off(hass: HomeAssistant, aioclient_mock):
    calls = code_service(hass, 'kkhome', 'set_code', 'clear_code')
    entry, bridge = await lock_bridge(hass, aioclient_mock)
    now = datetime.datetime.now(datetime.timezone.utc)
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [],
                                                  'codes': [a_code(now - datetime.timedelta(minutes=5), now + datetime.timedelta(hours=2))]}))
    assert [c[0] for c in calls] == ['set']
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow['flow_id'], {CONF_ALLOW_LOCKS: False})
    await hass.async_block_till_done()
    assert [c[0] for c in calls] == ['set', 'clear']


def test_kinekt_timer_and_code_settings_are_checked():
    now = datetime.datetime.now(datetime.timezone.utc)
    good = {'commands': [], 'timezone': 'America/Denver', 'codes': [a_code(now, now + datetime.timedelta(hours=1))],
            'timers': [{'id': TIMER_AT, 'kind': 'at', 'entityIds': ['lock.front_door'], 'at': {'kind': 'sunset', 'offsetMinutes': 30}, 'days': [5, 6]},
                       {'id': TIMER_AFTER, 'kind': 'after', 'entityIds': ['lock.front_door'], 'minutes': 5}]}
    clean = logic.validate_locks(good)
    assert [t['kind'] for t in clean['timers']] == ['at', 'after'] and clean['codes'][0]['code'] == '482915'
    for bad in [
        {**good, 'timers': [{'id': TIMER_AT, 'kind': 'at', 'entityIds': ['light.porch'], 'at': {'kind': 'time', 'time': '22:00'}, 'days': [1]}]},
        {**good, 'timers': [{'id': TIMER_AFTER, 'kind': 'after', 'entityIds': ['lock.front_door'], 'minutes': 0}]},
        {**good, 'timers': [{'id': TIMER_AFTER, 'kind': 'unlock', 'entityIds': ['lock.front_door'], 'minutes': 5}]},
        {**good, 'codes': [dict(a_code(now, now + datetime.timedelta(hours=1)), code='12ab')]},
        {**good, 'codes': [a_code(now, now - datetime.timedelta(hours=1))]},
        {**good, 'codes': [a_code(now, now + datetime.timedelta(hours=1), entities=('switch.porch',))]},
        {**good, 'timezone': 'Mars/Olympus'},
    ]:
        with pytest.raises(logic.BridgeError):
            logic.validate_locks(bad)
    assert logic.parse_slots('20-25') == [20, 21, 22, 23, 24, 25]
    assert logic.parse_slots(' 20, 21,30 ') == [20, 21, 30]
    assert logic.parse_slots('') == []
    for bad in ('0-3', 'a', '1-300', '5-2', '1-60'):
        with pytest.raises(ValueError):
            logic.parse_slots(bad)


# 1.6: unlock windows (#431).
WINDOW = '7d2b8f3c-0000-4000-8000-0000000000f3'


def passage_service(hass):
    """kkhome.set_passage_mode: on unlocks (as the real lock does); off leaves the lock as it is."""
    calls = []

    async def handle(call):
        calls.append(call.data['on'])
        if call.data['on']:
            hass.states.async_set('lock.garage_door', 'unlocked', {'friendly_name': 'Garage door'})
    hass.services.async_register('kkhome', 'set_passage_mode', handle)
    return calls


def a_window(start, end, entities=('lock.garage_door',)):
    return {'id': WINDOW, 'kind': 'open', 'entityIds': list(entities), 'days': [1, 2, 3, 4, 5, 6, 7],
            'at': {'kind': 'time', 'time': start.astimezone(DENVER).strftime('%H:%M')}, 'until': {'kind': 'time', 'time': end.astimezone(DENVER).strftime('%H:%M')}}


async def test_an_unlock_window_on_a_kk_home_lock_uses_passage_mode(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await lock_bridge(hass, aioclient_mock)
    passage, calls = passage_service(hass), lock_service(hass, 'lock.garage_door')
    await bridge.check_in(fetch=False)
    assert 'unlock-windows' in sent(aioclient_mock, '/v1/home-bridge/report')[-1]['features']
    now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
    end = now + datetime.timedelta(hours=2)
    timers = [a_window(now, end), {'id': TIMER_AFTER, 'kind': 'after', 'entityIds': ['lock.garage_door'], 'minutes': 10}]
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': timers, 'codes': []}))
    # Its start: Passage Mode on (it unlocks, and the lock won't lock itself), and the owners hear it.
    assert passage == [True] and calls == []
    report = sent(aioclient_mock, '/v1/home-bridge/locks/windows/report')[-1]
    assert {k: report[k] for k in ('timerId', 'event', 'entityIds')} == {'timerId': WINDOW, 'event': 'opened', 'entityIds': ['lock.garage_door']}
    # Mid-window: the "lock again after 10 min" timer leaves it alone, and nothing opens twice.
    await bridge.run_windows(now + datetime.timedelta(minutes=5))
    await bridge.run_lock_timers(now + datetime.timedelta(minutes=30))
    assert passage == [True] and calls == []
    # Its end: Passage Mode off, then locked; checked a minute and a half later, no news is good news.
    await bridge.run_windows(end + datetime.timedelta(seconds=5))
    assert passage == [True, False] and calls == ['lock']
    await bridge.run_windows(end + datetime.timedelta(minutes=2))
    await bridge.flush_window_reports()
    assert len(sent(aioclient_mock, '/v1/home-bridge/locks/windows/report')) == 1
    assert bridge.ledger['windowsOpen'] == {} and bridge.ledger['windowsClosing'] == {}
    # The next minute of the same day: not again.
    await bridge.run_windows(now + datetime.timedelta(minutes=3))
    assert passage == [True, False]


async def test_an_unlock_window_paused_locks_and_a_door_that_wont_lock_is_told(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await lock_bridge(hass, aioclient_mock, platform='zwave_js')
    calls = []

    async def handle(call):
        calls.append(call.service)
        if call.service == 'unlock':
            hass.states.async_set('lock.garage_door', 'unlocked', {'friendly_name': 'Garage door'})
    hass.services.async_register('lock', 'lock', handle)
    hass.services.async_register('lock', 'unlock', handle)
    now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
    window = a_window(now, now + datetime.timedelta(hours=3))
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [window], 'codes': []}))
    assert calls == ['unlock']
    # Paused in Kinekt (it isn't sent any more): locked now, and the lock (stuck open) is tried again, then told.
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [], 'codes': []}))
    assert calls == ['unlock', 'lock']
    later = datetime.datetime.now(datetime.timezone.utc)
    await bridge.run_windows(later + datetime.timedelta(seconds=100))
    assert calls == ['unlock', 'lock', 'lock']
    await bridge.run_windows(later + datetime.timedelta(seconds=200))
    await bridge.flush_window_reports()
    told = sent(aioclient_mock, '/v1/home-bridge/locks/windows/report')
    assert [r['event'] for r in told] == ['opened', 'not_locked'] and told[-1]['entityIds'] == ['lock.garage_door']
    # Resumed the same day: it doesn't open again until tomorrow.
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [window], 'codes': []}))
    assert calls.count('unlock') == 1


async def test_an_unlock_window_never_opens_late_and_ends_when_locks_are_turned_off(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await lock_bridge(hass, aioclient_mock)
    passage, calls = passage_service(hass), lock_service(hass, 'lock.garage_door')
    now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
    # Started 20 minutes ago (Home Assistant was off): stays locked.
    late = a_window(now - datetime.timedelta(minutes=20), now + datetime.timedelta(hours=1))
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [late], 'codes': []}))
    assert passage == [] and calls == []
    # One starting now opens; the family turns locks from Kinekt off: Passage Mode off and locked, at once.
    await bridge.take_locks(logic.validate_locks({'commands': [], 'timezone': 'America/Denver', 'timers': [dict(a_window(now, now + datetime.timedelta(hours=1)), id=TIMER_AT)], 'codes': []}))
    assert passage == [True]
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow['flow_id'], {CONF_ALLOW_LOCKS: False})
    await hass.async_block_till_done()
    assert passage == [True, False] and calls == ['lock']


def test_unlock_window_settings_are_checked():
    good = {'commands': [], 'timezone': 'America/Denver', 'codes': [], 'timers': [
        {'id': WINDOW, 'kind': 'open', 'entityIds': ['lock.garage_door'], 'days': [1, 2, 3, 4, 5],
         'at': {'kind': 'sunrise', 'offsetMinutes': 0}, 'until': {'kind': 'time', 'time': '21:00'}}]}
    assert logic.validate_locks(good)['timers'][0]['until'] == {'kind': 'time', 'time': '21:00'}
    for bad in [{**good['timers'][0], 'until': None}, {**good['timers'][0], 'until': {'kind': 'time', 'time': '25:00'}},
                {**good['timers'][0], 'entityIds': ['switch.porch']}]:
        with pytest.raises(logic.BridgeError):
            logic.validate_locks({**good, 'timers': [bad]})
    # 9 PM to 6 AM ends the next morning.
    timer = {'at': {'kind': 'time', 'time': '21:00'}, 'until': {'kind': 'time', 'time': '06:00'}}
    start, end = logic.window_span(timer, datetime.date(2026, 11, 22), 'America/Denver', None)
    assert (end - start) == datetime.timedelta(hours=9)


# 1.7 (#436): TVs. TK's living room: a Roku Premiere (on, apps, keys, search) and a Samsung (volume to the soundbar, off).
TV = '7d2b8f3c-0000-4000-8000-0000000000e1'
BEDTIME = '7d2b8f3c-0000-4000-8000-0000000000e2'
PRESS = ['7d2b8f3c-0000-4000-8000-0000000000d%d' % i for i in range(1, 9)]
ROKU, SAMSUNG = 'media_player.living_room_roku', 'media_player.samsung_tv'


async def take(bridge, tvs):
    """What /wait said about TVs, and every press in it run (1.7.2: they run beside the rest)."""
    await bridge.take_tvs(tvs)
    await bridge.tv_presses_done()


async def tv_bridge(hass, aioclient_mock, roku_host=None):
    """The Roku and the Samsung, each with its remote on the same device, shared with the family. `roku_host`: the
    Roku integration's address (1.7.2 opens shows on it)."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for platform, unique, media, remote in (('roku', 'roku-1', 'living_room_roku', 'living_room_roku'), ('samsungtv', 'tv-1', 'samsung_tv', 'samsung_tv')):
        owner = MockConfigEntry(domain=platform, unique_id=unique, data={'host': roku_host} if platform == 'roku' and roku_host else {})
        owner.add_to_hass(hass)
        device = devices.async_get_or_create(config_entry_id=owner.entry_id, identifiers={(platform, unique)})
        entities.async_get_or_create('media_player', platform, unique, suggested_object_id=media, device_id=device.id, config_entry=owner)
        entities.async_get_or_create('remote', platform, unique, suggested_object_id=remote, device_id=device.id, config_entry=owner)
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set(ROKU, 'idle', {'friendly_name': 'Living room Roku', 'source': 'Home', 'app_name': 'Home', 'source_list': ['Home', 'HBO Max', 'Netflix'], 'latitude': 1})
    hass.states.async_set(SAMSUNG, 'off', {'friendly_name': 'Samsung', 'is_volume_muted': False, 'source_list': ['TV', 'HDMI']})
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', ROKU, SAMSUNG]})
    entry = await setup(hass, aioclient_mock)
    return entry, entry.runtime_data


def tv_services(hass):
    """The media player, remote and Roku services, recording (service, entity, data); turn_on wakes the Samsung (CEC)."""
    calls = []

    def record(domain):
        async def handle(call):
            data = dict(call.data)
            entity = data.pop('entity_id')
            entity = entity[0] if isinstance(entity, list) else entity
            calls.append((call.service, entity, data))
            if domain == 'media_player' and call.service in ('turn_on', 'turn_off'):
                hass.states.async_set(SAMSUNG, 'on' if call.service == 'turn_on' else 'off', {'friendly_name': 'Samsung', 'is_volume_muted': False, 'source_list': ['TV', 'HDMI']})
        return handle
    for service in ('turn_on', 'turn_off', 'volume_up', 'volume_down', 'volume_mute', 'media_play_pause', 'select_source'):
        hass.services.async_register('media_player', service, record('media_player'))
    hass.services.async_register('remote', 'send_command', record('remote'))
    hass.services.async_register('roku', 'search', record('roku'))
    return calls


def a_tv(bedtimes=(), kids_rules=False):
    return {'id': TV, 'box': ROKU, 'screen': SAMSUNG, 'kidsRules': kids_rules, 'bedtimes': list(bedtimes)}


def tvs_payload(commands=(), tvs=None):
    return {'timezone': 'America/Denver', 'commands': list(commands), 'tvs': [a_tv()] if tvs is None else tvs}


def press(n, action, **extra):
    return {'id': PRESS[n], 'tvId': TV, 'action': action, 'expiresAt': iso(datetime.timedelta(seconds=20)), **extra}


async def test_tvs_say_what_they_are_doing_and_nothing_more(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    report = sent(aioclient_mock, '/v1/home-bridge/report')[-1]
    assert 'tvs' in report['features']
    assert report['media'] == [{'entityId': ROKU, 'app': 'Home', 'apps': ['Home', 'HBO Max', 'Netflix'], 'search': True},
                               {'entityId': SAMSUNG, 'app': None, 'apps': ['TV', 'HDMI'], 'search': False}]
    assert 'latitude' not in json.dumps(report)


async def test_remote_mode_presses_go_to_the_right_device_once(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    calls = tv_services(hass)
    commands = [press(0, 'on'), press(1, 'volume_up'), press(2, 'mute'), press(3, 'key', key='select'), press(4, 'app', app='Netflix'),
                press(5, 'play_pause'), press(6, 'off')]
    await take(bridge, logic.validate_tvs(tvs_payload(commands)))
    # On through the Roku (it wakes the TV), volume and mute through the Samsung (the soundbar), keys to the Roku's
    # remote, the app on the Roku, off through the Samsung.
    assert calls == [('turn_on', ROKU, {}), ('volume_up', SAMSUNG, {}), ('volume_mute', SAMSUNG, {'is_volume_muted': True}),
                     ('send_command', 'remote.living_room_roku', {'command': ['select']}), ('select_source', ROKU, {'source': 'Netflix'}),
                     ('media_play_pause', ROKU, {}), ('turn_off', SAMSUNG, {})]
    assert [r['status'] for r in sent(aioclient_mock, '/v1/home-bridge/tvs/report')] == ['done'] * 7
    # The same presses again (Kinekt hasn't heard yet): nothing twice. An old press and an app it doesn't have: never.
    await take(bridge, logic.validate_tvs(tvs_payload(commands + [dict(press(7, 'app', app='Hulu'))])))
    assert len(calls) == 7 and sent(aioclient_mock, '/v1/home-bridge/tvs/report')[-1] == {'commandId': PRESS[7], 'status': 'failed'}
    old = dict(press(0, 'on'), id='7d2b8f3c-0000-4000-8000-0000000000d9', expiresAt=iso(datetime.timedelta(seconds=-1)))
    await take(bridge, logic.validate_tvs(tvs_payload([old])))
    assert len(calls) == 7


async def test_watch_turns_the_tv_on_and_opens_the_app(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    calls = tv_services(hass)
    # The Roku's address isn't known here, so not the show itself, even with its id: its app (1.7.5; Roku's search
    # can't launch anything since Roku OS 12.5).
    await take(bridge, logic.validate_tvs(tvs_payload([press(0, 'watch', search='Lanterns', app='HBO Max')])))
    assert calls == [('turn_on', ROKU, {}), ('select_source', ROKU, {'source': 'HBO Max'})]
    await take(bridge, logic.validate_tvs(tvs_payload([press(1, 'watch', search='FROM', app='Netflix', contentId='81231974')])))
    assert calls[-1] == ('select_source', ROKU, {'source': 'Netflix'})
    # No app at all: Roku's search for it.
    await take(bridge, logic.validate_tvs(tvs_payload([press(2, 'watch', search='Lanterns')])))
    assert calls[-1] == ('search', ROKU, {'keyword': 'Lanterns'})


ROKU_APPS = ('<?xml version="1.0"?><apps><app id="12" type="appl" version="5.1">Netflix</app><app id="61322" type="appl">HBO Max</app>'
             '<app id="13" type="appl">Prime Video</app><app id="551012" type="appl">Apple TV</app>'
             '<app id="593099" type="appl">Peacock TV</app><app id="31440" type="appl">Paramount Plus</app></apps>')


async def test_watch_opens_the_show_in_its_app_on_a_roku(hass: HomeAssistant, aioclient_mock):
    # 1.7.5 (#496; TK, Dec 2: "watch still brings up search in roku"): Roku OS 12.5+ can't launch from its search, so a
    # show Kinekt knows the Netflix id of opens by the app's deep link; one it doesn't opens the app.
    entry, bridge = await tv_bridge(hass, aioclient_mock, roku_host='10.0.0.203')
    calls = tv_services(hass)
    aioclient_mock.get('http://10.0.0.203:8060/query/apps', text=ROKU_APPS)
    aioclient_mock.post('http://10.0.0.203:8060/launch/12', text='')
    await take(bridge, logic.validate_tvs(tvs_payload([press(0, 'watch', search='FROM', app='Netflix', contentId='81231974')])))
    assert calls == [('turn_on', ROKU, {})]
    launched = [c for c in aioclient_mock.mock_calls if c[0] == 'POST' and c[1].path == '/launch/12']
    assert len(launched) == 1 and dict(launched[0][1].query) == {'contentId': '81231974', 'mediaType': 'series'}
    assert not [c for c in aioclient_mock.mock_calls if c[1].path == '/search/browse']
    assert sent(aioclient_mock, '/v1/home-bridge/tvs/report')[-1] == {'commandId': PRESS[0], 'status': 'done'}
    # No id: the app, not Roku's search.
    await take(bridge, logic.validate_tvs(tvs_payload([press(1, 'watch', search='Lanterns', app='Netflix')])))
    assert calls[-1] == ('select_source', ROKU, {'source': 'Netflix'})
    assert len([c for c in aioclient_mock.mock_calls if c[1].path == '/launch/12']) == 1
    # An app the Roku doesn't list: its search instead.
    await take(bridge, logic.validate_tvs(tvs_payload([press(2, 'watch', search='Wednesday', app='Hulu')])))
    assert calls[-1] == ('search', ROKU, {'keyword': 'Wednesday'})
    # 1.7.6 (#501; TK's Roku, Dec 3): Prime Video by Amazon's id, the Apple TV app by the show's whole address.
    aioclient_mock.post('http://10.0.0.203:8060/launch/13', text='')
    aioclient_mock.post('http://10.0.0.203:8060/launch/551012', text='')
    await take(bridge, logic.validate_tvs(tvs_payload([press(3, 'watch', search='The Boys', app='Prime Video', contentId='B07QQQ52B3')])))
    prime = [c for c in aioclient_mock.mock_calls if c[0] == 'POST' and c[1].path == '/launch/13']
    assert len(prime) == 1 and dict(prime[0][1].query) == {'contentId': 'B07QQQ52B3', 'mediaType': 'series'}
    apple_show = 'https://tv.apple.com/show/umc.cmc.455js879szmdywutf3qjewagm'
    await take(bridge, logic.validate_tvs(tvs_payload([press(4, 'watch', search='The Office', app='Apple TV', contentId=apple_show)])))
    apple = [c for c in aioclient_mock.mock_calls if c[0] == 'POST' and c[1].path == '/launch/551012']
    assert len(apple) == 1 and dict(apple[0][1].query) == {'contentId': apple_show, 'mediaType': 'series'}
    # 1.7.7 (#502; TK's Roku, Dec 3): Paramount+ and Peacock by an episode's id, any plain id.
    aioclient_mock.post('http://10.0.0.203:8060/launch/593099', text='')
    await take(bridge, logic.validate_tvs(tvs_payload([press(5, 'watch', search='The Office', app='Peacock TV', contentId='GMO_00000000001657_01')])))
    peacock = [c for c in aioclient_mock.mock_calls if c[0] == 'POST' and c[1].path == '/launch/593099']
    assert len(peacock) == 1 and dict(peacock[0][1].query) == {'contentId': 'GMO_00000000001657_01', 'mediaType': 'series'}
    assert logic.validate_tvs(tvs_payload([press(6, 'watch', search='Star Trek', app='Paramount Plus', contentId='vnDpwO4ZpMxZzKbgJUmXIGhESkEKD6mD')]))['commands'][0]['contentId'] == 'vnDpwO4ZpMxZzKbgJUmXIGhESkEKD6mD'
    # An id goes only with ▶ Watch and its app, and only a plain one.
    for bad in ({'action': 'app', 'app': 'Netflix', 'contentId': '81231974'}, {'action': 'watch', 'search': 'FROM', 'contentId': '81231974'},
                {'action': 'watch', 'search': 'FROM', 'app': 'Netflix', 'contentId': '8123/../x'},
                {'action': 'watch', 'search': 'FROM', 'app': 'Netflix', 'contentId': '1234'},
                {'action': 'watch', 'search': 'FROM', 'app': 'Netflix', 'contentId': 'x' * 201},
                {'action': 'watch', 'search': 'FROM', 'app': 'Apple TV', 'contentId': apple_show + '&x=1'},
                {'action': 'watch', 'search': 'FROM', 'app': 'Apple TV', 'contentId': apple_show + '?x=1'},
                {'action': 'watch', 'search': 'FROM', 'app': 'Peacock', 'contentId': 'GMO 1'},
                {'action': 'watch', 'search': 'FROM', 'app': 'Peacock', 'contentId': '-GMO_00000000001657_01'}):
        with pytest.raises(logic.BridgeError):
            logic.validate_tvs(tvs_payload([press(3, **bad)]))


PHILIPS = 'media_player.philips_4k_tv'


async def test_an_android_tv_opens_apps_and_shows_by_link(hass: HomeAssistant, aioclient_mock):
    # 1.8.0 (#503; TK's Philips, Dec 4): Home Assistant's Android TV Remote. Keys by Android's names, apps by package
    # (it lists none, so Kinekt offers the common ones) and ▶ Watch, by an address the app owns.
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    owner = MockConfigEntry(domain='androidtv_remote', unique_id='f3:2d:29:2d:6a')
    owner.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=owner.entry_id, identifiers={('androidtv_remote', 'philips')})
    for domain in ('media_player', 'remote'):
        er.async_get(hass).async_get_or_create(domain, 'androidtv_remote', 'philips', suggested_object_id='philips_4k_tv', device_id=device.id, config_entry=owner)
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set(PHILIPS, 'on', {'friendly_name': 'PHILIPS 4k TV', 'app_id': 'com.wbd.stream', 'app_name': 'com.wbd.stream', 'is_volume_muted': False})
    kinekt(aioclient_mock, config={'entityIds': ['sun.sun', PHILIPS]})
    entry = await setup(hass, aioclient_mock)
    bridge = entry.runtime_data
    report = sent(aioclient_mock, '/v1/home-bridge/report')[-1]
    assert report['media'] == [{'entityId': PHILIPS, 'app': 'HBO Max', 'apps': list(logic.ANDROID_APPS), 'search': False, 'links': True}]
    # An app Kinekt doesn't know is named by nobody, not by its package.
    assert logic.project_media(PHILIPS, 'on', {'app_id': 'com.mediatek.wwtv.tvcenter', 'app_name': 'com.mediatek.wwtv.tvcenter'}, 'androidtv_remote')['app'] is None
    calls = []

    async def handle(call):
        data = dict(call.data)
        entity = data.pop('entity_id')
        calls.append((call.service, entity[0] if isinstance(entity, list) else entity, data))
    for service in ('turn_on', 'turn_off', 'volume_up', 'play_media'):
        hass.services.async_register('media_player', service, handle)
    hass.services.async_register('remote', 'send_command', handle)
    tv = {'id': TV, 'box': None, 'screen': PHILIPS, 'kidsRules': False, 'bedtimes': []}
    lanterns = 'https://play.hbomax.com/show/8c11d041-6b71-4e54-8369-fdb310e063b8'
    office = 'https://www.peacocktv.com/deeplink?deeplinkData=%7B%22providerSeriesId%22%3A%224902514835143843112%22%2C%22type%22%3A%22SERIES%22%2C%22action%22%3A%22PDP%22%7D'
    commands = [press(0, 'key', key='select'), press(1, 'app', app='Netflix'), press(2, 'watch', search='Lanterns', app='HBO Max', link=lanterns),
                press(3, 'watch', search='The Office', app='Peacock', link=office), press(4, 'watch', search='FROM', app='Netflix'), press(5, 'volume_up')]
    await take(bridge, logic.validate_tvs(tvs_payload(commands, tvs=[tv])))
    assert calls == [('send_command', 'remote.philips_4k_tv', {'command': ['DPAD_CENTER']}),
                     ('play_media', PHILIPS, {'media_content_type': 'url', 'media_content_id': 'https://www.netflix.com/browse'}),
                     ('play_media', PHILIPS, {'media_content_type': 'url', 'media_content_id': lanterns}),
                     ('play_media', PHILIPS, {'media_content_type': 'url', 'media_content_id': office}),
                     ('play_media', PHILIPS, {'media_content_type': 'url', 'media_content_id': 'https://www.netflix.com/browse'}),
                     ('volume_up', PHILIPS, {})]
    # An app Kinekt doesn't know: nothing opens.
    await take(bridge, logic.validate_tvs(tvs_payload([press(6, 'app', app='Crunchyroll')], tvs=[tv])))
    assert len(calls) == 6 and sent(aioclient_mock, '/v1/home-bridge/tvs/report')[-1] == {'commandId': PRESS[6], 'status': 'failed'}
    # A link goes only with ▶ Watch, only https, only to the apps' own sites.
    for bad in ({'action': 'app', 'app': 'Netflix', 'link': lanterns}, {'action': 'watch', 'search': 'x', 'link': 'http://play.hbomax.com/show/x'},
                {'action': 'watch', 'search': 'x', 'link': 'https://evil.example/show'}, {'action': 'watch', 'search': 'x', 'link': 'https://play.hbomax.com.evil.example/x'},
                {'action': 'watch', 'search': 'x', 'link': 'intent://x#Intent;end'}, {'action': 'watch', 'search': 'x', 'link': lanterns + ' x'},
                {'action': 'watch', 'search': 'x', 'link': 'https://play.hbomax.com/' + 'x' * 600}):
        with pytest.raises(logic.BridgeError):
            logic.validate_tvs(tvs_payload([press(3, **bad)], tvs=[tv]))


async def test_typing_on_a_roku_and_an_android_tv(hass: HomeAssistant, aioclient_mock):
    # 1.9.0 (#504; TK, Dec 4: "use the phone keyboard"): a Roku types each letter (ECP Lit_), an Android TV takes the
    # words through its Android TV Remote connection; ⌫ and Enter are keys. Not on a TV that can't.
    entry, bridge = await tv_bridge(hass, aioclient_mock, roku_host='10.0.0.203')
    calls = tv_services(hass)
    aioclient_mock.post(re.compile(r'http://10\.0\.0\.203:8060/keypress/Lit_.*'), text='')
    await take(bridge, logic.validate_tvs(tvs_payload([press(0, 'text', text='The Office & co'), press(1, 'key', key='enter'), press(2, 'key', key='backspace')])))
    import urllib.parse
    typed = [str(c[1]).split('/keypress/Lit_')[1] for c in aioclient_mock.mock_calls if c[0] == 'POST' and '/keypress/Lit_' in str(c[1])]
    assert [urllib.parse.unquote(t) for t in typed] == list('The Office & co'), typed
    assert calls == [('send_command', 'remote.living_room_roku', {'command': ['enter']}), ('send_command', 'remote.living_room_roku', {'command': ['backspace']})]
    assert [r['status'] for r in sent(aioclient_mock, '/v1/home-bridge/tvs/report')][-3:] == ['done'] * 3
    # The Samsung alone can't be typed on.
    samsung = {'id': TV, 'box': None, 'screen': SAMSUNG, 'kidsRules': False, 'bedtimes': []}
    await take(bridge, logic.validate_tvs(tvs_payload([press(3, 'text', text='x')], tvs=[samsung])))
    assert sent(aioclient_mock, '/v1/home-bridge/tvs/report')[-1] == {'commandId': PRESS[3], 'status': 'failed'}
    # An Android TV: through Home Assistant's own connection to it.
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    owner = MockConfigEntry(domain='androidtv_remote', unique_id='atv')
    owner.add_to_hass(hass)
    sent_text = []
    owner.runtime_data = type('Api', (), {'send_text': lambda self, text: sent_text.append(text)})()
    device = dr.async_get(hass).async_get_or_create(config_entry_id=owner.entry_id, identifiers={('androidtv_remote', 'atv')})
    er.async_get(hass).async_get_or_create('media_player', 'androidtv_remote', 'atv', suggested_object_id='philips_4k_tv', device_id=device.id, config_entry=owner)
    hass.states.async_set(PHILIPS, 'on', {})
    philips = {'id': TV, 'box': None, 'screen': PHILIPS, 'kidsRules': False, 'bedtimes': []}
    bridge.selected = list(bridge.selected) + [PHILIPS]
    await take(bridge, logic.validate_tvs(tvs_payload([press(4, 'text', text='Lanterns')], tvs=[philips])))
    assert sent_text == ['Lanterns'] and sent(aioclient_mock, '/v1/home-bridge/tvs/report')[-1] == {'commandId': PRESS[4], 'status': 'done'}
    # Text only with typing; letters, not control characters; 80 at most.
    for bad in ({'action': 'text'}, {'action': 'text', 'text': ''}, {'action': 'text', 'text': 'a\nb'}, {'action': 'text', 'text': 'x' * 81},
                {'action': 'key', 'key': 'enter', 'text': 'x'}, {'action': 'text', 'text': 5}):
        with pytest.raises(logic.BridgeError):
            logic.validate_tvs(tvs_payload([press(5, **bad)]))


async def test_a_slow_tv_holds_up_nothing(hass: HomeAssistant, aioclient_mock, monkeypatch):
    # 1.7.2 (TK, Nov 24: presses after the TV went off never ran): a press runs beside the rest, at most TV_PRESS_SECONDS,
    # and the ones behind it still run.
    from custom_components.kinekt import const
    monkeypatch.setattr(const, 'TV_PRESS_SECONDS', 0.2)
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    calls = tv_services(hass)
    stuck = asyncio.Event()

    async def never(call):
        calls.append(('turn_on', ROKU, {}))
        await stuck.wait()
    hass.services.async_register('media_player', 'turn_on', never)
    await asyncio.wait_for(bridge.take_tvs(logic.validate_tvs(tvs_payload([press(0, 'on'), press(1, 'volume_up')]))), 0.1)
    await bridge.tv_presses_done()
    assert calls == [('turn_on', ROKU, {}), ('volume_up', SAMSUNG, {})]
    assert [r['status'] for r in sent(aioclient_mock, '/v1/home-bridge/tvs/report')] == ['failed', 'done']
    stuck.set()
    # Whatever a TV's integration raises: that press failed, the next still runs.
    async def broken(call):
        raise RuntimeError('synthetic')
    hass.services.async_register('media_player', 'media_play_pause', broken)
    await take(bridge, logic.validate_tvs(tvs_payload([press(2, 'play_pause'), press(3, 'volume_down')])))
    assert [r['status'] for r in sent(aioclient_mock, '/v1/home-bridge/tvs/report')][-2:] == ['failed', 'done']


def test_roku_addresses_and_channels_are_checked():
    assert logic.roku_host('10.0.0.203') == '10.0.0.203' and logic.roku_host('roku.local') == 'roku.local'
    assert logic.roku_host('10.0.0.203/evil') is None and logic.roku_host(None) is None and logic.roku_host('') is None
    assert logic.roku_channel(ROKU_APPS, 'Netflix') == '12' and logic.roku_channel(ROKU_APPS, 'hbo max') == '61322'
    assert logic.roku_channel(ROKU_APPS, 'Hulu') is None and logic.roku_channel(None, 'Netflix') is None


async def test_a_samsung_key_uses_its_own_names(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    calls = tv_services(hass)
    alone = {'id': TV, 'box': None, 'screen': SAMSUNG, 'kidsRules': False, 'bedtimes': []}
    await take(bridge, logic.validate_tvs(tvs_payload([press(0, 'key', key='back'), press(1, 'key', key='replay')], tvs=[alone])))
    # Back is KEY_RETURN on a Samsung; it has no Replay, so that one fails.
    assert calls == [('send_command', 'remote.samsung_tv', {'command': ['KEY_RETURN']})]
    assert [r['status'] for r in sent(aioclient_mock, '/v1/home-bridge/tvs/report')] == ['done', 'failed']


async def test_bedtime_turns_it_off_and_kids_rules_keep_it_off(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    calls = tv_services(hass)
    hass.states.async_set(SAMSUNG, 'on', {'friendly_name': 'Samsung'})
    now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
    local = now.astimezone(DENVER)
    bedtime = {'id': BEDTIME, 'off': local.strftime('%H:%M'), 'until': (local + datetime.timedelta(hours=9)).strftime('%H:%M'), 'days': [1, 2, 3, 4, 5, 6, 7], 'pausedOn': None}
    await bridge.take_tvs(logic.validate_tvs(tvs_payload(tvs=[a_tv([bedtime], kids_rules=True)])))
    await bridge.run_tv_bedtimes(now + datetime.timedelta(seconds=5))
    assert calls == [('turn_off', SAMSUNG, {})]
    # Turned back on a minute later (kids' rules): off again; not again within the minute; then again.
    hass.states.async_set(SAMSUNG, 'on', {'friendly_name': 'Samsung'})
    await bridge.run_tv_bedtimes(now + datetime.timedelta(minutes=2))
    await bridge.run_tv_bedtimes(now + datetime.timedelta(minutes=2, seconds=30))
    assert calls == [('turn_off', SAMSUNG, {})] * 2
    hass.states.async_set(SAMSUNG, 'on', {'friendly_name': 'Samsung'})
    await bridge.run_tv_bedtimes(now + datetime.timedelta(minutes=3, seconds=30))
    assert len(calls) == 3
    # Kids' rules off: bedtime turns it off once, and then it stays on if someone wants it.
    calls.clear()
    other = dict(bedtime, id='7d2b8f3c-0000-4000-8000-0000000000e3')
    hass.states.async_set(SAMSUNG, 'on', {'friendly_name': 'Samsung'})
    await bridge.take_tvs(logic.validate_tvs(tvs_payload(tvs=[a_tv([other], kids_rules=False)])))
    await bridge.run_tv_bedtimes(now + datetime.timedelta(minutes=1))
    hass.states.async_set(SAMSUNG, 'on', {'friendly_name': 'Samsung'})
    await bridge.run_tv_bedtimes(now + datetime.timedelta(minutes=5))
    assert calls == [('turn_off', SAMSUNG, {})]


async def test_a_paused_night_leaves_the_tv_alone(hass: HomeAssistant, aioclient_mock):
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    calls = tv_services(hass)
    hass.states.async_set(SAMSUNG, 'on', {'friendly_name': 'Samsung'})
    now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
    local = now.astimezone(DENVER)
    bedtime = {'id': BEDTIME, 'off': local.strftime('%H:%M'), 'until': (local + datetime.timedelta(hours=9)).strftime('%H:%M'), 'days': [1, 2, 3, 4, 5, 6, 7],
               'pausedOn': local.date().isoformat()}
    await bridge.take_tvs(logic.validate_tvs(tvs_payload(tvs=[a_tv([bedtime], kids_rules=True)])))
    await bridge.run_tv_bedtimes(now + datetime.timedelta(minutes=1))
    await bridge.run_tv_bedtimes(now + datetime.timedelta(minutes=5))
    assert calls == []


def test_kinekt_tv_settings_are_checked():
    good = tvs_payload([press(0, 'key', key='up')], [a_tv([{'id': BEDTIME, 'off': '21:30', 'until': '07:00', 'days': [7, 1], 'pausedOn': None}], True)])
    clean = logic.validate_tvs(good)
    assert clean['tvs'][0]['bedtimes'][0]['days'] == [1, 7] and clean['commands'][0]['key'] == 'up'
    assert logic.validate_tvs(None) == {'timezone': None, 'commands': [], 'tvs': None}
    bad = [
        tvs_payload([press(0, 'key', key='power')]),  # not a key Kinekt sends
        tvs_payload([press(0, 'reboot')]),
        tvs_payload([press(0, 'app')]),  # an app with no name
        tvs_payload([dict(press(0, 'on'), tvId='7d2b8f3c-0000-4000-8000-00000000ffff')]),  # a TV it wasn't told about
        tvs_payload(tvs=[dict(a_tv(), box='light.porch')]),  # only media players
        tvs_payload(tvs=[dict(a_tv(), box=None, screen=None)]),
        tvs_payload(tvs=[a_tv([{'id': BEDTIME, 'off': '21:30', 'until': '21:30', 'days': [1], 'pausedOn': None}])]),
        tvs_payload(tvs=[a_tv([{'id': BEDTIME, 'off': '25:00', 'until': '07:00', 'days': [1], 'pausedOn': None}])]),
        tvs_payload([press(0, 'watch', search='Lanterns\n')]),
    ]
    for payload in bad:
        with pytest.raises(logic.BridgeError):
            logic.validate_tvs(payload)


def test_bedtime_nights_match_kinekt():
    """The same nights as packages/domain/src/home-tvs.ts: a 9:30 PM bedtime on Sundays is kept off until 7 AM Monday;
    a 12:30 AM one is kept off until 7 AM the same morning."""
    tv = a_tv([{'id': BEDTIME, 'off': '21:30', 'until': '07:00', 'days': [7], 'pausedOn': None}], True)
    sunday = datetime.datetime(2026, 11, 22, 21, 31, tzinfo=DENVER)
    assert logic.kept_off(tv, sunday, 'America/Denver') == datetime.datetime(2026, 11, 23, 7, 0, tzinfo=DENVER)
    assert logic.kept_off(tv, sunday + datetime.timedelta(hours=9, minutes=30), 'America/Denver') is None
    assert logic.kept_off(tv, sunday - datetime.timedelta(minutes=2), 'America/Denver') is None
    late = a_tv([{'id': BEDTIME, 'off': '00:30', 'until': '07:00', 'days': [1], 'pausedOn': None}], True)
    assert logic.kept_off(late, datetime.datetime(2026, 11, 23, 3, 0, tzinfo=DENVER), 'America/Denver') == datetime.datetime(2026, 11, 23, 7, 0, tzinfo=DENVER)
    assert logic.kept_off(dict(tv, kidsRules=False), sunday, 'America/Denver') is None


async def test_device_list_leaves_out_a_tvs_cast_only_twin(hass: HomeAssistant, aioclient_mock):
    """1.7.1 (TK, Nov 22: "Tv shows twice"): a Samsung's DLNA renderer ("[TV] Samsung…") can't turn on or change volume."""
    entry, bridge = await tv_bridge(hass, aioclient_mock)
    from homeassistant.helpers import entity_registry as er
    er.async_get(hass).async_get_or_create('media_player', 'dlna_dmr', 'dlna-1', suggested_object_id='tv_samsung_6_series')
    hass.states.async_set('media_player.tv_samsung_6_series', 'idle', {'friendly_name': '[TV] Samsung 6 Series'})
    await bridge.share_catalog({'operationId': '7d2b8f3c-0000-4000-8000-0000000000aa', 'expiresAt': iso(datetime.timedelta(minutes=2))})
    [catalog] = sent(aioclient_mock, '/v1/home-bridge/catalog')
    ids = [e['entityId'] for e in catalog['entities']]
    assert ROKU in ids and SAMSUNG in ids and 'media_player.tv_samsung_6_series' not in ids


async def test_an_answer_in_pieces_is_read_whole():
    # 1.7.3 (Nov 26: arrows and Spotify did nothing; "Unterminated string" at char 1312): Kinekt's answer can arrive in
    # pieces; it is read to the end, and one past the limit is still refused.
    from custom_components.kinekt import bridge as bridge_module

    class Content:
        def __init__(self, pieces):
            self.pieces = list(pieces)

        async def read(self, n):
            return self.pieces.pop(0)[:n] if self.pieces else b''

    class Response:
        def __init__(self, pieces):
            self.status, self.content = 200, Content(pieces)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def __init__(self, pieces):
            self.pieces = pieces

        def request(self, *args, **kwargs):
            return Response(self.pieces)

    body = json.dumps({'etag': 'x', 'tvs': {'commands': [{'key': 'down'}] * 40}}).encode()
    pieces = [body[:1312], body[1312:2000], body[2000:]]
    assert await bridge_module.kinekt_request(Session(pieces), 'https://kinekt.test', 'synthetic', '/v1/home-bridge/wait') == json.loads(body)
    big = [b'"' + b'a' * bridge_module.LIMIT, b'a"']
    with pytest.raises(logic.BridgeError):
        await bridge_module.kinekt_request(Session(big), 'https://kinekt.test', 'synthetic', '/v1/home-bridge/wait')


def test_reconnects_only_shared_sensors_and_well_formed():
    """#543: Kinekt asks to reconnect a stuck appliance; the add-on takes only a shared sensor, by a proper id."""
    from custom_components.kinekt.logic import BridgeError as Refused, validate_reconnects
    washer = 'binary_sensor.laundry_room_ge_washer_laundry_end_of_cycle'
    asked = {'reconnects': [{'id': '3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e', 'entityId': washer}]}
    assert validate_reconnects(asked, [washer]) == [{'id': '3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e', 'entityId': washer}]
    assert validate_reconnects({'entityIds': [washer]}, [washer]) == []
    for bad in ({'reconnects': [{'id': 'x', 'entityId': washer}]},
                {'reconnects': [{'id': '3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e', 'entityId': 'lock.front_door'}]},
                {'reconnects': [{'id': '3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e', 'entityId': 'sensor.not_shared'}]},
                {'reconnects': 'all'}):
        try:
            validate_reconnects(bad, [washer, 'lock.front_door'])
        except Refused:
            continue
        raise AssertionError(f'took {bad}')


async def test_cameras_report_whether_they_answer_and_their_battery(hass: HomeAssistant, aioclient_mock):
    """1.14 (#669): each motion camera's switch is reported, reachable or not and since when, with the battery on its
    own device (a camera that died with its battery stays offline until charged by hand)."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    devices, entities = dr.async_get(hass), er.async_get(hass)
    owner = MockConfigEntry(domain='ring', unique_id='ring-account')
    owner.add_to_hass(hass)
    for unique, name in (('cam-new', 'backyard_2'), ('cam-old', 'backyard')):
        device = devices.async_get_or_create(config_entry_id=owner.entry_id, identifiers={('ring', unique)})
        entities.async_get_or_create('switch', 'ring', unique + '-motion', suggested_object_id=f'{name}_motion_detection', device_id=device.id, config_entry=owner)
        entities.async_get_or_create('sensor', 'ring', unique + '-battery', suggested_object_id=f'{name}_battery', device_id=device.id, config_entry=owner)
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('switch.backyard_2_motion_detection', 'on', {'friendly_name': 'Backyard Motion detection'})
    hass.states.async_set('sensor.backyard_2_battery', '18', {'device_class': 'battery', 'unit_of_measurement': '%'})
    hass.states.async_set('switch.backyard_motion_detection', 'unavailable', {'friendly_name': 'Backyard Motion detection'})
    hass.states.async_set('sensor.backyard_battery', 'unavailable', {'device_class': 'battery'})
    hass.states.async_set('switch.porch_light', 'on')
    kinekt(aioclient_mock)
    await setup(hass, aioclient_mock)
    [report] = sent(aioclient_mock, '/v1/home-bridge/report')
    assert 'cameras' in report['features']
    cameras = report['cameras']
    assert [c['entityId'] for c in cameras] == ['switch.backyard_2_motion_detection', 'switch.backyard_motion_detection']
    assert cameras[0]['available'] is True and cameras[0]['battery'] == 18 and cameras[0]['name'] == 'Backyard Motion detection'
    assert cameras[1]['available'] is False and cameras[1]['battery'] is None
    assert all(datetime.datetime.fromisoformat(c['since']).tzinfo for c in cameras)
    # Nothing but the camera's state and battery: no shared readings beyond what the family picked.
    assert 'porch' not in json.dumps(cameras)


# 1.16: air purifiers and fans (#792; TK, Dec 31: "Schedules for when it's on off low med hi… Filter life").
PURIFIER = {'preset_modes': ['sleep'], 'preset_mode': None, 'percentage': 100, 'percentage_step': 100 / 3, 'supported_features': 57}


def fans(commands=(), routines=()):
    return {'timezone': 'America/Denver', 'commands': list(commands), 'routines': list(routines)}


def a_fan_tap(command, n=1, entity='fan.bedroom'):
    return {'id': f'7d2b8f3c-0000-4000-8000-0000000002{n:02d}', 'entityId': entity, 'command': command, 'expiresAt': iso(datetime.timedelta(minutes=5))}


def purifier(hass, obeys=None):
    """A Core 200S as Home Assistant's own integration has it: its fan, its filter and the button that starts it over."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    obeys = obeys if obeys is not None else {'now': True}
    entry = MockConfigEntry(domain='vesync')
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={('vesync', 'x1')}, model='Core200S', name='Bedroom')
    registry = er.async_get(hass)
    for domain, key, name in (('fan', 'x1', 'bedroom'), ('sensor', 'x1-filter-life', 'bedroom_filter_lifetime'), ('button', 'x1-reset', 'bedroom_reset_filter')):
        registry.async_get_or_create(domain, 'vesync', key, device_id=device.id, suggested_object_id=name)
    hass.states.async_set('sun.sun', 'above_horizon')
    hass.states.async_set('fan.bedroom', 'on', PURIFIER)
    hass.states.async_set('sensor.bedroom_filter_lifetime', '0', {'unit_of_measurement': '%'})
    hass.states.async_set('button.bedroom_reset_filter', 'unknown')
    calls = []

    async def handle(call):
        calls.append((call.service, {k: v for k, v in call.data.items() if k != 'entity_id'}))
        if not obeys['now']:
            return
        if call.service == 'press':
            hass.states.async_set('sensor.bedroom_filter_lifetime', '100', {'unit_of_measurement': '%'})
            return
        state, now = hass.states.get('fan.bedroom').state, dict(hass.states.get('fan.bedroom').attributes)
        if call.service == 'set_percentage':
            state, now = 'on', {**now, 'percentage': call.data['percentage'], 'preset_mode': None}
        elif call.service == 'set_preset_mode':
            state, now = 'on', {**now, 'percentage': None, 'preset_mode': call.data['preset_mode']}
        else:
            state = 'on' if call.service == 'turn_on' else 'off'
        hass.states.async_set('fan.bedroom', state, now)
    for service in ('turn_on', 'turn_off', 'set_percentage', 'set_preset_mode'):
        hass.services.async_register('fan', service, handle)
    hass.services.async_register('button', 'press', handle)
    return calls


async def with_purifier(hass, mock, obeys=None):
    calls = purifier(hass, obeys)
    chosen = {'entityIds': ['sun.sun', 'fan.bedroom']}
    kinekt(mock, config=chosen, wait={'etag': 'e1', 'config': chosen, 'effects': [], 'fans': fans(), 'checkInSeconds': 600})
    entry = await setup(hass, mock)
    bridge = entry.runtime_data
    assert await until(lambda: bridge.etag == 'e1')
    bridge.revoked = True
    return bridge, calls


async def test_a_purifier_says_how_it_is_set_and_its_filter(hass: HomeAssistant, aioclient_mock):
    bridge, _calls = await with_purifier(hass, aioclient_mock)
    report = sent(aioclient_mock, '/v1/home-bridge/report')[-1]
    assert 'fans' in report['features']
    assert report['fans'] == [{'entityId': 'fan.bedroom', 'levels': ['sleep', 'low', 'medium', 'high'], 'level': 'high', 'model': 'Core200S', 'filter': 0, 'canReset': True}]
    # Nothing else about it leaves: its filter isn't among the shared readings.
    assert [s['entityId'] for s in report['states']] == ['sun.sun', 'fan.bedroom']
    hass.states.async_set('sensor.bedroom_filter_lifetime', 'unavailable')
    assert bridge.fans(['fan.bedroom'])[0]['filter'] is None


async def test_a_purifier_is_set_from_kinekt_once(hass: HomeAssistant, aioclient_mock):
    bridge, calls = await with_purifier(hass, aioclient_mock)
    taps = [a_fan_tap('sleep', 1), a_fan_tap('low', 2), a_fan_tap('medium', 3), a_fan_tap('high', 4), a_fan_tap('turn_off', 5), a_fan_tap('reset_filter', 6)]
    await bridge.take_fans(logic.validate_fans(fans(taps)))
    await bridge.take_fans(logic.validate_fans(fans(taps)))
    assert calls == [('set_preset_mode', {'preset_mode': 'sleep'}), ('set_percentage', {'percentage': 33}), ('set_percentage', {'percentage': 66}),
                     ('set_percentage', {'percentage': 100}), ('turn_off', {}), ('press', {})]
    assert [r['status'] for r in sent(aioclient_mock, 'lights/report')] == ['done'] * 6
    assert bridge.fans(['fan.bedroom'])[0]['filter'] == 100
    # It has no auto: refused here too, whatever Kinekt asks, and tried no more once the tap expires.
    await bridge.take_fans(logic.validate_fans(fans([a_fan_tap('auto', 7)])))
    assert len(calls) == 6
    await bridge.retry_lights(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=6))
    assert sent(aioclient_mock, 'lights/report')[-1]['status'] == 'failed' and len(calls) == 6


def bedtime(now, command='sleep'):
    at = now.astimezone(DENVER)
    return {'id': ROUTINE, 'entityIds': ['fan.bedroom'], 'command': command, 'at': {'kind': 'time', 'time': at.strftime('%H:%M')}, 'days': [1, 2, 3, 4, 5, 6, 7]}


async def test_a_purifier_schedule_runs_from_the_ledger_and_a_hand_wins(hass: HomeAssistant, aioclient_mock):
    obeys = {'now': False}
    bridge, calls = await with_purifier(hass, aioclient_mock, obeys)
    now = datetime.datetime.now(datetime.timezone.utc)
    bridge.ledger['fans'] = {'timezone': 'America/Denver', 'routines': logic.validate_fans(fans(routines=[bedtime(now)]))['routines']}
    await bridge.run_routines(now)
    await bridge.run_routines(now)
    assert calls == [('set_preset_mode', {'preset_mode': 'sleep'})], 'once a day'
    # It took the call and stayed on high: tried again after a minute, and it works.
    obeys['now'] = True
    await bridge.retry_lights(now + datetime.timedelta(seconds=90))
    assert len(calls) == 2 and hass.states.get('fan.bedroom').attributes['preset_mode'] == 'sleep' and bridge.ledger['lightRetries'] == []
    # Another day it doesn't, and someone sets it to low themselves (still on the whole time): left alone, nobody told.
    hass.states.async_set('fan.bedroom', 'on', PURIFIER)
    obeys['now'], bridge.ledger['fanRuns'] = False, {}
    await bridge.run_routines(now)
    hass.states.async_set('fan.bedroom', 'on', {**PURIFIER, 'percentage': 33})
    await bridge.retry_lights(now + datetime.timedelta(seconds=90))
    assert len(calls) == 3 and bridge.ledger['lightRetries'] == [] and not bridge.ledger.get('lightMisses')


async def test_a_purifier_that_never_does_its_schedule_is_told(hass: HomeAssistant, aioclient_mock):
    bridge, _calls = await with_purifier(hass, aioclient_mock, {'now': False})
    now = datetime.datetime.now(datetime.timezone.utc)
    bridge.ledger['fans'] = {'timezone': 'America/Denver', 'routines': logic.validate_fans(fans(routines=[bedtime(now)]))['routines']}
    await bridge.run_routines(now)
    await bridge.retry_lights(now + datetime.timedelta(minutes=11))
    assert [(m['entityId'], m['command'], m['routineId']) for m in sent(aioclient_mock, 'lights/missed')] == [('fan.bedroom', 'sleep', ROUTINE)]


def test_what_each_fan_can_do():
    def levels(**changes):
        return logic.fan_levels({**PURIFIER, **changes})
    assert levels() == ['sleep', 'low', 'medium', 'high']
    assert levels(preset_modes=['Auto', 'Sleep', 'Turbo']) == ['sleep', 'auto', 'low', 'medium', 'high']
    assert levels(percentage_step=50, preset_modes=None) == ['low', 'high']
    assert levels(percentage_step=100, preset_modes=[]) == [] and levels(supported_features=48, preset_modes=[]) == [], 'only on and off'
    assert levels(percentage_step='x') == ['sleep']
    for count in range(2, 11):
        step = {**PURIFIER, 'percentage_step': 100 / count}
        for level in logic.fan_levels(step)[1:]:
            _service, data = logic.fan_service(level, step)
            assert logic.fan_level('on', {**step, 'percentage': data['percentage']}) == level, (count, level)
    smooth = {**PURIFIER, 'percentage_step': 1}
    assert [logic.fan_level('on', {**smooth, 'percentage': p}) for p in (10, 33, 66, 90)] == ['low', 'low', 'medium', 'high']
    assert logic.fan_level('on', {**PURIFIER, 'percentage_step': 20, 'percentage': 40}) is None, 'a speed between'
    assert logic.fan_level('off', PURIFIER) is None and logic.fan_level('on', {**PURIFIER, 'preset_mode': 'turbo'}) is None
    assert logic.fan_service('auto', PURIFIER) is None


def test_fan_settings_are_checked():
    now = datetime.datetime.now(datetime.timezone.utc)
    assert logic.validate_fans(None) == {'timezone': None, 'commands': [], 'routines': []}
    for bad in ([], fans([a_fan_tap('explode')]), fans([a_fan_tap('low', entity='light.porch')]), fans([a_fan_tap('reset_filter', entity='button.restart')]),
                fans(routines=[bedtime(now, 'reset_filter')]), fans(routines=[{**bedtime(now), 'entityIds': ['fan.bedroom', 'switch.plug']}]), fans(routines=[{**bedtime(now), 'days': [0]}])):
        try:
            logic.validate_fans(bad)
        except logic.BridgeError:
            continue
        raise AssertionError(f'accepted {bad}')
    # And a fan never counts as a light.
    try:
        logic.validate_lights({**lights(), 'routines': [bedtime(now, 'turn_on')]})
    except logic.BridgeError:
        return
    raise AssertionError('a fan among the lights')


def test_up_to_100_things_shared():
    """1.16: 100, was 30."""
    many = [f'sensor.room_{i}' for i in range(101)]
    assert logic.validate_selection({'entityIds': many[:100]}) == many[:100]
    with pytest.raises(logic.BridgeError):
        logic.validate_selection({'entityIds': many})
