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
| `esphome:3#sensor.humidity`, `esphome:3#binary_sensor.door` | A sensor on ESPHome device 3, asked directly without Home Assistant |

Topics are read from the broker in the settings (`mqtt_enabled`, `mqtt_broker` and so on), the one the MQTT relay and MQTT
smart plugs use. A name with `+` or `#` in it isn't a topic. A device that sends only when something changes should send
its messages retained, else its sensor is empty after a restart until the next one.

For an on/off sensor on a topic, the words on, true, 1, yes, open, detected and wet count as on, and off, false, 0, no,
closed, clear and dry as off. Zigbee2MQTT's `contact` is true for a closed door, so its alert is on `off`.

ESPHome devices are added with their address and, when their configuration has one under `api:`, their encryption key. The
engine keeps one connection to each (port 6053) and only reads: numbers and on/off sensors. A device sends a value when it
changes, and the connection comes back by itself after a restart or a network fault. The key is stored encrypted and never
sent back. A name such as `drybox.local` needs mDNS on the engine's network; an IP address always works. When one device has
two sensors with the same id on different sub-devices, the first is used.

A sensor that can't be read gives no opinion: it never alerts and never holds a print. That is so when Home Assistant,
the broker or the device is away, and before a topic's first message.

- `GET /api/v1/ha-sensors/overview`: every sensor with its reading.
- `POST /api/v1/ha-sensors/` and `POST /api/v1/location-ha-sensors/`: add one to a printer or a storage location.
- `GET`, `POST /api/v1/esphome-devices/`, `PATCH`, `DELETE /api/v1/esphome-devices/{id}`: the ESPHome devices. One is added once
  it answered, and removed when no sensor reads it. `GET /api/v1/esphome-devices/{id}/entities`: its sensors.
- `GET /api/v1/ha-sensors/entities`: what Home Assistant has. `GET /api/v1/ha-sensors/mqtt-topic?topic=`: the values in a topic.
