import asyncio
import logging
import json

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .exceptions import ZontAuthError, ZontWsError, ZontUrlError, ZontInitError
from .zont_protocol import (
    BOILER_ADAPTER_TYPE, INTERNAL_STATE_PREFIX, apply_init_message
)
from ..const import (
    WS_TIMEOUT_REQUEST, HEARTBEAT, WS_KEY_USER, WS_KEY_AUTH, WS_KEY_IDS,
    WS_KEY_REQUEST_IDS, WS_KEY_ID, WS_KEY_REQUEST_STATE, WS_KEY_CMD,
    WS_KEY_SERVICE_CMD, WS_KEY_PASS, TIMEOUT_RECONNECT,
    INIT_SYS_COMMANDS, WS_KEY_SERVICE_CMD_RESPONSE, WS_KEY_TYPE
)

_LOGGER = logging.getLogger(__name__)


class ZontWsApi:
    def __init__(self,
            hass: HomeAssistant,
            name: str,
            url: str,
            login: str,
            password: str) -> None:
        self._hass = hass
        self.name = name
        self.url = url
        self._host = self.get_ip(url)
        self._login = login
        self._password = password
        self._session = async_get_clientsession(hass)
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._lock = asyncio.Lock()
        self.is_connected = False
        self._listener_task = None
        self._runner_task = None
        self.is_reconnecting = False
        self._callbacks = []

    @staticmethod
    def get_ip(url: str) -> str:
        try:
            ip = url.split('/')[2]
        except Exception as err:
            _LOGGER.error(f'The URL is incorrect.')
            raise ZontUrlError
        return ip

    async def connect(self) -> None:
        """Open websocket and authorize."""
        if self.is_connected:
            return

        _LOGGER.debug(f'Connecting to ZONT WS: {self._host}')

        try:
            self._ws = await self._session.ws_connect(
                url= self.url,
                ssl=False,
                heartbeat=HEARTBEAT,
                timeout=WS_TIMEOUT_REQUEST,
            )

            await self._ws.send_str(
                json.dumps(
                    {WS_KEY_USER: self._login, WS_KEY_PASS: self._password},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )                
            )

            msg = await self._ws.receive(timeout=5)

            if msg.type != aiohttp.WSMsgType.TEXT:
                raise ZontWsError(f'Invalid auth response. Host: {self._host}')

            data = msg.json()
            _LOGGER.debug(f'message from host: {self._host} -> {data}')
            if data.get(WS_KEY_AUTH) != 200:
                raise ZontAuthError(f'ZONT authentication failed! '
                                    f'Host: {self._host}')

            self.is_connected = True
            _LOGGER.debug(f'ZONT WS connected and authorized. '
                          f'Host: {self._host}')

        except Exception as err:
            await self.close()
            raise ZontWsError(f'WS connect failed: {err}. '
                              f'Host: {self._host}') from err

    async def start(self):
        if self._runner_task:
            return
        self._runner_task = asyncio.create_task(self._run())

    async def _run(self):
        """Main reconnect loop."""
        i = 0
        while True:
            _LOGGER.info(f'Start _run. Loop - {i}')
            i += 1
            try:
                await self.connect()
                await self._listen()
            except Exception as err:
                _LOGGER.warning(f'WS error: {err}')
            self.is_connected = False
            if not self.is_reconnecting:
                _LOGGER.warning(
                    f'Reconnecting in {TIMEOUT_RECONNECT} seconds...'
                )
                await asyncio.sleep(TIMEOUT_RECONNECT)
            else:
                break
        _LOGGER.info(f'Finish _run')

    async def _listen(self):
        _LOGGER.debug('WS listener started')
        async for msg in self._ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = msg.json()
                for cb in self._callbacks:
                    self._hass.async_create_task(cb(data))
            else:
                break
        _LOGGER.warning('WS listener stopped')

    def add_listener(self, callback):
        self._callbacks.append(callback)

    async def close(self):
        if self._listener_task:
            self._listener_task.cancel()
        if self._ws:
            _LOGGER.debug(f'Closing ZONT WS. Host: {self._host}')
            await self._ws.close()
        self.is_connected = False
        self._ws = None
        _LOGGER.debug(f'WS closed. Host: {self._host}')

    async def send_message(self, payload: dict[str, str | int]):
        async with self._lock:
            if not self.is_connected:
                _LOGGER.error(f'WS not connected. Host: {self._host}')
                raise ZontWsError('WS not connected')
            _LOGGER.debug(f'Host: {self._host}. ZONT WS => {payload}')
            await self._ws.send_json(payload)

    async def get_init_data(self) -> dict:
        data = {WS_KEY_SERVICE_CMD_RESPONSE: {},}

        await self.get_ids()
        deadline = asyncio.get_running_loop().time() + 2
        while asyncio.get_running_loop().time() < deadline:
            try:
                msg = await self._ws.receive(timeout=1)
            except asyncio.TimeoutError:
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            control_data = msg.json()
            _LOGGER.debug(f'ZONT WS <= {control_data}')
            if WS_KEY_IDS in control_data:
                _LOGGER.debug(f'Got ids for initialization.')
                data.update(control_data)
        if not data.get(WS_KEY_IDS):
            _LOGGER.error(f'Host: {self._host}. Init failed.')
            raise ZontInitError('Couldn`t get ids.')

        for sys_command in INIT_SYS_COMMANDS:
            await self.send_system_command(sys_command)
        for control_id in data[WS_KEY_IDS]:
            await self.get_state(control_id)

        loop = asyncio.get_running_loop()
        adapters_requested: set[int] = set()
        deadline = loop.time() + 5

        while loop.time() < deadline:
            try:
                msg = await self._ws.receive(timeout=1)
            except asyncio.TimeoutError:
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            control_data = msg.json()
            obj_id = apply_init_message(data, control_data)
            if obj_id is None:
                continue
            _LOGGER.debug(
                f'Init data updated by "{obj_id}: {control_data}"'
            )
            if (
                control_data.get(WS_KEY_TYPE) == BOILER_ADAPTER_TYPE
                and obj_id not in adapters_requested
            ):
                adapters_requested.add(obj_id)
                await self.get_internal_state(obj_id)

        await self._wait_init_internal_states(data, adapters_requested)
        return data

    async def _wait_init_internal_states(
            self, data: dict, adapter_ids: set[int]) -> None:
        """Ждёт ответы #Y для адаптеров котла при инициализации."""
        if not adapter_ids:
            return
        expected = {
            f'{INTERNAL_STATE_PREFIX}{obj_id}' for obj_id in adapter_ids
        }
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2
        while (
            expected - set(data.get(WS_KEY_SERVICE_CMD_RESPONSE, {}))
            and loop.time() < deadline
        ):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                msg = await self._ws.receive(timeout=min(remaining, 1))
            except asyncio.TimeoutError:
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            apply_init_message(data, msg.json())

    async def get_ids(self, obj_type: int = 255):
        """Request list of object IDs."""
        await self.send_message({WS_KEY_REQUEST_IDS: obj_type})

    async def get_state(self, obj_id: int):
        """Request object state."""
        _LOGGER.debug(f'Host: {self._host}. Get state for id: {obj_id}')
        await self.send_message({WS_KEY_ID: obj_id, WS_KEY_REQUEST_STATE: 0,})

    async def get_internal_state(self, obj_id: int):
        """Request internal object state (#Y<id>?)."""
        _LOGGER.debug(
            f'Host: {self._host}. Get internal state for id: {obj_id}'
        )
        await self.send_system_command(f'#Y{obj_id}')

    async def send_command(self, obj_id: int, command: int):
        """Send command to object."""
        await self.send_message({WS_KEY_ID: obj_id, WS_KEY_CMD: command})

    async def send_system_command(self, command: str):
        """Send system command."""
        await self.send_message({WS_KEY_SERVICE_CMD: f'{command}?'})
