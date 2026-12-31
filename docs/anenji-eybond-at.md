# Anenji / SmartESS collector support (`eybond_at`)

Reads an Anenji inverter through the EyBond/SmartESS Wi-Fi collector it ships
with, over the local network. No cloud account, no dongle swap, no router
changes.

**Status as of 2026-08-21:** proven end to end on real hardware. A live Anenji
was onboarded through Home Assistant running in a Docker container, and a
reading reached Svitgrid:

```json
{ "inverterId": "ha-9d17a7fc5fc0", "source": "edge",
  "gridVoltageL1": 231.8, "gridFrequency": 50.03,
  "loadVoltageL1": 233.4, "loadPower": -2.0,
  "inverterTemperature": 26.0,
  "gridPower": 0.0, "batteryPower": 0.0, "batterySoc": 5.0, "pvPower": 0.0 }
```

`sync_state = sent`. The path from a register to the cloud works.

**Battery, PV and load remain unexercised.** The bench unit has none of that
hardware attached, so those registers read zero and their addresses are still
`IDENTIFIED` rather than `CONFIRMED`. Two values are worth knowing about:

* **`batterySoc` reads 5 with no battery attached** (register 229), and that
  value reaches the cloud even with `hasBattery: false`. Anything downstream
  that treats it as a real state of charge would raise a low-battery alert
  against a battery that does not exist.
* **`pvVoltage1` reads 27.3 V with no panels** (register 219) -- a floating
  MPPT input.

## How it works

The collector is a TCP **client**. It dials its vendor cloud and never listens,
so nothing can poll it. It does implement one unauthenticated UDP command,
`set>server=<ip>:<port>;` on port **58899**, which re-points it at a server of
our choosing. We become that server on TCP **8899**.

```
add-on  --UDP 58899-->  collector      "dial me instead"
collector --TCP 8899->  add-on         one session, the collector's only one
add-on  --optional-->   vendor cloud   relay, so SmartESS keeps working
```

Measured: the collector dialled in **0.6 seconds** after the first announce.

## The protocol, as measured

Two protocols share the one socket:

| | |
| --- | --- |
| Control | AT-text lines. `AT+CMD?` query, `AT+CMD=value` write, `AT+CMD:value` reply |
| Data | **Bare Modbus RTU.** No wrapper, no length prefix, no transaction id |
| Framing | AT ends at CRLF; Modbus length is derived from the function code and byte count |
| Concurrency | Strictly serialized. 84/84 Modbus and 67/67 AT pairs over 89 polling cycles |

**There is no transaction id.** A response is matched to its request by order
and by nothing else. That single fact shapes the whole design: our own reads
are interleaved *between* the vendor cloud's, never concurrent with them, and a
frame that cannot be attributed ends the connection rather than being guessed
at.

## Choosing the register map

**Never from the brand or the model name.** Anenji ships at least two
platforms: the 12 kW split-phase is SRNE ASF-HF, and the SmartESS family clones
EASUN/ISolar SMG II. Inside SMG II the map is versioned again, by a protocol
number the device reports at register **184**.

Our bench unit reports **11**. The most complete published SMG II map documents
protocols 3 to 6 and calls register 202 "Total Grid Current" — which would make
an idle inverter draw 238 A. On protocol 11 it is AC voltage and reads 228.4 V.

So the map is dispatched from the device, and an unrecognised protocol number
**publishes nothing**. Decoding on a guess produces plausible numbers, which is
the failure nobody notices.

| Register | Meaning |
| --- | --- |
| 171 | Device type, packed BCD. `0x7803` matches the firmware prefix |
| 184 | **Protocol number** — selects the register map |
| 186 (12 regs) | Serial number, ASCII |
| 626 (8 regs) | Firmware string, ASCII |

## Configuration

Set `harvest_config` on the inverter:

```json
{
  "protocol": "eybond_at",
  "listen_port": 8899,
  "slave_id": 1
}
```

| Key | Default | Notes |
| --- | --- | --- |
| `protocol` | — | Must be `eybond_at` |
| `listen_port` | 8899 | Our TCP listener. 0 lets the OS choose |
| `announce_target` | `255.255.255.255` | Set a unicast address when broadcast cannot reach the collector |
| `advertised_ip` | auto-detected | The address we tell the collector to dial. **Required for HA in a bridge-mode container** |
| `announce_port` | 58899 | The collector's fixed command port |
| `slave_id` | 1 | Modbus slave of the inverter behind the collector |
| `inverter_serial` | none | Which inverter this is, for an SMG II. See "Several inverters" |
| `collector_pn` | none | The same for a PI30 inverter: the PN of its stick. See "Anern (PI30)" |
| `cloud_proxy_host` | none | Vendor cloud to relay to. See below |
| `cloud_proxy_port` | none | Required whenever the host is set |

### Home Assistant must be reachable on the local network

The collector opens a connection **to** Home Assistant on TCP 8899. That is
the one hard requirement, and it is a property of the INSTALL, not of this
integration — nothing in here can publish a port on a container it is running
inside.

| Install method | Works out of the box? |
| --- | --- |
| Home Assistant Operating System | Yes — runs on the host |
| Home Assistant Supervised | Yes |
| Home Assistant Container, `--network=host` | Yes — this is what the official Docker instructions use |
| Home Assistant Core (venv) | Yes |
| Home Assistant Container, bridge + `-p 8123:8123` | **No** — 8899 is not exposed |

For the last case the fix is `--network=host`, or `-p 8899:8899` plus the
addresses the onboarding form asks for. On Docker Desktop for Mac and Windows
host networking reaches the virtual machine rather than the local network, so
publishing the port is the only option there.

Onboarding detects this and says so, rather than silently finding nothing.

**And it does not rely on detecting the cause.** Container ranges are
recognised so the useless scan is skipped, but a VirtualBox NAT adapter
(`10.0.2.15`), a host-only adapter (`192.168.56.x`), a VLAN that does not
carry broadcast, a port 8899 already in use and an inverter that is switched
off all look identical from inside. Enumerating isolation schemes is a losing
game, so **any** empty discovery leads to the same form, naming the address
and port actually in use and listing what to check.

### Finding the collector

**You do not need its IP.** The announce is a broadcast to
`255.255.255.255:58899`, so every collector on the LAN hears it and dials in.
On the bench unit that took **0.6 seconds**, before we knew which host it was.

Three cases where that is not enough:

**Home Assistant in a bridge-mode container.** `default_local_ip()` returns the
*container's* address (172.x). The collector cannot reach it, so it never
connects — and there is no error, because the announce was sent successfully.
Set `advertised_ip` to the host's LAN address.

**Broadcast that does not cross a VLAN.** Set `announce_target` to the
collector's address. To find it, the decisive test is a UDP port-state probe:
a host with 58899 closed replies with ICMP port-unreachable, and a collector
stays silent. `tools/anenji-probe/` in the main repo does this; on the bench
LAN it ruled out 24 of 26 hosts in one pass. An OUI lookup corroborates —
the bench collector is a Shenzhen SC Technologies MAC and drops every TCP
port, which is what an EyBond collector looks like from outside.

**More than one collector on the same LAN.** Handled: one hub serves them
all. See "Several inverters" below.

Once a collector has connected the hub remembers its address, so a missing
one can be recalled by unicast without disturbing the others.

**The announce is demand-driven, and that is not cosmetic.** Measured
2026-08-20: a collector that receives `set>server=` while already connected
**redials**. Announcing every 3 s produced **18 reconnects in 45 seconds**;
announcing only while someone is missing produced **one**, held for the whole
window. So:

| State | Announce |
| --- | --- |
| Someone expected is missing, never seen | Broadcast |
| Someone expected is missing, address known | Unicast to that one only |
| All expected connected | Silence |

The unicast case is what stops one dead inverter making the healthy ones
churn.

### The vendor relay is off by default

Relaying keeps the customer's SmartESS app working, and we want that. But the
vendor host belongs to the collector, not to us — the bench unit answers
`AT+CLDSRVHOST1` with `dtu_ess.eybond.com,18899,TCP`, while others in this
family use `m2m.eybond.com` or `iot.eybond.com`. Hardcoding one would relay
some customers' traffic to a cloud that is not theirs.

`discover_upstream(link)` reads the endpoint from the device, for callers that
want to enable the relay automatically.

**With the relay off, the SmartESS app stops receiving data** while the add-on
holds the collector.

## The contract that matters most

**A dead, refusing, or throttled vendor cloud must never tear down the
collector session.**

This was learned by breaking it. On 2026-08-20 a hand-rolled proxy coupled the
two: an ordinary cloud disconnect closed the collector socket, the collector
redialled, the proxy opened a fresh cloud connection, the cloud closed it again
— **19 collector reconnects in 43 seconds**. With the two decoupled, one
collector session held for a **full hour** across roughly fifty cloud
disconnects.

`test_a_dead_upstream_never_tears_down_the_collector_session` and
`test_an_upstream_that_connects_then_hangs_up_leaves_the_collector_alone` both
exist for that. The second one matters more: the real cloud *accepted*, ran a
handshake, and then closed, and the first test alone did not catch a teardown
on close.

## Modules

| File | Role |
| --- | --- |
| `at_codec.py` | AT-text line protocol |
| `modbus_rtu.py` | CRC16, read requests, response parsing |
| `demux.py` | Frame boundaries on the shared socket |
| `scheduler.py` | Whose turn it is on the serialized line |
| `link.py` | Sockets: announcer, listener, isolated vendor relay |
| `identity.py` | Read the identity block, dispatch the map |
| `register_map.py` | The protocol-11 map, with per-field confidence |
| `reader.py` | One poll cycle |
| `harvest.py` | The loop, feeding the existing reading pipeline |
| `setup.py` | Config translation and startup |

Everything except `link.py` is pure: no sockets, no clock, no Home Assistant
imports.

## Confidence, and what is still unproven

`register_map.py` marks every field. `CONFIRMED` means verified against a live
value on hardware; `IDENTIFIED` means the address comes from a map that matched
our hardware everywhere it could be checked, but which we have not exercised.

**Confirmed:** grid voltage, grid frequency, output voltage, inverter
temperature.

**Identified, not confirmed:** battery voltage, current, power, SOC; PV
voltage, current, power; load power; grid power. All of these read zero on the
bench unit because it runs from a wall socket with no battery, no panels, and
no load. **Zero is undecidable, not evidence.**

Also unresolved: whether daily energy counters exist. The protocol documents
daily PV generation at register **702**, and our sweep read it as zero with no
panels attached.

See `docs/inverter-registers-deye-vs-anenji.md` and
`docs/inverter-research/2026-08-20-anenji-smg-ii-register-families.md` in the
main svitgrid repo for the measurements behind all of this.

## The first reading lands with onboarding

The harvest loop does **not** sleep the poll cadence while waiting for a
collector. It blocks on the hub's change signal and reads as soon as one is
identified.

That is not a refinement. Measured 2026-08-20: the loop's first tick ran
**0.6 s before** the collector connected, so it correctly skipped -- and then
slept the full 300 s cadence while the app showed "Waiting for data" and the
pipe worked perfectly the whole time. Every fresh install hit it, because the
loop always starts before a collector has had time to dial in.

Re-measured after the fix, against a live Home Assistant:

```
21:08:40  collector connected
21:08:40  is inverter 99432604107106
21:08:40  bound to collector
21:08:40  reading appended
```

The 30 s ceiling only bounds the case where no collector ever arrives.

## Several inverters

**One hub per config entry, N sessions, routed by inverter serial.**

One listener per inverter does not work, and fails twice: every listener wants
TCP 8899 so the second and third get `address already in use`, and three
announcers each tell every collector a different port, so they flap between
servers forever.

The protocol's "one transaction at a time" rule is **per collector, not per
network** — three collectors are three independent serialized lines, and each
gets its own `CollectorSession` with its own framing buffer, scheduler and
vendor relay. Sharing a scheduler would attribute one collector's response to
another's request, and with no transaction id nothing downstream could detect
it.

### An inverter that the owner deletes in the app

The phone can take its stick back at once, so the hub must stop calling it. With
the cloud copy on, the command `remove_inverter` says so. A true island polls no
command. It compares the inverters in the answer for the outage schedule instead
(`cloud_inverters.py`, `inverterIds`). An inverter goes only when all of this is
true:

- The hub reads it through a Wi-Fi stick. An inverter on the local network stays.
- An earlier list named it.
- Two answers in a row, 5 minutes to an hour apart, leave it out, and name
  another inverter of this setup.
- No inverter was added since the first of the two.

No list (an older API), an empty one, or an error changes nothing.

### Which inverter is which

The collector says so. `harvest_config.inverter_serial` is the routing key,
matched against the serial each collector reports at register **186**. Never
connection order, never IP: order is whatever the collectors do after a power
cut, and a DHCP lease moves.

Adding one is a pick, not a form. The options flow lists what is on the LAN,
hiding serials already configured:

```
99432604107106 — phase L2 — 192.168.1.117
```

The topology comes from register **300**, read from the device:

| Value | Meaning |
| --- | --- |
| 0 | Single — standalone |
| 1 | Parallel — one bank, shared battery |
| 2 / 3 / 4 | Phase P1 / P2 / P3 of a three-phase set |

It is shown because it is the one thing a user can check against reality:
three inverters wired one per phase should read L1, L2 and L3, and three
reading "standalone" say the inverters have not been told they are a
three-phase set.

**Discovery reuses the running hub.** Opening a second listener would collide
on the port, and its broadcast would yank already-working collectors onto a
listener about to be torn down. A temporary listener is opened only when no hub
runs at all — the first EyBond inverter on the installation.

**A search on a running station calls out.** With every collector connected the
hub is silent, so a new one would never dial in. While a pairing form looks,
the hub announces at once and then every 6 seconds, three times at most, and
stops when a new collector is found. A connected one hears the call too and
redials each time, except where `announce_target` names hosts one by one.

A search takes 12 seconds. It goes on, to 45 seconds at most, only while a
collector is still being identified. For an SMG II it ends at 12 seconds when
one is found.

Every inverter on the hub shares the listener keys, so a new one takes them
from the first: one that differs stops the whole hub.

### What the topology means downstream

The hub is unchanged in every case; topology decides how Svitgrid models the
inverters, not how we talk to them.

| Reported | Modelled as |
| --- | --- |
| `Phase P1/P2/P3` | Three inverter documents, one phase each, summed by the household |
| `Parallel` | Three documents, master and slaves, `sharedBattery` |
| `Single` ×3 | Three unrelated inverters |

## Anern (PI30)

An Anern EVO-2000, 3200, 4200, 6200, 7200, 8200 or 10200 has the same stick and
speaks PI30 through it, not Modbus. It shares the hub with the SMG II inverters.

- **Identity.** PI30 gives no serial that can be relied on, so
  `harvest_config.collector_pn` is the routing key. A stick that does not tell
  its PN is closed, with the reason in the log.
- **When PI30 is tried.** Only when a configured inverter has a `collector_pn`,
  or while a pairing form looks for one of `PI30_MODELS`. Otherwise the hub
  sends the bytes it always sent.
- **Which model.** `QPIRI` gives the rated battery voltage, 12 V for the
  EVO-2000, 24 V for the EVO-3200 and EVO-4200, and 48 V for the others, and the
  size (`pi30_identity.py`). An EVO-2000 may print 1600 to 2000 W, and an
  EVO-3200 may print 3000 to 3200 W: it is not known if they print their watts or
  their volt-amperes. The picker lists only what fits the chosen model, and says
  so when the inverter has another size. A model id that the owner types leads to
  the same search. A stick on AT text is not asked, because there an inverter
  that does not answer costs the connection. It is listed without a voltage, and
  its size is not judged. One that was identified before the pairing is asked
  before it is listed.
- **Readings.** `QPIGS` every 5 minutes (`pi30_reader.py`), decoded as the phone
  does. A failed `QPIGS` posts nothing.
- **Solar inputs.** A preset gives one input, and two for the EVO-10200. Some
  EVO-8200 units have only the first. `anern_input_2.py` looks for the second
  one of these two models.
- **The EVO-2000, EVO-3200 and EVO-7200 are only read.** No real reply of them is
  known, so their settings are shown and never changed (`READ_ONLY_MODELS`), by
  the owner, a rule or an event. The ranges of the first two are not published,
  so they have no `rangeClass` in the catalogue.
- **Settings.** `Pi30StickExecutor` reads and writes them, with the catalogue
  and the refusal codes of the phone. They are read with the settings sync,
  served on `/settings`, and copied to the cloud unless the station is an
  island.
- **A write by the owner** arrives only as a signed command on the home network.
  The setter leaves once. Its result comes from a read-back, never from the ACK
  alone. A result that nothing shows is `pi30_write_unconfirmed`.
- **A rule or a calendar event** arrives only through the cloud's command queue,
  as one of the eight commands in `RULE_COMMANDS` (`pi30_rules.py`).
  `Pi30RuleExecutor` runs them. The queue takes nothing else for an Anern, and
  the island scheduler and the home network take no rule. The signature must
  name the command and the inverter, also when `envelopeEnforce` is off. The
  contract is `tests/fixtures/anern_rule_commands.json`, vendored from the
  monorepo and replayed by `tests/test_anern_rule_vectors.py`.
- **The owner's values** are in `pi30_holds.db` before a rule's setter leaves.
  Home Assistant looks at the deadlines once a minute and at each start, without
  the cloud. A stick that is away keeps its record. While the file cannot be
  used, no rule runs. A damaged file is moved aside as `.damaged-<time>`, with an
  error in the log.
- **The cloud learns how a hold ended without a command** from
  `telemetry.lastLocalRevert` of a readings batch, the field that an ED board
  uses. Readings normally go over MQTT, without `telemetry`. So when the report
  changed, the next reading goes in one HTTP batch instead (`HoldEnds` in
  `reading_sender.py`). If that fails, or gets no answer in 15 seconds, it is
  tried again after 10 seconds, then after longer and longer, up to 5 minutes
  (15 after a 401), and the readings go over MQTT in the meantime. Without a
  reading there is no batch, and the report waits: if Home Assistant reads only
  this Anern and its stick is away, the cloud learns of a value that is not back
  when the readings start again. The report has `at`, `cmdId`, `ok`, `action`,
  `error`, `left`, and the other holds in `more`. It is a state. The end stays
  in `pi30_holds.db` and is in each HTTP batch until a later hold of that
  inverter and action ends without a command. A command that takes over or ends
  the hold clears a failed end. The end of an inverter that is not read here any
  more is dropped. An older cloud keeps `at`, `cmdId` and `ok` of the first one,
  drops the rest, and takes the readings. With the cloud upload off, nothing is
  sent.
- **An Anern that leaves the setup** gets the owner's values back first
  (`pi30_leaving.py`), in 60 seconds at most. If its stick is away, the hub lets
  that stick in later for this alone, with no reading and no command.
- **A station that is deleted in the app** (the cloud answers 410) stops the hub
  at once, because the phone reads the sticks from then on (`StickHub`). When an
  event still holds a value of an Anern, the hub lets every other stick go, gives
  the value back without waiting for the end of the event, and then stops. The
  limits below apply to it too. A new pairing gets the port, and the holds.
  On a true island, which neither polls nor uploads, a 410 for its report or for
  the outage schedule means the same for its sticks. The rest of the island goes
  on. When `pi30_holds.db` cannot be read, the hub stops 10 minutes after the
  deletion, with an error in the log.
- **A stick obeys the last call it hears**, and the owner may have moved it to a
  phone. So the hub calls such a stick for 10 minutes in all, restarts included:
  from when the inverter left or its station was deleted. When the
  calls end, it logs an error and raises the repair notice, once for each hold. A
  stick that connects by itself is still served until 10 minutes after that or
  after the end of the event, whichever is later, and the notice clears itself when the values are back. Then the hold
  ends.
- **One hub has the port.** After a deletion the hub waits up to 60 seconds for
  the stick. A new pairing or another setup stops it first, in 10 seconds at
  most, and takes the hold over when it has the same stick. With a hold on
  record, hubs start one at a time (`stick_port`). The search of a pairing form
  keeps the port until it ends, so a hub that starts meanwhile cannot open it.
  With no hold on record nobody waits.
- **A repair notice belongs to one hold**, by its command id. It goes away when
  its value is back, or when a new event takes the hold over. A voltage that has
  no room to go back keeps its notice. When another inverter answers on the
  stick, the notice says that it is about the earlier one (`value_left_earlier`),
  and nothing clears it.
- **An inverter that an ED board or another source reads now** gets no write
  from Home Assistant. If a value is still owed, it logs an error and raises the
  repair notice `value_left`. It does the same when the integration is removed
  and the stick did not come.
- **A QPIRI that names no Anern EVO**, such as the zeros of an inverter that is
  still starting after a power cut, does not end a hold. The answer is
  `pi30_not_read`: nothing is written, and the next check tries again. Only the
  ratings of another EVO, another QMN or another QID end it. A QID of only
  zeros is not read either, and it is never kept as the number of the inverter.
- **A battery on its BMS.** If the last try to give a value back found that the
  BMS controls that setting, `onBms` keeps that beside the hold, and the
  notice is `value_left_bms`. It does not ask the owner to set the value.
  A later try that finds a change replaces the text of a notice that is there,
  under the same id, so one that the owner ignored stays ignored.
- **Voltages that are out of order.** No rule starts over them (`pi30_order`),
  because a restore could not put them back.
- **A downgrade below 0.40.0** during a rule leaves the rule's value on the
  inverter until the next upgrade.
- **A repeated command id** gets the first answer for 5 minutes, also while the
  first is still running. The answers are kept in memory, so a restart of Home
  Assistant forgets them.
- **A late reply.** A stick can label it with the newest transaction id. After a
  command with no answer, a setter waits until the line was quiet for 8 seconds.
- **The vendor relay** is not available for these sticks.
- **Unproven.** No real Anern has been read through this integration yet.

## Anern SPI

An Anern SPI-4000 to SPI-12000 has the same stick, but speaks neither PI30 nor
Modbus. All sizes have the model id `anern_spi`. The codec (`spi.py`) replays the
frames of the monorepo, `tests/fixtures/spi_frames.json`. They were recorded on a
12 kW unit; no unit of ours was read.

- **Identity.** `MD`, sent only after `QPI` fails and only on the binary
  framing. An inverter that answers `QPI` is never asked. The stick's PN is the
  routing key, as for PI30. A search for an EVO does not list an SPI, and the
  other way round.
- **Readings.** `spi_reader.py` posts what the phone posts. The inverter does not
  measure grid power and load, so they are absent, never 0. `mainsPresent` is its
  mains flag: no grid voltage and this flag together are an outage. Without a
  BMS there is no battery power. The local store has none, and the cloud gets
  `batteryPower: 0` with `batteryPowerMeasured: false`, because its schema needs
  the field.
- **Read only.** It is in `CLOSED_MODELS`: no settings, rules or events, on any
  way. `spi.py` has no write.
- **The panel** leaves a gap in the charts for a value that is not measured.
