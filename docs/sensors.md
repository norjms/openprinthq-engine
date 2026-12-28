# Sensors

A sensor belongs to a printer (an enclosure's door or temperature) or to a storage location (a dry box's humidity). It is
read only: nothing is switched. Each can have an alert, which colors it, sends a notification when it begins, and for a
printer can hold queued jobs until it is over.

`entity_id` says where the state comes from:

| `entity_id` | Read from |
|---|---|
| `sensor.shelf_humidity`, `binary_sensor.door` | An entity in Home Assistant (`ha_url` and `ha_token` in the settings) |
| `mqtt:zigbee2mqtt/shelf#humidity` | The value `humidity` in the JSON a topic sends. A dot goes deeper: `#battery.low`, `#list.0` |
| `mqtt:home/door` | The whole payload of a topic |

Topics are read from the broker in the settings (`mqtt_enabled`, `mqtt_broker` and so on), the one the MQTT relay and MQTT
smart plugs use. A name with `+` or `#` in it isn't a topic. A device that sends only when something changes should send
its messages retained, else its sensor is empty after a restart until the next one.

For an on/off sensor on a topic, the words on, true, 1, yes, open, detected and wet count as on, and off, false, 0, no,
closed, clear and dry as off. Zigbee2MQTT's `contact` is true for a closed door, so its alert is on `off`.

A sensor that can't be read gives no opinion: it never alerts and never holds a print. That is so when Home Assistant or
the broker is away, and before a topic's first message.

- `GET /api/v1/ha-sensors/overview`: every sensor with its reading.
- `POST /api/v1/ha-sensors/` and `POST /api/v1/location-ha-sensors/`: add one to a printer or a storage location.
- `GET /api/v1/ha-sensors/entities`: what Home Assistant has. `GET /api/v1/ha-sensors/mqtt-topic?topic=`: the values in a topic.
