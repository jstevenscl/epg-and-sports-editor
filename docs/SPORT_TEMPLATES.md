# Sport Templates Guide

[← Back to the README](../README.md#documentation) · [Actions Reference](../README.md#actions-reference) · [Settings Reference](../README.md#settings-reference) · [FAQ](../README.md#faq)

A step-by-step walkthrough for turning auto-created sports channels into fully renamed, logo'd channels with real Pregame/Live/Postgame EPG data — driven by a public live sports schedule.

> This feature builds on the [Sports Editor](../README.md#sports-editor)'s per-channel-group Rename Rules. If you haven't set those up yet, do that first — see the README's [Quick Start — Sports Editor](../README.md#quick-start--sports-editor).

**On this page:**
[How it works](#how-it-works-in-one-paragraph) ·
[Prerequisites](#prerequisites) ·
[Step 1 — Enable the Sports Editor](#step-1--enable-the-sports-editor-for-your-channel-group) ·
[Step 2 — Pick a Sport Template](#step-2--pick-a-sport-template) ·
[Step 3 — Review the templates](#step-3--review-or-customize-that-sports-templates) ·
[Step 4 — Run it](#step-4--run-it) ·
[Step 5 — Check your TV Guide](#step-5--check-your-tv-guide) ·
[The matching engine](#the-matching-engine-explained) ·
[Full League List](#full-league-list) ·
[Variable Reference](#full-variable-reference) ·
[Game Thumbs & Logos](#game-thumbs--logo-url-parameters) ·
[Starter Templates](#starter-templates-per-league) ·
[Troubleshooting](#troubleshooting)

---

## How it works, in one paragraph

Dispatcharr's **Auto Channel Sync** creates channels automatically from an M3U stream group (e.g. an "NFL Game Pass" group), usually named whatever the provider calls the stream — often something like `NFL Game Pass 03: Denver Broncos at Atlanta Falcons`. Right after that sync finishes, EPG & Sports Editor parses each auto-created channel's name into an away/home matchup, looks it up against a live public schedule feed ([sports-data-platform](https://api.tickarr.com)), and — if it finds a confident match — renames the channel, assigns it a matchup logo, and writes three real EPG program blocks (Pregame, Live, Postgame) using templates you define once per sport. If no confident match is found, your regular Rename Rules still apply as a fallback.

---

## Prerequisites

1. **Auto Channel Sync configured** in Dispatcharr for the M3U stream group you want (see the main README's Sports Editor Quick Start, Step 1).
2. **Sports Editor enabled for that channel group**, with the toggle on (Settings → find your group's section).
3. That's it — Sport Templates piggyback on the same per-group section; there's no separate enable step.

---

## Step 1 — Enable the Sports Editor for your channel group

On the plugin page, open the **SPORTS EDITOR** section in the Settings column. Find your channel group (e.g. "NFL Game Pass Test") — each group is its own collapsible section — and toggle **Enable Sports Editor for this group** on.

![Sports Editor section for one channel group — enable toggle, Sport Template dropdown, and Rename Rules](screenshots/07_sports_editor_group_section.png)

## Step 2 — Pick a Sport Template

In that same group's section, set **Sport Template** to the sport this group carries. Leave it at **(none — regex rules only)** if you just want the plain Rename Rules behavior with no live-schedule matching.

The list is alphabetical (v0.6.03+), with **(none)** and **Any Sport** pinned at the top, and the per-sport template sections further down the settings page follow the same order.

EPG & Sports Editor wires up every league sports-data-platform exposes with real event history (confirmed against SDP's own league registry as of 2026-08-16) — see [Full League List](#full-league-list) below for the complete set of 95 leagues across soccer, baseball, softball, volleyball, basketball, football, tennis, golf, motorsports, MMA, boxing, darts, and more.

> **Two different matching engines run under the hood, per sport.** Most sports are "matchup" sports — the channel name is split into two competitors (`Team A @ Team B`, `Player A vs Player B` for tennis/UFC) and each side is matched independently. Golf (PGA TOUR/LPGA), NASCAR, Formula 1, World Surf League, and Sport Fishing Championship are "single-title" sports — there's no two-sided split; SDP has one descriptive broadcast-feed title per event (e.g. `FedEx St. Jude Championship: McIlroy Group (Third Round)`), and matching is fuzzy title scoring instead. You don't need to configure this — it's automatic per sport — but it explains why single-title templates use `{event_title}` instead of `{away_team_pascal}`/`{home_team_pascal}`, and why that matching is inherently more heuristic (see [Golf & NASCAR matching caveats](#golf--nascar-matching-caveats) below — the same caveats apply to F1/WSL/fishing).

> **Sport Templates and Rename Rules are not mutually exclusive.** If a channel can't be confidently matched to a real game (wrong team names, no game currently in the schedule window, etc.), your group's Rename Rules still run as a fallback. If a Sport Template match *is* found, the Sport Template's Channel Name always wins over the regex rules for that channel.

> **`Any Sport (network channel — match by network, not teams)` (v0.5.00+)** is a third option alongside a specific league and `(none)`, for channels named after a broadcast network instead of two teams (`ESPN2`, `SEC Network`, a numbered `NCAAF 06: ABC` feed). See [Network Channel matching](#the-matching-engine-explained) below and [Network Channels](../README.md#network-channels) in the README.

![Sport Template dropdown: (none) and Any Sport (network channel) first, then every league in alphabetical order](screenshots/11_network_channel_any_sport.png)

## Step 3 — Review (or customize) that sport's templates

Scroll down to the **SPORT TEMPLATES** section — one sub-section per sport, shared across every group that selects it (templates are defined once per sport, not per group). Each sport has 8 fields, plus 3 optional program-artwork fields:

| Field | Used for |
|---|---|
| **Channel Name** | Renames the matched channel |
| **Logo URL** | Assigned as the channel's logo — and, as of v0.5.04, also written onto each generated Pregame/Live/Postgame program as a programme-level XMLTV `<icon>`, so guide apps that show per-program artwork (Jellyfin, Plex) display the matchup image instead of generic placeholder art. No separate setting — it's the same rendered URL, just applied in both places. |
| **Program Poster URL** / **Program Thumb URL** / **Program Backdrop URL** (optional) | Per-program artwork in different shapes — see [Program artwork](#program-artwork). Blank = off: the program keeps the Logo URL as its only image. |
| **Pregame Title** / **Pregame Description** | EPG block from the start of the **Pregame Window** through kickoff (see [Pregame and Postgame windows](#pregame-and-postgame-windows)) |
| **Live Title** / **Live Description** | EPG block covering the estimated game window |
| **Postgame Title** / **Postgame Description** | EPG block from the estimated end through the end of the **Postgame Window** |

Every field comes pre-filled with a sensible starter template (see [Starter Templates Per League](#starter-templates-per-league) below) — you don't have to touch anything to get a working result. Customize any field using the `{variable}` syntax described next.

![NFL Sport Template — Channel Name and Logo URL defaults, followed by the optional Program Poster and Thumb URL fields](screenshots/08_sport_templates_nfl.png)

### Pregame and Postgame windows

Two global dropdowns in the **Sports Editor — Global Settings** section (below the channel groups, above **Local Display Timezone**) control how long a matched channel is treated as "about to start" and "just finished". They apply to every sport and every channel group.

![Pregame Window, Postgame Window, and Hide Past-Date Channels After settings, above Local Display Timezone](screenshots/10_pregame_postgame_windows.png)

| Setting | Options | Default | What it does |
|---|---|---|---|
| **Pregame Window (before kickoff)** | All day · 0 · 1 · 2 · 3 · 4 · 6 · 12 · 24 hours | **All day** | When the Pregame guide block starts. **All day** = from midnight on game day in your **Local Display Timezone** (US Eastern if that's blank), but never less than **6 hours** before kickoff. A number = exactly that long before kickoff (0 = no Pregame block). |
| **Postgame Window (hours after the game ends)** | 0 · 1 · 2 · 3 · 4 · 6 · 8 · 12 hours | **3 hours** | How long the channel keeps its game name, logo and a "Postgame" block after the game's *estimated* end. |

**What each one does — and doesn't — do**
- The **Pregame Window** only sizes the Pregame *guide block*. A game is matched and its channel renamed as soon as it appears in the schedule (up to 14 days ahead), whatever this is set to.
- The **Postgame Window** is also the cut-off for matching: once *estimated end + Postgame Window* has passed, the game counts as finished and is treated as *no match* (see [the matching engine](#the-matching-engine-explained)). On the next M3U refresh, Auto Channel Sync restores the provider's original channel name and the plugin no longer rewrites it. Example: an 8:00 PM ET NHL game is estimated to end at 10:45 PM ET; with the default 3 hours the channel keeps its game name until 1:45 AM ET, whereas the old fixed 1 hour ended at 11:45 PM ET.
- Both are stored in UTC like everything else; only the "midnight" used by **All day** depends on a timezone.

**Choosing a Pregame Window if you're far from the game's timezone.** "All day" follows *your* midnight, so a US game that kicks off just after your local midnight would get a very short pregame — that's why "All day" has a 6-hour floor. Example, a viewer set to `Pacific/Auckland`:

| US kickoff | = NZ time | Pregame with "All day" |
|---|---|---|
| Fri 7:00 PM ET | Sat 11:00 AM | 11 h |
| Sat 8:00 PM ET | Sun 1:00 PM | 12 h |
| Sat 12:00 PM ET | Sun 5:00 AM | 6 h (floor) |

Choose a fixed number of hours (e.g. **12** or **24**) if you want every game to show the same pregame length regardless of timezone.

### Hiding auto-created channels with a past date in their name (v0.5.02+)

Some providers reuse a fixed numbered channel slot for each day's game, and it briefly still shows yesterday's matchup (e.g. `... SEP 25 - 8:00 PM ET`) until their next refresh — if that channel never matches a real game (spelling, or simply no current game to match), it's normally just left as-is. Turn on **Hide auto-created channels with a past date in their name**, in that group's own section (right below **Sports Channel Rename Rules**), to hide it from your guide/output instead.

![Hide auto-created channels with a past date in their name, group setting](screenshots/12_hide_past_date_channels.png)

- Only acts on a channel that **didn't** get a real Sport Template match this run and whose raw name has a recognizable embedded date/time — it parses the same kind of text the matching engine already strips as noise (`SEP 27 - 8:50 PM ET`, `23 Aug 01:35 PM ET`, and as of v0.5.07 also `Wednesday Sep 30 at 1:00 PM NZDT` and all-numeric `9.29 8:00 PM ET`), so no separate configuration is needed. A channel whose name has no date the plugin can read is handled by the schedule instead (next bullet).
- **Names with no date (v0.6.08+).** `NFL 03: Houston Texans @ Cleveland Browns 1:00 PM` says nothing about the day. If both team names are recognised in the league's schedule but the two have no game in the last two weeks or the next two weeks, the channel is hidden. It is un-hidden as soon as a game for them comes within range. A name the schedule doesn't recognise is never hidden this way, and neither is anything while the league has no upcoming games in the schedule (off-season).

  ![Old dateless NFL channels hidden, the current game matched](screenshots/v068_hide_unscheduled_channels.png)

  *Channel list with hidden channels shown (the crossed-out eye marks a hidden one).*

- **Which start time is used (v0.5.16+).** For a channel the plugin has matched to a game, the exact kickoff it stored on that channel's generated EPG (always UTC) is used, as long as the channel still has the name the plugin gave it. The time written in the name is only read for raw provider names the plugin hasn't matched, or after the provider has renamed the channel.
- **How long after the game?** "Past" means that start time is more than the **Hide Past-Date Channels After** setting ago (Settings, near Postgame Window; default **4 hours**, v0.5.07+). It counts from the game's **start**, not its end. A channel that still matches a game is never hidden, so if your game length + Postgame Window is longer than this number, the channel hides when that window ends.
- Hiding uses Dispatcharr's own **`hidden_from_output`** channel field (requires **Dispatcharr v0.26.0+**) — the channel stays in Dispatcharr, keeps its identity, and Auto Channel Sync keeps updating it normally; it's just excluded from HDHR/M3U/EPG/XC output until un-hidden.
- **Automatically un-hidden** the moment either (a) the channel gets a real Sport Template match again (a live/upcoming game — always un-hidden, since that's now clearly current), or (b) its raw name no longer parses as a past date on a later run (the provider refreshed that slot) even without a fresh match, or (c) you turn this setting **off** for the group — every channel this feature hid is un-hidden on the next M3U refresh or **Sports Editor EPG** run (previously those channels stayed hidden after the toggle was switched off).
- **Never touches a channel you hid manually for any other reason.** This feature only ever un-hides a channel it hid itself — it keeps a list of which channels those are, and a channel that's already hidden for some other reason is left alone entirely, in both directions. As of v0.5.15 that list is stored in the database (on the Sports Editor EPG source), so it survives a Dispatcharr restart or update; before that it lived in Dispatcharr's cache, was wiped by every restart, and channels hidden earlier then stayed hidden for good.
- Off by default, per group.

**Channels stuck hidden after an update or restart? (v0.5.15+)** In v0.5.14 and earlier, a Dispatcharr restart or update made the plugin forget which channels it had hidden. Those channels then never came back — not when they matched a game, were renamed and given EPG and a logo, and not when you switched the setting off — which looks like channels being hidden for no reason. Update and press **Release Stuck Hidden Channels** in the Actions list once. It un-hides every hidden auto-created channel in your Sports Editor groups that has this plugin's generated EPG. One caveat: a channel you hid by hand that also has that EPG is un-hidden too, so re-hide it if that happens. After that you don't need the button again — the plugin now remembers what it hid. Turn the hide setting back on afterwards if you want it.

**Channels hidden and you didn't turn this on? (v0.5.10+)** This feature can only hide a channel in a group where its toggle is on, so if a group's toggle is off and channels are still hidden, something else hid them (a manual hide, another plugin, or Dispatcharr itself). To tell, check the Dispatcharr log (filter for `EPG & Sports Editor`). Every Sports Editor pass — the automatic one after an M3U refresh and **Run Sport Templates Now** — logs one line per group, for example:

```
[manual] hide-state 'USA NHL GAMES' (id 1430): past-date hide setting=OFF, hidden before=0, after=3, newly hidden=3, newly un-hidden=0, tracked-as-ours=0
[manual]   hidden during pass: 53633 'NHL 04 - ...' (NOT by plugin past-date hide)
```

`hidden before` / `after` count the group's channels hidden from output at the start and end of the pass. Each channel hidden during the pass is listed and labelled **by past-date hide** or **NOT by plugin past-date hide**. When this feature hides or un-hides a channel it also logs that channel by id and name. For a clean test, un-hide the channels in the affected groups first, then run a refresh; any channel that shows up as hidden afterward was hidden during that pass. **Scheduled refreshes now log too (v0.5.17).** Before v0.5.17 these lines were missing for any pass triggered by a *scheduled* M3U refresh, because Dispatcharr's background worker runs at log level WARNING and the plugin's INFO lines were dropped; only passes you started by hand were logged. Update to get them. v0.5.17 also adds two lines to help find out who hid a channel:

```
EPG & Sports Editor: AUDIT hide flag set on channel 55878 'Name' (was visible; auto_created=True; created 2026-11-03 09:16Z; updated 2026-11-03 09:16Z) pid=460 thread=MainThread via views.py:1566 update <- ...
EPG & Sports Editor: [auto] 'USA | NCAA WOMENS VB' (id 2940): 1 hidden channel(s) NOT hidden by the past-date feature (1 newly seen)
EPG & Sports Editor: [auto]   hidden, not ours: 55878 'Name' (created 2026-11-03 09:16Z, last saved 2026-11-03 09:16Z)
```

`AUDIT` appears when anything saves a channel with the hide flag turned on, and shows the call path that did it (the Dispatcharr UI or API, another tool, or this plugin). It can't see changes made straight in the database; those show up in the `hidden, not ours` line on the next pass, listed once per channel. A hide or un-hide you do by hand in the Dispatcharr UI is now visible through these lines.

**Old hidden channels that now carry a live game (v0.5.19).** The un-hide rule above only covers channels the plugin hid and recorded. A channel hidden under an old game's name before hides were recorded durably (v0.5.14 and earlier) stays hidden when the provider reuses its slot for a new game. As of v0.5.19, if the group's past-date setting is on and such a hidden channel is matched to a current game, the plugin un-hides it and logs `un-hid channel ... (it was hidden by something other than this plugin's tracking, but it now matches a current game)`. Unmatched channels that are hidden for other reasons are never touched.

**College basketball and other split leagues (v0.5.20).** The feed publishes some sports under more than one league name, so a template now searches every name that can carry its games: NCAAM Basketball searches `ncaam`, `ncaab` and `big-ten-basketball-m`; NCAAW Basketball searches `ncaaw-basketball`, `ncaaw` and `big-ten-basketball-w`; the Big Ten volleyball, soccer and football templates, NCAA soccer and La Liga are paired the same way. When two rows describe one game the complete row (with abbreviations and logos) wins. Channel names like `Basketball (W) X at Y Mon` and `Women's Basketball - X at Y` are cleaned before matching. EuroLeague Basketball and EuroCup Basketball were added as sports. The two Euro templates search each other's games (v0.5.21), because providers mix both competitions in one channel group.

**One summary line per account (v0.5.18).** After every refresh the plugin also logs one line for the M3U account that just refreshed, so you can see what that account's refresh did without reading every group:

```
EPG & Sports Editor: ACCOUNT SUMMARY 'My Provider' (id 17): auto-created channels=240, created in last 30 min=3, removed during pass=0, renamed=2, matched=13, hidden now=43 (by past-date hide=43, not ours=0), newly hidden this pass=0, newly un-hidden=0
EPG & Sports Editor: ACCOUNT SUMMARY 'My Provider':   new channel 2101 'Team A @ Team B' created 2026-11-05 08:20:41Z, visible
EPG & Sports Editor: ACCOUNT SUMMARY 'My Provider':   hidden this pass 2105 'Name' (by past-date hide)
```

The indented lines list channels created in the last 30 minutes (with their creation time and whether they were created hidden) and channels hidden during the pass, each labelled **by past-date hide** or **NOT by plugin past-date hide**. Only channels auto-created by that account are counted: a refresh of one provider never changes another provider's channels.

**"Past" is calculated in real UTC time, never your own local time zone — a viewer far ahead of US time zones (e.g. New Zealand) will not get channels hidden early.** The date/time text embedded in a channel's name (`SEP 27 8:50 PM ET`) is parsed using the time zone written *in that text* (`ET`/`CT`/`MT`/`PT`/`UK` follow that region's real daylight-saving rules as of v0.5.16; `EDT`/`EST`/`CDT`/`CST`/`MDT`/`MST`/`PDT`/`PST`, `UTC`/`GMT`, `BST`, `NZDT`/`NZST`, `AEDT`/`AEST` are fixed; `CST` means US Central and `PST` US Pacific) and converted to one specific real-world UTC instant. A time with **no** zone written is read as US Eastern. A time whose zone the plugin can't read (`CET`, `JST`, `IST`, `+03`, …) is never used to hide a channel — the channel stays visible rather than being hidden on a guess. That instant — the same instant everywhere on Earth. That instant, plus a small grace buffer, is then compared against the actual current UTC time. Your own clock, calendar date, or **Local Display Timezone** setting never enters this calculation at all — a NZ viewer being ~16–21 hours ahead of US Eastern cannot make a game look "already past" any sooner than it would for a viewer sitting in that same US time zone. It never checks "has the calendar date SEP 27 passed" (which is the thing that *would* break for a viewer far ahead); it checks "has enough real elapsed time passed since that exact moment."

### Merging duplicate game channels from different providers (v0.6.02+)

If you have several IPTV providers, each one usually creates its own channel for the same game, so one game can show up as three or four identical channels. Turn on **Merge duplicate game channels from different providers** in a channel group's section to collapse them into one.

![The Merge duplicate game channels from different providers toggle, in a channel group's section](screenshots/v061_merge_duplicate_channels_toggle.png)

**What it does.** When channels from different M3U accounts are matched to the *same* game, the plugin keeps one of them visible (normally the one with the lowest channel number), adds the other providers' streams to it as backups, and hides the other channels. Dispatcharr tries a channel's streams in order, so if the first provider's stream fails or buffers, the next provider's takes over.

![One game channel with three streams, one per provider, and the two hidden duplicate channels below it](screenshots/v061_merged_channel_hidden_duplicates.png)

In that example, channel 90179 is the visible channel and carries a stream from each of three providers. Channels 98000 and 98500 are the duplicates, hidden from the guide and from your clients.

**Why the extra channels are hidden instead of deleted.** Dispatcharr's Auto Channel Sync gives every provider stream a channel of its own. If a duplicate channel were deleted, or its stream moved, the provider's next refresh would create it again. A hidden channel that still holds its own stream is left alone, so the merge stays in place across refreshes. The streams are *copied* to the visible channel, not moved.

**How it decides two channels are the same game.** Both channels must have been matched to the same schedule entry: same kickoff time and the same two sides (and, for providers that run separate HOME/AWAY feeds, the same feed). It does not compare channel names.

**What it never merges**
- Channels from the **same** M3U account, even if they are the same game.
- A channel you hid yourself.
- **Network channels.** A channel named after a broadcast network (`ESPN2`, `NCAAF 06: ABC`, anything matched through [Network Channels](../README.md#network-channels) rather than by its two teams) is never merged. Two networks carrying the same game are different channels, and merging them would make one of them disappear from your guide.
- Channels that were not matched to a game, or whose game has already finished.

**It undoes itself.** A merge is released, the hidden channel is shown again and the streams the plugin added are removed from the visible channel, when:
- the game is over (its Pregame, Live and Postgame blocks have all ended);
- a provider reuses a channel slot for a different game;
- you turn **Merge duplicate game channels** off for the group, or turn the Sports Editor off for every group (or remove its Sport Template) the next time a pass or **Run Sport Templates Now** runs;
- the visible channel disappears. Another channel for that game then takes over as the visible one.

**Setting it up.** Open the channel group's section, make sure a **Sport Template** is selected, and turn on **Merge duplicate game channels from different providers**. It works across every group that has the toggle on, so turn it on for each group your providers use for the same sport. If your providers put the same sport in different groups, enable it on each of them.

**After updating from an earlier version.** The merge needs to know which game each channel was matched to, and the plugin records that when it matches a channel. Channels matched by an earlier version get it the next time their provider refreshes, or right away if you click **Run Sport Templates Now** (Actions). Until then those channels are simply left as they are.

**Things to know**
- A stream that a provider has dropped stays attached for as long as Dispatcharr keeps it as a stale stream, the same as it does on any channel.
- If **Hide auto-created channels with a past date** is also on for the group, the two features cooperate: the hidden duplicates are not un-hidden by it.
- **Release Stuck Hidden Channels** leaves merged duplicates alone too.
- When a merge is released and the group's past-date hide is on, each released channel is checked against it straight away (v0.6.06+). If its game is already older than your **Hide Past-Date Channels After** time, it goes back to hidden in the same pass instead of showing up with its raw provider name until its own provider next refreshes. A released channel whose game is still current stays visible.

Three providers carried the same game, so the merge showed one channel (9011) and hid the other two (9000 and 9021, the crossed-out eye):


![Merged: one visible channel, two hidden duplicates](screenshots/v066_merged_before_release.png)


After the game's Postgame window ended and the visible channel's provider refreshed, the merge was released. The two duplicates stay hidden, and the visible channel went back to its provider name and was hidden by the past-date hide too (before 0.6.06 the two duplicates would have reappeared here):


![After the release: all three channels hidden](screenshots/v066_merged_after_release.png)

**Checking what it did.** Each time the merge changes something, the plugin log has a line like `duplicate merge: channel 56853 'Georgia Bulldogs @ South Carolina Gamecocks' now has 2 added backup stream(s); hid 2 duplicate channel(s) [56883, 56886]`, and `duplicate merge: un-hid ...` / `removed ... added stream(s)` when it releases one.

### Showing how many streams a channel has (v0.6.05+)

A merged channel carries a stream from each provider, but in your client it looks like any other channel. If you want to see which channels have backups, put one of these variables in the sport's **Channel Name** template (Settings, Sport Templates, your sport):

| Variable | Result |
|---|---|
| `{stream_count}` | The number of streams on the channel: `3` |
| `{stream_count_tag}` | ` (3)` when the channel has more than one stream, nothing at all when it has one |
| `{stream_star}` | ` *` when the channel has more than one stream, nothing at all when it has one |

`{stream_count_tag}` and `{stream_star}` carry their own leading space, so you add them straight after the name with no space of your own. For example, a Channel Name of `{away_team_pascal} @ {home_team_pascal}{stream_count_tag}` gives:

![Channels page: Detroit Pistons @ Orlando Magic (3) and Boston Celtics @ Washington Wizards (2) are merged channels; Dallas Mavericks @ Denver Nuggets has one stream and no marker; the hidden duplicates keep their plain names](screenshots/v065_stream_count_in_channel_name.png)

- It is off unless you add a variable to a template. Existing channel names do not change.
- It counts the streams actually on the channel, whether they came from a merge or the provider put several on one channel.
- The hidden duplicates are not renamed. Only the visible channel shows the count.
- The count follows the merge. When a merge is released, the added streams are removed and the name goes back to having no marker.
- It is available in **Channel Name** only, not in program titles or descriptions.

## Step 4 — Run it

- **Automatically**: nothing to do — it runs right after every successful M3U refresh, immediately after Rename Rules.
- **Manually / right now**: click **Run Sport Templates Now** in the Actions list. This is the fastest way to test a template change without waiting for the next refresh.

The result message shows per-group match counts and a few example renames:

```
Sports Editor EPG: 3 channel(s) matched to live games across 1 group(s), 3 auto-created channel(s) scanned.
NFL Game Pass Test (NFL): scanned 3, matched 3
  'NFL: Denver Broncos at Atlanta Falcons' -> 'Denver Broncos @ Atlanta Falcons'
  ...
```

> **Note:** On Dispatcharr 0.33 and older (a known display-only regression, present since v0.25.0; not seen on 0.34), the result text above doesn't render in the Actions modal even though the action ran and wrote all its data correctly. If clicking **Run Sport Templates** doesn't visibly show anything, click **Show Status** instead to confirm — or just check your TV Guide/Channels list directly.

> **Don't use Dispatcharr's own per-source refresh icon (⟳) in M3U & EPG Manager on the "EPG & Sports Editor: Sports Editor" or "EPG & Sports Editor: Fill" rows.** These sources deliberately have no URL — EPG & Sports Editor writes their program data directly instead of Dispatcharr fetching it — so Dispatcharr's native refresh will always fail with something like "Failed to download EPG data, cannot parse programs." **This is expected and harmless**: it only flips the source's cosmetic Status column to "Error," it never touches or deletes your actual EPG data. Use **Run Sport Templates Now** (or **Fill**, or **Apply Now**) in the plugin's own Actions list instead — those are the only actions that should ever be used to refresh EPG & Sports Editor-managed data, and running any of them again immediately restores the Status column to "Success."

## Step 5 — Check your TV Guide

Matched channels show up in your TV Guide with the Pregame/Live/Postgame blocks for their real game — including the game-thumbs logo you configured. A channel whose game is still days away will simply show its next-scheduled blocks like any other future EPG entry.

---

## The matching engine, explained

You don't need to understand this to use the feature, but it helps when a channel *doesn't* match the way you expect.

1. **Parsing the matchup.** EPG & Sports Editor splits the channel's current name (after Rename Rules, if any ran first) on the words `@`, `vs`, `v`, or `at` — so `Denver Broncos at Atlanta Falcons` becomes away=`Denver Broncos`, home=`Atlanta Falcons`. If a channel's name doesn't contain one of those separators, it's skipped (no matchup to look up). Provider decoration is then removed from each team's text — from the **start of the away side** and the **end of the home side** only, so a real team name is never altered: feed tags and game numbers (`NCAAF 04:`, `NHL09:`, `US - NHL GAME 03 :`, `(Apple) (MLS) 031 |`, `US| NBA LIVE [BG] 03 [`), leading times (`7:30PM`, `8pm`), trailing times/dates (`@7:00 pm`, `@ 25 Sep 07:00 PM ET`, `SEP 25 - 8:00 PM ET / 1:00 AM UK`), language/feed notes (`(Spanish)`, `(NHLN Feed )`), an NFL prime-time slot code with an optional resolution tag (`4K - SNF`, `HD MNF:`, bare `TNF`, v0.5.03+), timestamps, rankings (`#15`, `No. 11`) and underscores (`New_York_City`). A name like `NCAAF01: 7:30PM NC State at Wake Forest` therefore becomes away=`NC State`, home=`Wake Forest`.
2. **Fetching the schedule.** The full live schedule feed from `api.tickarr.com` is cached for 30 minutes, so repeated refreshes don't hammer the API.
3. **Scoring candidates.** Every event in the feed for the selected league is scored against both the away and home team text — comparing **whole words**, ignoring case, accents and punctuation (`Montréal` = `Montreal`, `D.C.` = `DC`). A team text scores full marks if it equals the team's name, abbreviation or short name; a slightly lower score if it is a whole-word *prefix or suffix* of it (`Vancouver` → `Vancouver Whitecaps`, `Everton FC` → `Everton`) — but never a word from the *middle* (`Tennessee` does **not** match `Middle Tennessee Blue Raiders`, `Kennesaw State` does not match `Jacksonville State`); near-identical spellings also count, loose similarity does not (`NYR` ≠ `NYI`). **Both sides must independently score well** — a strong match on one team and a weak/unrelated match on the other is rejected, not averaged into a false positive. When two feed rows score equally, the complete main schedule row wins over a broadcast/watch duplicate, then **the game closest to now**, then (only among rows still tied on both of those — i.e. the same game listed twice, like a main row vs. its ESPN+ watch duplicate) the row whose away/home order matches your channel name. Time proximity deliberately outranks orientation as of v0.5.02: the same two teams can legitimately meet more than once in the matching window (a home-and-home, or a best-of playoff series where home/away alternates each game) — orientation alone can't tell which DATE a channel means, only which of two rows *for the same date* is the complete one. **Spelling differences between your provider and ESPN** (`Southeastern Louisiana` vs `SE Louisiana`, `SC State` vs `South Carolina State`, `Grambling State` vs `Grambling`, `Penn` vs `Pennsylvania`) are bridged by an *alias step*: common short/long forms of a word (`SE`/`Southeastern`, `SC`/`South Carolina`, `St`/`State`/`Saint`, `Pitt`/`Pittsburgh`, `UMass`, …) and an optional trailing "State" are tried, and score just *below* a real match (0.80), so a genuine name match always wins. Guard rails: an alias is only accepted when the *other* team in the game is a real match; it is never used for a side of the channel that has a real match to some team in the same window (so `Colorado State` is not aliased onto `Colorado` while a real Colorado State game exists); and one-word feed names of four letters or fewer (`IOWA`, `OHIO`) match by equality only (`Northern Iowa` does not match `IOWA`). If your provider uses a spelling that still doesn't match, use a **Rename Rule** on that group to rewrite it into ESPN's form first (rules run before matching). Rows whose "team" is a TV-show title (`SEC Inside: Auburn`) are ignored. **ESPN+ watch-feed rows** list home and away in the opposite order of the real scoreboard for US leagues (college football and NHL measured at 61/61 and 35/37; soccer is not reversed), so the plugin detects that per league from the feed and corrects it — a game that only exists as a watch row comes out in your provider's order. Very loose abbreviations (`Man Utd` for Manchester United) may not match — a missed match is safer than renaming the wrong game.
4. **Time window.** Only events starting within roughly the last 20 hours to the next 14 days are considered (Network Channel matching looks 10 days ahead) — wide enough to catch a game that just ended (so a Postgame recap can still show) without matching something from weeks ago.
   ![A game more than 10 days out, matched from the provider name shown under the channel](screenshots/v0610_lookahead_match.png)
5. **Stale-channel date sanity check (v0.5.05+).** Most provider formats embed the actual kickoff date/time in the raw channel name (`SEP 25 - 7:30 PM ET`, `Sep 26 7:00 PM`, `2027-01-11 19:30 EST`, etc.). If that date can be parsed and it disagrees with the matched game's real date by more than 36 hours, the match is rejected — even though the team names matched perfectly. This catches a real failure mode: a channel whose own named game has aged out of the time window above (it went unprocessed while that game was still current — the channel simply wasn't refreshed in time) has no correct candidate left, but the same two teams often play again later in the season; without this check, that unrelated future rematch would win by default and silently rename the channel to the wrong date's game. A channel with no parseable date in its name is completely unaffected by this check.
6. **Dead-game guard.** If the matched game's entire window — including its Postgame block (the **Postgame Window** setting, 3 hours by default) — has already fully elapsed, it's treated as *no match*. This prevents writing EPG data that's already 100% in the past by the time anyone looks at the guide; your Rename Rules fallback applies instead.
7. **No match found?** The channel is left as-is (after Rename Rules, if configured) and simply isn't touched by the Sport Template step. It'll be re-evaluated on the next run — most commonly, this resolves itself once your M3U provider updates the stream to reflect an upcoming game.

**Network Channel matching (v0.5.00+):** if a channel's name doesn't split into `Team @ Team` at all (step 1 above finds no `@`/`vs`/`v`/`at` separator), EPG & Sports Editor tries one more thing before giving up: looking for a recognizable broadcast network name or code somewhere in the channel's name — `ABC` in `NCAAF 06: ABC`, `SEC Network` in `USA | SEC Network`, or a bare `ESPN2`. If one is found, the channel is matched to whatever game is currently airing (or about to air) on that network instead of on team names. This runs automatically for every league-scoped group — no separate setting needed, it only kicks in once the normal matchup parse has already failed. For a channel that isn't tied to any one league at all (a plain `ABC` or `ESPN2` channel that could carry any sport during the day), set that group's **Sport Template** to **Any Sport (network channel — match by network, not teams)** instead of a specific league; matching then searches every league for the network, and renders the match using *that game's own sport's* templates. Network matching prefers a game live right now, then the soonest upcoming one; if two games are genuinely airing simultaneously on the same network (common for ABC/CBS regional Saturday windows), the schedule feed has no way to tell which numbered regional feed is which, so a real tie is left unmatched rather than guessed at. See [Network Channels](../README.md#network-channels) in the README for the quick version.

**Tennis (ATP/WTA) specifics:** parsing works the same way (`Player A vs Player B`), but two extra things happen automatically: provider "Last, First" name order (e.g. `Djokovic, Novak`) is tried against SDP's "First Last" player names, and common provider noise — numbered feed prefixes (`(CA) (CBC 01) |`), trailing `@ <date/time> - <tournament> :Tennis NN` suffixes — is stripped before matching. **Doubles matches are not supported in this release**: a doubles pairing like `Arevalo M, Pavic M vs Arribage T, Olivetti A` is deliberately left unmatched rather than guessed at, since there's no reliable way to tell which two names belong to the same team without a player-pairing lookup EPG & Sports Editor doesn't have. It'll simply fall through to your Rename Rules, same as any other unmatched channel.

### Golf & NASCAR matching caveats

PGA TOUR and NASCAR use a different matcher entirely, because there's no two-sided "team A vs team B" structure — SDP has one descriptive title per broadcast feed, and providers word the *same* underlying feed wildly differently across ESPN+, Kayo, TSN+, and other providers' naming conventions.

**PGA TOUR uses SDP's `pga` league slug, not `pga-tour`.** This isn't a naming quirk — `pga-tour` is a superseded, no-longer-updating slug (still using an older ESPN-based ingest); `pga` is the one actively fed by SDP's dedicated PGA TOUR broadcast-coverage integration (`pgatour_coverage`), with real round-by-round, group-by-group data including actual player pairings (e.g. `"Featured Groups - R. Fox, S. Theegala & N. Højgaard, C. Morikawa"`). Confirmed directly against live data before wiring this up — an earlier pass had built and validated everything against `pga-tour`, which was already going stale.

**Tournament name lives on a separate row and gets inherited.** Under the `pga` slug, SDP puts the tournament name on one standalone marker row per tournament (e.g. a `"BMW Championship"` row with no round), and every actual round/feed row under that tournament has a blank tournament name of its own. EPG & Sports Editor backfills it forward chronologically (`_inherit_tournament_names`) so every row can be matched and rendered as if it carried its own tournament name. One real limitation from this: if a tournament's marker row has already aged out of SDP's rolling ~2-week feed window while its round/feed rows are still active (happens for a tournament that started before the window began), there's nothing to inherit from and tournament name stays blank for that tournament's rows — matching still works off round + time + feed-type text, just without tournament-name disambiguation for that specific tournament.

This was built and tuned against real examples from ESPN+/Kayo/TSN+, plus real ATP/WTA tennis listings, but it's genuinely heuristic — some things worth knowing:

- **Tournament identity is judged on "distinctive" words only** (sponsor/place names ≥3 characters, hole numbers) — generic words like "Championship", "Round", "Main Feed", and "Tour" (PGA TOUR's own branding, present in nearly every broadcast) are deliberately ignored for this check, since two *different* tournaments sharing that vocabulary was an actual false-positive found during testing (a "Wyndham Championship" stream was matching "FedEx St. Jude Championship" SDP data before this was fixed). A provider stream naming a different tournament/player than what's currently airing will correctly **not** match, rather than risk matching the wrong event.
- **Known residual edge case:** a handful of real PGA TOUR events have names that reduce to *zero* distinctive words once generic vocabulary is stripped — "TOUR Championship" is the clearest example, since its only content word ("Tour") is itself deliberately excluded as generic. For these, the identity check can't help at all, and the time window becomes the sole safeguard against a same-named-round collision with a different tournament. In practice this is low-risk since PGA TOUR events run consecutively with days between them (comfortably outside the ~30h matching window), but it's a real gap, not a solved case, if two events' windows were ever close together.
- **Same-day renaming is assumed.** The time window for golf/NASCAR matching is tight (roughly ±30 hours of right now, wider for tournament-level-only sports), on the premise — confirmed against real Dispatcharr behavior — that these auto-sync stream names get refreshed by the provider the same day the event airs. A stale, not-yet-refreshed channel name for a game/round from several days ago will correctly fail to match rather than attach to today's unrelated event.
- **Generic group names may pick an arbitrary specific feed.** If a provider's channel name just says "Featured Groups" with no player name (some do), and SDP has several distinctly-named "Featured Groups" entries for that round, EPG & Sports Editor will match to *one* of them — right tournament and round, but the specific players named in your EPG description may not be the exact group that stream actually shows. This is a real limitation, not a bug: there's no way to know which specific group a generic-named stream is without the provider naming it.
- **NASCAR has no real Dispatcharr channel-name examples validated yet** at time of writing — the matcher itself was built and tested against SDP's NASCAR schedule shape (one race per broadcast, e.g. `Cook Out 400`, with real network/radio/streaming fields), but real provider auto-sync channel names for NASCAR streams haven't been checked against it the way golf/tennis were. If NASCAR matches don't behave as expected, that's the most likely reason — treat it as less battle-tested than golf/tennis until confirmed against real examples.

**LPGA is supported, but tournament-level only — no round or group data.** LPGA.com's own schedule/leaderboard data is server-side rendered with no underlying API call to hook into (confirmed by direct investigation), so unlike PGA TOUR, SDP's `lpga` league slug does **not** have PGA TOUR's per-round, per-group broadcast-feed granularity ("Main Feed (Round 2)", "Featured Groups", named player pairings, etc.) — it has exactly one schedule row per tournament, with a tournament name and a single start time covering the whole multi-day event. Practically, that means:
- A provider stream naming the right tournament (`CPKC Women's Open`, in any of the naming variations seen for PGA TOUR — sponsor-prefix-dropped, provider feed-numbered, etc.) will correctly match and get renamed/logo'd.
- It **cannot** distinguish which round or which specific group/hole a stream is showing, since SDP doesn't have that data for LPGA — every stream for a given tournament resolves to the same one event, regardless of what round or group the provider's own name says.
- The Live EPG block is sized to span the whole ~4-day tournament (96 hours) rather than a single round, since there's no per-round timing data to size a shorter window against — a deliberate tradeoff given the coarser data, not a bug. Revisit if/when SDP adds round-level LPGA data matching PGA TOUR's.

**Several sports were wired up with zero live events to verify against.** Boxing (Most Valuable Promotions), PFL, Legacy Alliance (MMA), PDC (Darts), College Women's Tennis, College Women's Golf, and World Amateur Golf Council all had zero events in SDP's rolling feed window when added — the matching mode was assigned based on the sport's inherent structure (boxing/MMA/darts are always exactly 2 individual competitors, same shape as tennis; the two golf variants are individual-field tournaments, same shape as PGA TOUR/LPGA), not verified against real data. This should work correctly given how consistently those sport structures hold, but hasn't been confirmed the way golf/tennis/NASCAR/UFC were. **Cornhole (ACL) and Gymnastics (College) were deliberately left out entirely** — cornhole's doubles/singles format and gymnastics' often-more-than-2-teams meet format don't cleanly fit the away/home binary matcher, and there was no live data available to check which shape SDP actually uses for them.

**World Table Tennis (WTT) is a different sport from ATP/WTA tennis and isn't covered by this release.** Real examples in provider feeds (`World Table Tennis · Europe Smash: Day 1 Afternoon`, `Table Tennis WTT Series Yokohama Semi-Finals`) are day/session-based like golf's round structure, not player-vs-player like ATP/WTA — it would need its own single-title-style matcher, not an extension of the tennis one. Not built in this release; the ATP/WTA matcher correctly ignores these (no `vs`/`@` two-sided split to find).

---

## Full League List

Every `league_slug` sports-data-platform exposes with real event history, cross-referenced against SDP's own league registry as of 2026-08-16 — 95 leagues wired into the Sport Template dropdown. "Matchup" sports split the channel name into two competitors; "single-title" sports match one descriptive event title instead (see above). "Person-vs-person" is a matchup sub-type for individual (not team) competitors — tennis, boxing, MMA, darts — that also gets the "Last, First" name-order handling.

**American football:** NFL, NCAA Football, NCAAF *(the feed publishes college football under two slugs — `ncaaf` is the real ESPN scoreboard, `ncaa-football` is an ESPN+ watch feed that is mostly studio/replay programming plus some real games — so **either template searches both** and prefers the scoreboard game; pick whichever you like)*, NFL FLAG, UFL — all matchup

**Basketball:** NBA, WNBA, NCAAM Basketball, NCAAW Basketball, NZNBL, EuroLeague Basketball, EuroCup Basketball — all matchup

**Baseball:** MLB, NCAA Baseball, ALB, WPBL, JLB, INTERLB, Little League Baseball, NECB, SLBASE — all matchup

**Softball:** AUSL, HSSOFT, JLSOFT, Little League Softball, NCAA Softball, SLSOFT — all matchup (zero live events when added — off-season for the college/adult leagues, added on the strength of softball's unambiguous team-vs-team structure, not verified against real data)

**Volleyball:** NCAA Volleyball, NCAA Women's Volleyball, Big Ten Volleyball (W) — all matchup *(NCAA Volleyball and NCAA Women's Volleyball are the same pair of feeds as college football: `ncaa-volleyball` is the full scoreboard with abbreviations and logos, `ncaa-womens-volleyball` is only a thin ESPN+ list, so **either template searches both** and prefers the full row — v0.5.15+)*

![Six NCAA Women's Volleyball channels after a Run Sport Templates Now: full team names, the plugin's generated EPG, and matchup logos](screenshots/13_ncaa_womens_volleyball.png)

**Ice hockey:** NHL — matchup

**Field hockey:** Big Ten Field Hockey — matchup

**Australian football:** AFL — matchup

**Lacrosse:** PLL, BHSLAX, GHSLAX, WLL — all matchup

**MMA:** UFC, PFL, Legacy Alliance — matchup, person-vs-person

**Boxing:** Most Valuable Promotions — matchup, person-vs-person

**Darts:** PDC — matchup, person-vs-person

**Tennis:** ATP, WTA, CWTEN (College Women's Tennis) — matchup, person-vs-person

**Golf:** PGA TOUR (`pga` slug — see caveat above, not `pga-tour`), LPGA, CWGOL (College Women's Golf), WAGC (World Amateur Golf Council) — all single-title (LPGA/CWGOL/WAGC are tournament-level only)

**Motorsports:** NASCAR Cup Series, NASCAR Xfinity Series, NASCAR Craftsman Truck Series, Formula 1 — all single-title

**Surfing:** World Surf League — single-title

**Fishing:** Sport Fishing Championship — single-title

**Soccer** (all matchup): MLS, Premier League, EFL Championship, EFL League One, EFL League Two, Carabao Cup, Community Shield, La Liga, LALIGA, LALIGA 2, Bundesliga, 3. Liga, Ligue 1, Serie A, Liga Portugal, Eredivisie, Süper Lig, Scottish Premiership, Liga MX, USL Championship, USL League One, USL Cup, Leagues Cup, NWSL, Northern Super League, J1 League, Brasileirão Série A, Copa Libertadores, Copa Sudamericana, Argentine Primera División, NCAAW Soccer, NCAAM Soccer, Big Ten Soccer (W), Big Ten Soccer (M), FIFA World Cup, UEFA Champions League, UCL Qualifying, UECL Qualifying, UEL Qualifying, Men's International Friendly

> **"La Liga" vs "LALIGA" vs "LALIGA 2" — this isn't a naming mistake, it's two different SDP ingest sources that haven't been merged.** `la-liga` and `laliga` both claim to be the same Spanish top flight, just via different underlying feeds — both are included as-is rather than guessed at. If one of a pair sits empty for your provider's channel names, just don't enable Sports Editor for a group against that one.

**Not included:**
- **World Table Tennis (WTT)** — different sport from ATP/WTA, needs its own matcher, not built (see above).
- **Mecum Auctions** — SDP files this under its `motor-sports` category, but it's a car auction livestream, not a sport. Deliberately excluded.
- **Cornhole (ACL) and Gymnastics (College)** — deliberately held back; their real-world formats (doubles/singles cornhole, multi-team gymnastics meets) don't obviously fit the away/home binary matcher, and there was no live data to check which shape SDP actually uses (see caveat above).
- **`pga-tour` (the old golf slug)** — superseded by `pga`, no longer updating. Not wired in on purpose (see PGA TOUR caveat above).

---

## Full Variable Reference

All of these are available in every template field (Channel Name, Logo URL, and all six title/description fields):

| Variable | Example | Notes |
|---|---|---|
| `{away_team}` | `den` | URL-safe slug — the team abbreviation, lowercased (for NCAAF / NCAA Football the full team name, e.g. `air-force-falcons`, since game-thumbs rejects some of ESPN's college abbreviations) — use in Logo URL |
| `{home_team}` | `atl` | Same, for the home team |
| `{away_team_pascal}` | `Denver Broncos` | Full readable team name — use in titles/descriptions |
| `{home_team_pascal}` | `Atlanta Falcons` | Same, for the home team |
| `{start_short}` | `7:00 PM` | Kickoff time, Eastern |
| `{start_day}` | `Friday` | Day of week, Eastern |
| `{start_date}` | `Aug 14` | Month + day, Eastern |
| `{start_time_et_ct}` | `7:00 PM ET / 6:00 PM CT` | Both US timezones in one string |
| `{start_short_utc}` | `11:00 PM` | Kickoff time, UTC — timezone-neutral alternative to `{start_short}` |
| `{start_day_utc}` | `Friday` | Day of week, UTC |
| `{start_date_utc}` | `Aug 14` | Month + day, UTC |
| `{start_time_utc}` | `11:00 PM UTC` | Timezone-neutral alternative to `{start_time_et_ct}` |
| `{start_short_local}` | `9:00 AM` | Kickoff time in your configured **Local Display Timezone** setting — blank if that setting is empty |
| `{start_day_local}` | `Saturday` | Day of week, local timezone — blank if unset |
| `{start_date_local}` | `Aug 15` | Month + day, local timezone — blank if unset |
| `{start_time_local}` | `9:00 AM AEST` | Local time with the zone's abbreviation — blank if unset |
| `{start_time_local_24h}` | `13:15` | 24-hour local time (`HH:MM`, no zone label) — blank if unset |
| `{game_number_suffix}` | ` (Game 2)` | Blank unless the feed marks a game number (doubleheaders, etc.) |
| `{broadcast}` | `ESPN Unlmtd, KUSA-TV (9NEWS)` | Raw broadcast field from the feed, blank if unknown |
| `{broadcast_line}` | ` on ESPN Unlmtd, KUSA-TV (9NEWS)` | Pre-formatted with leading " on " — blank (not just empty) when no broadcast info exists, so your sentence doesn't end with a dangling " on " |
| `{venue}` | `Mercedes-Benz Stadium, Atlanta` | Venue name + city, blank if unknown |
| `{venue_line}` | ` at Mercedes-Benz Stadium, Atlanta` | Pre-formatted with leading " at " |
| `{winner}` | `Denver Broncos` | Blank until the game has a final score |
| `{loser}` | `Atlanta Falcons` | Same |
| `{score_line}` | `Final: Denver Broncos 24 - Atlanta Falcons 17` | Blank until the game has a final score — used in Postgame Description |
| `{league}` | `NFL` | Full league name from the feed |
| `{league_slug}` | `nfl` | Short slug — matches the game-thumbs league path |
| `{gamethumbs_base}` | `https://game-thumbs.tickarr.com` | Your configured Game Thumbs Base URL, trailing slash stripped |
| `{phase}` | `pregame` / `live` / `postgame` | Which of the three blocks is being rendered — mostly useful if you want one shared template across phases |
| `{event_title}` | `FedEx St. Jude Championship: McIlroy Group (Third Round)` | **Golf/NASCAR only.** The one descriptive broadcast-feed title — use this instead of `{away_team_pascal}`/`{home_team_pascal}`, which don't apply (no away/home split for these sports) |
| `{tournament_name}` | `Cincinnati Open` | **Tennis only.** Blank for every other sport |
| `{round_name}` | `Round 2` | **Tennis only.** Blank for every other sport |
| `{court}` | `P&G Stadium Court` | **Tennis only.** Populated on roughly 30% of matches (not every court is reported) — blank otherwise |
| `{court_line}` | ` on P&G Stadium Court` | Pre-formatted with leading " on ", blank (not just empty) when court is unknown |
| `{result}` | `Novak Djokovic bt Thiago Agustin Tirante 6-2 6-4` | **Tennis only.** Free-text final result — tennis doesn't use the numeric `{score_line}` team sports do, since SDP reports it as text |
| `{result_line}` | ` — Novak Djokovic bt Thiago Agustin Tirante 6-2 6-4` | Pre-formatted with a leading " — ", blank until the match has a result |
| `{feed_tag}` | `HOME` | Populated when your provider runs separate regional-broadcast channels for the same game, tagged `HOME`/`AWAY`/`NATIONAL` right before the date/time in the raw auto-sync name (e.g. `... Baltimore Orioles HOME 23 Aug 01:35 PM ET`) — confirmed on MLB, and the same shape applies to any matchup sport (NBA, NFL, etc.) whose provider tags feeds this way. Also populated when the provider names the feed in a parenthetical before the date, e.g. `NBA League Pass 01: Pistons vs Pelicans (Pistons In-Arena) @ 30 Dec 07:00 PM ET` → `Pistons In-Arena` (v0.6.11; the parenthetical must end in `In-Arena`, `Arena`, `Feed` or `Broadcast`, so a team qualifier like `Miami (OH)` is never read as a feed). Blank for every other provider. |
| `{feed_line}` | ` (Home Feed)` | Pre-formatted from `{feed_tag}` — blank (not just empty) when there's no feed tag, so a shared Channel Name template doesn't grow a dangling suffix for providers that don't split feeds. `HOME`/`AWAY`/`NATIONAL` render as ` (Home Feed)`; a provider's own feed name renders as-is, e.g. ` (Pistons In-Arena)` |

| `{stream_count}` | `3` | **Channel Name only.** How many streams the channel has right now (1 when it has just one). See [Showing how many streams a channel has](#showing-how-many-streams-a-channel-has-v0605) |
| `{stream_count_tag}` | ` (3)` | **Channel Name only.** Blank when the channel has one stream, ` (N)` when it has more. Carries its own leading space |
| `{stream_star}` | ` *` | **Channel Name only.** Blank when the channel has one stream, ` *` when it has more. Carries its own leading space |

**Tip:** `{broadcast_line}` and `{venue_line}` already include their own leading space and connector word — just append them directly to a sentence, don't add your own " on " / " at " in front of them.

**UTC vs. ET/CT — what's actually timezone-dependent and what isn't:**
- The **stored program times** (where each block starts/ends in your TV Guide) are always UTC, same as everything else in Dispatcharr's database — this is fully timezone-neutral and works correctly for viewers anywhere in the world regardless of which time-format variables you use in your templates. The schedule feed's game times, the matching window and the game start/end are all UTC too. The one place a timezone enters the *placement* of a block is the default **All day** Pregame Window, whose "midnight" is taken in your Local Display Timezone (US Eastern if blank) — see [Pregame and Postgame windows](#pregame-and-postgame-windows).
- The **`{start_short}` / `{start_day}` / `{start_date}` / `{start_time_et_ct}` variables** are US Eastern/Central-formatted text, since that's the broadcast-standard convention for the leagues SDP covers (NFL, NBA, MLB, NHL, NCAA, MLS are all US sports). Use the `_utc` variants (`{start_short_utc}`, `{start_day_utc}`, `{start_date_utc}`, `{start_time_utc}`) instead if you'd rather your titles/descriptions read in UTC.
- If your audience is mostly outside the US, set **Local Display Timezone** (in the **Sports Editor — Global Settings** section, an IANA zone name like `Europe/London` or `Australia/Sydney`) to unlock the `_local` variants (`{start_short_local}`, `{start_day_local}`, `{start_date_local}`, `{start_time_local}`, `{start_time_local_24h}`) — DST-correct, unlike doing arithmetic on a UTC string. This is one setting for the whole Dispatcharr instance, not per-viewer: every viewer sees the same local time, since these EPG titles/descriptions are generated once server-side rather than rendered per-viewer at watch time. Leave it blank (the default) and the `_local` variables just render as empty strings — every existing template using only `_utc`/`_et_ct` is unaffected.

![Local Display Timezone, in the Sports Editor — Global Settings section just above Sport Templates](screenshots/09_local_display_timezone.png)

**24-hour local time (v0.6.07).** `{start_time_local_24h}` gives the kickoff as `HH:MM` in your Local Display Timezone (`13:15`, `19:00`), with no AM/PM and no zone label. It is blank when Local Display Timezone is unset. For example, a Pregame Description of `{start_day_local}, {start_date_local} at {start_time_local_24h} ({start_time_local})` with Local Display Timezone set to `Pacific/Auckland` gives `Friday, Dec 4 at 14:00 (2:00 PM NZDT)` for an 8:00 PM ET game. It only changes the text the plugin writes; it does not change how provider channel names are read or matched.

![The variable in the Local Display Timezone help text and the Sport Templates variable list](screenshots/v067_local_24h_variable.png)

![A Pregame block in the TV Guide using {start_time_local_24h}](screenshots/v067_local_24h_in_guide.png)

![The Sports Editor — Global Settings section, below the channel group sections](screenshots/v061_global_settings_section.png)

---

## Program artwork

Guide apps can show a program's image in more than one shape: main artwork on program cards (often portrait), a
landscape (16:9) image on wide tiles, and a backdrop behind a program's detail view. XMLTV carries these as the
programme's `<icon>` and its `<image type="still">` and `<image type="backdrop">` elements. With only the Logo URL,
every slot gets the same matchup logo. The three optional fields give each slot its own image:

| Field | Written as | Typically used for | Suggested game-thumbs template |
|---|---|---|---|
| **Program Poster URL** | the program's `<icon>` (replaces the Logo URL there; the channel logo is unchanged) | main card art | `{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/cover?style=1` (portrait, 1080×1440) |
| **Program Thumb URL** | `<image type="still">` | wide (16:9) tiles | `{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/thumb?aspect=16-9&style=1` (1920×1080) |
| **Program Backdrop URL** | `<image type="backdrop">` | detail-view background | `{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/thumb?aspect=16-9&style=2` (1920×1080) |

![The three optional Program Poster, Thumb and Backdrop URL fields in a sport's template section, blank by default with an example in each](screenshots/v064_program_artwork_fields.png)

All three accept the same variables as every other template, and each is shown as the field's placeholder. Leave a
field blank to turn it off. Dispatcharr exports a program's `custom_properties["images"]` as XMLTV `<image>`
elements (`apps/output/epg.py`), which is how the Thumb and Backdrop reach the guide.

## Game Thumbs & Logo URL Parameters

The default Logo URL template uses [sethwv/game-thumbs](https://github.com/sethwv/game-thumbs), a self-hostable matchup logo/thumbnail API:

```
{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/logo?style=1
```

- **`{gamethumbs_base}`** — set once in **Settings → Sports Editor → Game Thumbs Base URL**. Defaults to a publicly hosted instance; point it at your own self-hosted instance if you run one.
- **`{league_slug}`** — the sport's league path (`nfl`, `nba`, `mlb`, `nhl`, `ncaa-football`, `mls`).
- **`{away_team}` / `{home_team}`** — team slugs: the abbreviation (`den`, `atl`, etc.) for most leagues, and the full team name (`air-force-falcons`) for college football, where ESPN's abbreviations (`AFA`, `MTSU`, …) aren't all known to game-thumbs. A few very small schools aren't in game-thumbs at all and can't get a logo.
- **`?style=1`** — game-thumbs supports multiple visual styles; check its README for the current list and swap the number to taste. You can also use its `/thumb` endpoint instead of `/logo` for a wider matchup graphic instead of a single team crest — e.g. `{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/thumb`.

### Using the public default instance

Nothing to do — **Game Thumbs Base URL** already defaults to a publicly hosted instance, and Logo URL templates work out of the box. This is fine for most users; skip straight to [Starter Templates Per League](#starter-templates-per-league).

### Self-hosting your own game-thumbs instance

Reasons to self-host: you want guaranteed uptime independent of a third party, you're customizing thumbnail styles, or you just prefer not depending on an external service for something that shows up in your guide constantly.

1. **Deploy the container.** [sethwv/game-thumbs](https://github.com/sethwv/game-thumbs) ships a standard Docker image — follow its own README for the current `docker run` / `docker-compose.yml` invocation. A minimal setup is a single container exposing its HTTP port; no database or persistent volume is required.
2. **Make it reachable from wherever your guide renders.** This is the detail people miss: the URL needs to be reachable not just from the Dispatcharr *server*, but from every device/browser/app that actually displays your TV guide (since the guide client fetches the logo image directly, not proxied through Dispatcharr). A container port only reachable inside your home network won't work for a phone on cellular data, for example. Options, roughly in order of effort:
   - **Reverse proxy + real domain** (what EPG & Sports Editor's own public default instance uses): put the container behind Caddy/Nginx/Traefik on a subdomain, with a real TLS cert.
   - **Cloudflare Tunnel**: no port-forwarding or public IP needed, works well for a home server. Give the tunnel its own isolated Docker network from your other services if you're running multiple containers, so a compromise of one doesn't expose the others.
   - **LAN-only**: fine if every device viewing your guide is always on the same network (e.g. a single Plex/Jellyfin server on your home LAN with no remote access) — just use the container's local IP/port directly.
3. **Point EPG & Sports Editor at it.** Settings → Sports Editor → **Game Thumbs Base URL** → your instance's base URL (no trailing slash, e.g. `https://game-thumbs.example.com`). This one setting applies to every sport's Logo URL template, since they all reference `{gamethumbs_base}`.
4. **Verify it.** Open `{your-base-url}/nfl/kc/buf/logo?style=1` (swap in any real team abbreviations) directly in a browser — you should get an image back, not an error. If that works, click **Run Sport Templates Now** and check a matched channel's logo in Channels or the TV Guide.

---

## Starter Templates Per League

These are the built-in defaults — a good base to start from and adjust. The six original team sports share the same Channel Name and Logo URL pattern; only the assumed game duration (used to size the Live block) differs under the hood. Tennis and golf/NASCAR use their own starting points, since they don't have an away/home matchup shape.

### NFL / NBA / MLB / NHL / NCAA Football / MLS (shared starting point)

| Field | Default template |
|---|---|
| Channel Name | `{away_team_pascal} @ {home_team_pascal}` |
| Logo URL | `{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/logo?style=1` |
| Pregame Title | `{away_team_pascal} @ {home_team_pascal} - Pregame` |
| Pregame Description | `{start_day}, {start_date} at {start_time_et_ct}{broadcast_line}{venue_line}` |
| Live Title | `{away_team_pascal} @ {home_team_pascal}` |
| Live Description | `Live: {away_team_pascal} at {home_team_pascal}{broadcast_line}{venue_line}` |
| Postgame Title | `{away_team_pascal} @ {home_team_pascal} - Final` |
| Postgame Description | `{score_line}{venue_line}` |

### ATP / WTA (tennis)

| Field | Default template |
|---|---|
| Channel Name | `{away_team_pascal} vs {home_team_pascal}` |
| Logo URL | *(blank — game-thumbs doesn't have player crests; set your own if you have a source)* |
| Pregame Title | `{away_team_pascal} vs {home_team_pascal} - {round_name}` |
| Pregame Description | `{tournament_name}{court_line}, {start_day} {start_date} at {start_time_et_ct}{broadcast_line}` |
| Live Title | `{away_team_pascal} vs {home_team_pascal}` |
| Live Description | `Live: {tournament_name} {round_name}{court_line}{broadcast_line}` |
| Postgame Title | `{away_team_pascal} vs {home_team_pascal} - Final` |
| Postgame Description | `{result}{court_line}` |

### PGA TOUR / LPGA / NASCAR (single-title sports — no away/home split)

| Field | Default template |
|---|---|
| Channel Name | `{event_title}` |
| Logo URL | *(blank — game-thumbs doesn't cover golf/NASCAR)* |
| Pregame Title | `{event_title} - Pregame` |
| Pregame Description | `{start_day}, {start_date} at {start_time_et_ct}{broadcast_line}{venue_line}` |
| Live Title | `{event_title}` |
| Live Description | `Live: {event_title}{broadcast_line}{venue_line}` |
| Postgame Title | `{event_title} - Final` |
| Postgame Description | `{score_line}{venue_line}` |

### Estimated game/match duration (sizes the Live block only — not user-editable, informational)

| League | Assumed duration |
|---|---|
| NFL | 3.5 hours |
| NBA | 2.5 hours |
| MLB | 3.25 hours |
| NHL | 2.75 hours |
| NCAA Football | 3.5 hours |
| MLS | 2.25 hours |
| ATP | 2.5 hours |
| WTA | 2.0 hours |
| PGA TOUR | 5.5 hours |
| LPGA | 96 hours (~4 days — tournament-level data only, see caveat above) |
| NASCAR Cup Series | 3.5 hours |
| NASCAR Xfinity Series | 3.0 hours |
| NASCAR Craftsman Truck Series | 2.5 hours |

Tennis match length varies enormously in reality (a straight-sets match can finish in under an hour, a five-setter can run well past three) — the 2.0–2.5 hour estimate is a rough middle ground, not a real prediction; expect the Live block to sometimes run short or long relative to the actual match.

The remaining ~80 leagues (soccer, softball, basketball, lacrosse, boxing/MMA/darts, and the smaller golf/motorsport variants) aren't listed individually here — each uses a reasonable estimate for its sport category (soccer/most team sports ≈2.25h, baseball/softball ≈2.5–3.25h, boxing/MMA/darts ≈1h broadcast-slot, tournament-level golf variants ≈96h same as LPGA) rather than a researched per-league figure. None of these are load-bearing for correctness — they only affect how long the Live EPG block runs, not whether a channel matches.

Every game gets a Pregame block before kickoff and a Postgame block after the estimated end, regardless of league. How long each lasts is set by the **Pregame Window** (default: all day from midnight on game day, at least 6 hours) and **Postgame Window** (default: 3 hours) settings — see [Pregame and Postgame windows](#pregame-and-postgame-windows). All stored times are UTC, since Dispatcharr itself is timezone-neutral and EPG & Sports Editor is used by viewers worldwide; only the "midnight" used by the default Pregame Window follows your Local Display Timezone (US Eastern if blank).

### Ideas for customizing per league

- **NCAA Football** — team names can be long; consider a shorter Channel Name like `{away_team_pascal} @ {home_team_pascal}` if your guide truncates titles. (`{away_team}` / `{home_team}` are full-name slugs for college football, so they're not short — see the variable table.)
- **MLB** — add `{game_number_suffix}` to Channel Name to distinguish doubleheaders: `{away_team_pascal} @ {home_team_pascal}{game_number_suffix}`.
- **Any league with separate HOME/AWAY regional feeds** — add `{feed_line}` to Channel Name so both feeds don't collide on an identical name: `{away_team_pascal} @ {home_team_pascal}{feed_line}` → `Tampa Bay Rays @ Baltimore Orioles (Home Feed)`.
- **Any league** — swap `@` for `vs.` in Channel Name if you prefer that convention: `{away_team_pascal} vs. {home_team_pascal}`.

---

## Troubleshooting

**A channel never gets matched.**
Run **Run Sport Templates Now** and check the result message — it reports scanned vs. matched counts per group. Common causes: the channel's raw/renamed name doesn't contain a recognizable `@`/`vs`/`at` separator; the two team names are too different from the feed's naming (try checking the raw provider name against team abbreviations); or there's simply no game for that exact matchup in the current schedule window (most common for a channel representing a game that already happened days ago and won't recur soon).

**A channel matched, but nothing shows in the TV Guide.**
Check the game's actual kickoff time — if the entire Pregame→Postgame window has already passed, EPG & Sports Editor intentionally skips it rather than writing dead data (see [step 5 of the matching engine](#the-matching-engine-explained)). It'll pick up the channel's next real game automatically once your M3U provider updates the stream.

**Logo doesn't load.**
Confirm your Game Thumbs Base URL is reachable from wherever your player renders the guide (not just from the Dispatcharr server) — if you're self-hosting game-thumbs, it needs to be publicly reachable, not just container-internal.

**I changed a template and want to see the new EPG text without waiting.**
Click **Run Sport Templates Now** — it always regenerates all three blocks fresh for every currently-matched channel using your latest saved templates.

**Clicking the refresh icon (⟳) next to "EPG & Sports Editor: Sports Editor" in M3U & EPG Manager gives an error about the source URL.**
Expected — see the note in [Step 4](#step-4--run-it) above. That row intentionally has no URL. Use **Run Sport Templates Now** in the plugin's Actions list instead; your real EPG data was never affected.

**I get a "failed to update plugin settings: 400" error when running Sport Templates actions.**
Fixed in v0.4.03 — see the README FAQ. The action itself still completed and your data was written; update the plugin to clear the spurious error.

**A channel like `NCAAF 06: ABC` or a plain `ESPN2` never matches (v0.5.00+).**
That name has no `Team @ Team` shape, so it needs [Network Channel matching](#the-matching-engine-explained), not the normal matchup matcher. Inside a specific-league group it's tried automatically (no extra setting); for a channel not tied to one league, set the group's Sport Template to **Any Sport**. If it still doesn't match: confirm the channel name actually contains a network name/code the plugin recognizes (`ABC`, `ESPN2`, `SEC Network`, etc. — see the README's [Network Channels](../README.md#network-channels) section for how this is parsed), and that a game is genuinely airing on that network right now or soon — SDP often doesn't publish a game's network until close to game day (see the no-network FAQ entries above), which looks identical to "no match" from the plugin's side. Also check the channel isn't just showing an **already-finished** game — a fully-elapsed Pregame→Postgame window is treated as no match on purpose (step 5 above), so a stale channel showing yesterday's matchup won't update until your provider refreshes it.

**A provider's numbered or "ALT" second feed of a network (`BIG TEN NETWORK 2`, `BIG TEN NETWORK ALT`, etc.) isn't recognized for Network Channel matching.**
Fixed in v0.5.01 (numbered feeds) and v0.5.06 (`ALT`/`ALTERNATE` feeds). SDP only carries one code per network (`BTN`, no separate `BTN2` or `BTN ALT`), so a trailing regional/alternate-feed marker is stripped before matching — `BIG TEN NETWORK 2` and `BIG TEN NETWORK ALT` both resolve to the same `BTN` as `BIG TEN NETWORK`. Networks whose code genuinely ends in a digit with no preceding space (`ESPN2`, `FS1`) are unaffected.

**Two channels for the same game (`(Pistons In-Arena)` / `(Pelicans In-Arena)`) get identical names and descriptions.**
Fixed in v0.6.11 (GH #40). A feed named in a parenthetical before the date wasn't recognized, so `{feed_tag}`/`{feed_line}` came back blank. Add `{feed_line}` to Channel Name (and `{feed_tag}` to a description) — `{away_team_pascal} @ {home_team_pascal}{feed_line}` → `Orlando Magic @ Detroit Pistons (Pistons In-Arena)`.

![Renamed channels](screenshots/v0611_feed_in_arena_channels.jpg)
![Guide descriptions](screenshots/v0611_feed_in_arena_guide.png)

**`{feed_line}`/`{feed_tag}` is empty even though the provider clearly tags Home/Away feeds.**
Fixed in v0.5.01. Some providers separate the feed tag from the date with a literal `@` (`... HOME @ 27 Sep 01:05 PM ET`) instead of a space (`... HOME 23 Aug 01:35 PM ET`) — only the space-separated shape was recognized before. Both are handled now.

**A channel matched the wrong DATE — same two teams, but a game days away instead of the one named in the channel's own text.**
Two separate fixes, same symptom, different cause. (1) Fixed in v0.5.02: when both the correct date's game AND a same-teams rematch were *both* still inside the matching window, the tie-break let "which row's team order matches the channel text" outrank "which date is closest to right now" — orientation is no longer trusted over date proximity for this. (2) Fixed in v0.5.05, a deeper case of the same symptom: a *stale* channel whose own named game had already aged completely out of the matching window (see [step 4](#the-matching-engine-explained)) had no correct candidate left at all — only an unrelated future rematch remained, which won by default. Now, whenever the channel's own name has a parseable date, a match whose real date disagrees by more than 36 hours is rejected outright rather than trusted — see [step 5](#the-matching-engine-explained).

**Can I stop a channel from showing an already-refreshed-but-stale game name until the provider catches up?**
Yes, as of v0.5.02 — see [Hiding auto-created channels with a past date in their name](#hiding-auto-created-channels-with-a-past-date-in-their-name-v0502).

**A channel for a prime-time NFL game (Sunday/Monday/Thursday Night Football) doesn't match, even though the game is definitely in the schedule.**
Fixed in v0.5.03 for the `4K - SNF`/`HD MNF:`/bare `TNF` shape (`NFL | 4K - SNF 8:20pm Rams at Broncos`) — a resolution tag plus prime-time broadcast-slot code wasn't recognized as noise, so it stayed stuck to the team name text (`4K - SNF 8:20pm Rams`) and scored nothing against any real team. If a similar new one turns up — any provider decoration this guide's parsing rules above don't already cover — that's not a same-day-matching weakness; the matching engine itself is solid once it has clean team text, the noise-stripping patterns are just a known list, and a genuinely new provider format has to be seen once before it can be added. **Report it** (with the exact raw channel name) rather than assuming it's unfixable — every format added here stays fixed for everyone going forward.

**College football channels like `B1G Football - Purdue at Illinois` or `Football - UTEP at New Mexico` don't match.**
Fixed in v0.5.08: a leading conference/league tag plus the word *Football* and a dash (`B1G Football - `, `Football - `, `SEC Football: `, `American Football NCAA Football `) is now recognized as decoration, and a time glued to the end of a team name (`UC Davis 10pm`) is stripped. As always, if you have a channel shape that still doesn't match, send the exact raw channel name.

---

## Still stuck?

Check the [README FAQ](../README.md#faq) — it has an entry for most reported problems, including channels that won't match, wrong-date matches and hidden channels — and the [Actions Reference](../README.md#actions-reference) for what each button does. If your problem isn't covered, [open an issue](https://github.com/jstevenscl/epg-and-sports-editor/issues) and include the **exact raw channel name** and the relevant Dispatcharr log lines.

---

## Credits

- The per-sport template UX (Channel Name / Logo URL / Pregame / Live / Postgame fields) was inspired by [Pharaoh-Labs' Teamarr](https://github.com/Pharaoh-Labs/teamarr), used with permission.
- Matchup logos/thumbnails via [sethwv/game-thumbs](https://github.com/sethwv/game-thumbs) (MIT), used with permission.
- Schedule data via [sports-data-platform](https://api.tickarr.com).
