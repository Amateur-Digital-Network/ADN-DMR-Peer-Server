# echo

Echo on a **private call to 9990**: speak, release the PTT, and after `delay_s` seconds the same hotspot hears the over back as a private call from 9990.

- Any number of hotspots can use it at the same time, and both slots of a repeater. Nobody else hears it.
- Transmitting again cancels the playback. If the signal is lost, it plays what it had received.
- Key-ups under half a second are ignored.
- The group echo on **TG 9990** is still the separate `adn-echo` service; both can run together.

## Configuration

The plugin is not loaded until it has a `config.yaml`. Copy the template; git ignores the copy, so updates never touch your values:

```bash
cp plugins/echo/config.example.yaml plugins/echo/config.yaml
systemctl reload adn-server
```


| Key | Default | Role |
|-----|---------|------|
| `enabled` | `true` | `false`: private calls to 9990 are treated like any other private call |
| `max_record_s` | `60` | Longest over kept (1–120 s); the rest of a longer one is not played back |
| `delay_s` | `2` | Pause before the playback (0–10 s) |

It answers 9990 without any permission entry. To use another ID, grant it in `adn-server.yaml`:

```yaml
PLUGINS:
  send:
    echo:
      private_ids: [9990]
```

## Tests

```bash
cd plugins/echo
PYTHONPATH=../../src python3 -m pytest tests/ -q
```
