# Kinekt for Home Assistant

Share a few Home Assistant readings with your family in [Kinekt](https://kinektfamily.com),
like the weather on the kitchen tablet, and let Kinekt switch lights on for a season or a visit
and back off afterwards.

Home Assistant tells Kinekt when a shared device changes, checks in every 10 minutes, and keeps one outbound request waiting for Kinekt’s news (a mute, a schedule). Nothing connects into your home: no open
router ports, no public address and no Home Assistant password to hand over.

## What leaves your home

Only the readings a household owner picks in Kinekt, up to 100, and for each one just its state and
unit (for example `21 °C`). Never locations, history, people, cameras or other attributes. The
integration enforces this itself: it reads and watches only sensors, binary sensors, lights, fans,
switches, locks (since 1.4), TVs and streaming boxes (media players, since 1.7), weather and sun,
whatever Kinekt asks for (since 1.2.4). For a shared TV or streaming box it also sends the app on now and
the names of the apps it can open. If an owner asks
Kinekt for its list of home devices, it sends the names and IDs of your sensors, lights, fans,
switches, locks, TVs, weather and sun, but none of their states. Everyone in the Kinekt household can
see the shared readings; only owners see the device list.

## What Kinekt can switch

Lights and switches, on or off, and shared TVs (1.7). Sirens, cameras, fans and every other kind of device
are refused, whatever Kinekt asks.

**Reconnecting a stuck appliance (1.10).** When a washer or dryer you share with a done-alert reports exactly
the same for three days, Kinekt asks this integration to reload that appliance's own integration (Home
Assistant's *Reload*, as you would from Settings → Devices & services), once. Nothing else: it can't add,
remove or change an integration. If the appliance is still quiet afterwards, Kinekt tells the family's owners
where to look (often the appliance's own Wi-Fi).

**Locks (1.4), only if you turn it on here.** Kinekt shows the family whether the locks you share are
locked. Locking and unlocking from Kinekt is **off** until you turn on **Let Kinekt lock and unlock** in
this integration (Settings → Devices & services → Kinekt → Configure). Off, the integration refuses every
lock request itself, so Kinekt's servers alone can never open a door. On, grown-ups in the family can lock
a shared lock, and only the family's owners can unlock one, each after a tap in the Kinekt app. Kinekt's AI
assistant tools can lock but never unlock. Turn it off here at any time.

**Lock timers and door codes (1.5).** With that option on, grown-ups can set lock timers in Kinekt (every
chosen day at a time or at sunset, or again some minutes after an unlock). They only ever lock, and this
integration keeps them, so they run without a connection. The family's owners can make door codes for a
time window (a sitter tonight); this integration puts the code on the lock and takes it off at the end.
Codes go on KK Home locks, and on Z-Wave JS and ZHA locks only in the **Code slots** you give Kinekt in
the options (like `20-25`), so your own codes are never touched. Leave Code slots empty for no codes on
those locks. Turning the option off takes Kinekt's codes off.

**Keep unlocked (1.6).** The family's owners can keep doors unlocked from one time to another on chosen
days (the garage 7 AM to 9 PM). This integration unlocks them at the start (only within 10 minutes of it,
never late) and always locks them again at the end, or as soon as the schedule is paused or removed in
Kinekt, or this option is turned off. KK Home locks stay unlocked through Passage Mode (kkhome 0.3); other
locks are unlocked once, so turn off a lock's own auto-lock if it locks itself. Kinekt tells the owners
when it unlocks a door, and if a door doesn't lock at the end.

**TVs (1.7).** An owner sets up a TV in Kinekt from a shared streaming box (a Roku) and the TV itself.
Everyone in the family can then use **Remote Mode** in Kinekt's TV Guide: on and off, volume and mute,
play/pause, the arrow keys, Back and Home, and the box's apps; and **▶ Watch** turns the TV on and searches
for a show (a Roku) or opens its app. On goes through the box (a Roku wakes the TV over HDMI-CEC); off and
volume through the TV (which passes volume to a soundbar). A press runs once, within 20 seconds, never
later. Grown-ups can give a TV **bedtimes**: this integration keeps them and turns the TV off at the time,
with or without a connection. With the TV's **kids' rules** on (a grown-up's switch in Kinekt), it's kept
off until the morning (turned on, it goes off again within a minute), the family's kids can't use it from
Kinekt then, and they get a heads-up 5 minutes before. A grown-up can pause tonight's bedtime.

- **For a season or a visit**, set by an owner. Before switching anything, the integration saves each
  device's original state. At the end of the window it puts them back, even if Kinekt can't be reached.
- **Now** (since 1.3): a grown-up taps a shared light on or off in Kinekt. It runs once, within
  seconds; a request that waited more than two minutes (Home Assistant was away) never runs.
- **Every day, or some days, at a time or at sunset/sunrise** (since 1.3). The integration keeps
  these schedules itself and runs them with or without a connection, up to ten minutes late after a
  restart, never later. Sunset and sunrise are Home Assistant's own, for your home's location. A
  light a season or visit is holding is left alone until it ends.

A restart of Home Assistant keeps all of it.

## Install

With HACS: **HACS → ⋮ → Custom repositories**, add `https://github.com/CoNetworked/kinekt-home-assistant` as an *Integration*, then
install **Kinekt** and restart Home Assistant.

By hand: copy `custom_components/kinekt` into your Home Assistant `config/custom_components/`
folder and restart Home Assistant.

## Connect

1. In the Kinekt app, as the household's owner: **Family → Kitchen tablet & fridge page → Home Assistant**. Give the
   connection a name and pair; Kinekt shows a pairing code once. Nothing is shared yet (1.11).
2. In Home Assistant: **Settings → Devices & services → Add integration → Kinekt**, and paste the code.
3. Back in Kinekt, once it says Connected: **Family → Home Assistant → Connection & advanced → Get the list from Home
   Assistant**, then **Choose what to share** by name. Or add a washer, grill, hot tub, lock or TV from its own section.

**1.16:** air purifiers and fans you share can be run from Kinekt: off, sleep, auto, low, medium or high, whichever
yours has, now or on a schedule this integration keeps and runs, connection or not. Kinekt also hears the device's
model and how much of its filter is left, and can press its reset button after you change it. A family can share up
to 100 things, not 30.

**1.15:** lights and plugs can turn themselves off when they're left on: after the minutes a grown-up chose in Kinekt,
between two times or all day. This integration does the counting, so it works without a connection; Kinekt hears 5
minutes before, for the heads-up. Turned off and on by hand, a light starts its minutes over. A light a season or visit
is holding is left alone. A restart of Home Assistant starts the count again.

**1.14:** each motion camera tells Kinekt whether Home Assistant can reach it, and its battery if it has one. A
camera offline for an hour, or down to 20%, tells the family's owners, and Family → Home Assistant → Cameras shows
it ("offline for 10 days", "🔋 18%").

**1.13:** a schedule's on or off is checked: Home Assistant taking the call isn't enough, the light or plug has to
really change (a minute later it's tried again). One that still hasn't when the schedule's 10 minutes end is told to
Kinekt, and the person who made the schedule gets a notice. Someone switching it by hand meanwhile wins.

**1.12:** a light or plug that doesn't change (a Wi-Fi plug off Matter for a minute) is tried again once Home Assistant
has it back: a tap from Kinekt until it expires, a schedule for its 10 minutes.

**1.11:** pairs with nothing shared, so you never type entity IDs; it checks in, answers Kinekt's ask for the device list,
and shares only what you pick. Kinekt may leave a 1.11 connection sharing nothing; 1.10 and older need at least one.

## Disconnect

Disconnect in Kinekt and the code stops working. Home Assistant puts back any lights Kinekt had
switched and asks you to pair again. Deleting the integration in Home Assistant also puts every
device back first.

Requires Home Assistant 2025.1 or newer.

## License

MIT. See [LICENSE](LICENSE).
