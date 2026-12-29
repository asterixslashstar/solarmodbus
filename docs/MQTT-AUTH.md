# MQTT authentication and the command token

The question this answers: **what stops someone else on the WiFi from switching
my inverter relay or moving my battery thresholds?**

Short answer: the broker's own authentication and ACLs. `command_token` is a
useful gate but it is **not** authentication, and it is important not to believe
otherwise — a security control that is misunderstood is worse than none.

## What `command_token` does

Set it under `mqtt:` in `config.yaml`:

```yaml
mqtt:
  command_token: change-me
```

Write commands then arrive on:

```
solar/<device_id>/set/<token>/<key>
```

instead of `solar/<device_id>/set/<key>`.

Two things follow, and they are the reason the token is a **topic segment**
rather than a prefix on the payload:

1. **Discovery moves with it.** Every `command_topic` this app publishes in its
   Home Assistant discovery payloads embeds the token, so HA keeps working with
   no configuration on the HA side.
2. **Anything publishing to the old topic is ignored.** A device that does not
   know the token cannot guess the topic, so casual or accidental writes
   (including a stale automation left pointing at the old topic) do nothing.

Home Assistant cannot be asked to prefix a payload for a `number` entity — the
value it sends is the number — which is why the payload-based scheme
`"<token>::<value>"` was rejected: it works for switches and silently fails for
the set points, which are the interesting targets.

## What `command_token` does *not* do

The discovery payloads are **retained and readable by any client that can
subscribe to `homeassistant/#`**, and they contain the command topics, which
contain the token. So:

- Anyone on the network who can connect to the broker and read discovery can
  also read the token and write commands.
- The token therefore stops *ignorant* writes, not *motivated* ones.

That is still worth having — it removes the entire class of "some other device
on the LAN happened to publish to `solar/.../set/relay_1`" — but it must not be
the only control.

## The control that actually matters: broker auth + ACLs

Mosquitto (2.x) config sketch. This is the boundary:

```conf
# /etc/mosquitto/conf.d/solar.conf
allow_anonymous false

# One password file; generate with: mosquitto_passwd -c /etc/mosquitto/passwd solarmodbus
password_file /etc/mosquitto/passwd

# The poller: reads everything, writes only its own tree.
acl_file /etc/mosquitto/acl

persistence true
persistence_location /var/lib/mosquitto/
```

```conf
# /etc/mosquitto/acl
# solarmodbus: the poller / firmware bridges
user solarmodbus
topic readwrite solar/#
topic readwrite homeassistant/#
topic read $SYS/#

# Home Assistant: reads state, writes commands
user homeassistant
topic read solar/#
topic readwrite homeassistant/#
```

The important property is that **ACLs are enforced by the broker, not by this
app**, so a client cannot publish to `solar/#/set/#` unless it is the identity
the broker says may. Give Home Assistant its own user, give the poller its own,
and do not share one credential between them.

### TLS

`mqtt.tls: true` in the config turns on TLS on the Python side. Without it the
username, password and token cross the WiFi in cleartext, which makes the
credential discussion academic. Mosquitto needs a `listeners` block to serve
TLS on 8883.

## Where the safety boundary actually is

Nothing above protects the battery from a bad network. The protections that do
are local and independent of MQTT:

- **Rules run in the poller / firmware**, not in HA automations. A broker outage
  cannot stop them.
- **Hysteresis is validated at load time.** An inverted engage/release pair is a
  startup error, not a relay oscillator.
- **Debounce** absorbs a momentary sag.
- **Comms loss forces the configured `safe_state`** on every relay unless the
  relay is explicitly `hold_on_comms_loss` or its rule says `on_stale: hold`.
- **The poll interval is floored by the driver map**, because Rover 40A units are
  reported to freeze under aggressive polling.

A hostile or confused client can therefore at worst move a threshold inside its
declared bounds, or turn a rule off and switch a relay — both of which are
visible (every rule publishes its reason string, and every set-point change is
logged) and both of which are bounded by the local failsafe.

## Checklist before trusting this on real hardware

1. `allow_anonymous false` on the broker.
2. Separate users for the poller, each bridge, and Home Assistant.
3. ACLs that restrict `solar/#/set/#` to the identities that need it.
4. TLS on, or the network segment isolated.
5. `command_token` set, so accidental writes and stale automations do nothing.
6. Every relay's `safe_state` chosen for what it actually switches — and
   physically verified: for DC loads, a DC-rated device, not a 10 A/250 VAC
   relay (see [firmware/README.md](../firmware/README.md)).
