"""Разбор ответов локального протокола ZONT."""

from dataclasses import dataclass

SCMD_DELIMITER_COLON = ':'
SCMD_DELIMITER_DOLLAR = '$'
INTERNAL_STATE_PREFIX = '#Y'
RESP_NO_DATA = '!'
INVALID_RAW_VALUE = 0xFFFF
BOILER_ADAPTER_TYPE = 6

WS_KEY_FAILED = 'failed'
WS_KEY_ID = 'id'
WS_KEY_SERVICE_CMD_RESPONSE = 'scmdres'

# Биты регистра status (y[0]) адаптера цифровой шины (type=6)
BOILER_STATUS_NO_ADAPTER_LINK = 0x01
BOILER_STATUS_NO_BOILER_LINK = 0x02
BOILER_STATUS_LINK_LOST_EVENT = 0x04
BOILER_STATUS_BOILER_FAILURE = 0x08
BOILER_STATUS_FAILURE_EVENT = 0x10

# OpenTherm Data-ID 0 (Status) в ответе #Y адаптера.
# На реальном контроллере ZONT (адаптер котла, id=20600) наблюдалось:
#   горелка выключена: Data-ID 0 = 0x5102 (младший байт 0x02)
#   горелка включена:  Data-ID 0 = 0x510A (младший байт 0x0A)
# Т.е. признак работы горелки — бит 0x08.
OPENTHERM_STATUS_DATA_ID_INDEX = 0
OPENTHERM_STATUS_FLAME_BIT = 0x08


def split_scmd_response(raw: str) -> tuple[str | None, str]:
    """Разделяет строку scmdres на ключ команды и значение ответа.

    Ответы на команды #S имеют формат ``#S7:<value>``, а ответы на
    внутренние команды #Y — ``#Y<id>$<value>``. Возвращает (None, raw),
    если разделитель не найден.
    """
    if not isinstance(raw, str):
        return None, ''
    for delimiter in (SCMD_DELIMITER_COLON, SCMD_DELIMITER_DOLLAR):
        if delimiter in raw:
            key, value = raw.split(delimiter, maxsplit=1)
            return key.strip(), value
    return None, raw


@dataclass(frozen=True)
class BoilerInternalState:
    """Внутреннее состояние адаптера цифровой шины (#Y, type=6)."""

    status: int | None
    parameters_mask: int | None
    opentherm_values: tuple[int | None, ...]

    @property
    def link_lost(self) -> bool | None:
        """Есть ли потеря связи с адаптером или котлом."""
        if self.status is None:
            return None
        return bool(
            self.status & (BOILER_STATUS_NO_ADAPTER_LINK
                           | BOILER_STATUS_NO_BOILER_LINK)
        )

    @property
    def opentherm_status(self) -> int | None:
        """Значение OpenTherm Data-ID 0 (status byte) или None."""
        if self.parameters_mask == 0:
            return None
        if len(self.opentherm_values) <= OPENTHERM_STATUS_DATA_ID_INDEX:
            return None
        value = self.opentherm_values[OPENTHERM_STATUS_DATA_ID_INDEX]
        if value is None or value == INVALID_RAW_VALUE:
            return None
        return value

    @property
    def is_flame(self) -> bool | None:
        """Работает ли горелка котла; None — достоверных данных нет."""
        if self.link_lost is None or self.link_lost:
            return None
        status = self.opentherm_status
        if status is None:
            return None
        return bool(status & OPENTHERM_STATUS_FLAME_BIT)


def apply_init_message(data: dict, control_data: dict) -> int | None:
    """Обновляет данные инициализации ZONT одним сообщением.

    Возвращает ID объекта, если сообщение содержало состояние объекта.
    """
    if not isinstance(control_data, dict):
        return None
    if WS_KEY_FAILED in control_data:
        return None
    obj_id: int | None = None
    if WS_KEY_ID in control_data:
        obj_id = control_data[WS_KEY_ID]
        current = data.get(obj_id)
        if isinstance(current, dict):
            data[obj_id] = {**current, **control_data}
        else:
            data[obj_id] = control_data
    if WS_KEY_SERVICE_CMD_RESPONSE in control_data:
        key, value = split_scmd_response(
            control_data[WS_KEY_SERVICE_CMD_RESPONSE]
        )
        if key is not None and value != RESP_NO_DATA:
            data.setdefault(WS_KEY_SERVICE_CMD_RESPONSE, {}).update(
                {key: value}
            )
    elif WS_KEY_ID not in control_data:
        data.update(control_data)
    return obj_id


def _parse_int(token: str) -> int | None:
    token = token.strip()
    if not token:
        return None
    try:
        return int(token, 10)
    except ValueError:
        return None


def parse_boiler_internal_state(raw: str) -> BoilerInternalState | None:
    """Разбирает ответ #Y<id>$... адаптера цифровой шины котла."""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw or raw == RESP_NO_DATA:
        return None
    if SCMD_DELIMITER_DOLLAR in raw:
        raw = raw.split(SCMD_DELIMITER_DOLLAR, maxsplit=1)[1]
    fields = [_parse_int(token) for token in raw.split(',')]
    status = fields[0] if len(fields) > 0 else None
    parameters_mask = fields[1] if len(fields) > 1 else None
    opentherm_values = tuple(fields[2:]) if len(fields) > 2 else ()
    return BoilerInternalState(
        status=status,
        parameters_mask=parameters_mask,
        opentherm_values=opentherm_values,
    )
