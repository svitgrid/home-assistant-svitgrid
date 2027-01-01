# Changelog

## Unreleased

### Added
- **A rule can leave a socket as it is when its condition ends.** Before, every
  rule put its sockets back. In the Svitgrid app, choose "Leave it as it is"
  for the sockets of a rule.
- **On a Deye, the battery charge current of a rule can follow the battery
  level.** Set up to six steps in the Svitgrid app, for example 17 A up to 84%
  and 12 A from 85%. The rule goes back to the previous step when the battery
  falls 2% below its limit.

### Fixed
- **An Anern behind its Wi-Fi stick is asked again when it refuses a
  question.** Before, one refusal while Home Assistant identified the inverter
  ended the connection, and finding it could fail.

## 0.44.0 — 2027-01-01

### Changed
- **Home Assistant checks the settings and times that you sign.** When a rule
  includes signed limits, Home Assistant checks solar export settings, battery
  charging periods and limits for each charger before it runs a command.
  New schedules can use the calendar day after midnight. Existing signatures
  keep their previous schedule and continue to work without the new fields.
- **You can change the hours of an active second output or charging priority**
  on Anenji inverters that use protocols 3 to 6. The start and end times must
  differ. Protocol 2 still requires you to turn the priority off first.
  We tested the change in simulation. Home Assistant reads the hour back
  and reports an error if the inverter did not save it.

## 0.43.0 — 2026-12-31

### Added
- **More Anern inverters are read through their SmartESS Wi-Fi stick.** Six new
  presets name the EVO-2000, EVO-3200, EVO-7200, EVO-8200 and EVO-10200, and
  the SPI from 4 to 12 kW. Tested with simulated inverters only, not on a real
  one (svitgrid D-3743).
- **The EVO-8200 and EVO-10200 take settings, rules and calendar events**, as
  the EVO-6200 does. Rules and events need a station that uses the Svitgrid
  cloud. The EVO-2000, EVO-3200 and EVO-7200 show their readings and settings,
  and nothing changes them. The SPI shows its readings only.
- **The second solar input of an EVO-8200 or EVO-10200 is read.**
- **The size of an Anern is checked.** An inverter that reports another size
  than the model you chose is not saved, and the message says so.
- **When the battery talks to an Anern through its BMS, the settings that the
  BMS controls are locked.** If the BMS keeps your own value from coming back
  after a rule, a repair notice says that.
- **A Telegram daily report for an Anern EVO** on a station that works without
  the cloud.
- **A rule can wait before its end for another time than before its start** on a
  station that works without the cloud. A rule without this setting runs as
  before (svitgrid D-2700).

### Changed
- **On a station that works without the cloud, energy is computed from power
  when the inverter has no counter for it.** This covers solar, house and
  battery energy. Stored days that showed 0 kWh get their energy after the
  update. An inverter with counters keeps its numbers.

### Fixed
- **Grid import and export of an inverter on a Svitgrid board now show on a
  station that works without the cloud.** They appear from 14 days before the
  update. Older days have no import and export, so a total for this month or
  the previous month can cover only a part of it.
- **Yesterday's total is no longer counted again after midnight** when the
  inverter's clock is slow. Days that still have all their readings correct
  themselves. Older days stay as they are.
- **A MUST that runs the house from the battery is no longer shown as an
  outage** while the grid is on. A MUST PV19 without a battery temperature no
  longer shows 0 °C (svitgrid D-4322).
- **The first and the last reading around a change are uploaded** when a
  station's local history goes to the cloud, or when an inverter is removed
  while its history is on its way.
- **A board that asks Home Assistant for work never gets a reply that is too
  long for it.** Such a reply could lose a command (svitgrid D-4377).
- **An event on an Anern keeps your values when the inverter gives an unclear
  answer**, for example while it starts after a power cut.
- **The Svitgrid panel opens after an update** without a reload of the
  browser's saved files.

## 0.42.0 — 2026-12-28

### Changed
- **A command from the Svitgrid app can arrive faster.** Until now, Svitgrid
  told Home Assistant that a command was waiting, and Home Assistant then asked
  the cloud for it. Now the command itself can come over the connection that is
  already open, and the result goes back the same way. Svitgrid turns this on
  for Home Assistant installations step by step. You need nothing but this
  update: no new pairing, no setting and no open port (svitgrid P-159).
- **The way of today stays.** Until Svitgrid turns the direct way on for you,
  commands come as they do now. The same way is used when the open connection
  is down or a direct message gets lost. A station that works without the
  Svitgrid cloud does not use the direct way.
- **The same checks hold for a direct command.** Home Assistant runs it only
  when the Svitgrid server signed it for this installation and one of your
  trusted phones signed it where a signature is needed today. Changes to the
  trusted phones, to the pairing and to the list of inverters still come only
  the old way.
- **A command is run once, also after a restart.** Home Assistant now writes
  down that a command started before it runs it. When the same command comes
  again, by either way, it is not run again. When Home Assistant stops in the
  middle of a command, it reports after the restart that the command was cut
  off, so look at the setting in the app before you send it again.

### Fixed
- **On a station that works without the cloud, a battery rule keeps running
  until a scheduled change of the inverter's priorities is ready to start.** A
  schedule with a condition used to hold the priorities while it still waited
  for that condition (svitgrid D-4090).
- **On a station that works without the cloud, a sale to the grid on a Deye no
  longer charges the battery from the grid at the same time.** While the sale
  runs, Home Assistant turns off grid charging only in the time slots that the
  sale overlaps, and turns it on again when the sale ends. A slot that you
  change during the sale keeps your change. Save an older sale again in the app
  to get this. Not yet tested on a real inverter (svitgrid D-2603).

## 0.41.0 — 2026-12-27

### Added
- **Matter Wi-Fi sockets work through Home Assistant.** The Svitgrid app adds
  a Matter socket to a station, and this integration joins it through Home
  Assistant's own Matter integration, which must be set up first. It switches
  the socket, and it posts the state, power, voltage, current and energy every
  30 seconds. A socket that someone turns on or off by hand shows in the app at
  once. The setup code is used once, and it is never stored or logged. Adding a
  socket needs a Svitgrid app version with Matter support. Tested with one
  metering plug; other Matter devices are not tested yet (svitgrid D-3730).
- **A socket that you remove from Svitgrid stays in Home Assistant.** Remove it
  there too if you no longer want it.

## 0.40.1 — 2026-12-27

### Fixed
- **Two island events that change one setting at the same time keep each
  other's values.** When one of them ended, the setting went back to the
  owner's value even though the other one still ran (an Anenji grid or battery
  charge current, or its SOC thresholds), or to the value of the wrong event
  when three ran at once (a Deye register). Now an event that ends while
  others still hold the setting puts back the value of the one that started
  last, and the last one to end puts back the owner's value. Back-to-back and
  nested events work as before. The cloud fixed the same class in svitgrid
  D-4323.
- **Deleting or turning off a running Anenji rule gives the owner's value
  back.** A rule that changed the grid or battery charge current, or the SOC
  thresholds, left its own value on the inverter when the owner deleted it or
  turned it off while it ran. An SRNE charge and discharge schedule did the
  same. Now a cancel sends the same restore as the end of the window, and hands
  the setting to another Anenji rule that still runs on it (svitgrid D-4324).

## 0.40.0 — 2026-12-26

### Added
- **An Anern EVO-4200 or EVO-6200 is read through its SmartESS Wi-Fi stick.**
  Two new presets name the models. The integration takes the stick over on the
  local network, as it does for an Anenji, and reads the inverter every 5
  minutes. The inverter tells no serial number, so the stick's PN stands for
  it, and an Anern and an Anenji can share one Home Assistant (svitgrid
  D-3743).
- **The settings of an Anern can be read and changed from the app**, through
  its Wi-Fi stick or through an ED board that Home Assistant has adopted. Each
  change is sent once and then read back. When neither shows what happened, the
  app says so, and nothing is sent again. After a change, the settings page
  shows the new value within seconds. A change right after a restart waits up
  to 40 seconds for the stick to connect again.
- **Rules and calendar events can change an Anern EVO-4200 or EVO-6200** on its
  SmartESS Wi-Fi stick, on a station that uses the Svitgrid cloud. A rule can
  set the priorities, the two charge currents, and the voltages at which the
  inverter goes to the grid and back to the battery (svitgrid D-3743).
  On a station that works without the cloud, and on an Anern behind an ED
  board that Home Assistant has adopted, rules do not change it yet.
- **Your own values come back on time without the internet.** They are saved on
  disk before a rule changes anything, and Home Assistant gives them back when
  the rule ends, also after a restart. When the stick is away at that moment,
  the values are kept and given back when it returns. A value that you choose
  in the app or on the inverter while a rule runs stays. When the values cannot
  be saved, for example on a full disk, the rule does not run.
- **Svitgrid learns how a rule ended while it had no part in it.** When Home
  Assistant gives your values back by itself, it reports that with the next
  readings, and names a value that could not go back.
- **Your values come back before an Anern leaves Home Assistant.** When you
  remove the inverter or the integration, disable it, delete the station in the
  app, or read the inverter in another way, Home Assistant first gives back
  what a running rule changed. That takes a minute at most. If the stick is
  away, Home Assistant calls it for 10 minutes in all, and then leaves it to
  your phone. If the values are still not back, a repair notice names each
  program and your value. The notice goes away by itself if the stick returns
  before the hold ends and the values are given back.
- **Before you go back to a version below 0.40.0**, wait until no rule or event
  holds a setting of an Anern. An older version does not give your values back
  and does not read the Anern. An Anenji beside it can then reconnect about once
  a minute.
- **An inverter with a SmartESS Wi-Fi stick can be added to a station that
  already runs.** Svitgrid, Configure, "Add an inverter with a SmartESS Wi-Fi
  stick". While it looks for the new stick, a connected one may reconnect up
  to three times.
- **"Edit an inverter" changes the Wi-Fi stick**, after a stick was replaced
  or when the pairing was finished without it. It can also keep the current
  one.
- **A repair notice names an inverter whose Wi-Fi stick was never chosen**, for
  example after a pairing over the home network, where the phone cannot wait
  for the search. Until now such an inverter was silently never read.
- **An inverter that you add again through the same SmartESS Wi-Fi stick
  continues the old one.** Home Assistant now tells the Svitgrid cloud which
  stick it reads: the PN of an Anern's stick, or the serial of an Anenji. The
  cloud can then give the inverter its old place back, with its history,
  instead of a second one. The number goes along with requests that are sent
  anyway. A station that works without the cloud, or with the cloud copy off,
  does not send it (svitgrid D-4281).

### Changed
- **The rules of 0.39.1 for Wi-Fi sticks hold for an Anern's stick too**, which
  is known by its PN. While a form searches, the connected sticks are called
  at most three times, and they reconnect each time. The listener also takes
  connections on an address that you type in the form (svitgrid D-2914).
- The search for a Wi-Fi stick shows its progress. It still takes 12 seconds,
  and waits up to 45 seconds only while a stick is being recognized. When a
  stick answers that does not fit the model, or does not tell its PN, the
  screen says so instead of asking about the network.
- When no stick answers, or none fits, the screen offers to search again, to
  enter the addresses, and to finish now. The list of sticks offers the same.
  The texts about the network are translated.
- "Edit an inverter" says that it changes a Wi-Fi stick as well as sensors. Its
  title and description are in Ukrainian too.
- The first pairing is in Ukrainian to the end: the code, the waiting and the
  errors.
- "Add an inverter from Home Assistant sensors" is now called "Add an inverter
  (sensors or Wi-Fi stick)".
- A pairing with several inverters on Wi-Fi sticks asks for the stick of each.
- The integration tells the Svitgrid cloud its version when it pairs and when
  it adds an inverter. When the cloud needs a newer one, the screen names it.
- The bundled register map of the MUST PV19-4024 and PV19-6048 reads the battery
  temperature, as the map from the cloud does (svitgrid D-3242).

### Fixed
- **A refresh in the app now reads an inverter on a SmartESS Wi-Fi stick.** This
  is for every brand on such a stick. Until now Home Assistant answered that the
  refresh had worked, and the next reading still came at its usual time. When
  the stick is away, or a change of a setting takes long, Home Assistant now
  answers that the refresh failed. These inverters also get
  the "Read now" button in Home Assistant and in the Svitgrid panel.
- **A refresh in the app now reads every inverter that Home Assistant reads
  itself.** Until now only the inverter that the refresh named was read, and the
  others kept their old values. Inverters from Home Assistant entities are not
  part of this: their values come from the entities at the usual times.
  Several refreshes in a row read each inverter once more at most, and a
  refresh that waits for a busy stick no longer holds up the next command.
- **Home Assistant's log is no longer filled when the stored solar strings
  cannot be read.** The file was tried again, with a traceback, at every
  reading. It is now left alone for a minute after a failure.
- **An address typed for a Wi-Fi stick is one more place to look, not the only
  one.** A second stick, or the same one after the router gave it a new
  address, was never found again. The next pairing on a station stores the wide
  search for the sticks that are there already. If you typed the address of a
  stick before 0.40.0, open "Edit an inverter" once and pick its stick again,
  so that it is found when its address changes.
- **"Enable grid start value" of a single-phase Deye stays on while "Bat
  Supply@Grid Cut" is on.** Without the start value, the inverter has no battery
  level at which to take the grid back. Home Assistant now refuses to turn it
  off, as an ED board and the phone do, and it can turn "Bat Supply@Grid Cut"
  off. It doesn't turn that setting on yet (svitgrid D-3856).
- **A deleted station lets its Wi-Fi stick go.** After you deleted the station
  in the app, Home Assistant stopped reading an inverter on a SmartESS Wi-Fi
  stick (Anenji, Anern), but it kept calling the stick until it restarted, so
  the phone could not keep it. Now it closes the connection and stops calling
  as soon as the cloud reports the deletion. Pair Home Assistant again to read
  the inverter here (svitgrid D-3743).
- **Pair Home Assistant again right after you deleted the station, and the
  Wi-Fi stick is read.** The deleted station held the network port for up to 10
  more minutes, until the cloud told it of the deletion. The new station then
  read no stick until Home Assistant restarted. Now it starts to read as soon
  as the port is free (svitgrid D-3743).
- **One deleted inverter lets its Wi-Fi stick go, too.** When you delete one of
  several inverters in the app, Home Assistant takes an inverter on a SmartESS
  Wi-Fi stick out of its setup and does not wait for that stick any more. With
  the cloud copy off this takes up to about 10 minutes online. The other
  inverters are read as before (svitgrid D-3743).
- **An island lets its Wi-Fi stick go, too.** With the cloud copy off, Home
  Assistant did not notice that you removed the station or the integration in
  the app, and kept calling the stick. Now it stops within about 5 minutes when
  it is online. The diagnostics sensor says that the device was removed. The
  other inverters, the calendar, the history and the access of your phones on
  the home network stay (svitgrid D-3743).
- **"Add an inverter" offers the Wi-Fi stick.** The form read a connection it
  never asked for. The inverter is made from its preset, so the cloud knows its
  model and accepts its settings.
- **A reading without a grid power is stored.** On an island, a PI30 inverter
  (Edecoa, Daxtromn, Anern) that ran its load from the grid was refused with
  "impossible deficit", because an unknown grid power counted as zero.
- **A P17 inverter (Axioma) on an ED board shows the right grid direction on an
  island.** It sends the power of phase R without a sign. The integration now
  repairs it, as the Svitgrid cloud does (svitgrid D-4236).
- **An impossible temperature is left out on an island**, as in the cloud: a
  Deye battery without a sensor read -100 °C (svitgrid D-4236).
- **A reading is stored when a PV string that is not set up gives power**, on an
  island as in the cloud. Its power is still left out, but the reading is no
  longer refused as an "impossible deficit" (svitgrid D-4236).
- **The power of a string on PV3 or higher is kept on an island** when the app
  sends which input each string is wired to. An ED board's reading was judged by
  the number of strings only, so one string on PV3 was stored as 0 W. This
  needs a version of the app that sends the inputs.
- **Requests from the app on the home network are checked more strictly**
  (svitgrid D-4234).
- **An address typed for Home Assistant itself is stored only when it is
  needed**, in a container or on a second network. It was kept for the whole
  station, so after Home Assistant got a new address no stick was called back.
  All the sticks of a station are told one address. So on a station with a
  stick that works without a typed one, a typed address serves the search only,
  and a stick that can reach Home Assistant only at another address is not
  called back after it drops.
- **The dialog can be closed after the code was used.** The station is created
  without the stick, instead of staying in the cloud with no integration.
- When the preset cannot be fetched during a pairing, the bundled one is used,
  so the stick is still asked about.

## 0.39.1 — 2026-12-26

### Changed
- **A Wi-Fi stick that is not paired is no longer served.** The integration
  used to keep every EyBond stick that dialled in, and kept it alive with a
  heartbeat, also a neighbour's. Now a stick whose inverter serial is not
  paired here is closed as soon as it names its serial. While an add-inverter
  form searches, such sticks are kept for 5 minutes so you can pick one, and
  for its first 15 seconds the integration calls them even when every paired
  stick is connected. With no serial configured, every stick is kept as
  before (svitgrid D-2914).
- **A second connection cannot take over a paired stick.** A connection from
  another address that names the serial of a stick already served replaces it
  only when the served stick no longer answers. A stick that reconnects from
  its own address replaces its old connection as before (svitgrid D-2914).
- **The listener uses the advertised address.** With "Home Assistant's
  address on your home network" set, the integration listens on that address
  only. When it cannot, as in a bridge-mode container, it listens on every
  address as before (svitgrid D-2914).

### Fixed
- **A missing Wi-Fi stick no longer makes a healthy one reconnect.** With two
  Anenji sticks paired and one of them off since Home Assistant started, the
  integration called the missing stick with a broadcast every 3 seconds. Every
  stick redials when it hears that call, so the healthy stick reconnected
  about 100 times in 5 minutes and its readings had gaps. Now, while some
  paired sticks are connected and others are missing, the call goes out at the
  normal rate for 30 seconds and then once a minute, as the Svitgrid app does.
  Between those calls, only addresses that reach no connected stick are
  called (svitgrid D-4229).

## 0.39.0 — 2026-12-25

### Added
- **Read-only probes for Svitgrid support.** Svitgrid's operator probe can
  send `read_inverter_settings`, `scan_registers` and `register_dump`
  unsigned for an Anenji (SMG II) inverter on an EyBond collector (svitgrid
  D-4285). The integration answers them as the ED-1 board does: holding
  register reads only (function code 03), at most 50 registers per scan,
  function code 04 refused, every block of the protocol's map for a dump. It
  never writes a register on this path, and it runs at most 12 of them an
  hour per inverter. A settings read goes to the cloud, which stores it as
  the inverter's settings mirror. Signed commands from the app work as
  before.

### Changed
- **Anenji SMG writes use Svitgrid's one identity allowlist.** Which
  settings open on which protocol 1, 2 and 11 inverter (protocol, device type
  and, where it matters, the exact firmware) now comes from
  `eybond_at/smg_identity_allowlist.json`, a copy of the file the app, the
  API and the ED-1 boards read (svitgrid D-4266). A key's codes and bounds
  limit the new word and the word the inverter holds. Every write still
  re-reads the identity first, writes one word and trusts only the read-back.
  The decisions are the same as before: a recorded test compares them over
  every identity, setting and sample word.

## 0.38.0 — 2026-12-22

### Added
- **Tuya Wi-Fi sockets are controlled on the local network.** When the
  Svitgrid API names this Home Assistant the controller of a station's Tuya
  Wi-Fi sockets, the integration switches them over the LAN (protocols 3.3,
  3.4 and 3.5), reads their power, voltage and current every 30 seconds, and
  posts the readings. A socket that changes its address is found again by its
  broadcast. The socket list, the local keys and the energy counters are kept
  in Home Assistant's storage, so the sockets keep working without the cloud.
  A local key is never logged. The API turns this on only for this version and
  later.
- **Tuya Wi-Fi sockets keep working on an island, and the app reads them over
  the LAN.** Home Assistant keeps serving the sockets from its storage when the
  cloud copy is off, and then sends the cloud nothing. It keeps each socket's
  name, its 5-minute power, voltage and current for 8 days, and today's energy
  from local midnight. The app reads them and switches a socket with its
  signed command through four routes under `/api/svitgrid/tuya/` that need the
  island key (svitgrid D-4127). No route returns a local key.

## 0.36.0 — 2026-12-10

### Added
- **GoodWe ES G2 (GW3000-6000-ES-20) can be paired.** A new preset,
  `goodwe-es-g2-v1`, names the inverter; the integration reads its registers
  itself over Modbus TCP through the inverter's Wi-Fi/LAN Kit-20 dongle. The
  preset is bundled, so a Home Assistant that pairs over the local network or
  has no cloud finds it too.

### Fixed
- **A battery's current shows in the same sign as its power** on an inverter
  that reports discharge as positive (svitgrid D-2950).
- **A large import or load is kept when the phases prove it.** A grid meter
  ahead of loads the inverter does not feed can measure far more than the
  inverter's rating; such readings were cut or dropped (svitgrid D-3024).
- **An outage rule keeps its devices off for the whole outage.** It judged the
  grid from the raw reading, so a reading without the grid relay bit could end
  the rule mid-outage (svitgrid D-2792).
- **Calendar events that change a priority profile run on the inverter.** The
  cloud's apply and restore commands were refused as unsupported before the
  inverter saw them (svitgrid D-2597).
- **The island checks the outage schedule every 5 minutes**, not every hour,
  so a warning arrives before a late-published outage starts (svitgrid D-3012).

### Changed
- The CI preset check follows the cloud's preset rules, so EyBond and Modbus TCP
  presets with no entities pass it.

## 0.35.5 — 2026-12-01

### Fixed
- **A 48 V Anenji set up as a 24 V model takes no battery voltage setting.**
  The pack voltage comes from the chosen model. Under the wrong one, an
  off-grid cutoff and a float voltage of a 24 V pack were accepted. All six
  voltage settings are now refused when the inverter holds voltages of a 48 V
  pack (svitgrid D-2829).

## 0.35.4 — 2026-12-01

### Added
- **An Anenji on protocol 2 (ANJ-6200-48PL) is read through its SmartESS
  collector.** It was refused as an unknown protocol. Its settings stay
  read-only (svitgrid D-2826).

### Fixed
- **A collector whose serial number reads blank is asked again**, up to twice,
  before it is given up (svitgrid D-2826).

## 0.35.3 — 2026-12-01

### Fixed
- **An Anenji collector is read one request at a time, and a slow one keeps
  its connection.** The integration waits up to 20 seconds for an answer, where
  it dropped the connection after 3, and pauses between requests. A late answer
  is never taken for the answer to another request. Calls to a collector that
  is gone are spaced out (svitgrid D-2826).
- **A poll that lost a grid, load, PV or Victron battery word is discarded**
  instead of being stored with a false zero. A word that never answered
  discards nothing, and after three losses in a row polls are kept again
  (svitgrid D-2958, D-2960, D-2979).
- **A three-phase Deye shows its load off grid.** When the CT side is idle, the
  load is the inverter's output legs (svitgrid D-2989). No such unit was read
  off grid by the integration yet.
- **Battery current has the same sign as battery power** on an island station
  and in the panel (svitgrid D-2663).

## 0.35.2 — 2026-11-30

### Security
- **Home Assistant refuses a value outside the rule's signed limits.** A rule
  now signs the limits of the values its commands may carry, and the time
  window they may run in. A cloud command whose value breaks a limit, that no
  limit names, or that arrives outside the window is refused, with the
  envelope switch on or off, as an ED-1 on 2.188.0 and the phone station
  already do. The reasons are `envelope_value_out_of_bounds`,
  `envelope_value_bounds_command_missing` and `envelope_outside_window`. An
  envelope with no limits is only reported as `value_bounds_missing`
  (svitgrid D-1714).

### Added
- **Directly read inverters can expose measurements as Home Assistant sensors.**
  Select an inverter in the Svitgrid panel and enable the measurements you
  want to use in dashboards or automations. Every new sensor starts disabled.
  The sensors use existing readings and make no extra inverter requests.

### Fixed
- **A dead register does not appear as a measured zero in a Home Assistant
  sensor.** The existing upload format stays the same, while the sensor shows
  unavailable for that register. The Svitgrid panel also stays open when
  enabling a sensor reloads the integration.

## 0.35.1 — 2026-11-22

### Security
- **Home Assistant refuses a planner delegation.** The planner's 30-day
  delegation was removed. A cloud command that carries one is refused with
  `command_mismatch` and reported as `planner_delegation`, with the envelope
  switch on or off, as an ED-1 on 2.184.0 and the phone station already do.
  One valid delegation used to pass any signed write on the inverters it
  listed (svitgrid D-1714, D-2486).

### Added
- **The emergency-outage rule condition is cloud-only.** A rule that waits
  for emergency outages in the region is skipped on a true island and shown
  as needing the cloud copy, like a scheduled-outage rule. Older versions
  already never run it, because an unknown condition type fails closed.

## 0.35.0 — 2026-11-20

### Security
- **Home Assistant adds a phone's key only as an ED-1 does.** A new key needs
  the signature of a key Home Assistant already holds; an unsigned first key
  is taken only by a store that has never held one, and adding the Svitgrid
  integration again is its reset. The key resync no longer adds keys, and it
  never removes them all. Revokes and clears report who signed them, and the
  uploads report the held key count, as a board does
  (svitgrid D-2336, D-2339; needs the API live since 2026-11-20).
- **An ED-1 on an island gets the owner's signature for station changes.**
  Pause, resume and inverter changes forward the phone's signature to the
  box. Zigbee removals, power-on changes and a new box's inverters, which Home
  Assistant builds itself, are signed by the phone too. A signature made for
  another command is refused (svitgrid D-2204).
- **A phone's revoke reaches the ED-1s signed**, so a removed phone loses its
  place on each box instead of filling it (svitgrid D-2380).

### Added
- **Deye settings over the LAN.** A Deye read by Home Assistant writes the
  seven settings the app offers (shutdown, restart and low battery levels, the
  grid-charge start level, max sell power and the generator port use)
  (svitgrid D-2346).

All of these keep working with older app builds: without a signature a
command goes as before.

## 0.34.2 — 2026-11-20

### Fixed
- **An ED-1's island readings go back to the cloud.** On the way back from
  an edge island, the history Home Assistant held for the board's inverters
  is uploaded too, with the history grant the app hands over on a local-only
  install; a refused grant ends the upload instead of retrying for 30 days
  (svitgrid D-2313, D-2317; needs the API live since 2026-11-20).
- **A removed station's island history still reaches its own household.**
  Removing the Svitgrid entry while an upload is unfinished hands it over:
  it finishes on that station's own key or grant and never goes to a
  household paired afterwards. The startup cleanup keeps the rows it still
  needs (svitgrid D-2341).
- **Removing the entry clears that station's island rules**, so a Home
  Assistant paired to another household no longer runs them (svitgrid D-2328).
- **An ED-1's key refusal reaches the app.** A phone the board doesn't trust
  yet gets the "board doesn't know this phone's key" message instead of a
  generic error, rules record the real reason, and the board page shows its
  uptime (svitgrid D-2323, D-2325).
- **A phone the board already trusts is no longer shown as pending** on an
  edge island (svitgrid D-2354).

## 0.34.1 — 2026-11-19

### Fixed
- **Live readings keep flowing after an edge island.** The live sender never
  sends the rows an adopted ED-1 stored in Home Assistant during the island,
  and when the cloud refuses a batch it resends it in halves, so one bad
  reading costs only itself. On 0.34.0 one such row blocked every live
  reading for about half an hour after the way back (svitgrid D-2312).
- **Island history carries outages.** The history upload works out grid
  presence from the raw samples, as the cloud does, so the island period's
  5-minute buckets and hourly totals show the outages the cloud would have
  shaded (svitgrid D-2297).

### Changed
- **A Zigbee relay shows power when it reports power.** Metering is decided
  by the relay's own readings instead of a per-model list; the list stays
  only to hide a model that reports garbage (svitgrid D-2081).

## 0.34.0 — 2026-11-19

### Added
- **Leaving an island sends Home Assistant's history to the cloud.** The first
  start with the cloud copy on after an island uploads, per inverter, the last
  7 days as 5-minute buckets, the hours back to 90 days as hourly totals, and
  older days as daily totals, through the cloud's history import. The upload
  runs beside the live sender, resumes after a restart, and ends once done or
  30 days after the return. A second island before it ends sends its own
  readings too. The cloud keeps a slot it already holds, so each kWh is
  counted once (svitgrid D-2103; needs the API with D-2101 and D-2102, live
  since 2026-11-19).

### Fixed
- Readings the Live gate holds back are marked skipped, not sent: only
  readings the cloud took count as synced (svitgrid D-2103).
- **An outage alert with no battery SOC leaves the figure out.** A battery
  with no BMS reports no SOC, and the island's Telegram alert read "is on
  battery power (0%)" or "(%)". It now drops the battery clause, in all 11
  languages (svitgrid D-2294).

### Tests
- The island scheduler's writes, restores and brand commands are checked
  against what an always-enforcing edge box authorizes for each event mode
  and custom action (svitgrid D-2288).

## 0.33.1 — 2026-11-19

### Fixed
- **Inverter settings save again on an edge island.** Home Assistant refused
  every settings write the app sent for an inverter read by an ED-1
  (`400 bad_request`), so nothing changed on LuxPower SNA, MUST, Edecoa and
  Anenji settings screens. The add-on now checks the write against the
  board's own signed event and relays it.

## 0.33.0 — 2026-11-19

### Added
- **An edge island's board is managed from the app.** Reboot, pause and
  resume, rename, factory-reset and remove a board; add, change or remove an
  inverter on it without adopting it again; and run a register dump, an
  RS-485 discover, a logger rescan or a probe. The add-on keeps the board
  state the board page needs (paused, trusted keys, serial port).
- **Island alerts by Telegram.** Battery low, critical and full; an inverter
  fault; a board or inverter that stops reporting; a rule's start and stop;
  a solar string that stops producing; and the daily and weekly energy
  reports. Each chat chooses which alerts it gets.
- **Rules on an edge island switch Zigbee sockets**, and «Lower consumption»,
  «Consume from Sun» and «Критичні пристрої» run there, with Zigbee sensor
  and socket conditions.
- **A signed-in island fetches its household's outage schedule** from the
  cloud (no readings are sent).
- A journal of island commands and rule runs on Home Assistant.
- A board's crash dump on an island is forwarded to the cloud.
- A true island reports its hourly status to the cloud.
- **Battery charge-current cap** on an island, with the model's and the
  BMS's limits and a revert after 6 hours.

### Changed
- **Cloud inverter commands are checked against their signed envelope.** The
  command must be one the owner's signature authorizes, for that inverter,
  inside its validity window. The add-on reports any mismatch on the ack, and
  refuses it only while the cloud turns enforcement on for the household,
  which it does after replaying that household's recent commands.
- A battery maintenance charge runs only when it is due, on both island paths.
- A replayed or stale signed LAN command or event write is refused.
- An idle ED-1 on a true island polls every 30 s while the app is unused.
- Island rules treat a missing home load as unknown, not 0 W.

### Fixed
- The MQTT readings publisher gets a new token after a drop and every 12 h.
- A Zigbee plug's energy today is served over the LAN instead of 0.00 kWh.
- The island settings view serves the Deye battery-mode word.
- An old board gets a clear answer instead of a silent battery sync.
- The answer to the last board's factory reset stays readable.

## 0.32.0 — 2026-11-17

### Changed
- **A Zigbee network reset carries the owner's signature to the hub.** The
  hub firmware that enforces signed commands runs `zigbee_factory_reset`
  only for the owner's signature over a payload naming the command and the
  board. The app now sends that signature with the reset, and the add-on
  forwards it to the box untouched. A signature made for any other command
  is refused with `box_signature_invalid`. A reset from an older app still
  goes out unsigned, and a hub that checks refuses it. **Update the add-on
  before that hub firmware.**
- The vendored list of commands the hub refuses unsigned now includes
  `zigbee_factory_reset`, `set_p17_hold` and `restore_p17_hold`.

## 0.31.0 — 2026-11-16

### Added
- **The add-on reads the rest of the Anenji settings menu.** Over an EyBond
  collector it now reads the settings blocks of SMG II protocols 1, 2, 3, 5
  and 6 as well as 4 and 11, plus the optional blocks that hold the rest of
  each menu. A block the inverter refuses is left out, and the app shows «—»
  for its settings instead of a 0. Settings stay writable on protocol 11
  only.
- **An edge island accepts the new hub firmware's Anenji settings.** A hub
  that reads the whole menu posts the optional blocks after the required
  ones, and the add-on stores them. A body the cloud would refuse, such as
  one missing a required block or with a block out of order, is refused here
  too. The app's onboarding snapshot follows the same rule. **Update the
  add-on before the hub firmware and the app**: an older add-on refuses an
  onboarding snapshot that carries the optional blocks.
- **The settings read sends the whole menu to the app in cloud mode.**
  Without a settings mirror in the cloud, the app sees an Anenji's settings
  only through the read command, so its result now carries the raw blocks
  as well. The app decodes every program of the inverter's own screen from
  them. A block that fails to read is left out; the named settings still
  answer.

## 0.30.0 — 2026-11-14

### Added
- **An island station can send its log to support from the app.** Support
  opens the station for 1 hour, then the owner taps «Надіслати логи в
  підтримку». Home Assistant uploads its own last 7 days, and for an ED-1
  that reports to it, the board's last 24 hours. The board's parts reach the
  cloud through Home Assistant, which used to refuse them. Nothing leaves the
  install outside an opening.
- **The add-on reads the Deye battery mode register** (3-phase 111, 1-phase
  213) with the settings sweep and sends it to the cloud, so a change made on
  the inverter's screen reaches the app before the next 30-minute heartbeat.

### Fixed
- **A Deye time-of-use write keeps the Gen battery level.** A slot's SOC
  register holds Batt in the low byte and Gen in the high byte. A Batt write
  used to zero Gen; it now keeps the live Gen byte, and a write that
  finds an invalid live slot word is refused with nothing written.

## 0.29.0 — 2026-11-12

### Added
- **The integration keeps its own log, and Svitgrid support can fetch an hour
  of it.** INFO, WARN and ERROR lines from the Svitgrid integration go to hourly
  files under `<config>/svitgrid/logs/`, kept for 7 days. API keys, tokens and
  JWTs are removed from every line. When support sends `upload_logs` for a time
  window of up to 24 hours, the integration posts that window's files to the
  cloud, the same way an ED-1 sends the log from its microSD card. Nothing
  leaves the install until that command arrives.

### Fixed
- **On a true island, the app can switch an inverter's read source over the
  LAN.** An island polls no cloud command, so `set_read_source` never reached
  it, and a station reading its Solarman logger natively could not move to the
  relay of HA's own Solarman sensors. The add-on now takes the switch at
  `POST /api/svitgrid/island/read-source`, signed like the other island LAN
  writes (svitgrid D-1848).

## 0.28.4 — 2026-11-12

### Fixed
- **An edge box on an island gets a clear refusal when it tries to upload its
  logs.** The box can now send its own hour logs from its SD card, but that
  upload is an operator command that comes through the cloud, so a box on an
  island never needs it. The add-on now answers the upload with 403
  `{"error": "island"}`, and the box records the refusal in its own log
  (svitgrid D-1844).

## 0.28.3 — 2026-11-12

### Fixed
- **An SMG II 8/11 kW inverter on an EyBond collector now reports readings.**
  An Anenji ANJ-11KW reports protocol 4 at register 184, and the add-on knew
  only protocols 1 and 11, so it refused the inverter with "unrecognised
  protocol number 4" and published nothing. Protocol 4 now decodes with the
  8/11 kW phase-block map from the Svitgrid app (svitgrid D-1781). Its
  battery, grid and PV addresses come from a published table and are not yet
  compared with the inverter's own display. Protocols 3, 5 and 6 are still
  refused.

## 0.28.2 — 2026-11-12

### Fixed
- **The readings publisher no longer floods the MQTT broker after an outage.**
  A connection attempt that timed out left its client retrying in the
  background, and a reconnect after a failed publish never stopped the old
  client. Every such client logs in under the same client id, so once the
  broker came back they pushed each other off it in a loop. On 2026-11-08 one
  install did this about 15 times a second for 5.5 hours, until Home Assistant
  restarted. The publisher now stops a client before it makes a new one, as
  the wake client has since 0.12.

## 0.28.1 — 2026-11-09

### Fixed
- **An edge box on an island reads its inverter every 10 seconds, as in the
  cloud.** The `config` block sent `pollingInterval` 60000, which the box
  applies over the `add_inverter` value, so it read the inverter once a minute
  and each reading held one sample (svitgrid#1305).
- **A switch from an idle edge box lands within about 2 seconds.** The box has
  no wake channel on the LAN, and it waited out a 30-second idle poll: 20-32 s
  on the e2e stack. The idle poll is now 2 s and the pending one 1 s.
- **A paused edge box no longer reads offline after 10 minutes.** Every box
  request stamps `lastContactAt` now, at most once a minute, not only an
  upload.

## 0.28.0 — 2026-11-06

### Fixed
- **Victron GX: grid voltage, daily PV and the BMS limits now read on every
  GX model.** A GX has assigned Modbus unit ids dynamically since Venus 2.60,
  so the fixed ids the register specs named (VE.Bus on unit 100, the solar
  charger on 247, the battery on 245) were wrong on a Cerbo GX, a Venus GX and
  a MultiPlus-II GX. Grid voltage read 0 V and daily PV was missing. A spec
  now carries `unitProbes`, and direct Modbus harvest finds the unit that
  answers each probe register, files its values under the placeholder unit,
  and caches the answer for an hour. Daily PV yield is also read at 0.1 kWh
  per step, not 0.01, so it no longer shows a tenth of the real figure.

### Removed
- `https://api-staging.svitgrid.app` is no longer an allowed cloud endpoint.
  The staging API was shut down on 2026-07-21, so a `set_cloud_endpoint`
  command naming it is now rejected.

### Changed
- The README describes setup as it works since pairing replaced YAML: install
  through HACS, add the integration, and pair it with the Svitgrid app. It
  links to the full guide at https://svitgrid.app/docs/home-assistant. The
  `configuration.yaml` instructions from v0.2.0 are gone; existing YAML
  installs keep working.

## 0.27.0 — 2026-11-04

### Removed
- **The integration no longer updates itself.** HACS installs and updates it,
  and you choose when to update and restart Home Assistant. Removed with it:
  the 12-hour GitHub release check, the automatic install and restart, the
  Svitgrid update entity, the **Automatic updates** option, and the server's
  `updateCheck` nudge over MQTT, which is now ignored. HACS shows its own
  update entity for the integration (hacs/default#13218).

## 0.26.1 — 2026-11-03

### Fixed
- The manifest passes Home Assistant's hassfest check. It declares the `http`
  dependency, and it no longer lists `aiohttp` and `cryptography`, which Home
  Assistant already ships. Nothing changes in how the integration behaves.

## 0.26.0 — 2026-11-03

### Added
- **Home Assistant hosts your edge connectors.** An ED-1 or ED-1.1 box can
  move onto a Home Assistant island and talk only to it. The box binds with a
  one-time pairing code, and a cloud claim of that code waits for your
  approval in Home Assistant. Home Assistant then stores the box's readings,
  grid events, settings, Zigbee devices and battery packs, and serves them to
  the app over your network. The app's commands, rules and phone keys reach
  the box through a local command queue. Leaving returns the box to the cloud
  (svitgrid#1200, #1201, #1203–#1210, #1215–#1217, #1229–#1235, #1249,
  #1252, #1254, #1255).
- **A box's Zigbee devices and battery packs work on the island.** The app
  reads and switches Zigbee plugs, sees sensor readings, imports pack labels
  and drivers, and removes a device from its box. Home Assistant shows them
  as read-only entities (svitgrid#1259, #1261–#1264, #1268, #1272, #1277,
  #1278, #1282).
- **Telegram alerts on an island.** Home Assistant links a Telegram chat by
  code and sends outage and grid-restored alerts itself, with no cloud. An
  outage the box confirms is sent at once. Otherwise Home Assistant waits
  5 minutes, judging the grid from per-phase voltages on a model with no
  frequency register.
- **Temperature rules on a true island.** A custom rule can use the
  inverter's temperature or the average temperature of your battery packs'
  sensors, as it can in the cloud. Packs that a phone reads over Bluetooth
  reach Home Assistant over your network and count too (svitgrid#1328,
  #1329).

### Fixed
- An edge box that binds starts clean, and a new box gets its inverters.
- A Zigbee switch the box ran updates the stored state.
- A gzip body that Home Assistant has already inflated is read correctly.
- The pairing wait follows the server's time limit (svitgrid#1209).
- `manifest.json` is read off the event loop (svitgrid#1210).

## 0.25.0 — 2026-10-28

### Added
- **The settings mirror works on every island.** The Svitgrid app can show an
  inverter's settings over the LAN for LuxPower SNA, MUST, Anenji (SMG II on
  the EyBond collector) and the Solis hybrids, as it already could for Deye,
  Sunsynk and Sol-Ark. Home Assistant reads the same settings the edge
  connector reads for each brand and keeps them in the house.
- **Settings are read on a fully local island too.** A local-only entry, or
  one with the cloud copy off, now reads its inverter's settings for the app.
  It never uploads them.
- **The app can tell why there are no settings yet.** An inverter this
  installation does not know, one whose model has nothing to configure, and
  one not read yet now get three different answers, so the app never waits
  for a read that cannot come. The installation advertises this to the app.
- **Onboarding settings for every brand.** The settings the app reads while
  it identifies a LuxPower, MUST, Anenji or Solis inverter are accepted over
  the LAN and shown straight away, as they already were for Deye.

## 0.24.0 — 2026-10-27

### Added
- **Live reporting («Наживо»).** When the household picks Live in the
  Svitgrid app, Home Assistant reads the inverter every 5 seconds and sends a
  reading only when something moved: any of PV, grid, load or battery power by
  50 W, or the battery charge by 1 %, since the last reading it sent, with a
  check-in every 30 seconds otherwise. The rule is the edge connector's, so
  both kinds of station send on the same moves. Every reading still stays in
  the local store, so the panel and the local totals are unchanged. Live
  arrives with the ingest response, the MQTT config push or the command poll,
  whichever comes first, and leaving Live returns to the chosen interval the
  same way. A send that fails waits one check-in before the next.
- **A fully local island starts in Live.** A local-only entry with no rate
  chosen in the panel reads every 5 seconds, because nothing leaves the
  house. A rate picked in the panel still wins.

### Fixed
- **The native harvest loop adopts the server's cadence after its first
  reading** (svitgrid#1117). The first sleep used the 5-minute default, so a
  new install's second reading came 5 minutes late.

## 0.23.0 — 2026-10-10

### Added
- **A guest pairs over the LAN, with no Svitgrid account.** The code the
  pairing screen shows is now accepted two ways, and the first claim wins: a
  signed-in app claims it through the cloud as before, and a guest app claims
  it on your network with `POST /api/svitgrid/pair-local`. Because the code is
  visible to anything on your network, a LAN claim needs your approval: the
  pairing dialog asks «Підключити <phone>?» / "Connect <phone>?", and nothing
  is shared until you tap Approve. If you reject it, or do not answer within
  two minutes, the pairing stays open and the phone can try again. A LAN
  pairing creates a local-only entry: nothing is sent to the cloud, and the
  app reads and controls the inverter over the LAN with its island key. Five
  wrong codes close pairing over the LAN; the signed-in app can still use the
  same code. Removing the entry also revokes the phone's keys.
- **True island: with island mode on and the cloud copy off, the cloud takes
  no part in day-to-day operation.** Home Assistant starts no command poller,
  no MQTT wake channel, no settings sync and no reading upload, so it reports
  nothing to the cloud, its version included. The app works with Home
  Assistant directly over your network. Presets and register maps are still
  read once at startup from the public endpoint, which needs no account, with
  the saved and bundled copies as the fallback. An island station paired
  through the cloud with the cloud copy off becomes a true island when you
  update; its phones, keys and calendar stay as they were. If the cloud copy
  is off but no phone holds an island key, the cloud command channel stays
  on, because nothing could reach the station otherwise.
- **The app manages a true island over your network.** Four endpoints, each
  signed by a trusted admin key on top of the phone's island key, with a
  nonce and a timestamp so a request cannot be replayed:
  `POST /api/svitgrid/island/cloud-copy` turns the cloud copy on or off,
  `POST /api/svitgrid/island/leave` leaves island mode, and
  `POST /api/svitgrid/keys/revoke` revokes a signing key and the island key
  of the phone it belongs to. `GET /api/svitgrid/island/status` (island key
  only) tells the app which of these this version serves. Turning the cloud
  copy on, or leaving island mode, restarts the cloud loops.
- **A second phone joins a station over your network.** On a Home Assistant
  that already has a station, guest or cloud-paired, the pairing screen adds
  a phone to it. The code is made on this Home Assistant and the Svitgrid
  cloud is not asked. When the phone claims the code, you choose
  **Approve with control** (it can change settings and the schedule) or
  **Approve view only** (it sees readings and history, and every change it
  sends is refused). Five wrong codes still close the pairing, and the code
  still expires after five minutes. Before, Home Assistant refused with
  `already_configured`, and without the cloud it could not show a code at
  all.
- **The app learns why an event does not run.** An event that needs cloud
  data records `skippedReason: "needs_cloud"` in its execution state, and
  the app says it does not work without the cloud copy: day planning, a
  forecast (today or tomorrow), day-ahead price or scheduled-outage
  condition, a sale or charge gated on the forecast or a price, and any
  event that waits for a scheduled outage. Such an event is skipped, never
  run without its threshold. The reason clears when the event no longer
  needs the cloud.
- **Rules run on the island.** A rule from the app's **Правила** tab (a
  custom event with `recurrence: "always"`) runs while it is enabled, with
  the API's semantics: sustain and release hysteresis, no change on a
  reading older than 15 minutes, a grid-voltage condition, and a windowed
  event on the same register pausing the rule for its window unless you
  placed the rule above it. Before, every rule raised an error on each tick
  and never ran. `GET /api/svitgrid/island/status` lists the `rules`
  capability. Each event records `lastActivatedAt` and `lastDeactivatedAt`,
  which the app shows as its history.
- **Pairing works without the cloud.** When the Svitgrid cloud cannot be
  reached, the pairing screen shows a code made on this Home Assistant instead
  of failing with "Could not reach the Svitgrid cloud". Only a guest pairing
  over the LAN can claim that code. If the internet drops after the code is
  shown, the pairing keeps waiting rather than failing.
- **`GET /api/svitgrid/local-presets`** lists the inverter presets that ship
  with the integration while a pairing is pending, for an app that cannot ask
  the cloud.
- **`/api/svitgrid/hello` reports `kind` and `localPairing`**, so the app
  offers LAN pairing only to an integration that supports it.

### Changed
- **Readings go to the cloud over MQTT, with HTTP as the backup.** The add-on
  takes its MQTT-primary switch from every ingest response's
  `mqttPublishReadings`, the way the edge firmware and the mobile harvester
  do. Before, only a `devices/{id}/config` push set it. The cloud sends that
  push only when the owner changes the reporting cadence or taps refresh, so an
  install sent over HTTP until then and went back to HTTP on every restart.
  The first batch of each session still goes over HTTP, and any reading the
  broker does not acknowledge falls back to HTTP.
- **Presets ship inside the integration.** HACS installs only
  `custom_components/svitgrid/`, so the presets never reached an install; they
  are now bundled there too. The cloud stays the source of updates.
- **Register maps for direct Modbus harvest survive without the cloud.** Every
  map the cloud returns is saved, and the integration bundles a copy of every
  map. Without the cloud, harvest starts on the saved map, or on the bundled
  one, instead of idling. When the cloud answers, its map is always used.
- **A local-only entry starts nothing that calls the cloud with a key**: no
  reading upload, command polling, MQTT wake or settings sync, so the log
  shows no 401s. It reads presets and register maps from the public endpoint
  at startup, as a true island does. Harvest, local history, the island API
  and the local calendar scheduler run as usual. Its options menu does not
  offer "Add another inverter", which registers the inverter with the cloud.
- **On a Home Assistant that already has a station, the pairing screen adds a
  phone** instead of starting a second cloud pairing. To pair the station
  with another account, remove the entry first.

### Fixed
- **A signing key revoked over your network stays revoked.** With the cloud
  copy on, the command poller kept its own copy of the trusted keys, so it
  ran cloud commands signed with a revoked key until Home Assistant
  restarted. A restart then trusted the key again, because the cloud never
  heard of the revoke. The poller now follows every change to the trusted
  keys at once, and Home Assistant records each key revoked over the LAN in
  `.storage/svitgrid`; no resync from the cloud trusts it again. To trust it
  again, pair the phone over the LAN and approve it with control. A cloud
  `add_trusted_key` for that key is refused with `key_revoked_locally`, and
  `POST /api/svitgrid/trust-key` answers 409 `key_revoked`. Removing an
  entry also untrusts the signing keys linked to its phones, but never the
  last trusted key while another entry remains.
- **A view-only phone can no longer give itself control.**
  `POST /api/svitgrid/trust-key` accepted any phone with an island key that
  proved it held the signing key it asked to trust, and a view-only phone
  holds an island key. The request is now a signed write like
  `POST /api/svitgrid/keys/revoke`: an already-trusted admin key signs
  `{action: "trust_key", keyId, publicKeyHex, nonce, ts}`. Anything else
  answers 403 `signature_invalid` or 400 `bad_request`. LAN pairing still
  trusts a phone's first key, after you approve it with control.
  `DELETE /api/svitgrid/trust-key/{id}` needed only an island key too, so a
  view-only phone could untrust any key, the last one included. It is now an
  alias of `POST /api/svitgrid/keys/revoke`: the same signed body, with
  `keyId` equal to the path, the same 409 `last_admin_key`, and the same
  record of revoked keys.
- **A device you revoke in the app is revoked in Home Assistant.** The cloud
  sends the key in `keyIdToRevoke`, and Home Assistant read only
  `signingKeyId`, so it skipped every cloud revoke as malformed and never
  acknowledged it. It now reads either field, untrusts the key at once in
  the running command poller, records it with the keys revoked over the LAN
  so no resync trusts it again, and acknowledges the command.
- **A phone paired over your network keeps control after a restart.** With
  the cloud copy on, every start and every resync replaced the trusted keys
  with the cloud's approved list, which never includes a key paired over
  the LAN. A resync now keeps the keys of phones paired over the LAN with
  control, unless they were revoked.
- **A second phone learns the station's inverters.** The answer to
  `POST /api/svitgrid/pair-local` carries `stationName` and
  `inverters: [{inverterId, modelId, name}]`, read from the entry, so a
  phone that joins an existing station can list each inverter's actions.
  The first phone's answer carries them too. The first phone may send an
  optional `modelId` with each inverter; Home Assistant stores it and
  reports it when neither the harvest config nor the preset names a model.
  Each inverter also carries `hasBattery`: true when its latest stored
  reading shows a battery's voltage, else the entry's answer (for a
  LAN-paired inverter, what the first phone sent, which replaces the
  preset's default), else null. The first phone may send `hasBattery`.
- **A battery-charge event reaches the inverter in local mode.** With direct
  Modbus harvest, a charge event or a quick charge from the app that set no
  power limit failed with `KeyError: 'powerLimit'` and never wrote a
  register. A command now writes only the fields it carries, as the edge
  device and the app do, so the slot's power limit and charge voltage keep
  the values set on the inverter. A `chargeVoltage` of 0 is not written.
- **A charge event from the cloud reaches the inverter as a whole program.**
  When the inverter's settings were synced in the last 48 hours, the cloud
  sends the six time-of-use slots as one program (`prevSlots`, no
  `slotIndex`), and the add-on failed with `KeyError: 'slotIndex'`. It now
  writes the program as the edge device does: each slot's start, power,
  voltage (not 0), SOC and charge-enable word. Bits 0 and 1 of the enable
  word come from the program; the other bits keep the inverter's own value.
- **The cloud puts your schedule back when a charge window ends.** The add-on
  reads all six slots before a battery-charge write and reports them, as the
  edge device does, and runs `restore_battery_charge`, which writes them
  back. Before, the restore was refused as unsupported, so the slots the
  window changed stayed changed. A restore that carries neither a slot table
  nor a slot index is refused rather than guessed. A battery-charge write
  that cannot read the six slots first writes nothing.
- **Writes over a Solarman logger land.** Every direct-Modbus write over
  Solarman V5 failed with `AttributeError`, because the add-on called a
  pysolarmanv5 method that does not exist. Each register is now written with
  FC16, as the edge device and the app write a Deye. A logger that closes
  the connection after each reply gets every register, not only the first.
- **A local charge event puts your schedule back exactly.** When a local
  battery-charge event ends, the add-on writes back the six slots it read
  before the charge, as the cloud does. Before, it wrote SOC 0 and left the
  event's own times in slot 1. When the slots were never read, it writes
  nothing and the app shows "Could not read the inverter's settings" on the
  event. Battery maintenance's grid fallback is restored the same way.
- **Cancelling a running local event stops it at the inverter.** Deleting or
  disabling an active event in the app now runs the event's restore first.
  Before, the add-on only dropped the event, so a charge ran until its slot
  ended. If the restore fails, the event leaves the app's list, and the
  add-on retries the restore with the usual backoff.
- **Local "sell to grid", "use battery" and battery maintenance put your
  settings back exactly.** When one of these events ended or was cancelled,
  the add-on wrote fixed values: work mode "Zero export to CT", time-of-use
  on, and solar sell off. Now each write reads the register first, the
  event keeps what the inverter held, and the restore writes exactly that.
  When a value could not be read, nothing is written for it and the app
  shows "Could not read the inverter's settings" on the event. A write
  whose register cannot be read first writes nothing.
- **Battery maintenance's grid fallback reaches the inverter in local mode.**
  When the fallback hour came after the event started, the add-on decided
  to charge from the grid and never wrote it. It now writes the charge at
  that hour, retries it if it fails, and puts your six slots back when the
  battery reaches 99 % or the window ends. A finished cycle no longer
  starts a second fallback.
- **Reads over a Solarman logger stay quiet when the logger drops the
  connection.** Reads no longer use pysolarmanv5's own reconnect, which
  raised uncaught `OSError`s in its reader thread against a logger that
  closes after each reply. A failed read range is retried once on a new
  connection, as before.
- **The cloud puts your settings back on an inverter that Home Assistant
  runs.** When a "sell to grid", "use battery" or custom event ended, the
  cloud's restores (`restore_work_mode`, `restore_solar_sell`,
  `restore_grid_charge_toggle`, `restore_sell_power_cap`, `restore_gen_force`,
  `restore_gen_port_mode`, `restore_energy_pattern`) were refused as
  unsupported, so the inverter stayed in Selling First or with time-of-use
  off. Each now runs on the matching write, and `set_energy_pattern` is
  accepted too. A sell-cap restore writes back the cap the inverter held,
  even above the 15000 W limit a new cap is held to. A solar-sell command that
  carries a work mode writes the work mode first, as the edge device does;
  when the preset cannot write the work mode, nothing is written.
- **A charge event turns off grid charge in your other time-of-use slots.**
  A battery-charge event asks for grid charge in its own slot only
  (`disableOtherSlots`), and the add-on ignored that, so another slot could
  keep charging from the grid during the event. It now clears the grid-charge
  bit of every other slot that has it, keeping the rest of the word, as the
  edge device does. The restore puts the bits back.
- **Local custom events write to the inverter.** The app saves a custom
  action as `{type, value}`, and the add-on read another shape, so a local
  custom event showed as active and wrote nothing. Work mode, solar sell, sell
  cap, time-of-use master, generator force, generator port, energy pattern
  and time-of-use slot actions now write, and the event's end puts back the
  values the inverter held. Smart-plug, EV-charger, priority-profile,
  grid-charge-current and peak-shaving actions are skipped locally.
- **Local "sell to grid" honours the battery floor, the sell cap and
  "disable time-of-use".** Selling stops at the floor and restores your
  settings, and starts again only 5 % above it, as in the cloud. The sell cap
  and time-of-use switch are written and put back. At the end, a work mode of
  Selling First is not restored when PV is below 500 W: the inverter goes to
  Zero Export To Load instead, so it does not sell the battery after sunset.
- **Overlapping local events put back your own settings.** An event that
  started while another event had changed the same setting stored that
  event's value as yours. It now takes your value from the other event. An
  event that ends while another one still holds the setting hands it back to
  that event instead of to your value; the last one to end restores yours.
- **A local event that failed partway is undone.** When some of an event's
  writes landed and one failed, the landed writes stayed on the inverter
  after the window ended or the event was cancelled. They are now put back
  when the event ends, is cancelled, or its condition goes.
- **"Use battery" in local mode clears grid charging.** It sent the field as
  `enabled` instead of `gridChargeEnabled`, so the write failed.
- **A local event whose write fails no longer shows as active.** It stays in
  its previous state, the app shows why on the event, and the add-on retries
  after 1 minute, backing off to 15 minutes. The log gets one error per
  failure, not one per retry.
- **A pairing code that expired on screen left the dialog spinning.** Home
  Assistant refuses to end a waiting step with an error, so the expiry raised
  an exception and the dialog never said the code had expired. It now does.
- **Closing the pairing dialog withdraws the code**, which the app could
  otherwise still read from `/api/svitgrid/hello`.

## 0.22.5 — 2026-10-05

### Added
- **A household with an external current transformer can map it.** The new
  optional field `gridPortPower` takes the inverter's own grid port. Map
  `gridPower` to the clamp (on a Deye with the Solarman integration,
  `sensor.inverter_external_power`) and `gridPortPower` to the port
  (`sensor.inverter_grid_power`), and the app shows import from the clamp and
  the load on the grid side of the inverter as its own branch. Set it in the
  options form for your inverter. No preset maps it, because a household
  without a clamp would send two identical figures (svitgrid#843).

### Changed
- **"Add Svitgrid" opens pairing with the mobile app directly.** The menu that
  also offered manual setup and the direct inverter connection is gone.
  Existing installs and the options flow are unchanged.

### Fixed
- **A pairing that cannot reach the inverter still creates the entry.** The
  station already exists in the cloud at that point, so the harvest loop's
  retries and diagnostics now report an unreachable inverter instead of the
  form reappearing with nothing to retry. The reachability check retries three
  times on a fresh session.
- **The first reading after pairing arrives in seconds, not five minutes.** A
  failed first poll retries on a short back-off, and "refresh" in the app now
  triggers one extra read.
- **A direct-harvest inverter paired through the app sends readings.** Its
  harvest configuration was stored with camelCase keys and the loop idled.
- **Switching cloud sync restarts the integration once, not twice.**
- **The phone that paired the add-on is listed by name** under local-mode
  devices, not as "Device paired before this update".
- **LuxPower/EG4 battery charge reads correctly.** Register 5 packs SOC and
  SOH into one word, and the add-on ignored the spec's mask, so a 70 % pack
  read as 100 %.
- **A meterless inverter, or a frame where no grid register answered, sends no
  grid figure** instead of a 0 W the app read as a measurement (svitgrid#649).

## 0.22.4 — 2026-09-12

### Changed
- **A refused pairing now hands you a new code instead of a dead end.** When
  the cloud answers 422 `no_buildable_inverter` — the app claimed this Home
  Assistant without an inverter profile — 0.22.3 explained the refusal and
  stopped. That was the wrong place to stop: the refused code stays `claimed`
  on the cloud and is rejected from then on, so the only way forward was to
  find "Add integration" again and walk the whole flow a second time. The
  add-on now calls `/ha-pairing/start` itself and shows the new code on the
  same waiting screen, under text saying that the previous claim was refused
  because the phone sent no inverter profile, that nothing was created, and
  that the app needs updating before the new code is entered. One restart
  only: a second refusal in the same pairing means the app is still the same,
  so the flow ends as it did before.

## 0.22.3 — 2026-09-11

### Fixed
- **Pairing ended with "Unknown error occurred" when the cloud refused the
  claim.** The Svitgrid cloud now answers 422 `no_buildable_inverter` when the
  app's claim named inverters none of which resolve to a preset or a manual
  spec (an app build that lost the inverter profile at claim time,
  2026-09-11). The finalize call did not catch it, so Home Assistant showed
  its generic error and the log held a traceback, with nothing telling the
  owner what happened or what to do. The refusal is now typed
  (`PairingRefused`, carrying the cloud's `code`) and the flow ends with a
  message that names the cause and the way out: nothing was created, that
  code cannot be claimed again, update the app and start the pairing again
  for a new code. Any other finalize error ends the flow as "Pairing failed"
  instead of escaping.

## 0.22.2 — 2026-09-10

Merges the 0.21.8 harvest fixes, which were written on a branch while 0.22.0
was being built from before them. 0.22.0 and 0.22.1 do NOT contain them —
anyone who installed either of those got a higher version number with the
0.21.8 fixes missing. This release is the first that carries everything.

## 0.22.1 — 2026-09-10

### Fixed
- **The Svitgrid app could not find this add-on until you had already paired
  it.** `/api/svitgrid/hello` was registered when the integration is set up,
  and Home Assistant does not set up an integration that has no configuration
  yet — so on a fresh install the endpoint answered 404, which is exactly the
  install it exists for. It is now also registered the moment you open
  Svitgrid in Home Assistant, which is when the pairing code appears, so the
  app can fill the code in for you instead of asking you to type it.

## 0.22.0 — 2026-09-10

### Added
- **A station can now carry more than one inverter from the start.** Pairing
  used to describe a single inverter, so a house with two had to pair one and
  add the other by hand afterwards. The pairing response now carries every
  inverter the Svitgrid app found, each with its own entity mapping and, on the
  direct-Modbus path, its own address.
- **An inverter added to an already-paired station arrives on its own.** The
  add-on's inverter list is written once, at pairing, and nothing re-read it
  from the cloud — so an inverter added later existed in the app and was polled
  by nothing, with no error shown anywhere. The new `add_inverter` command
  appends it and reloads.
- **`GET /api/svitgrid/hello`.** The one endpoint that answers without
  authentication, so the Svitgrid app can find this add-on on the network
  during onboarding: it reports the version, the instance name, whether the
  add-on is already paired, and how many inverters it can carry. While a
  pairing is pending it also returns the six-character code, so the app fills
  it in instead of asking you to copy it from one screen to another. The code
  is offered only during that window, and the pairing secret is never
  published.
## 0.21.8 — 2026-09-07

### Fixed
- **Battery amps read about half on a three-phase Deye or Sunsynk.** On the LV
  three-phase hybrids — `deye_sg04lp3`, `deye_sg05lp3`, `sunsynk_3phase`,
  `sunsynk_3phase_15k` — some units run two current branches on one shared DC
  bus. Register 591 carries one of them; register 594 carries the other. The
  add-on read 591 alone, so a two-branch install reported roughly half the
  current the pack was really doing, while voltage, power and state of charge
  were all correct.

  It is not fleet-wide even on one model, so the second branch is not simply
  added. It is taken only when doing so moves V x I closer to the power the
  inverter itself reports: a one-branch unit reads 594 = 0 and is left
  untouched, and a 594 holding something unrelated is pushed away from that
  power and refused.

  This release only teaches the decoder the new `battery_bus_current_2_sum`
  behaviour. Nothing changes until the matching register specs are published
  cloud-side — and they are deliberately held back until this release is out,
  because an install that meets a behaviour it does not implement refuses the
  whole spec and reports nothing at all.

  Matches the edge firmware (svitgrid#553) and the mobile harvester
  (svitgrid#558). Closes svitgrid#562.

## 0.21.7 — 2026-08-29

### Fixed
- **An install that was ever unpaired could never upload again — and
  re-pairing did not help.** When the cloud revokes a device's key (the usual
  cause: its household was deleted), it answers 410 and the add-on stops
  uploading. That state was written to disk and treated as permanent: it
  survived a restart, removing and re-adding the integration, and pairing into
  a brand-new household.

  Nothing about that was visible. Pairing still completed, the add-on still
  received a working key, and the Svitgrid device still appeared in Home
  Assistant — it simply never sent a reading, so the app waited on "waiting for
  the first data from Home Assistant" indefinitely. The add-on's own advice,
  "re-pair to resume", was wrong.

  The stop is now recorded against the device it was about. Pairing always
  creates a new device, so a new pairing starts clean. Installs already stuck
  in this state recover on upgrade, with no re-pairing and no manual cleanup:
  the add-on retries once, and the cloud decides.

## 0.21.6 — 2026-08-27

### Fixed
- **Writing an Anenji/EASUN SMG II setting never worked.** Every write this
  add-on sent used Modbus function code 06 (write single register), which does
  not exist in the SMG II protocol — it defines only 03 to read and 16 to
  write. An unsupported function code draws no reply at all, not even an
  error, so the symptom was silence followed by the collector dropping the
  connection. It looked like a dead bus or a read-only logger; it was neither.

  Writes now use function code 16, confirmed against real hardware: a register
  was set, acknowledged, read back changed, and restored.

  Note that a function-code-16 acknowledgement echoes the address and the
  number of registers written, never the value. The add-on therefore still
  re-reads the register separately rather than treating the acknowledgement as
  proof the setting took effect.

- **A refused write now says why.** The inverter answers a refusal with a
  reason — the register is read-only, the value is out of range, or the
  registers cannot be modified in the current working mode. Those reasons now
  reach the caller instead of collapsing into a generic failure. The third is
  worth knowing: with a preset battery profile selected, the inverter owns the
  charge voltages and refuses every custom value until the battery type is set
  to User.

## 0.21.5 — 2026-08-25

### Added
- **Read and write an Anenji/EASUN SMG II inverter's settings.** The add-on can
  now answer `read_inverter_settings` and `set_inverter_setting` for inverters
  reached through an EyBond/SmartESS collector, so the mobile app's Anenji
  settings screen works when the inverter is harvested by Home Assistant rather
  than by the phone.

  Which settings appear depends on the pack voltage. The catalogue was measured
  on a 24 V unit; the 48 V bounds are derived from it by doubling. A pack
  voltage with no bounds table publishes only the twelve settings that do not
  depend on one — deliberately, because a doubled charge-voltage bound is a
  cooked or flattened battery rather than a display bug.

  Every write is verified rather than assumed: the add-on re-reads the register
  and compares, because a device that echoed the request would otherwise look
  identical to one that applied it. Nothing about this write path has been
  confirmed on real hardware yet.

### Fixed
- **A truncated register read could let an unvalidated write reach a protective
  setpoint.** The check that decides whether the device's answers can be trusted
  only ever examined settings whose bounds are *derived*. On a 24 V pack nothing
  is derived, so the check reported "everything confirmed" however much of the
  read had gone missing — and the cross-field rules that protect the battery
  (float below bulk, bulk below over-voltage) were then skipped for any register
  that had not arrived. A write is now refused, naming the constraint and the
  missing register, when a short read leaves it unevaluatable.

## 0.21.4 — 2026-08-24

### Added
- **SolaX X3-Hybrid G4 support.** This platform publishes no house-load
  register — not on any revision of the vendor's protocol specification — so
  the add-on now understands a new decoding rule the cloud sends for it,
  `load_energy_balance`, which computes consumption from the energy-flow
  identity `solar − battery + grid` and clamps it at zero.

  Two things worth knowing about the number it produces. Its error term is the
  inverter's own conversion loss, so it reads slightly **high** — on the
  reference unit, 550 W against the inverter's own reported 411 W. And it is
  only as good as its three inputs: if the grid meter reading is missing, no
  load is reported at all, rather than a load that silently omits the grid.

  A SolaX is read through a third-party RS-485 gateway (an Elfin EW11 set to
  `Protocol = Modbus`, on the gateway's own port 8899), not through the
  manufacturer's cloud dongle. The factory setting of `Protocol = None` looks
  connected and decodes nothing.

## 0.21.3 — 2026-08-18

### Fixed
- **Some inverter models paired successfully, showed as configured in the app,
  and then reported nothing at all — indefinitely.** No error, no warning,
  nothing in the Home Assistant log above debug level. It affected 31 of the 70
  models Svitgrid now publishes: every SRNE, Megarevo, KSTAR and Afore, plus
  Solis 30K-5G. Three separate causes, all fixed together.

  Two of the decoding rules the cloud sends (`grid_sign_normalize` and
  `battery_power_from_vi`) were missing from this add-on, and hitting an unknown
  rule made the whole poll throw — which the harvest loop caught and hid. In the
  same change, 32-bit meter readings now honour the word order the model
  declares (`lowWordFirst`); the two Megarevo models put the low half first, and
  without this their six daily-energy totals came out word-swapped — a large,
  believable, wrong number rather than an error. These two had to ship together:
  fixing only the first would have turned a loud failure into a quiet one.

  Separately, models that read their data from *input* registers (function code
  4) were being read from *holding* registers instead — a different bank
  entirely. That is 16 Afore, 3 KSTAR and Solis 30K-5G, on 100% of their
  readings. The add-on now issues the right request, and refuses to guess if it
  ever meets a function code it cannot serve.

- **A model this add-on cannot decode, or one the cloud has no data for, now
  says so.** Previously it looked exactly like an inverter that was working
  fine: setup completed, the integration loaded, and nothing was ever published.
  The register spec is now validated when it is loaded, and any problem appears
  on the *Svitgrid Diagnostics* sensor and at error level in the log, naming the
  model. A spec that never arrives escalates to a warning after a few polls.

- **Solar generation showed 0 W forever on models that report one combined PV
  total instead of per-string power** — the four Huawei SUN2000 variants, and
  now `swatten_sih_th_10k` too. The add-on's payload builder only ever summed
  `pv1Power`..`pv6Power` into the `pvPower` figure the app displays; a model
  that reads a single `totalPvPower` register never had any of those fields to
  sum, so `pvPower` was silently defaulted to zero on every reading. It now
  falls back to the combined reading when no per-string figure is available,
  and still prefers the finer per-string sum when both are present.

- **The solar card never showed a voltage or current under a PV string.** Tap
  the sun on the dashboard and each string listed only its watts — the
  "354.0 V · 1.0 A" line underneath was blank, on every Home Assistant
  household, always. It read like a display bug in the app and was not one: the
  integration had no per-string voltage or current field at all, so there was
  nothing to point at your inverter's sensors and nothing to send. A check
  across the fleet on 2026-08-18 found the figures present on all 65 inverters
  reporting through a Svitgrid edge device and on none of the Home Assistant
  ones.

  Per-string voltage and current are now mappable fields (strings 1–4), and the
  Deye-via-Solarman presets map them for you. If your inverter was set up from
  a preset you need do nothing — the new mappings arrive on their own. If you
  mapped your sensors by hand, add them under the integration's options.

## 0.21.2 — 2026-08-07

### Fixed
- **Home Assistant logged a wall of "Detected blocking call" warnings whenever
  the Svitgrid integration was set up or reloaded.** Seven at a time, naming
  `listdir`, `read_text`, `load_default_certs` and `set_default_verify_paths`,
  all pointing at `mqtt_wake.py`. They were not cosmetic: both offenders ran
  directly on Home Assistant's event loop, so everything else in Home Assistant
  — every integration, the whole interface — was frozen for as long as they
  took. The wake-bell loop is started as an *eager* background task, meaning its
  first stretch of work runs immediately and inline rather than being scheduled
  for later, and that stretch contained two pieces of disk I/O: importing the
  MQTT library for the first time (which walks every installed package) and
  setting up TLS (which reads the system certificate store). Both now run on a
  worker thread. The TLS one also happened on every reconnect, not just at
  startup. Nothing about the MQTT connection itself changes.

### Fixed
- **Control actions stopped working after a restart, with no error anywhere.**
  Changing your charge schedule, battery settings or grid-charge switch from the
  app appeared to do nothing: the app sat spinning next to the setting you had
  just changed, the inverter never changed, and the only trace was a warning in
  the Home Assistant log — `Skipping command … not in trusted keys (cache has
  0)`. Your phone *was* approved; the integration had simply forgotten it.

  Two causes, both fixed. The list of approved phones was read back under the
  wrong name when the integration started, so it always came up empty; and
  every restart or reload overwrote the approved phones with the (usually
  shorter) list captured at the moment you first paired. Anything approved
  afterwards was lost the next time Home Assistant restarted, the add-on
  updated, or you flipped local mode or cloud sync — which is why control could
  work for a while and then quietly stop.

  Readings were never affected: telemetry is authenticated differently and kept
  arriving throughout, which is what made this so hard to spot from the app.

### Added
- **Svitgrid now repairs its own list of approved phones.** Until now that list
  could only ever be *pushed* to your Home Assistant, and nothing re-sent it —
  so once it was lost, it was lost for good. The integration now asks Svitgrid
  for the approved list when it starts, and again if a control instruction
  arrives signed by a phone it doesn't recognise. A household already stuck in
  the state described above therefore fixes itself once this version is
  installed; no support request, no re-pairing.

  Two deliberate limits: a failed check (no internet, older Svitgrid server)
  leaves your existing list untouched rather than clearing it, and an answer of
  "no approved phones at all" is ignored for the same reason — removing a phone
  still works the way it always has, through the app.

## 0.21.0 — 2026-08-05

### Added
- **You are now told when this integration is still waiting to be approved.**
  When you add Svitgrid to a home that already has an approved phone, the new
  integration's key has to be approved from the app before Svitgrid will accept
  any control instruction from it — but nothing ever said so. Everything looked
  perfectly healthy (your readings kept arriving as normal) right up until the
  moment a control action mysteriously did nothing. The **Diagnostics** sensor on
  the Svitgrid device page now says `waiting for approval — open the Svitgrid app
  -> Household -> Your devices and approve this integration`, and the message
  clears itself the moment you approve. Readings were never affected by this and
  still aren't.

  Requires the matching server release; on older servers nothing changes and no
  warning is shown.

## 0.20.1 — 2026-08-05

### Fixed
- **One unavailable sensor no longer hides all of your data.** If a single
  sensor you had mapped stopped reporting — a battery state-of-charge that
  briefly went unavailable was enough — the integration threw away the *whole*
  reading, including perfectly good solar, grid and load values. Because
  readings are stored locally before they are uploaded, this blanked both the
  Svitgrid panel inside Home Assistant *and* the app at the same time, with no
  visible error: sensors looked fine on your own dashboards, and Svitgrid simply
  showed nothing. Battery state of charge is no longer treated as essential (it
  is optional for Svitgrid — the app shows "Calculating" while it is unknown),
  so a reading now goes through whenever the values Svitgrid genuinely requires
  are there.

### Added
- **Mapped sensors that go quiet are now named instead of silently ignored.**
  A sensor you mapped that stops producing a value used to just vanish from the
  data — a dead PV sensor read as a flat 0 W with nothing anywhere explaining
  why. The **Diagnostics** sensor on the Svitgrid device page now says which
  field and which entity is affected (`ok — but no value from mapped sensor(s):
  pv1Power (sensor.victron_pv_power)`), and one matching warning is written to
  the Home Assistant log each time that set changes.

## 0.20.0 — 2026-08-04

### Added
- **Cloud sync can now be switched on again from your phone on the same WiFi,
  with no internet involved.** Re-enabling uploads previously required a command
  delivered *through the cloud* — the very connection that was switched off — so
  a household that turned cloud sync off could be left unable to turn it back on.
  The Svitgrid app now sends that change straight to the add-on over your local
  network. Same security as every other local command: it only works with a
  paired device's local key and a valid signature, so being on the WiFi is not
  enough on its own.

## 0.19.0 — 2026-08-04

### Fixed
- **"Keep data in Home Assistant" no longer forces cloud sync off for good.**
  Choosing local (island) mode always switched cloud upload off, whatever you
  picked alongside it — so "store it here *and* send it to the cloud" could only
  ever be set while first pairing, and never changed afterwards. If you ended up
  local-only, the app showed nothing once you left the house, and the only ways
  out were to give up local mode or re-pair from scratch. Turning local mode on
  now respects your cloud-sync choice, and cloud sync can be switched on or off
  at any time from the app without re-pairing or disturbing local access.

  Your data was never lost while this was happening: the add-on kept collecting
  and storing everything in Home Assistant throughout — it simply wasn't
  uploading, so only the app's away-from-home view was affected. Once cloud sync
  is switched back on, the stored backlog (up to 48h) uploads on its own.

### Added
- **`set_cloud_ingest` command.** Turns the cloud sender on or off on its own,
  without touching your local-mode key or local access. This is what makes the
  setting changeable after pairing. Older add-ons don't understand it, so the
  app only offers the switch once you're on 0.19.0 or newer.

## 0.18.0 — 2026-07-25

### Added
- **Settings sync: TOU/work-mode register mirror for Solarman/Modbus inverters
  (5-min cadence, hash-gated).** Direct-harvest inverters (native Solarman V5
  or Modbus TCP, not the relay/HA-entity path) now mirror their TOU/work-mode
  config register block to the cloud every 5 minutes, so the app can show and
  reason about the inverter's actual on-device schedule. A hash of the
  register block is cached per inverter; an unchanged block is skipped, and a
  30-minute heartbeat re-uploads even unchanged registers so the cloud copy
  never silently goes stale. A failed upload never marks the cache — the next
  cycle retries with the same block. Preset/relay-only and MQTT-only
  inverters are never read or uploaded for this.

## 0.17.1 — 2026-07-23

### Fixed
- **Failed uploads now back off instead of retrying every 5 seconds.** If the
  cloud rejected a reading — or the integration's API key had been revoked
  (for example after re-pairing from another device) — the uploader retried
  the same request every 5 seconds around the clock, silently generating tens
  of thousands of pointless requests per day. Now: a rejected API key pauses
  uploads for 15 minutes at a time (with a log message telling you to re-pair
  if it persists), other failures back off progressively (10s doubling to a
  5-minute cap, resetting on the first success), and a reading the server has
  permanently refused ten times is set aside instead of blocking newer
  readings behind it forever. Temporary server outages are unaffected:
  readings still queue locally and the full backlog (up to 48h) uploads when
  the connection recovers.

## 0.17.0 — 2026-07-20

### Added
- **Remove a device's local-mode access.** The Svitgrid app now lists every
  device holding local (island) access and lets you remove any of them.
  Previously a device that had ever paired kept access permanently — there was
  no way to revoke it. A device paired before 0.16.0 appears as an
  unidentified entry and can also be removed.

## 0.16.0 — 2026-07-20

### Changed
- **Island mode: each device keeps its own key.** Setting up island mode on a
  second device no longer signs the first device out.

### Fixed
- **Charts now use your Home Assistant timezone instead of UTC.** The Day
  chart's hourly profile was drawn on UTC hours while its axis reads as local
  time, so a household at UTC+3 saw its whole curve shifted three hours early —
  a solar peak at 08:00 rendered at 05:00. The same mismatch meant "a day" was
  fetched as the UTC day: the first three local hours of every day were missing
  from the chart and three hours of the next morning were folded onto its right
  edge. The panel now asks for your LOCAL midnight-to-midnight window, and
  each hourly/5-minute bucket carries the local hour it belongs to.

  The mobile app is unaffected by this release: it already compensates for the
  UTC window on its side, so the local window is opt-in (`local_day=1`) and
  only the panel opts in. Switching the endpoint under the app would have
  blanked its charts every night between 00:00 and 03:00, and the add-on
  auto-updates long before an app release could catch up. The new `localHour`
  field is sent to every client regardless, so the app can adopt it on its own
  schedule.
- **Month and Year bars bucket energy to local days.** `readings_daily` was
  keyed by UTC date, misattributing a few hours of energy across midnight on
  every bar. Existing rows are re-keyed once, in place, from the retained
  hourly data; days too old to re-derive are left untouched rather than
  dropped. One known cosmetic seam: at the very bottom of your history (the
  ~2-year hourly-retention floor) a small extra bar remains, overlapping the
  first re-keyed day by your UTC offset — 3 hours for Ukraine. Removing it
  would mean deleting real data that can no longer be rebuilt, so it stays.
- **DST days are handled exactly.** A local day is 23, 24, or 25 hours long
  across a transition, and the windows are computed from local midnights so no
  hour is lost or double-counted. On a fall-back day the repeated local hour is
  averaged in the Day chart rather than summed (it used to render as a 2x
  spike).

## 0.15.2 — 2026-07-15

### Fixed
- **"Refresh now" no longer gets silently dropped.** The app's poll-now
  ("Refresh now") command has no admin signature, so the command poller was
  discarding it as an "unsigned non-internal command" — which also left it
  un-acknowledged, so the device's pending-command counter stayed above zero and
  the poller re-fetched and re-skipped the same command every cycle. `poll_now`
  is now handled internally as a no-op that acknowledges success: the readings
  publisher already republishes on its own short cadence (≥5s), so there's
  nothing to force, but the acknowledgement clears the counter and stops the
  skip-loop. (No on-demand re-read yet; that would require waking the readings
  loop — tracked as a follow-up.)

## 0.15.1 — 2026-07-15

### Fixed
- **First reading now lands within seconds of setup, not minutes.** On a fresh
  install (or any restart) the add-on starts on the 5-minute idle cadence, and
  the readings publisher used to spend that whole window collecting samples
  before storing its first reading — so the app's "Waiting for data from Home
  Assistant" screen could sit there for ~5 minutes. The publisher now always
  captures and stores an immediate single-snapshot reading on its first pass
  (mirroring the edge connector's boot reading), then settles into the normal
  cadence on later iterations. While still waiting for that first reading,
  incomplete snapshots (source sensors not yet populated — common for the first
  few seconds after an HA restart) are retried every few seconds instead of
  parking a full cadence, so data appears as soon as the sensors come online.
  After the first reading the add-on also adopts the server's real cadence
  within seconds (it no longer commits to the cold-start default while the
  server response is still in flight), so readings keep flowing without a gap.

## 0.15.0 — 2026-07-15

### Changed
- **Readings now go over MQTT first, HTTPS as a safety net.** The add-on
  publishes each reading to the Svitgrid broker and waits for the broker to
  confirm it (QoS-1 acknowledgement); only readings the broker does **not**
  confirm are sent over HTTPS instead. This cuts redundant cloud round-trips
  while guaranteeing nothing is lost — any unconfirmed, disconnected, or
  timed-out reading still falls back to the HTTPS upload. The first upload
  after each restart always goes over HTTPS to bootstrap control.
- **Control now arrives over MQTT.** The reporting cadence and the
  MQTT-primary enable flag are delivered on `devices/{id}/config` (in addition
  to the existing HTTPS-response path), so a healthy install no longer needs
  the periodic HTTPS call to learn its settings.
- Off by default; Svitgrid enables MQTT-primary per install (same allowlist as
  the edge connector). Island mode is unaffected (publishing rides the cloud
  sender, which never runs in island mode).

## 0.14.0 — 2026-07-13

### Added
- **Faster cloud reads via MQTT.** The add-on now also publishes each
  cloud-sent reading to the Svitgrid broker (in addition to the normal HTTPS
  upload), so the app can serve fresh data straight from the cache instead of
  waiting on the periodic sync. It's additive and best-effort — if the broker
  is briefly unreachable, the HTTPS upload is still the source of truth, so
  nothing is lost. Off by default; Svitgrid enables it per install.
- **Island mode is unaffected.** Publishing rides on the cloud sender, which
  never runs in island mode, so a local-only install sends nothing to the
  broker.

## 0.13.0 — 2026-07-10

### Changed
- **Svitgrid panel history chart — pick your own time span.** The old fixed
  7d/30d/90d/365d buttons are replaced with a **Day / Month / Year / All-time**
  selector that changes the bar granularity to match: hourly bars for a day,
  daily bars for a month, monthly bars for a year, and yearly bars for all time.
  Step through periods with the ‹ / › arrows or tap the date to jump to any
  day, month or year. Monthly and yearly totals are rolled up locally from the
  add-on's stored daily history, so this works in island mode with no cloud
  round-trip. The Sources and Trends views remain for Month/Year/All-time; the
  Day view shows the hourly profile directly (the old tap-a-bar drill-down is
  no longer needed).
- **Toggle series on the hourly chart.** Click a legend entry (Solar / House /
  Battery / Grid) to hide or show that line; the chart rescales to what's
  visible and your choice is remembered per browser.
- **Per-metric bar colors.** The Month/Year/All-time Energy bar chart now colors
  bars by the selected metric (Generated amber, Consumed violet, Imported blue,
  Exported cyan, Battery charge/discharge green, Losses gray) instead of a flat
  gold, matching the mobile app's palette.

## 0.12.0 — 2026-07-07

### Added
- **Island mode — keep your energy data on your own Home Assistant.** The add-on
  can now serve the Svitgrid app directly over your LAN with no cloud round-trip:
  your live dashboard, charts, history and financial reports are computed on Home
  Assistant from its own stored readings. Turn it on/off from the app (or via the
  `enable_island` / `disable_island` commands); a cloud-sync toggle decides whether
  readings still flow to the cloud so forecasts, arbitrage and smart schedules keep
  working.
  - **Local history endpoint** (`GET /api/svitgrid/history`) serving hourly, daily
    and **5-minute** buckets computed live from raw readings — including the
    current, still-in-progress hour and day — with per-phase grid voltage preserved
    in the buckets. (Pairs with the Svitgrid app 1.0.12 Day-chart update.)
  - **Local financial settlement** (`settlement-input`) — pure per-hour
    import/export energy deltas with meter-reset handling, so the app's green-tariff,
    cooperative, business and active-consumer (РДН) reports compute locally.
  - **LAN trust keys** — add/revoke endpoints that pair the app's device key to the
    add-on over the local network (trust-on-first-use with proof-of-possession), so
    signed control commands work with no internet.
- **Configurable harvest cadence** (`GET`/`PUT /api/svitgrid/cadence`), with the
  polling floor lowered to 5 seconds.
- **Change the inverter connection in place** (`set_harvest_config`) — probes the
  new connection before applying it, and the change now persists across restarts.

### Fixed
- HA-Solarman battery sign is normalized on the local path — charging vs
  discharging is no longer inverted on the branded panel.
- The MQTT wake client is torn down before back-off, stopping a reconnect flood.
- Daily generator runtime is now included in the daily-counter rollup.
- Island enable/config changes reload the integration idempotently and no longer
  cancel the reading poller mid-apply.

## 0.11.0 — 2026-07-02

### Added
- Automatic updates: the integration now keeps itself on the latest GitHub release
  and restarts Home Assistant to apply it. Toggle it off under
  Settings → Devices & Services → Svitgrid → Configure → Settings.

## 0.10.1 — 2026-06-30

### Changed
- Default `api_base` for new installs is now `https://api.svitgrid.app` (prod), promoted from staging as part of the platform's 100%-to-prod cutover. Existing installs keep their stored value and are moved by the server-issued `set_cloud_endpoint` command (prod is already on the endpoint allow-list).

## 0.10.0 — 2026-06-28

### Added
- **Direct Modbus harvesting (no separate inverter integration needed).** The add-on can now talk to a supported inverter directly over its own protocol — Solarman V5 (data-logger sticks) or raw Modbus TCP (Victron, Huawei, Solplanet) — decoding readings itself instead of only relaying existing Home Assistant sensor entities. Set it up from the Svitgrid phone app: choose **Home Assistant → Direct**, run the usual inverter-discovery wizard (scan the inverter's IP, pick the model, set the Modbus slave id / optional port), and that connection is handed to the add-on through pairing. A **manual** "Set up direct inverter connection" option is also available in the integration's **Configure** menu for the no-phone path.
- **Reachability check before finishing setup.** When a direct-harvest connection is handed off, the add-on does one quick Modbus read at the given address before completing — if Home Assistant can't reach the inverter (wrong address, different network), setup stops with a clear error instead of silently collecting no data.
- **Inverter control over direct Modbus.** For supported Deye / Sunsynk / Sol-Ark hybrids, the add-on can now execute control commands directly — work mode, force generator, solar sell, grid-charge toggle, generator-port mode, max sell-power, and time-of-use battery-charge windows — each written and then read back to confirm it applied.

### Notes
- Only `deye_sg04lp3` is hardware-verified; every other model's register addresses are best-effort starting points. The reachability check proves connectivity, not that the register map is correct — verify a new model against live data before trusting its readings/writes.
- Requires the Svitgrid API with the direct-harvest pairing fields (register-spec endpoint + `harvestConfig` on pairing claim/finalize).

## 0.9.1 — 2026-06-25

### Fixed
- **Pre-flight probe before `set_cloud_endpoint` apply.** Mirrors the firmware sub-project D5 probe semantics: before mutating ConfigEntry + reloading, the integration now hits `/api/v3/me` on the target endpoint with the existing api_key. If the new endpoint can't authenticate the integration, the migration is rejected (ACK returns `reason="probe_failed"`) instead of mutating to a dead URL. Closes a cutover-breaker discovered during the v0.9.0 live smoke on 2026-06-25 — the HA Test household migrated successfully but every subsequent ACK to prod returned 401 because the household's trusted-keys list hadn't been synced. Layered defense: even after the sync gap is fixed server-side, future sync gaps WILL recur, so the probe stays.

### Added
- **Tier-1 telemetry (battery temperature/current, inverter temperature, grid frequency)** mapped from Deye hybrid Solarman presets and surfaced in the Details panel.
- **Tier-2 daily energy tiles (battery charged/discharged, generator)** collected from the same Deye Solarman presets and shown in the panel.

## 0.9.0 — 2026-06-25

### Added
- Runtime cloud-endpoint switch: the integration now handles a server-issued `set_cloud_endpoint` executor command, validating the target URL against an allow-list (`api-staging.svitgrid.app`, `api.svitgrid.app`), updating the ConfigEntry's `api_base`, and reloading the integration in-place. Mirrors the edge-device firmware behaviour from svitgrid sub-project D — lets Svitgrid migrate an HA-paired household between staging and prod without the user touching the HA UI.

### Changed
- Default `api_base` for new installs is now `https://api-staging.svitgrid.app` (was the raw Cloud Run hostname `https://api-334146986852.us-central1.run.app`). Existing installs keep their stored value.

## 0.8.1
- **Back off when the server rejects a reading.** If `/ingest/reading` returns a 4xx (e.g. the inverter is missing required sensors, so the payload is incomplete), the publisher now parks at the 30-minute ceiling interval instead of re-POSTing the same rejected payload every 60 seconds. It keeps retrying slowly and recovers automatically once the missing sensors are mapped — but stops hammering the API (and your network) with requests it will keep refusing. Transient 5xx / network errors still retry at the normal cadence. Most installs already skip incomplete payloads via local gating; this is the safety net for older configs and any future schema divergence.

## 0.8.0
- **Full inverter fleet in the pairing picker.** Added 19 preset profiles so the "Марка та модель інвертора" dropdown covers every model the app supports — Deye SG04LP1 / **SG05LP1-EU** / SG01LP1 16K / SG05LP3 (with battery/work-mode control), Deye GB-S20K and SUN-60K-G03 (read-only), all 8 Victron MultiPlus-II / Quattro-II, the 3 Huawei SUN2000 commercial strings, and both Solplanet ASW-LT. Deye low-voltage hybrids ship the force-charge / work-mode / solar-sell / grid-charge commands; HV (GB-S20K), grid-tie, Victron, Huawei and Solplanet ship read-only until their registers/entities are hardware-verified (their entity maps are best-guess starting points the user remaps in the config flow). A coverage test now fails CI if a supported model is missing a preset.

## 0.7.0
- **Per-phase grid and load power on 3-phase systems.** New mappable fields `gridPowerL1..L3` and `loadPowerL1..L3` (alongside the existing `gridVoltageL1..L3`); the API folds them into its canonical `phaseVoltages` / `phaseGridPowers` / `phaseLoads` arrays at ingest, lighting up the per-phase grid card and load split in the app. 3-phase Deye Solarman presets (SG04LP3 v4, SG01HP3 v2, SG01HP3-50K v2) now map them from the Solarman `deye_p3` profile sensors (`Grid Lx Power`, `Load Lx Power`). Existing installs: open **Configure → Edit inverter** and map the new fields (or re-apply the preset). Requires API with per-phase scalar folding (2026-06-10) — on older APIs the new fields are stripped server-side (harmless).

## 0.6.0
- Diagnostics sensor (status line + recent ingest log); ingest gate skips empty payloads with visible reason.

## 0.5.1
- **Fix: fresh pairings published no readings.** Since 0.5.0 the config entry is created at version 2, so the v1→v2 migration that wraps a pairing's `entity_map` into the `inverters` list never ran — leaving the entry with no inverters, so the readings publisher never started ("no inverters configured; nothing to publish"). Pairing finalize now writes the `inverters` list directly. Existing installs that added an inverter via **Configure → Add inverter** were unaffected; anyone who only paired needs this update (or can re-add the inverter from the Configure page).

## 0.5.0
- Multiple inverters per add-on: add inverters from the integration's **Configure** page (Add / Edit / Remove inverter). Each inverter publishes its own readings and is independently controllable. No second pairing code required. Requires the Svitgrid API endpoint POST /api/v1/ha/inverters.

## 0.4.1
- Per-string PV power sensors: fixed name mismatch between add-on (`pv1Power`) and API (`pvPower1`); add-on now emits canonical names so per-string values are correctly ingested.
