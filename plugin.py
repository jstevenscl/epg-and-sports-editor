"""
EPG & Sports Editor — Dispatcharr Plugin
Maintains transformed virtual copies of EPG sources using per-source, per-field
regex and find/replace rules. Fields are generated dynamically from the DB so
any user's EPG sources appear as toggles without hardcoded names.

Also generates fill EPG schedules for channels with no EPG data, and includes
a Sports Editor that matches auto-synced channels against live schedule data.
"""

import collections
import contextlib
import json
import logging
import os
import re
import threading
import unicodedata
from functools import lru_cache
from django.db import transaction

LOGGER = logging.getLogger("plugins.epg-and-sports-editor")


def _ensure_log_visible():
    """Dispatcharr's Celery workers start with the root logger at WARNING (the worker is
    launched without `-l info`), and the scheduled M3U/EPG refresh — and therefore every
    post-refresh Sports Editor pass, including the past-date hide — runs inside those
    workers. Without this, all of this plugin's INFO lines ("hid channel", "un-hid",
    "hide-state", ...) were silently dropped for any pass a scheduled refresh triggered.
    Raises ONLY this plugin's logger to the level Dispatcharr is configured for (INFO by
    default); an explicit quieter DISPATCHARR_LOG_LEVEL (warning/error) is respected, and
    the web processes, already at INFO, are unaffected."""
    try:
        wanted = (os.environ.get("DISPATCHARR_LOG_LEVEL") or "info").strip().lower()
        level = {"trace": logging.DEBUG, "debug": logging.DEBUG, "info": logging.INFO}.get(wanted)
        if level is not None and LOGGER.getEffectiveLevel() > level:
            LOGGER.setLevel(level)
    except Exception:
        pass


_ensure_log_visible()
VIRTUAL_PREFIX = "EPG & Sports Editor: "
PLUGIN_KEY = "epg_and_sports_editor"


def _candidate_plugin_keys():
    """Every PluginConfig.key this install could be stored under, best guess first.

    Dispatcharr keys a plugin by its FOLDER name (folder.replace(" ", "_").lower()),
    hyphens preserved — so a registry install lands as "epg_and_sports_editor" but
    a manual copy into "epg-and-sports-editor" is keyed with hyphens. Guessing one
    constant has broken this twice (v0.4.00 rename, then a hyphen-folder install
    where the M3U/EPG post-refresh signals silently found no settings). Derive the
    key the same way the loader does, and keep both known spellings as fallbacks."""
    folder = os.path.basename(os.path.dirname(os.path.abspath(__file__)))
    keys = []
    for k in (folder.replace(" ", "_").lower(), PLUGIN_KEY, PLUGIN_KEY.replace("_", "-")):
        if k and k not in keys:
            keys.append(k)
    return keys


def _find_plugin_config(enabled_only=False):
    """This plugin's PluginConfig row, whichever key spelling the install used."""
    from apps.plugins.models import PluginConfig
    qs = PluginConfig.objects.filter(key__in=_candidate_plugin_keys())
    if enabled_only:
        qs = qs.filter(enabled=True)
    rows = {c.key: c for c in qs}
    for k in _candidate_plugin_keys():
        if k in rows:
            return rows[k]
    return None


# ── Manifest-version-aware settings UI (Dispatcharr 0.34.0+) ─────────────────────
# `section` / `multiselect` field types only exist from manifest_version 1. On a v0
# manifest the host DROPS them (with a log warning), so the plugin must pick its field
# style from its OWN plugin.json: v1+ on a host that knows the types -> modern fields;
# anything else -> the legacy flat text fields. One codebase serves both; flipping
# plugin.json "manifest_version" is the whole switch.
def _own_manifest_version():
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugin.json")
        with open(path, encoding="utf-8") as fh:
            return int(json.load(fh).get("manifest_version", 0))
    except Exception:
        return 0


def _modern_ui():
    """True when this install should render sections + multiselects."""
    if _own_manifest_version() < 1:
        return False
    try:
        from apps.plugins.field_versions import FIELD_TYPE_VERSIONS
        return "multiselect" in FIELD_TYPE_VERSIONS and "section" in FIELD_TYPE_VERSIONS
    except Exception:
        return False


# ── Channel-group name settings (include / exclude / fill) ───────────────────────
# Stored as a LIST by the multiselect control, or as a legacy comma-separated string
# (older versions, and the text field on a v0 manifest). Every reader goes through
# _as_name_list / _resolve_group_names so both shapes work.
_GROUP_NAME_KEYS = ("include_groups", "exclude_groups", "fill_groups")


def _as_name_list(raw):
    """Group names from a multiselect value (list) or a legacy comma-separated string."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(n).strip() for n in raw if str(n).strip()]
    return [n.strip() for n in str(raw).split(",") if n.strip()]


def _resolve_group_names(raw):
    """Exact ChannelGroup names for saved group names. EXACT match first; only a name
    with no exact match falls back to a case-insensitive match (which may legitimately
    return several groups). IPTV providers ship groups that differ only by case
    ("BEIN SPORTS" and "Bein Sports") — a hand-typed legacy "Bein Sports" used to match
    nothing when the provider spelled it "BEIN SPORTS", while a pure __iexact lookup
    raises on duplicates. One query, never raises."""
    names = _as_name_list(raw)
    if not names:
        return []
    from apps.channels.models import ChannelGroup
    existing = list(ChannelGroup.objects.values_list("name", flat=True))
    # Saved names arrive stripped (and the UI strips option values), so compare on the
    # stripped form: providers do ship "24/7 CHANNELS" and "24/7 CHANNELS " as two groups.
    by_strip = {}
    by_fold = {}
    for n in existing:
        by_strip.setdefault(n.strip(), []).append(n)
        by_fold.setdefault(n.strip().casefold(), []).append(n)
    resolved = []
    for name in names:
        hits = by_strip.get(name) or by_fold.get(name.casefold(), [])
        for h in hits:
            if h not in resolved:
                resolved.append(h)
    return resolved


def _migrate_group_name_settings():
    """One-time, idempotent: legacy CSV strings in the group-name settings become lists
    so the multiselect controls show the user's existing selections. Modern UI only."""
    try:
        cfg = _find_plugin_config()
        if not cfg or not cfg.settings:
            return
        settings = dict(cfg.settings)
        changed = False
        for key in _GROUP_NAME_KEYS:
            if isinstance(settings.get(key), str):
                settings[key] = _as_name_list(settings[key])
                changed = True
        if changed:
            cfg.settings = settings
            cfg.save(update_fields=["settings"])
            LOGGER.info("EPG & Sports Editor: migrated group-name settings from comma-separated text to multiselect lists")
    except Exception as e:
        LOGGER.warning(f"EPG & Sports Editor: group-name settings migration skipped: {e}")


# Per-entity sections start collapsed (one per EPG source / channel group / sport
# template — hundreds of fields otherwise); the top-level ones start open.
_COLLAPSED_SECTION_RE = re.compile(r"^_section_(src_\d+|sports_editor_\d+|sport_template_.+)$")


def _apply_sections(fields):
    """Turn this plugin's `_section_*` info headers into collapsible `section` fields and
    attach the fields that follow each header to it. Display-only: setting ids and saved
    values are untouched. The header's description stays visible as the section's first
    (info) member."""
    out, current = [], None
    for f in fields:
        fid = f.get("id", "")
        if f.get("type") == "info" and fid.startswith("_section"):
            current = "sec" + fid                       # e.g. sec_section_src_5
            marker = {"id": current, "type": "section",
                      "label": (f.get("label") or fid).strip(" ═─-") or fid}
            if _COLLAPSED_SECTION_RE.match(fid):
                marker["collapsed"] = True
            out.append(marker)
            if f.get("description"):
                out.append({"id": fid, "type": "info", "label": "", "description": f["description"],
                            "section": current})
            continue
        if current and f.get("type") != "section" and "section" not in f:
            f = {**f, "section": current}
        out.append(f)
    return out


def _link_channel_epg(channel, epg_entry):
    """Point `channel` at a plugin-owned EPGData row WITHOUT firing Dispatcharr's
    Channel post_save signal.

    That signal queues parse_programs_for_tvg_id for the newly linked EPGData, which
    expects an XMLTV file on disk for the source. Every EPG source this plugin owns
    (Sports Editor / Fill / the per-source virtual copies) is a URL-less xmltv source
    because the plugin writes the ProgramData rows itself — so the parse task can
    only fail, and it stamps the source `status="error"` ("Failed to download EPG
    data, cannot parse programs") even though the program data is fine. A queryset
    .update() skips model signals; callers invalidate the guide cache themselves via
    _invalidate_epg_output_cache() once their program rows are committed."""
    type(channel).objects.filter(pk=channel.pk).update(epg_data=epg_entry)
    channel.epg_data = epg_entry


def _invalidate_epg_output_cache():
    """Drop Dispatcharr's cached /output/epg (XMLTV) chunks once the current
    transaction commits, so the guide rebuilds from the programs this plugin just
    wrote. Dispatcharr's own signal did this as a side effect of linking a channel
    (before our program rows were written, and not at all when a channel was already
    linked and only its programs changed). Guarded: a Dispatcharr without this
    helper simply skips it."""
    def _do():
        try:
            from apps.output.streaming_chunk_cache import invalidate_epg_chunk_cache
            invalidate_epg_chunk_cache()
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: could not invalidate EPG output cache: {e}")
    try:
        transaction.on_commit(_do)
    except Exception:
        _do()


# Pre-rename identifiers (this plugin shipped as "EPGeditARR"/"epgeditarr" through
# v0.3.03) — kept around solely so _migrate_from_legacy_key() can find and carry
# forward an existing install's settings/virtual EPG sources without orphaning them.
_LEGACY_PLUGIN_KEY = "epgeditarr"
_LEGACY_VIRTUAL_PREFIX = "EPGeditARR: "
_LEGACY_CUSTOM_PROP_KEYS = {
    "epgeditarr_source_id": "epg_and_sports_editor_source_id",
    "epgeditarr_sports": "epg_and_sports_editor_sports",
    "epgeditarr_fill": "epg_and_sports_editor_fill",
}

FILL_SOURCE_NAME = "EPG & Sports Editor: Fill"
FILL_CACHE_KEY = "fill_channel_cache"
FILL_CACHE_UPDATED_KEY = "fill_channel_cache_updated"
FILL_CACHE_TTL_DAYS = 7

# Preview Rule Changes scans this many programs per source. It used to stop at the first 2000
# — of a 9,889-program guide, in arbitrary order — so a rule aimed at a few games could report
# "0 changes" simply because none of them were in the sample.
PREVIEW_MAX_PROGRAMS = 50000

SDP_SCHEDULE_URL = "https://api.tickarr.com/v1/schedule.json"
SPORTS_EPG_SOURCE_NAME = "EPG & Sports Editor: Sports Editor"
# Django cache key (Redis-backed in Dispatcharr) — deliberately NOT stored in
# PluginConfig.settings. Dispatcharr's plugin UI round-trips the WHOLE current
# settings blob on every Save/Run click (silently, before running the action),
# and this schedule payload (4-6MB+ for the full multi-league feed) was getting
# uselessly re-uploaded on every click — large enough to trip a body-size limit
# in some deployments (reverse proxy or WSGI layer) and surface as a "failed to
# update settings: 400" error even though the action itself completes fine.
SDP_CACHE_KEY = "epg_and_sports_editor:sdp_schedule_cache"
SDP_CACHE_TTL_SECS = 30 * 60

# How long after a game's estimated end a matched channel keeps its game name/logo and
# a "Postgame" EPG block. User-configurable (Sports Editor -> "Postgame Window"); the
# automatic post-refresh path reads RAW saved settings, so an unsaved field must fall
# back to this default rather than to "nothing".
SPORTS_POSTGAME_HOURS_DEFAULT = 3.0
SPORTS_POSTGAME_HOURS_MAX = 12.0          # _find_sdp_event only looks back 20h from now
SPORTS_POSTGAME_HOURS_OPTIONS = ["0", "1", "2", "3", "4", "6", "8", "12"]

# When a matched game's "Pregame" guide block starts. "midnight" (default) = 00:00 on the
# game's calendar day in the viewer's timezone (Local Display Timezone, else US Eastern),
# so a game-dedicated channel reads as pregame all day — but never less than
# SPORTS_PREGAME_MIDNIGHT_MIN_HOURS before kickoff, so a kickoff shortly after local
# midnight (common for viewers far from the game's timezone) still gets a real pregame.
# Otherwise N hours before kickoff.
SPORTS_PREGAME_DEFAULT = "midnight"
SPORTS_PREGAME_MIDNIGHT_MIN_HOURS = 6.0   # "midnight" never yields less than this before kickoff
SPORTS_PREGAME_HOURS_MAX = 48.0
SPORTS_PREGAME_OPTIONS = ["midnight", "0", "1", "2", "3", "4", "6", "12", "24"]


def _pregame_start(start_utc, settings):
    """UTC datetime at which the Pregame block starts for a game kicking off at
    `start_utc`, per the "Pregame Window" setting (see SPORTS_PREGAME_*). A missing,
    blank or garbled value means the default. The old behavior anchored "all day" to
    UTC midnight, which made it depend on whether kickoff crossed UTC midnight — an
    8:10 PM ET game got ~10 minutes of pregame, a 7:00 PM ET game ~23 hours."""
    from datetime import timedelta, timezone
    settings = settings or {}
    val = settings.get("sports_editor_pregame_hours")
    raw = SPORTS_PREGAME_DEFAULT if val in (None, "") else str(val).strip().lower()
    if raw != SPORTS_PREGAME_DEFAULT:
        try:
            return start_utc - timedelta(hours=max(0.0, min(SPORTS_PREGAME_HOURS_MAX, float(raw))))
        except ValueError:
            pass
    tz = None
    try:
        from zoneinfo import ZoneInfo
        for name in (settings.get("sports_editor_display_tz"), "America/New_York"):
            if not name:
                continue
            try:
                tz = ZoneInfo(name)
                break
            except Exception:
                continue
    except Exception:
        pass
    if tz is None:
        std = start_utc + timedelta(hours=-5)       # US Eastern, real DST rule (no tz database)
        tz = timezone(timedelta(hours=-4 if _us_dst_active(std.year, std.month, std.day, std.hour) else -5))
    local = start_utc.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return min(midnight, start_utc - timedelta(hours=SPORTS_PREGAME_MIDNIGHT_MIN_HOURS))


def _postgame_hours(settings):
    """Configured postgame window in hours, clamped to [0, SPORTS_POSTGAME_HOURS_MAX];
    the default for a missing/blank/garbled value."""
    try:
        hours = float((settings or {}).get("sports_editor_postgame_hours"))
    except (TypeError, ValueError):
        return SPORTS_POSTGAME_HOURS_DEFAULT
    return max(0.0, min(SPORTS_POSTGAME_HOURS_MAX, hours))
# How long a stale cache entry stays available as a fetch-failure fallback.
SDP_CACHE_STALE_TTL_SECS = 24 * 60 * 60

# Tracks which Channel ids the "Hide auto-created channels with a past date in
# their name" feature has itself hidden (Channel.hidden_from_output=True). This is
# the ONLY thing that lets the plugin tell its own hides from a user's manual ones,
# so it must be durable: it lives in the Sports Editor EPGSource's custom_properties
# (Postgres), NOT in the cache — Dispatcharr's bundled Redis has no persistence, so a
# container restart/update used to wipe the set while hidden_from_output stayed True,
# leaving matched/EPG'd channels hidden forever with no way to un-hide them. Also kept
# out of PluginConfig.settings (the plugin UI round-trips and can overwrite that blob).
HIDDEN_PAST_CHANNELS_PROP_KEY = "hidden_past_channel_ids"
# Pre-v0.5.15 location, read once to migrate then deleted.
HIDDEN_PAST_CHANNELS_CACHE_KEY = "epg_and_sports_editor_hidden_past_channels"
# Diagnostic only: ids of hidden-but-not-ours channels already logged, so each is listed once.
HIDDEN_UNTRACKED_SEEN_CACHE_KEY = "epg_and_sports_editor_hidden_untracked_seen"
# Grace period after a channel's embedded date/time before it counts as "past" —
# absorbs the coarse timezone/DST approximation in _parse_embedded_datetime.
# Measured from the game's START time as stated in the channel name, not from its end.
# User-configurable ("sports_editor_hide_past_grace_hours"); this is the default.
PAST_CHANNEL_GRACE_HOURS = 4.0
PAST_CHANNEL_GRACE_HOURS_MAX = 72.0
PAST_CHANNEL_GRACE_HOURS_OPTIONS = ["1", "2", "3", "4", "5", "6", "8", "12", "24", "48"]


def _past_grace_hours(settings):
    """Configured hide-past grace in hours (clamped to [0, PAST_CHANNEL_GRACE_HOURS_MAX]);
    the default for a missing/blank/garbled value — the automatic post-refresh path
    reads RAW saved settings, so an unsaved field must fall back to the default."""
    try:
        hours = float((settings or {}).get("sports_editor_hide_past_grace_hours"))
    except (TypeError, ValueError):
        return PAST_CHANNEL_GRACE_HOURS
    return max(0.0, min(PAST_CHANNEL_GRACE_HOURS_MAX, hours))


GAME_START_PROP_KEY = "game_start_utc"
# Identity of the game a channel was matched to (see _event_merge_key); stored next to
# game_start_utc on the generated ProgramData so the "merge duplicate game channels"
# pass can compare channels from different M3U accounts without re-matching them.
GAME_KEY_PROP_KEY = "game_key"
# Durable state of the "merge duplicate game channels" feature, on the Sports Editor
# EPGSource's custom_properties (same reasoning as HIDDEN_PAST_CHANNELS_PROP_KEY):
#   {"<primary channel id>": {"dups": [hidden duplicate channel ids],
#                             "streams": [stream ids this feature copied onto the primary]}}
MERGED_DUPES_PROP_KEY = "merged_duplicate_channels"


def _event_merge_key(event, feed_tag=""):
    """Stable identity for a matched game: kickoff + both sides (+ tournament and HOME/
    AWAY feed tag). Deliberately NOT the league slug — a game can sit under two pooled
    slugs (see _SPORT_SLUG_POOL) and channels matched via either are still the same game.
    None when the event has no usable identity, so unrelated games are never merged."""
    def norm(s):
        return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())
    start = event.get("start_time_utc") or ""
    away = event.get("away_team_name") or event.get("away_team_abbr") or ""
    home = event.get("home_team_name") or event.get("home_team_abbr") or ""
    if not start or not (norm(away) or norm(home)):
        return None
    return "|".join([start, norm(away), norm(home), norm(event.get("tournament_name")), norm(feed_tag)])


def _merged_dup_ids(epg_source):
    """Channel ids currently hidden as merged duplicates (read from the loaded EPGSource)."""
    out = set()
    state = (getattr(epg_source, "custom_properties", None) or {}).get(MERGED_DUPES_PROP_KEY) or {}
    for entry in state.values():
        for d in (entry or {}).get("dups") or ():
            try:
                out.add(int(d))
            except (TypeError, ValueError):
                pass
    return out


def _generated_game_start(ch):
    """Exact UTC kickoff recorded on this plugin's generated EPG for `ch`, or None.
    Only trusted while the channel's name is still the one this plugin wrote (the EPG
    entry's name is set to the rendered channel name on every match); a provider rename
    since then means the stored game may no longer be the channel's game. None also for
    rows written before this key existed — callers fall back to parsing the name."""
    from datetime import datetime, timezone
    from apps.epg.models import ProgramData
    row = (
        ProgramData.objects.filter(
            epg__tvg_id=f"epg-and-sports-editor-sports-{ch.id}", epg__name=ch.name,
            custom_properties__has_key=GAME_START_PROP_KEY,
        ).order_by("start_time").first()
    )
    if row is None:
        return None
    try:
        when = datetime.fromisoformat(str((row.custom_properties or {}).get(GAME_START_PROP_KEY)))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _has_current_generated_epg(ch, now):
    """True if this plugin's own generated Sports Editor EPG for `ch` (the per-channel
    EPGData keyed `epg-and-sports-editor-sports-<id>`, see _process_sports_editor_
    channel) still has a programme block that hasn't ended by `now`."""
    from apps.epg.models import ProgramData
    return ProgramData.objects.filter(
        epg__tvg_id=f"epg-and-sports-editor-sports-{ch.id}", end_time__gt=now
    ).exists()

_MATCHUP_SEP_RE = re.compile(r"\s+(?:@|vs\.?|v\.?|at)\s+", re.IGNORECASE)


# Key = sports-data-platform's own league_slug (api.tickarr.com), reused directly
# as the game-thumbs league slug too for team sports. Covers every league_slug SDP
# exposes as of 2026-08-16 except: table tennis/WTT (different sport, day/session-
# based, needs its own matcher — not built yet) and "mecum-auctions" (a car auction
# livestream SDP files under motor-sports, not an actual sport — deliberately
# excluded). Two near-duplicate slugs worth knowing about, both included as-is
# rather than guessed at: "la-liga" (25 events) and "laliga" (8 events) both claim
# to be Spanish La Liga — likely two different ingest sources SDP hasn't merged;
# same for "laliga-2"/LALIGA 2. If one of a pair is consistently empty for you,
# just don't enable it for any group.
_SPORT_TEMPLATES = {
    "nfl":           "NFL",
    "nba":           "NBA",
    "mlb":           "MLB",
    "nhl":           "NHL",
    "ncaa-football": "NCAA Football",
    "mls":           "MLS",
    "atp":           "ATP (Men's Tennis)",
    "wta":           "WTA (Women's Tennis)",
    "pga":           "PGA TOUR (Golf)",
    "lpga":          "LPGA (Golf)",
    "nascar-cup-series":       "NASCAR Cup Series",
    "nascar-xfinity-series":   "NASCAR Xfinity Series",
    "nascar-craftsman-trucks": "NASCAR Craftsman Truck Series",
    # Soccer
    "premier-league":       "Premier League",
    "championship":         "EFL Championship",
    "efl-league-one":       "EFL League One",
    "efl-league-two":       "EFL League Two",
    "carabao-cup":          "Carabao Cup",
    "community-shield":     "Community Shield",
    "la-liga":              "La Liga",
    "laliga":               "LALIGA",
    "laliga-2":             "LALIGA 2",
    "bundesliga":           "Bundesliga",
    "3-liga":               "3. Liga",
    "ligue-1":              "Ligue 1",
    "serie-a":              "Serie A",
    "liga-portugal":        "Liga Portugal",
    "eredivisie":           "Eredivisie",
    "super-lig":            "Süper Lig",
    "scottish-premiership": "Scottish Premiership",
    "liga-mx":              "Liga MX",
    "usl-championship":     "USL Championship",
    "usl-league-one":       "USL League One",
    "leagues-cup":          "Leagues Cup",
    "nwsl":                 "NWSL",
    "northern-super-league": "Northern Super League",
    "j1-league":            "J1 League",
    "brasileirao":          "Brasileirão Série A",
    "copa-libertadores":    "Copa Libertadores",
    "copa-sudamericana":    "Copa Sudamericana",
    "arg-primera":          "Argentine Primera División",
    "ncaaw-soccer":         "NCAAW Soccer",
    "ncaam-soccer":         "NCAAM Soccer",
    "big-ten-soccer-w":     "Big Ten Soccer (W)",
    "big-ten-soccer-m":     "Big Ten Soccer (M)",
    "world-cup":                 "FIFA World Cup",
    "champions-league":          "UEFA Champions League",
    "ucl-qualifying":            "UCL Qualifying",
    "uecl-qualifying":           "UECL Qualifying",
    "uel-qualifying":            "UEL Qualifying",
    "mens-international-friendly": "Men's International Friendly",
    "usl-cup":                   "USL Cup",
    # Baseball
    "ncaa-baseball": "NCAA Baseball",
    "alb":           "ALB",
    "wpbl":          "WPBL",
    "jlb":           "JLB",
    "interlb":               "INTERLB",
    "little-league-baseball": "Little League Baseball",
    "necb":                  "NECB",
    "slbase":                "SLBASE",
    # Softball (all standard team-vs-team, same as baseball — no live events in the
    # rolling feed window when this was added since it's spring/summer sport
    # off-season, but a real team sport not requiring data-shape verification)
    "ausl":                   "AUSL",
    "hssoft":                 "HSSOFT",
    "jlsoft":                 "JLSOFT",
    "little-league-softball": "Little League Softball",
    "ncaa-softball":          "NCAA Softball",
    "slsoft":                 "SLSOFT",
    # Volleyball
    "ncaa-volleyball":        "NCAA Volleyball",
    "ncaa-womens-volleyball": "NCAA Women's Volleyball",
    "big-ten-volleyball-w":   "Big Ten Volleyball (W)",
    # Basketball
    "ncaam":           "NCAAM Basketball",
    "ncaaw-basketball": "NCAAW Basketball",
    "nznbl":           "NZNBL",
    "euroleague-basketball": "EuroLeague Basketball",
    "eurocup-basketball":    "EuroCup Basketball",
    # Other team sports
    "wnba":                 "WNBA",
    "afl":                  "AFL",
    "pll":                  "PLL (Lacrosse)",
    "bhslax":               "BHSLAX (Lacrosse)",
    "ghslax":               "GHSLAX (Lacrosse)",
    "wll":                  "WLL (Lacrosse)",
    "big-ten-field-hockey": "Big Ten Field Hockey",
    "ncaaf":                "NCAAF",  # separate live slug from ncaa-football, confirmed distinct in feed
    "nfl-flag":             "NFL FLAG",
    "ufl":                  "UFL",
    "ufc":                  "UFC",
    # Person-vs-person sports (boxing/MMA/darts/college tennis) — same matchup
    # shape as tennis/UFC by the nature of the sport (always exactly 2
    # competitors), used with _person_name_score. No live events to verify field
    # population against at the time these were added (see docs caveat).
    "most-valuable-promotions": "Boxing (Most Valuable Promotions)",
    "pfl":                      "PFL (MMA)",
    "legacy-alliance":          "Legacy Alliance (MMA)",
    "pdc":                      "PDC (Darts)",
    "cwten":                    "College Women's Tennis",
    # Single-title sports (no away/home split — see _SPORT_MATCH_MODE below)
    "f1":                          "Formula 1",
    "world-surf-league":           "World Surf League",
    "sport-fishing-championship":  "Sport Fishing Championship",
    "cwgol": "College Women's Golf",
    "wagc":  "World Amateur Golf Council",
}

# Estimated game length used to size the "Live" EPG block. Approximate on purpose —
# real end times aren't published by SDP, so this just needs to comfortably cover
# a typical broadcast window.
_LEAGUE_DURATION_HOURS = {
    "nfl":           3.5,
    "nba":           2.5,
    "mlb":           3.25,
    "nhl":           2.75,
    "ncaa-football": 3.5,
    "mls":           2.25,
    "atp":           2.5,
    "wta":           2.0,
    "pga":           5.5,
    # LPGA's SDP ingest is tournament-level only (no round/group breakdown like
    # PGA TOUR has) — one row per multi-day tournament, so there's no sensible
    # single-round duration to estimate. Sized to span a whole 4-day event instead
    # of one round, so the Live block covers the tournament rather than reading as
    # "Postgame" by the second day. Revisit once/if SDP adds round-level LPGA data.
    "lpga":          96.0,
    "nascar-cup-series":       3.5,
    "nascar-xfinity-series":   3.0,
    "nascar-craftsman-trucks": 2.5,
    # Soccer — standard ~2 hour broadcast (90 min + halftime + stoppage) across
    # every league here; no per-league variation known, same estimate as MLS.
    "premier-league": 2.25, "championship": 2.25, "efl-league-one": 2.25,
    "efl-league-two": 2.25, "carabao-cup": 2.25, "community-shield": 2.25,
    "la-liga": 2.25, "laliga": 2.25, "laliga-2": 2.25, "bundesliga": 2.25,
    "3-liga": 2.25, "ligue-1": 2.25, "serie-a": 2.25, "liga-portugal": 2.25,
    "eredivisie": 2.25, "super-lig": 2.25, "scottish-premiership": 2.25,
    "liga-mx": 2.25, "usl-championship": 2.25, "usl-league-one": 2.25,
    "leagues-cup": 2.25, "nwsl": 2.25, "northern-super-league": 2.25,
    "j1-league": 2.25, "brasileirao": 2.25, "copa-libertadores": 2.25,
    "copa-sudamericana": 2.25, "arg-primera": 2.25, "ncaaw-soccer": 2.25,
    "ncaam-soccer": 2.25, "big-ten-soccer-w": 2.25, "big-ten-soccer-m": 2.25,
    "world-cup": 2.25, "champions-league": 2.25, "ucl-qualifying": 2.25,
    "uecl-qualifying": 2.25, "uel-qualifying": 2.25,
    "mens-international-friendly": 2.25, "usl-cup": 2.25,
    # Baseball — same estimate as MLB.
    "ncaa-baseball": 3.25, "alb": 3.25, "wpbl": 3.25, "jlb": 3.25,
    "interlb": 3.25, "little-league-baseball": 2.0, "necb": 3.25, "slbase": 3.25,
    # Softball — shorter than baseball (7 innings standard vs 9, no fixed real
    # figure researched, this is a reasonable estimate not a confirmed one).
    "ausl": 2.5, "hssoft": 2.0, "jlsoft": 2.5, "little-league-softball": 2.0,
    "ncaa-softball": 2.5, "slsoft": 2.5,
    # Volleyball
    "ncaa-volleyball": 2.0, "ncaa-womens-volleyball": 2.0, "big-ten-volleyball-w": 2.0,
    "ncaam": 2.5, "ncaaw-basketball": 2.5, "nznbl": 2.5,
    "euroleague-basketball": 2.25, "eurocup-basketball": 2.25,
    "ncaab": 2.5, "ncaaw": 2.5, "big-ten-basketball-m": 2.5, "big-ten-basketball-w": 2.5,
    "big-ten-football": 3.5,
    "wnba": 2.5,
    "afl": 2.5,
    "pll": 2.0, "bhslax": 2.0, "ghslax": 2.0, "wll": 2.0,
    "big-ten-field-hockey": 2.0,
    "ncaaf": 3.5,
    "nfl-flag": 1.5,
    "ufl": 3.5,
    # UFC/boxing/MMA/darts: SDP has both whole-card summary rows (empty away
    # side, ignored by the matchup matcher) and individual-bout rows (real
    # competitor names). This is a rough single-bout broadcast-slot estimate, not
    # a researched figure — actual bout length varies enormously, so this is
    # sized for the surrounding broadcast window, not the bout itself.
    "ufc": 1.0, "most-valuable-promotions": 1.0, "pfl": 1.0, "legacy-alliance": 1.0,
    "pdc": 1.0,
    "cwten": 2.0,
    # F1 and World Surf League are single rows per race weekend / contest window,
    # not per-session — same tournament-level shape as LPGA, sized the same way
    # (span the whole weekend/window rather than one session). World Surf League's
    # duration is a rough guess given only ever seeing 1 event in the feed.
    "f1": 72.0,
    "world-surf-league": 120.0,
    # Sport Fishing Championship already has day-level granularity in its own
    # title ("Texas Billfish Open (Day 1)"), unlike LPGA/F1/WSL — treat like a
    # normal single-day broadcast block, not a multi-day span.
    "sport-fishing-championship": 8.0,
    # College golf — no live data to size against; assumed similar shape to LPGA
    # (tournament-level, not per-round) since these are lower-volume niche feeds.
    "cwgol": 96.0, "wagc": 96.0,
}

# "matchup" = existing away/home two-sided parsing (team sports + tennis singles/
# doubles). "single_title" = one descriptive broadcast-feed title with no fixed
# two-sided structure at all (golf, NASCAR, F1, surfing, fishing) — SDP puts the
# whole thing in home_team_name and leaves away_team_name empty. Any slug not
# listed here is assumed "matchup" (keeps the original 6 team sports behaving
# exactly as before).
_SPORT_MATCH_MODE = {
    "pga":                     "single_title",
    "lpga":                    "single_title",
    "nascar-cup-series":       "single_title",
    "nascar-xfinity-series":   "single_title",
    "nascar-craftsman-trucks": "single_title",
    "f1":                          "single_title",
    "world-surf-league":           "single_title",
    "sport-fishing-championship":  "single_title",
    "cwgol": "single_title",
    "wagc":  "single_title",
}

# Sports where each side of a "matchup" is one person, not a team — gets
# _person_name_score (tries the "Last, First" -> "First Last" flip) instead of
# the plain team-name matcher. Same treatment as tennis for the same reason:
# boxing/MMA/darts are always exactly 2 individual competitors, never 2 teams.
_PERSON_VS_PERSON_SPORTS = {"atp", "wta", "ufc", "most-valuable-promotions",
                            "pfl", "legacy-alliance", "pdc", "cwten"}

# Sports whose raw auto-created channel names carry provider-specific noise
# (numbered feed prefixes, trailing date/time suffixes, channel-number tags) that
# needs stripping before matchup/title parsing. Originally scoped to exclude the
# original 6 team sports (nfl/nba/mlb/nhl/ncaa-football/mls), on the assumption
# that users would configure per-group Rename Rules to strip that noise before
# Sport Template matching ever saw the name. In practice, users commonly enable
# a Sport Template without setting up Rename Rules first, and the un-stripped
# noise can dilute the fuzzy team-name match score enough to miss games whose
# team names aren't an exact substring of the noisy text (see MLB report:
# "MLB 01 | Toronto Blue Jays at New York Yankees HOME 22 Aug 01:35 PM ET").
# Stripping is a conservative heuristic (only removes leading tag prefixes and
# trailing date/tag suffixes — see docs/SPORT_TEMPLATES.md) so applying it
# universally carries no real regression risk.
# Alphabetical by label for the Sport Template dropdown and the per-sport sections
# (the dict itself stays in grouping order; nothing keys off its order).
_SPORT_TEMPLATES_SORTED = sorted(_SPORT_TEMPLATES.items(), key=lambda kv: kv[1].casefold())
_NOISE_STRIP_SPORTS = set(_SPORT_TEMPLATES)

# ── Provider-noise stripping (golf/NASCAR/tennis auto-sync channel names) ──
# Heuristic on purpose — real provider channel-naming conventions are wildly
# inconsistent (see docs/SPORT_TEMPLATES.md for real examples this was built and
# tested against). This strips the common shapes seen in practice; new provider
# formats may need new patterns added here over time.
# The (?!\d{2}\s*[AaPp][Mm]) guard stops a kickoff time ("... Southern Miss 7:00 PM ET") from being
# read as one more "tag 7:" and swallowing the whole matchup when the names are short.
_LEADING_FEED_TAG_RE = re.compile(
    r'^(?:\(?[A-Z]{2,3}\)?\s+)?'                       # optional country code: "US ", "(CA) "
    r'(?:'
    r'\([A-Za-z0-9+.\s]{2,24}\d{1,3}\)\s*[|:](?!\d{2}\s*[AaPp][Mm])\s*'      # "(ESPN+ 001) |"
    r'|[A-Za-z0-9+.\s]{2,24}\d{1,3}\s*[|:](?!\d{2}\s*[AaPp][Mm])\s*'         # "ESPN+ 04:", "Kayo AU 01:", "TSN+ 01:"
    r')+',
    re.IGNORECASE,
)
_MONTHS_RE_FRAG = r'(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)'
_TRAILING_AT_DATE_RE = re.compile(
    rf'\s+@\s+(?:\d{{1,2}}\s+)?{_MONTHS_RE_FRAG}\s+\d{{1,2}}\b.*$', re.IGNORECASE,
)
_TRAILING_ISO_DT_RE = re.compile(r'\s*\(\d{4}-\d{2}-\d{2}[^)]*\)\s*$')
_TRAILING_CHANNEL_TAG_RE = re.compile(r'\s*:\s*[A-Za-z][A-Za-z ]{1,20}\d{1,4}\s*$')
# Some providers (seen on MLB/NBA/NFL auto-sync feeds) tag each side's regional
# broadcast as its own channel, e.g. "Tampa Bay Rays at Baltimore Orioles HOME
# 23 Aug 01:35 PM ET" / "... AWAY 23 Aug 01:35 PM ET" / "... NATIONAL 23 Aug
# 03:15 PM ET". Neither _TRAILING_AT_DATE_RE (day-before-month order, no "@")
# nor _TRAILING_CHANNEL_TAG_RE catches this shape, so it used to survive into
# the matchup split as part of the home team's text (e.g. "Baltimore Orioles
# HOME 23 Aug 01:35 PM ET"), tanking the fuzzy-match score against the real
# schedule and leaving the channel permanently unmatched. Strip it before
# parsing; the optional feed word is captured separately by _extract_feed_tag
# so it isn't lost, just moved out of the matchup text.
_FEED_TAG_WORDS_RE_FRAG = r'HOME|AWAY|NATIONAL'
# Some providers put a literal "@" between the feed tag and the date ("HOME @ 27
# Sep 01:05 PM ET") instead of a plain space ("HOME 23 Aug 01:35 PM ET"). Both
# regexes below tolerate an optional "@ " connector so either shape is caught as
# one unit — without it, the "@ <date>" tail alone got stripped by a different
# regex (_TRAILING_AT_DATE_RE) but left the feed word dangling on the team text,
# and _extract_feed_tag/{feed_line} silently came back empty.
_FEED_TAG_DATE_CONNECTOR_RE_FRAG = r'(?:@\s+)?'
_TRAILING_FEED_DATETIME_RE = re.compile(
    rf'\s+(?:(?:{_FEED_TAG_WORDS_RE_FRAG})\s+)?{_FEED_TAG_DATE_CONNECTOR_RE_FRAG}'
    rf'\d{{1,2}}\s+{_MONTHS_RE_FRAG}\s+\d{{1,2}}:\d{{2}}\s*(?:AM|PM)\s*(?:ET|CT|MT|PT)?\s*$',
    re.IGNORECASE,
)
_TRAILING_FEED_TAG_ONLY_RE = re.compile(
    rf'(?P<feed>{_FEED_TAG_WORDS_RE_FRAG})(?=\s+{_FEED_TAG_DATE_CONNECTOR_RE_FRAG}\d{{1,2}}\s+{_MONTHS_RE_FRAG}\s+\d{{1,2}}:\d{{2}})',
    re.IGNORECASE,
)
# Some providers instead name the feed in a parenthetical just before the date:
# "NBA League Pass 01: Pistons vs Pelicans (Pistons In-Arena) @ 30 Dec 07:00 PM ET".
# Only a parenthetical that ends in an In-Arena/Arena/Feed/Broadcast word counts, so
# a real team qualifier like "Miami (OH)" is never treated as a feed. Captured by
# _extract_feed_tag and stripped from the matchup text by _strip_provider_noise.
_PAREN_FEED_RE = re.compile(
    r'\s*\(\s*(?P<feed>[^()]{1,40}?\b(?:In[- ]?Arena|Arena|Feed|Broadcast))\s*\)(?=\s*(?:@\s*)?(?:\d{1,2}\s+)?'
    + _MONTHS_RE_FRAG + r'\b|\s*$)',
    re.IGNORECASE,
)
# "TSN+ | Event 1 | 7:45AM PGA TOUR Live: ..." -- no digit before the first "|" so
# _LEADING_FEED_TAG_RE doesn't catch it; handled as its own pipe-delimited shape.
_LEADING_PIPE_EVENT_RE = re.compile(
    r'^[A-Za-z0-9+]{2,10}\s*\|\s*Event\s*\d+\s*\|\s*\d{1,2}(?::\d{2})?(?:AM|PM)\s+', re.IGNORECASE,
)

# ── Embedded date/time extraction (for "Hide auto-created channels with a past
# date in their name") ──────────────────────────────────────────────────────────
# Unlike the noise-stripping regexes above (which only need to find/remove this
# text), this needs to understand it well enough to build a real datetime — used
# for a coarse, generously-tolerant past/future check, not for scheduling, so a
# fixed DST-by-month offset (same approximation as _pregame_start's US Eastern
# fallback) is good enough. Handles both day-then-month ("27 Sep 01:05 PM ET") and
# month-then-day ("SEP 27 - 8:50 PM ET") orders, with "-", "-", "@" or plain
# whitespace between the date and time.
_DATE_TIME_SEP_RE_FRAG = r'(?:\s*[-–—@,]\s*|\s+at\s+|\s+)'
# Also handles a purely numeric month.day date ("9.29 8:00 PM ET"), a "Wednesday Sep
# 30 at 1:00 PM NZDT" style, and explicit timezone abbreviations beyond ET/CT/MT/PT.
_EMBEDDED_DATETIME_RE = re.compile(
    # ISO form "2027-01-11 19:30" states its own year.
    rf'(?:(?<!\d)(?P<iso_y>20\d{{2}})-(?P<iso_m>\d{{2}})-(?P<iso_d>\d{{2}})(?!\d)'
    rf'|(?P<day1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<mon1>{_MONTHS_RE_FRAG})'
    rf'|(?P<mon2>{_MONTHS_RE_FRAG})\.?\s+(?P<day2>\d{{1,2}})(?:st|nd|rd|th)?'
    rf'|(?<![\d./:])(?P<num1>\d{{1,2}})[./](?P<num2>\d{{1,2}})(?![\d./:]))'
    rf'{_DATE_TIME_SEP_RE_FRAG}'
    rf'(?P<hour>\d{{1,2}}):(?P<minute>\d{{2}})\s*(?P<ampm>[AaPp][Mm])?'
    rf'(?:\s*(?P<tz>E[SD]T|C[SD]T|M[SD]T|P[SD]T|NZ[SD]T|AE[SD]T|UTC|GMT|BST|UK|ET|CT|MT|PT)\b)?',
    re.IGNORECASE,
)
_MONTH_NUM = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
)}
# (DST offset, standard offset), matching _pregame_start's month-based approximation.
_US_TZ_DST_STD_OFFSET_HOURS = {"ET": (-4, -5), "CT": (-5, -6), "MT": (-6, -7), "PT": (-7, -8)}
# Abbreviations that already say which side of DST they are — a fixed offset, no
# month-based guess needed. "UK" is a provider shorthand for London local time.
# Deliberate: CST = US Central Standard and PST = US Pacific Standard, the overwhelmingly
# common meaning in US sports provider names (CST also means China/Cuba, PST Philippines —
# not supported; a name this plugin wrote itself never needs these, see GAME_START_PROP_KEY).
_FIXED_TZ_OFFSET_HOURS = {
    "EDT": -4, "EST": -5, "CDT": -5, "CST": -6, "MDT": -6, "MST": -7, "PDT": -7, "PST": -8,
    "UTC": 0, "GMT": 0, "BST": 1, "NZDT": 13, "NZST": 12, "AEDT": 11, "AEST": 10,
}


def _nth_weekday_day(year, month, weekday, n):
    """Day-of-month of the n-th `weekday` (Mon=0..Sun=6) of the month; n=-1 is the last."""
    import calendar
    days = [d for d, wd in calendar.Calendar().itermonthdays2(year, month) if d and wd == weekday]
    return days[n]


def _us_dst_active(year, month, day, hour):
    """True if US daylight time is in effect for a LOCAL wall-clock moment. US DST runs
    from the 2nd Sunday of March 02:00 to the 1st Sunday of November 02:00 — the old
    "March through November" month test was wrong for the first days of November (DST
    ended Nov 1 in 2026) and the first ~2 weeks of March."""
    if month < 3 or month > 11:
        return False
    if 3 < month < 11:
        return True
    if month == 3:
        start = _nth_weekday_day(year, 3, 6, 1)
        return (day, hour) >= (start, 2)
    end = _nth_weekday_day(year, 11, 6, 0)
    return (day, hour) < (end, 2)


def _uk_bst_active(year, month, day, hour):
    """True if UK summer time is in effect: last Sunday of March 01:00 UTC to last
    Sunday of October 01:00 UTC (approximated at the hour on local wall-clock)."""
    if month < 3 or month > 10:
        return False
    if 3 < month < 10:
        return True
    if month == 3:
        return (day, hour) >= (_nth_weekday_day(year, 3, 6, -1), 1)
    return (day, hour) < (_nth_weekday_day(year, 10, 6, -1), 2)


# Generic provider labels (no DST side stated) -> the IANA zone whose real rules apply.
_GENERIC_TZ_LABEL_ZONES = {
    "ET": "America/New_York", "CT": "America/Chicago", "MT": "America/Denver",
    "PT": "America/Los_Angeles", "UK": "Europe/London",
}
DEFAULT_PROVIDER_TZ = "America/New_York"
# A zone label that directly follows a time but is NOT one the parser understands.
# Reading such a time as the provider/US-Eastern default is silently wrong by hours, so
# _parse_embedded_datetime returns None for it instead (callers then never hide on it).
# Deliberately a curated list, not "any capitals": "8:00 PM ESPN2" must stay parseable.
# Ambiguous labels (IST, AST, ...) are included on purpose — they mean different zones
# in different countries, so no lookup table could be right.
_UNRECOGNIZED_TZ_LABEL_RE = re.compile(
    r"\s*\(?(?:[+\-−]\d{1,2}(?::?\d{2})?"
    r"|CEST|CET|EEST|EET|WEST|WET|MSK|IST|JST|KST|HKT|SGT|PHT|WIB|WITA|WIT|PKT|"
    r"AST|ADT|AKST|AKDT|HST|HDT|NST|NDT|SAST|EAT|WAT|CAT|ACST|ACDT|AWST|AWDT|"
    r"ChST|CHST|SST|GST|IRST|TRT|BRT|ART|CLT|COT|PET)\b"
)


def _provider_zone(name):
    """ZoneInfo for an IANA name, or None if blank/unknown/zoneinfo unavailable."""
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name).strip())
    except Exception:
        return None


def _parse_embedded_datetime(text, provider_tz=None):
    """Best-effort UTC datetime parsed out of a raw provider channel name (e.g.
    "SEP 27 - 8:50 PM ET" or "27 Sep 01:05 PM ET"). Returns None if no recognizable
    date/time is found — or if the time carries a zone label the parser doesn't
    understand (CET, JST, "+03", ...), since guessing a zone there is wrong by hours.
    A time with NO label is read in `provider_tz` (IANA name, default US Eastern).
    Without a stated year (only the YYYY-MM-DD form has one) it assumes the current one, correcting for a Dec/Jan boundary by picking whichever
    of {this year, last year, next year} lands closest to now."""
    from datetime import datetime, timezone, timedelta

    for m in _EMBEDDED_DATETIME_RE.finditer(text or ""):
        ampm = (m.group("ampm") or "").lower()
        tz_name = (m.group("tz") or "").upper()
        if m.group("iso_y") is not None:
            month, day = int(m.group("iso_m")), int(m.group("iso_d"))
        elif m.group("num1") is not None:
            # A bare "9.29" is also what sub-channel numbers ("4.1 7:00") and versions
            # look like — only trust it when the time carries AM/PM or a timezone.
            if not ampm and not tz_name:
                continue
            month, day = int(m.group("num1")), int(m.group("num2"))
            if month > 12 and day <= 12:
                month, day = day, month     # day.month order
        else:
            month = _MONTH_NUM.get((m.group("mon1") or m.group("mon2") or "").lower())
            day = int(m.group("day1") or m.group("day2") or 0)
        hour, minute = int(m.group("hour")), int(m.group("minute"))
        if not month or not 1 <= month <= 12 or not 1 <= day <= 31 or hour > 23 or minute > 59:
            continue
        if not tz_name and _UNRECOGNIZED_TZ_LABEL_RE.match(text[m.end():]):
            return None
        break
    else:
        return None
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0

    # Zone for this time: an explicit fixed label wins; a generic label (ET/CT/MT/PT/UK)
    # uses that region's real rules; no label uses the configured provider zone.
    zone = None
    if tz_name not in _FIXED_TZ_OFFSET_HOURS:
        zone = _provider_zone(_GENERIC_TZ_LABEL_ZONES.get(tz_name) if tz_name
                              else (provider_tz or DEFAULT_PROVIDER_TZ))
        if zone is None and not tz_name:
            zone = _provider_zone(DEFAULT_PROVIDER_TZ)    # bad/unknown provider_tz setting

    def _tz_for(year):
        # Per-year, because DST start/end dates move with the calendar.
        if tz_name in _FIXED_TZ_OFFSET_HOURS:
            return timezone(timedelta(hours=_FIXED_TZ_OFFSET_HOURS[tz_name]))
        if zone is not None:
            return zone
        # No tz database available: hand-rolled US/UK rules (US Eastern when unlabeled).
        if tz_name == "UK":
            off = 1 if _uk_bst_active(year, month, day, hour) else 0
        else:
            dst_off, std_off = _US_TZ_DST_STD_OFFSET_HOURS.get(tz_name or "ET", _US_TZ_DST_STD_OFFSET_HOURS["ET"])
            off = dst_off if _us_dst_active(year, month, day, hour) else std_off
        return timezone(timedelta(hours=off))

    now = datetime.now(timezone.utc)
    best = None
    iso_year = m.group("iso_y")
    for year in (int(iso_year),) if iso_year else (now.year, now.year - 1, now.year + 1):
        tz = _tz_for(year)
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=tz)
        except ValueError:
            continue
        if best is None or abs((candidate - now).days) < abs((best - now).days):
            best = candidate
    return best.astimezone(timezone.utc) if best else None


# Some sports are published under more than one league slug in the schedule feed.
# College football: "ncaaf" is the real ESPN scoreboard, while "ncaa-football" is the
# ESPN+ *watch* feed (mostly studio/replay programming, plus some real games the
# scoreboard row is missing) — and both appear in the Sport Template dropdown, so a
# user picking either one must see games from both. Team-vs-team ranking already
# prefers the complete scoreboard row (see _find_sdp_event).
#
# College volleyball is split the same way: "ncaa-volleyball" is the full ESPN scoreboard
# (abbreviations, team ids, logos), while "ncaa-womens-volleyball" is only the ESPN+ watch
# feed (381 rows vs 1383, no abbreviations, short school names). Choosing the Women's
# template used to search only the watch rows, so most channels matched nothing or rendered
# without logos.
#
# College basketball is split three ways, and the Sport Template slugs never matched the feed:
# the template "ncaaw-basketball" has NO rows in the feed (women's games are under "ncaaw"),
# and men's regular-season games are under "ncaab" while "ncaam" is mostly exhibitions. Big Ten
# games also appear under "big-ten-basketball-m/w", sometimes with no other row. The same
# happens for Big Ten volleyball and soccer, and la-liga is published as both "la-liga" and
# "laliga". Each template searches every slug that can carry its games (the first entry is the
# template's own slug, kept so a feed that renames things back still works).
_SPORT_SLUG_POOL = {
    "ncaa-football": ("ncaa-football", "ncaaf", "big-ten-football"),
    "ncaaf": ("ncaaf", "ncaa-football", "big-ten-football"),
    "ncaa-womens-volleyball": ("ncaa-womens-volleyball", "ncaa-volleyball", "big-ten-volleyball-w"),
    "ncaa-volleyball": ("ncaa-volleyball", "ncaa-womens-volleyball", "big-ten-volleyball-w"),
    "big-ten-volleyball-w": ("big-ten-volleyball-w", "ncaa-volleyball", "ncaa-womens-volleyball"),
    "ncaam": ("ncaam", "ncaab", "big-ten-basketball-m"),
    "ncaaw-basketball": ("ncaaw-basketball", "ncaaw", "big-ten-basketball-w"),
    "ncaaw-soccer": ("ncaaw-soccer", "big-ten-soccer-w"),
    "big-ten-soccer-w": ("big-ten-soccer-w", "ncaaw-soccer"),
    "ncaam-soccer": ("ncaam-soccer", "big-ten-soccer-m"),
    "big-ten-soccer-m": ("big-ten-soccer-m", "ncaam-soccer"),
    # Providers (e.g. a "EuroLeague TV" group) mix both European competitions in one channel
    # group, so either template must find games from both.
    "euroleague-basketball": ("euroleague-basketball", "eurocup-basketball"),
    "eurocup-basketball": ("eurocup-basketball", "euroleague-basketball"),
    "la-liga": ("la-liga", "laliga"),
    "laliga": ("laliga", "la-liga"),
}

# A feed row's own league slug -> the Sport Template that renders it. Used when the
# MATCHED event's slug is not itself a template (an "Any Sport" network match landing on a
# pooled slug): without this the match was thrown away as "no template for this league".
_EVENT_SLUG_TEMPLATE = {
    "ncaab": "ncaam", "big-ten-basketball-m": "ncaam",
    "ncaaw": "ncaaw-basketball", "big-ten-basketball-w": "ncaaw-basketball",
    "big-ten-football": "ncaaf",
}

# SDP league_slug -> the slug game-thumbs actually serves. game-thumbs has no
# "ncaa-volleyball" (HTTP 400 for every team); the same games live under
# "ncaa-womens-volleyball". Likewise it has no big-ten-basketball-* (HTTP 400).
_GAMETHUMBS_SLUG_ALIASES = {
    "ncaa-volleyball": "ncaa-womens-volleyball",
    "big-ten-basketball-m": "ncaab",
    "big-ten-basketball-w": "ncaaw",
}

# ── Network Channels ────────────────────────────────────────────────────────────
# A "Network Channel" is a channel that names a broadcast network instead of two
# teams — a bare "ESPN2", or a provider's numbered regional-feed slot like
# "NCAAF 06: ABC" (common for out-of-market sports packages, where several numbered
# channels carry the same network because it airs a different game per region).
# Matched via _find_sdp_event_by_network / _event_has_network below, using SDP's
# broadcast_networks field (falling back to parsing the older `broadcast` string for
# cached events fetched before that field existed — see docs on the SDP feed).
#
# Sentinel value for the per-group "Sport Template" dropdown meaning "match by
# network only, across every league" — for a channel/group that's just a network and
# could plausibly carry any sport during the day (a plain "ABC" or "ESPN2" channel),
# as opposed to a specific-league group whose network channels only ever show that
# league's games (e.g. "NCAAF 06: ABC" inside an NCAA-football-only group).
_ANY_SPORT_VALUE = "any"
_ANY_SPORT_LABEL = "Any Sport (network channel — match by network, not teams)"

# SDP's 42 canonical broadcast_networks codes (see SDP feed docs). A provider's own
# channel-name spelling, or the older comma-joined `broadcast` string, is normalized
# via _normalize_network_token before being compared against these.
_NETWORK_TV_CODES = {
    "ABC", "ACCN", "BTN", "CBS", "CBSSN", "CW", "ESPN", "ESPN2", "ESPND", "ESPNEWS",
    "ESPNU", "FOX", "FS1", "FS2", "GOLF", "MLBN", "NBATV", "NBC", "NBCSN", "NFLN",
    "NHLN", "SECN", "SPORTSNET", "TBS", "TNT", "TRUTV", "USA",
}
_NETWORK_STREAMING_CODES = {
    "ACCNX", "APPLETV", "BTN+", "DISNEY+", "ESPN+", "ESPNUNLMTD", "FLOSPORTS",
    "MLBTV", "MW+", "NETFLIX", "PARAMOUNT+", "PEACOCK", "PRIME", "SECN+", "YOUTUBE",
}
_NETWORK_CODES = _NETWORK_TV_CODES | _NETWORK_STREAMING_CODES

# Common alternate spellings for the same network (a provider's raw channel name, or
# an older un-split `broadcast` string), keyed by the ALREADY-NORMALIZED form (see
# _normalize_network_token: uppercased, everything but letters/digits/+ stripped) ->
# canonical code. A code already spelled canonically (e.g. "ABC", "ESPN2") needs no
# entry here — normalizing it is already a no-op that equals the code itself.
_NETWORK_NAME_ALIASES = {
    "ACCNETWORK": "ACCN",
    "ACCNETWORKEXTRA": "ACCNX", "ACCNEXTRA": "ACCNX",
    "BIGTENNETWORK": "BTN",
    "BIGTENNETWORKPLUS": "BTN+", "BTNPLUS": "BTN+", "B1G+": "BTN+", "B1GPLUS": "BTN+",
    "SECNETWORK": "SECN", "SECNET": "SECN",
    "SECNETWORKPLUS": "SECN+", "SECNETWORK+": "SECN+", "SECNPLUS": "SECN+",
    "ESPNDEPORTES": "ESPND",
    "ESPNPLUS": "ESPN+",
    "ESPNUNLIMITED": "ESPNUNLMTD",
    "GOLFCHANNEL": "GOLF", "GOLFCHNL": "GOLF",
    "NHLNETWORK": "NHLN", "NHLNET": "NHLN",
    "NFLNETWORK": "NFLN", "NFLNET": "NFLN",
    "MLBNETWORK": "MLBN", "MLBNET": "MLBN",
    "USANETWORK": "USA", "USANET": "USA",
    "CBSSPORTSNETWORK": "CBSSN",
    "FOXSPORTS1": "FS1",
    "FOXSPORTS2": "FS2",
    "PARAMOUNTPLUS": "PARAMOUNT+",
    "APPLETVPLUS": "APPLETV", "APPLETV+": "APPLETV",
    "MOUNTAINWESTPLUS": "MW+", "MOUNTAINWESTNETWORKPLUS": "MW+", "MWPLUS": "MW+",
    "DISNEYPLUS": "DISNEY+",
    "MLBDOTTV": "MLBTV",
}
_NETWORK_SPLIT_RE = re.compile(r"[:|]")


def _normalize_network_token(text):
    """Normalize a network name/code fragment — from a provider's own channel name, or
    a comma-separated `broadcast` string — into a canonical code for comparison against
    _NETWORK_CODES / SDP's broadcast_networks[].code. Best-effort: an unrecognized
    fragment is returned as its stripped/uppercased self rather than dropped, matching
    SDP's own "keep unknowns" behavior for broadcast_networks."""
    stripped = re.sub(r"[^A-Za-z0-9+]", "", text or "").upper()
    return _NETWORK_NAME_ALIASES.get(stripped, stripped)


# Leagues whose logo URL should be built from the full team-name slug instead of the
# feed's abbreviation (see _build_sdp_template_vars).
_LOGO_NAME_SLUG_LEAGUES = {"ncaaf", "ncaa-football"}

# espn_watch rows used to list away/home in REVERSE order of the real scoreboard row for
# some US leagues (measured: ncaa-football 61/61 reversed, nhl 35/37, ncaa-womens-volleyball
# 400/409) but not for soccer (laliga/usl/eredivisie all same). SDP fixed this at the source
# (commit 3c6e2ca, deployed and verified live) for ncaa-football, nhl and ncaa-womens-volleyball,
# so orientation is now detected purely from paired watch/scoreboard rows in the feed itself —
# no hard-coded fallback needed. Leagues with no scoreboard twin to measure against (college
# soccer, field hockey, etc.) are simply left unswapped, as before.
_WATCH_SWAP_FIELDS = ("team_name", "team_abbr", "team_short_name", "team_id", "team_logo_url", "record", "score")

# Providers and ESPN spell the same school differently ("Southeastern Louisiana" vs "SE
# Louisiana", "SC State" vs "South Carolina State", "Penn" vs "Pennsylvania", "Grambling
# State" vs "Grambling"). Two-way token aliases: any token below may be swapped for its
# partner(s) when comparing team text. Alias matches score 0.8 — lower than a real
# prefix/suffix match (0.85) — so a genuine name match always outranks an alias one.
_TEAM_TOKEN_ALIAS_PAIRS = [
    ("southeastern", "se"), ("southwestern", "sw"), ("northeastern", "ne"), ("northwestern", "nw"),
    ("southeast", "se"), ("southwest", "sw"),
    ("sc", "south carolina"), ("nc", "north carolina"), ("nd", "north dakota"), ("sd", "south dakota"),
    ("wv", "west virginia"), ("penn", "pennsylvania"), ("pitt", "pittsburgh"), ("cal", "california"),
    ("umass", "massachusetts"), ("uconn", "connecticut"), ("miss", "mississippi"),
    ("tenn", "tennessee"), ("fla", "florida"), ("ga", "georgia"), ("ala", "alabama"), ("ky", "kentucky"),
    ("st", "state"), ("st", "saint"), ("univ", "university"), ("intl", "international"),
    ("central", "cent"), ("eastern", "east"), ("western", "west"), ("southern", "south"), ("northern", "north"),
    # Full official school names providers use vs the short forms ESPN publishes.
    ("appalachian", "app"), ("mississippi", "ole miss"), ("brigham young", "byu"),
    ("southern methodist", "smu"), ("texas christian", "tcu"), ("louisiana state", "lsu"),
    ("central florida", "ucf"), ("north carolina state", "nc state"), ("florida international", "fiu"),
    ("florida atlantic", "fau"), ("nevada las vegas", "unlv"), ("virginia commonwealth", "vcu"),
    ("alabama birmingham", "uab"), ("texas el paso", "utep"), ("texas san antonio", "utsa"),
    ("southern california", "usc"), ("louisiana monroe", "ul monroe"), ("louisiana lafayette", "louisiana"),
    ("connecticut", "uconn"), ("massachusetts", "umass"),
]
_TEAM_TOKEN_ALIASES = {}
for _a, _b in _TEAM_TOKEN_ALIAS_PAIRS:
    _TEAM_TOKEN_ALIASES.setdefault(tuple(_a.split()), []).append(tuple(_b.split()))
    _TEAM_TOKEN_ALIASES.setdefault(tuple(_b.split()), []).append(tuple(_a.split()))
_TEAM_ALIAS_MAX_VARIANTS = 24


@lru_cache(maxsize=16384)
def _team_tokens(value):
    """Lower-cased, accent-stripped word tuple ("St. Louis" -> ("st", "louis"))."""
    v = unicodedata.normalize("NFKD", (value or "").lower())
    v = "".join(ch for ch in v if not unicodedata.combining(ch))
    tokens = re.findall(r"[a-z0-9]+", v)
    if len(tokens) > 1 and tokens[-1] == "st":
        tokens[-1] = "state"        # "Utah St." / "Ohio St." are the State schools (a leading "St." stays)
    return tuple(tokens)


@lru_cache(maxsize=4096)
def _alias_variants(tokens):
    """Alias spellings of a word tuple: up to two token substitutions from
    _TEAM_TOKEN_ALIASES, and the name with a trailing "State" dropped
    ("Grambling State" -> "Grambling"). Cached — the same channel text is scored
    against every event in the window."""
    out, seen = [], {tokens}
    frontier = [tokens]
    for _ in range(2):
        nxt = []
        for seq in frontier:
            for size in (2, 1):
                for i in range(len(seq) - size + 1):
                    for alt in _TEAM_TOKEN_ALIASES.get(seq[i:i + size], ()):
                        v = seq[:i] + alt + seq[i + size:]
                        if v not in seen:
                            seen.add(v)
                            out.append(v)
                            nxt.append(v)
        frontier = nxt
        if len(out) >= _TEAM_ALIAS_MAX_VARIANTS:
            break
    # "State" is dropped from the name AS WRITTEN only — never from an already-aliased
    # variant, or "Mississippi State" would chain (drop State -> Mississippi -> Ole Miss).
    if len(tokens) > 1 and tokens[-1] == "state" and tokens[:-1] not in seen:
        out.append(tokens[:-1])
    return tuple(out[:_TEAM_ALIAS_MAX_VARIANTS])

# ── Per-side matchup cleanup ────────────────────────────────────────────────
# Provider names wrap the real team text in feed tags and times, e.g.
#   "NCAAF01: 7:30PM NC State at Wake Forest"   "NCAAF 04: NCAAF Harvard at Brown @7:00 pm"
#   "(Apple) (MLS) 031 |  Vancouver vs. D.C. (Spanish) (2026-09-26 22:25:25)"
#   "US| NBA LIVE [BG] 03 [Grizzlies vs Warriors (ESPN In_Arena) (2026-07-19 21:00:00)]"
#   "NHL | 04 - 7pm Hurricanes at Panthers"   "USA NHL 07: UTA VS VGK (NHLN Feed ) @ 10:00 pm"
# Once the name is split on the away/home separator the junk sits at the START of the
# away side and the END of the home side, so it is removed per side (never from the
# middle of a team name). Every pattern is anchored and requires a digit/time/keyword
# so real team names ("49ers", "Miami (OH)", "Bayer 04 Leverkusen") are left alone.
_LEAGUE_WORDS_RE_FRAG = (
    r"(?:NCAAF|NCAAB|NCAA|CFB|NFL|NBA|WNBA|MLB|MLS|NHL|NWSL|EPL|UFC|ATP|WTA|"
    r"COLLEGE FOOTBALL|COLLEGE BASKETBALL)"
)
_MATCHUP_LEAD_RES = [
    re.compile(r"^\s*(?:\([^)]{1,20}\)\s*)+"),                                      # "(Apple) (MLS) "
    re.compile(r"^\s*(?:USA?|CA|UK)\s*[-|:]\s*", re.IGNORECASE),                    # "US| " "US - "
    re.compile(r"^\s*[A-Za-z][A-Za-z0-9+.\s]{0,22}?\|\s*\d{1,3}\s*[-:|\]]\s*"),      # "NHL | 04 - "
    re.compile(r"^\s*[A-Za-z][A-Za-z0-9+.\s]{0,22}?\d{1,3}\s*[|:\]\-]\s*"),         # "NCAAF 04:" "NHL09:" "NFL GP 34 |"
    re.compile(r"^\s*\d{1,3}\s*[|:\-]\s*"),                                         # leftover "031 | "
    re.compile(rf"^\s*{_LEAGUE_WORDS_RE_FRAG}\s*[:\-|]?\s+", re.IGNORECASE),        # repeated league word
    re.compile(r"^\s*\d{1,2}(?::\d{2})?\s*[AaPp][Mm]\s*[-:|]?\s+"),                 # "7:30PM " "8pm "
    # "12/25 8:15pm Rams" -- numeric date then time (MegaOTT puts both inside the bracket).
    # The time is required, so a bare number pair is never taken for a date.
    re.compile(r"^\s*\d{1,2}/\d{1,2}\s+\d{1,2}(?::\d{2})?\s*[AaPp][Mm](?:\s+(?:E[SD]?T|C[SD]?T|M[SD]?T|P[SD]?T)\b)?\s*[-:|]?\s+"),
    # "4K - SNF ", "HD MNF: ", bare "TNF " -- a resolution/quality tag (optional)
    # plus an NFL prime-time broadcast-slot code. The kickoff time that usually
    # follows ("8:20pm Rams at Broncos") is stripped separately, on a later pass,
    # by the "7:30PM "/"8pm " rule two lines up.
    re.compile(r"^\s*(?:(?:4K|UHD|FHD|HD|SD)\s*[-:|]?\s*)?(?:SNF|MNF|TNF)\s*[-:|]?\s+", re.IGNORECASE),
    # "B1G Football - Purdue", "Football - UTEP", "SEC Football: LSU", "College Football - Utah"
    # -- a (conference/league) tag plus the word Football and a dash/colon/pipe. The
    # existing "Big 12: TCU" colon rule can't catch these when the separator is a dash.
    re.compile(r"^\s*(?:[A-Za-z0-9+&]{1,12}\s+)?(?:College\s+)?Football\s*[-–:|]\s*", re.IGNORECASE),
    re.compile(r"^\s*American\s+Football\s+NCAA\s+Football\s+", re.IGNORECASE),    # "American Football NCAA Football Stanford"
    # "Basketball (W) Cleveland St.", "Basketball (M) Bucknell", "Women's Basketball - Jessup",
    # "Men's Basketball: UTSA" -- a sport tag with a (W)/(M) marker or a dash/colon/pipe.
    re.compile(r"^\s*(?:Women'?s\s+|Men'?s\s+)?Basketball\s*(?:\([WM]\)\s*[-–:|]?\s*|[-–:|]\s*)", re.IGNORECASE),
]
_MATCHUP_RANK_RE = re.compile(r"^\s*(?:#\d{1,2}|\(\d{1,2}\)|No\.\s*\d{1,2})\s+", re.IGNORECASE)
_MATCHUP_TRAIL_RES = [
    re.compile(                                                                      # " on Saturday Oct 31 at 5:00 AM NZDT" (an abbreviated school name like "Iona" can't absorb the leftover "on Saturday")
        r"\s+on\s+(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b\.?,?\s+\S.*$",
        re.IGNORECASE,
    ),
    re.compile(                                                                      # "(Spanish)" "(NHLN Feed )" "(2026-09-26 19:25)"
        r"\s*\((?=[^)]*(?:\d|feed|spanish|french|english|portuguese|\bhd\b|\balt\b|espn|arena|cast|home|away|national|\bfox\b|\babc\b|\bcbs\b|\bnbc\b|sports|network|peacock|prime|\btnt\b|\btbs\b))[^)]*\)\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"\s*@\s*\d{1,2}(?::\d{2})?\s*[AaPp][Mm].*$"),                       # "@7:00 pm"
    re.compile(rf"\s*@\s*(?:\d{{1,2}}\s+)?{_MONTHS_RE_FRAG}\w*\.?\s+\d{{0,2}}.*$", re.IGNORECASE),  # "@ 25 Sep 07:00 PM" "@ Sep 24 08:15 PM ET - Special Feed"
    re.compile(rf"\s+-\s+{_MONTHS_RE_FRAG}\w*\s+\d{{1,2}}\b.*$", re.IGNORECASE),    # " - Sep 24 - 8:40 am"
    re.compile(rf"\s+{_MONTHS_RE_FRAG}\w*\s+\d{{1,2}}\s+\d{{1,2}}(?::\d{{2}})?\s*[AaPp][Mm].*$", re.IGNORECASE),  # "Aug 23 7:00PM ET"
    re.compile(rf"\s+{_MONTHS_RE_FRAG}[a-z]*\.?\s+\d{{1,2}}\b.*$", re.IGNORECASE),  # " SEP 25 - 8:00 PM ET / 1:00 AM UK"
    re.compile(r"\s*\|\s*[A-Za-z]+,\s.*$"),                                         # "| Saturday, 08 March 2025 20:00"
    re.compile(r"\s*@\s*$"),                                                        # dangling "@"
    re.compile(r"\s+(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)\.?\s*$", re.IGNORECASE),  # "Penn State Mon" (day-of-week tag)
    re.compile(r"\s+\d{1,2}(?::\d{2})?\s*[AaPp][Mm](?:\s*(?:ET|CT|MT|PT))?\s*$"),    # "UC Davis 10pm" "Trinity (TX) 8pm"
]


def _clean_matchup_side(text, side):
    """Strip provider tags/times off one side of an already-split matchup. `side` is
    "away" (leading junk) or "home" (trailing junk). Falls back to the input if
    cleaning would leave nothing."""
    orig = (text or "").strip()
    s = orig.replace("_", " ")
    if side == "away":
        if "[" in s:
            pre, post = s.rsplit("[", 1)
            if post.strip() and re.search(r"\d|live", pre, re.IGNORECASE):
                s = post
        for _ in range(4):
            before = s
            for rx in _MATCHUP_LEAD_RES:
                s2 = rx.sub("", s, count=1)
                if s2.strip():
                    s = s2
            if s == before:
                break
        # Broadcast/segment decoration ending in a colon ("FOX College Football - Big 12:
        # TCU"): real team names never contain a colon, so everything up to the last
        # ": " is decoration. (A time like "7:30PM" has no space after its colon.)
        if ": " in s:
            tail = s.rsplit(": ", 1)[1].strip()
            if tail:
                s = tail
    else:
        for _ in range(3):
            before = s
            for rx in _MATCHUP_TRAIL_RES:
                s2 = rx.sub("", s, count=1)
                if s2.strip():
                    s = s2
            # A trailing ")" / "]" is noise only when it has no opener in the text
            # (left over from a wrapper like "[Team vs Team (note)]") — never strip
            # the closer of a balanced group such as "Miami (OH)".
            s = s.rstrip()
            while s and s[-1] in ")]" and s.count(s[-1]) > s.count("(" if s[-1] == ")" else "["):
                s = s[:-1].rstrip()
            if s == before:
                break
    s2 = _MATCHUP_RANK_RE.sub("", s, count=1)
    if s2.strip():
        s = s2
    s = re.sub(r"\s+", " ", s).strip(" \t-|:,")
    return s or orig


# Golf/NASCAR single-title scoring: words too generic to identify *which event
# this is* (shared across nearly every broadcast in the sport) — excluded from
# the identity-overlap gate so they can't paper over a genuinely different event.
_SINGLE_TITLE_STOPWORDS = {
    "the", "a", "an", "of", "and", "live", "main", "feed", "tour", "tv", "plus",
    "presented", "by", "pga", "on", "at", "featured", "feat",
}
_IDENTITY_EXTRA_STOPWORDS = {
    "championship", "open", "classic", "invitational", "tournament", "round",
    "first", "second", "third", "fourth", "final", "group", "groups",
    "marquee", "hole", "holes",
    "golf", "lpga", "uspga", "uslpga", "elpga",
}
_ROUND_WORDS = {
    "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4, "final": 99,
}
_ROUND_NUM_RE = re.compile(r'\bround\s*(\d)\b', re.IGNORECASE)
_ROUND_DIGIT_RE = re.compile(r'\bround\s*\d\b', re.IGNORECASE)

# Per-mode starter templates. Team sports (and tennis, which reuses the same
# away/home matching path) get away/home-shaped defaults; golf/NASCAR have no
# away/home split at all, so their defaults are built around {event_title}.
_MATCHUP_DEFAULTS = {
    "channel_name": "{away_team_pascal} @ {home_team_pascal}",
    "logo_url": "{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/logo?style=1",
    "poster_url": "",
    "thumb_url": "",
    "backdrop_url": "",
    "pre_title": "{away_team_pascal} @ {home_team_pascal} - Pregame",
    "pre_desc": "{start_day}, {start_date} at {start_time_et_ct}{broadcast_line}{venue_line}",
    "live_title": "{away_team_pascal} @ {home_team_pascal}",
    "live_desc": "Live: {away_team_pascal} at {home_team_pascal}{broadcast_line}{venue_line}",
    "post_title": "{away_team_pascal} @ {home_team_pascal} - Final",
    "post_desc": "{score_line}{venue_line}",
}
_PERSON_VS_DEFAULTS = {
    "channel_name": "{away_team_pascal} vs {home_team_pascal}",
    "logo_url": "{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/logo?style=1",
    "poster_url": "",
    "thumb_url": "",
    "backdrop_url": "",
    "pre_title": "{away_team_pascal} vs {home_team_pascal} - Pregame",
    "pre_desc": "{start_day}, {start_date} at {start_time_et_ct}{broadcast_line}{venue_line}",
    "live_title": "{away_team_pascal} vs {home_team_pascal}",
    "live_desc": "Live: {away_team_pascal} vs {home_team_pascal}{broadcast_line}{venue_line}",
    "post_title": "{away_team_pascal} vs {home_team_pascal} - Final",
    "post_desc": "{score_line}{venue_line}",
}
_TENNIS_DEFAULTS = {
    "channel_name": "{away_team_pascal} vs {home_team_pascal}",
    "logo_url": "",
    "poster_url": "",
    "thumb_url": "",
    "backdrop_url": "",
    "pre_title": "{away_team_pascal} vs {home_team_pascal} - {round_name}",
    "pre_desc": "{tournament_name}{court_line}, {start_day} {start_date} at {start_time_et_ct}{broadcast_line}",
    "live_title": "{away_team_pascal} vs {home_team_pascal}",
    "live_desc": "Live: {tournament_name} {round_name}{court_line}{broadcast_line}",
    "post_title": "{away_team_pascal} vs {home_team_pascal} - Final",
    "post_desc": "{result}{court_line}",
}
_SINGLE_TITLE_DEFAULTS = {
    "channel_name": "{event_title}",
    "logo_url": "",
    "poster_url": "",
    "thumb_url": "",
    "backdrop_url": "",
    "pre_title": "{event_title} - Pregame",
    "pre_desc": "{start_day}, {start_date} at {start_time_et_ct}{broadcast_line}{venue_line}",
    "live_title": "{event_title}",
    "live_desc": "Live: {event_title}{broadcast_line}{venue_line}",
    "post_title": "{event_title} - Final",
    "post_desc": "{score_line}{venue_line}",
}

# Example programme-artwork templates shown as field placeholders (not defaults: the
# artwork fields are opt-in, so existing setups keep exactly one image, the Logo URL).
_ARTWORK_EXAMPLES = {
    "poster_url": "{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/cover?style=1",
    "thumb_url": "{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/thumb?aspect=16-9&style=1",
    "backdrop_url": "{gamethumbs_base}/{league_slug}/{away_team}/{home_team}/thumb?aspect=16-9&style=2",
}

_RULE_FORMAT_HELP = (
    "One rule per line. Lines starting with # are comments.\n"
    "Formats:\n"
    "  regex::PATTERN::REPLACEMENT\n"
    "  replace::FIND::REPLACEMENT\n"
    "Leave REPLACEMENT empty to strip the match.\n"
    "Use $1 $2 in REPLACEMENT to insert capture groups.\n"
    "To add text: regex::$:: (New)  or  regex::^::PREFIX: \n"
    "Examples:\n"
    "  regex::S\\d+E\\d+\\s*::\n"
    "  replace::[HD]::\n"
    "  regex::^(.+)$::$1 [HD]\n"
    "  regex::$:: (New)"
)


class Plugin:
    name = "EPG & Sports Editor"
    version = "0.6.11"
    description = (
        "Transform EPG program data into virtual EPG sources using "
        "per-source, per-field regex and find/replace rules. "
        "Also generates fill EPG schedules for channels with no EPG data, "
        "and includes a Sports Editor that auto-renames channels created by "
        "Dispatcharr's Auto Channel Sync."
    )

    def __init__(self):
        self._signal_uid = "epg_and_sports_editor_transform"
        self._m3u_signal_uid = "epg_and_sports_editor_sports_editor"
        self._hide_audit_uid = "epg_and_sports_editor_hide_audit"
        _ensure_log_visible()
        self._migrate_from_legacy_key()
        if _modern_ui():
            _migrate_group_name_settings()
        self.fields = self._build_fields()
        LOGGER.info("EPG & Sports Editor: initialized")
        self._connect_signal()
        self._connect_m3u_signal()
        try:
            self._connect_hide_audit_signal()
        except Exception as e:                      # diagnostics must never break plugin load
            LOGGER.warning(f"EPG & Sports Editor: hide-flag audit not connected: {e}")

    def _migrate_from_legacy_key(self):
        """One-time, non-destructive carryover from the pre-rename "epgeditarr"
        install (through v0.3.03): copies its PluginConfig.settings forward under
        this plugin's new key if the new key has no settings yet, and renames
        (in place, not delete+recreate — so existing EPGData/ProgramData/Channel
        foreign keys stay intact) any virtual EPGSource still under the old
        "EPGeditARR: " name prefix. Safe to run on every init: guarded by a
        `_migrated_from_epgeditarr` flag written into the new settings so it's a
        no-op after the first successful run, and a no-op entirely for a fresh
        install that never had the old "epgeditarr" key."""
        try:
            from apps.plugins.models import PluginConfig
            new_cfg = _find_plugin_config()
            if not new_cfg:
                return
            new_settings = dict(new_cfg.settings or {})
            settings_dirty = False
            if not new_settings.get("_migrated_from_epgeditarr"):
                old_cfg = PluginConfig.objects.filter(key=_LEGACY_PLUGIN_KEY).first()
                if old_cfg and old_cfg.settings and not new_settings:
                    new_settings = dict(old_cfg.settings)
                    LOGGER.info(
                        "EPG & Sports Editor: carried settings forward from the "
                        "legacy 'epgeditarr' plugin install"
                    )
                new_settings["_migrated_from_epgeditarr"] = True
                settings_dirty = True

            # One-time cleanup for installs upgrading from a version that cached the
            # fetched SDP schedule inside PluginConfig.settings (moved to Django's
            # cache framework — see SDP_CACHE_KEY). That multi-MB blob was getting
            # echoed back on every settings Save/Run round-trip from the plugin UI
            # (see SDP_CACHE_KEY comment). Strip it out of already-affected installs.
            for legacy_key in ("sdp_schedule_cache", "sdp_schedule_cache_updated"):
                if legacy_key in new_settings:
                    del new_settings[legacy_key]
                    settings_dirty = True

            if settings_dirty:
                new_cfg.settings = new_settings
                new_cfg.save(update_fields=["settings"])

            from apps.epg.models import EPGSource
            renamed = 0
            for src in EPGSource.objects.filter(name__startswith=_LEGACY_VIRTUAL_PREFIX):
                src.name = VIRTUAL_PREFIX + src.name[len(_LEGACY_VIRTUAL_PREFIX):]
                props = dict(src.custom_properties or {})
                for old_key, new_key in _LEGACY_CUSTOM_PROP_KEYS.items():
                    if old_key in props:
                        props[new_key] = props.pop(old_key)
                src.custom_properties = props
                src.save(update_fields=["name", "custom_properties"])
                renamed += 1
            if renamed:
                LOGGER.info(f"EPG & Sports Editor: renamed {renamed} legacy virtual EPG source(s) in place")
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: legacy migration check failed (non-fatal): {e}")

    # ── Dynamic field generation ──────────────────────────────────────────
    # Fields are built from the live DB so every user sees their own EPG
    # sources as toggles — no hardcoded names required.

    _channel_scope_fields = [
        {
            "id": "_section_channels",
            "label": "Channel Scope",
            "type": "info",
            "description": (
                "Controls which channels get reassigned to each virtual EPG "
                "during Setup. Leave both group fields empty to reassign all "
                "channels currently mapped to that source."
            ),
        },
        {
            "id": "auto_reassign",
            "label": "Auto-Reassign Channels on Setup",
            "type": "boolean",
            "default": True,
            "help_text": (
                "When ON, channels mapped to each enabled source are "
                "automatically moved to its virtual EPG when Setup runs."
            ),
        },
        {
            "id": "include_groups",
            "label": "Include Channel Groups",
            "type": "text",
            "default": "",
            "placeholder": "e.g. Sports, News, Movies",
            "help_text": (
                "Comma-separated group names. Only channels in these groups "
                "will be reassigned. Leave empty to include all groups."
            ),
        },
        {
            "id": "exclude_groups",
            "label": "Exclude Channel Groups",
            "type": "text",
            "default": "",
            "placeholder": "e.g. PPV, Adult",
            "help_text": "Comma-separated group names to skip. Applied after Include Groups.",
        },
    ]

    _fill_fields = [
        {
            "id": "_section_fill",
            "label": "EPG Fill",
            "type": "info",
            "description": (
                "Generate a repeating placeholder EPG schedule for channels that have no EPG data. "
                "Use 'Scan' to discover which channels need filling, then set Fill Groups "
                "and optionally add channel names to Skip Channels."
            ),
        },
        {
            "id": "fill_groups",
            "label": "Fill Groups",
            "type": "text",
            "default": "",
            "placeholder": "e.g. Radio, Local",
            "help_text": (
                "Comma-separated channel group names. Channels in these groups "
                "with no EPG will get a generated schedule. Leave empty to disable."
            ),
        },
        {
            "id": "fill_skip_channels",
            "label": "Skip Channels",
            "type": "text",
            "default": "",
            "placeholder": "Sports 969\nSports 970\nSports 971",
            "help_text": (
                "One channel name per line. These channels are excluded from Fill EPG "
                "even if they are in a Fill Group. Copy names from Scan output."
            ),
        },
        {
            "id": "_section_schedule",
            "label": "── Schedule Settings ───────────────────────────",
            "type": "info",
            "description": "Block Duration and Days Ahead used to generate the Fill EPG schedule.",
        },
        {
            "id": "fill_block_hours",
            "label": "Block Duration",
            "type": "select",
            "options": [
                {"value": "1",  "label": "1 hour"},
                {"value": "2",  "label": "2 hours"},
                {"value": "4",  "label": "4 hours"},
                {"value": "6",  "label": "6 hours"},
                {"value": "12", "label": "12 hours"},
                {"value": "24", "label": "24 hours"},
            ],
            "default": "1",
            "help_text": "Duration of each generated program block.",
        },
        {
            "id": "fill_days_ahead",
            "label": "Days Ahead",
            "type": "select",
            "options": [
                {"value": "7",  "label": "7 days"},
                {"value": "14", "label": "14 days"},
                {"value": "30", "label": "30 days"},
            ],
            "default": "14",
            "help_text": "How many days of schedule to generate ahead.",
        },
    ]

    def _build_sports_editor_fields(self):
        """One Sports Editor section per Dispatcharr channel group, each with its own
        independent enable toggle and rename rule set — mirrors the per-EPGSource
        section pattern above, but keyed by ChannelGroup id instead of EPGSource id.
        """
        from apps.channels.models import ChannelGroup, Channel
        groups = []
        try:
            # ChannelGroup includes every raw group name Dispatcharr has ever seen from
            # M3U/XC providers (often 1000+), most with zero actual channels assigned.
            # Only show groups that have at least one real Channel — that's the set a
            # user could plausibly want Sports Editor rules for.
            group_ids = set(Channel.objects.values_list("channel_group_id", flat=True).distinct())
            # Also list groups that have Auto Channel Sync switched on but haven't
            # produced their first channels yet — otherwise a brand-new group can't
            # be configured until AFTER its first (unprocessed) refresh.
            try:
                from apps.channels.models import ChannelGroupM3UAccount
                group_ids |= set(
                    ChannelGroupM3UAccount.objects.filter(auto_channel_sync=True)
                    .values_list("channel_group_id", flat=True)
                )
            except Exception as e:
                LOGGER.debug(f"EPG & Sports Editor: could not read auto-sync groups: {e}")
            groups = list(ChannelGroup.objects.filter(id__in=group_ids).order_by("name"))
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: could not load channel groups for field generation: {e}")

        fields = [
            {
                "id": "_section_sports_editor",
                "label": "══════════════ SPORTS EDITOR ══════════════",
                "type": "info",
                "description": (
                    "Automatically renames channels that Dispatcharr's Auto Channel Sync just "
                    "created, using a dedicated rule set per channel group below (separate from "
                    "the EPG Sources rules above — each group's rules are independent of every "
                    "other group's). Runs automatically right after each successful M3U refresh — "
                    "no manual step needed. Only touches auto-created channels, so it never "
                    "renames manually-added channels.\n\n"
                    + _RULE_FORMAT_HELP
                ),
            },
        ]

        for group in groups:
            gid = group.id
            fields += [
                {
                    "id": f"_section_sports_editor_{gid}",
                    "label": group.name,
                    "type": "info",
                    "description": (
                        f"Enable to rename auto-created channels in '{group.name}' using the "
                        f"rules below. This group's rules only apply to this group."
                    ),
                },
                {
                    "id": f"sports_editor_{gid}_enabled",
                    "label": "Enable Sports Editor for this group",
                    "type": "boolean",
                    "default": False,
                    "help_text": f"Rename auto-created channels in '{group.name}'.",
                },
                {
                    "id": f"sports_editor_{gid}_sport",
                    "label": "Sport Template",
                    "type": "select",
                    "default": "none",
                    "options": (
                        [{"value": "none", "label": "(none — regex rules only)"},
                         {"value": _ANY_SPORT_VALUE, "label": _ANY_SPORT_LABEL}]
                        + [{"value": k, "label": v} for k, v in _SPORT_TEMPLATES_SORTED]
                    ),
                    "help_text": (
                        "When set, auto-created channels are matched against live schedule data "
                        "(sports-data-platform) and renamed/EPG-generated from that sport's "
                        "templates (configured further down). When a channel can't be matched to "
                        "a real game, the Rename Rules below still apply as a fallback. Pick a "
                        "specific league for team-matchup channels (\"Chiefs @ Bills\"); pick "
                        f"\"{_ANY_SPORT_LABEL}\" for channels named after a broadcast network "
                        "instead of two teams (a bare \"ESPN2\", or a numbered feed like \"NCAAF "
                        "06: ABC\") — those are matched by network across every sport instead."
                    ),
                },
                {
                    "id": f"sports_editor_{gid}_rename_rules",
                    "label": "Sports Channel Rename Rules",
                    "type": "text",
                    "default": "",
                    "placeholder": "regex::^NFL Game Pass \\d+:\\s*::NFL: ",
                    "help_text": "Rules applied to auto-created channel names in this group. One per line. Used as a fallback when no Sport Template match is found (or always, if no Sport Template is selected).",
                },
                {
                    "id": f"sports_editor_{gid}_hide_past",
                    "label": "Hide auto-created channels with a past date in their name",
                    "type": "boolean",
                    "default": False,
                    "help_text": (
                        "For a channel that never matches a real game (wrong spelling, no "
                        "current game, etc.) but whose raw provider name shows an already-"
                        "past date/time (e.g. \"SEP 27 - 8:50 PM ET\"), hide it from the "
                        "guide/output instead of leaving it visible — a numbered channel slot "
                        "showing yesterday's game until the provider's next refresh. A name with "
                        "two recognised teams but no date is also hidden while the schedule has "
                        "no game for them in the last or next two weeks. Only ever "
                        "un-hides a channel this feature itself hid — a channel you hide "
                        "manually for any other reason is never touched. Requires Dispatcharr "
                        "v0.26.0+ (older versions don't have the hidden-from-output field)."
                    ),
                },
                {
                    "id": f"sports_editor_{gid}_merge_dupes",
                    "label": "Merge duplicate game channels from different providers",
                    "type": "boolean",
                    "default": False,
                    "help_text": (
                        "When several M3U accounts each create their own channel for the SAME game "
                        "(matched to the same schedule entry), keep one channel and add the other "
                        "providers' streams to it as backups (the first stream plays; if it buffers "
                        "or fails, the next takes over), then hide the extra channels. Works across "
                        "every group that has this turned on. The extra channels are only hidden — "
                        "never deleted — so provider sync does not recreate them, and they are "
                        "restored automatically (and the added streams removed) once the game is "
                        "over or a channel is reused for another game. Channels from the same "
                        "provider are never merged with each other, and a channel you hid yourself "
                        "is left alone. Needs a Sport Template selected above."
                    ),
                },
            ]

        if not groups:
            fields.append({
                "id": "_section_sports_editor_none",
                "label": "No channel groups found",
                "type": "info",
                "description": (
                    "No channel groups exist yet in Dispatcharr. Create a channel group (or let "
                    "Auto Channel Sync create one), then reload this page to configure the "
                    "Sports Editor for it."
                ),
            })

        # Without its own header these global settings would be attached to the last
        # per-group section by _apply_sections (GH #36: Local Display Timezone was
        # hidden inside a collapsed channel-group accordion).
        fields.append({
            "id": "_section_sports_editor_global",
            "label": "══════════ SPORTS EDITOR — GLOBAL SETTINGS ══════════",
            "type": "info",
            "description": "Settings that apply to every channel group above and to all Sport Templates.",
        })

        fields.append({
            "id": "sports_editor_gamethumbs_url",
            "label": "Game Thumbs Base URL",
            "type": "text",
            "default": "https://game-thumbs.tickarr.com",
            "placeholder": "https://game-thumbs.tickarr.com",
            "help_text": (
                "Base URL of a sethwv/game-thumbs instance (https://github.com/sethwv/game-thumbs), "
                "used for matchup thumbnail/logo generation. Defaults to a publicly hosted instance — "
                "point this at your own self-hosted instance instead if you run one."
            ),
        })

        fields.append({
            "id": "sports_editor_pregame_hours",
            "label": "Pregame Window (before kickoff)",
            "type": "select",
            "default": SPORTS_PREGAME_DEFAULT,
            "options": [
                {"value": v, "label": (
                    "All day — from midnight on game day (min. 6 hours)" if v == "midnight"
                    else "No pregame block" if v == "0"
                    else f"{v} hour" + ("" if v == "1" else "s") + " before kickoff")}
                for v in SPORTS_PREGAME_OPTIONS
            ],
            "help_text": (
                "When a matched game's 'Pregame' guide block starts. The default shows the channel as "
                "pregame from midnight on game day (in your Local Display Timezone below, or US Eastern if "
                "that is blank) — but never for less than 6 hours before kickoff, so a game that starts "
                "shortly after your local midnight still gets a real pregame. Pick a number of hours to "
                "show pregame for exactly that long before kickoff. "
                "This controls only the Pregame guide block — a game is matched and the channel renamed as "
                "soon as it appears in the schedule, regardless of this setting."
            ),
        })

        fields.append({
            "id": "sports_editor_postgame_hours",
            "label": "Postgame Window (hours after the game ends)",
            "type": "select",
            "default": str(int(SPORTS_POSTGAME_HOURS_DEFAULT)),
            "options": [
                {"value": v, "label": ("No postgame — revert as soon as the game ends" if v == "0" else f"{v} hour" + ("" if v == "1" else "s"))}
                for v in SPORTS_POSTGAME_HOURS_OPTIONS
            ],
            "help_text": (
                "How long a matched channel keeps its game name, logo and a 'Postgame' guide block AFTER "
                "the game's estimated end. Once this window passes, the game is treated as finished: the "
                "next M3U refresh restores the provider's original channel name and the channel is no "
                "longer rewritten. Longer values keep finished games' names and recaps visible for longer "
                "(useful if you check the guide late at night); shorter values free the channel sooner."
            ),
        })

        fields.append({
            "id": "sports_editor_hide_past_grace_hours",
            "label": "Hide Past-Date Channels After (hours past the start time)",
            "type": "select",
            "default": str(int(PAST_CHANNEL_GRACE_HOURS)),
            "options": [
                {"value": v, "label": f"{v} hour" + ("" if v == "1" else "s")}
                for v in PAST_CHANNEL_GRACE_HOURS_OPTIONS
            ],
            "help_text": (
                "Used by 'Hide auto-created channels with a past date in their name' (per group, above). "
                "A channel is hidden once the date/time in its raw provider name is more than this many "
                "hours in the past — counted from the game's START time, not its end — AND it no longer "
                "matches a game. A channel still inside its match window (game length + Postgame Window) "
                "is never hidden, so with a long Postgame Window the channel hides when that window ends, "
                "not at this number. Times in the name are read in the zone the provider writes "
                "(ET, CT, NZDT, ...); a time with no zone label is read as US Eastern."
            ),
        })

        fields.append({
            "id": "sports_editor_display_tz",
            "label": "Local Display Timezone (optional)",
            "type": "text",
            "default": "",
            "placeholder": "e.g. Australia/Sydney, Europe/London, America/Los_Angeles",
            "help_text": (
                "Optional IANA timezone name (see https://en.wikipedia.org/wiki/List_of_tz_database_time_zones "
                "for the full list). When set, enables the {start_time_local} / {start_time_local_24h} / {start_short_local} / "
                "{start_day_local} / {start_date_local} template variables, converted from UTC with correct "
                "DST handling, for use alongside the existing US Eastern/Central and UTC variables. This is "
                "instance-wide — every viewer of this Dispatcharr instance sees the same local time, so pick "
                "the timezone that matches most of your audience. Leave blank to leave those variables unset."
            ),
        })

        return fields

    # Template variable placeholders offered for every Sport Template field —
    # kept as one shared help string so every field's help_text stays consistent.
    _SPORT_TEMPLATE_VAR_HELP = (
        "Variables: {away_team} {home_team} {away_team_pascal} {home_team_pascal} "
        "{start_short} {start_day} {start_date} {start_time_et_ct} "
        "{start_short_utc} {start_day_utc} {start_date_utc} {start_time_utc} "
        "{start_short_local} {start_day_local} {start_date_local} {start_time_local} {start_time_local_24h} "
        "(local vars need Local Display Timezone set above — blank otherwise) {game_number_suffix} "
        "{broadcast} {broadcast_line} {venue} {venue_line} {winner} {loser} {score_line} "
        "{league} {league_slug} {gamethumbs_base} {phase}\n"
        "Tennis (ATP/WTA) also has: {tournament_name} {round_name} {court} {court_line} "
        "{result} {result_line} (away/home vars above are the two players).\n"
        "Golf/NASCAR (single-broadcast sports with no away/home split) use "
        "{event_title} instead of away/home team vars, plus {tournament_name} where available."
    )

    @staticmethod
    def _sport_default_templates(slug):
        if slug in ("atp", "wta"):
            return _TENNIS_DEFAULTS
        if slug in _PERSON_VS_PERSON_SPORTS:
            return _PERSON_VS_DEFAULTS
        if _SPORT_MATCH_MODE.get(slug) == "single_title":
            return _SINGLE_TITLE_DEFAULTS
        return _MATCHUP_DEFAULTS

    def _build_sport_template_fields(self):
        """One section per sport in _SPORT_TEMPLATES, each defining the Channel Name /
        Logo URL / Pregame / Live / Postgame title+description templates used to render
        real EPG data once a channel group's auto-created channel is matched to a live
        game from sports-data-platform. A channel group opts into a sport via its own
        'Sport Template' dropdown (see _build_sports_editor_fields above); the templates
        themselves are defined once per sport here, not per group.
        """
        fields = [
            {
                "id": "_section_sport_templates",
                "label": "══════════════ SPORT TEMPLATES ══════════════",
                "type": "info",
                "description": (
                    "Define how each sport's channels, logos, and EPG titles/descriptions "
                    "are generated from live schedule data (sports-data-platform, "
                    "api.tickarr.com). A channel group picks one of these sports from its "
                    "'Sport Template' dropdown above to use it.\n\n" + self._SPORT_TEMPLATE_VAR_HELP
                ),
            },
        ]

        for slug, label in _SPORT_TEMPLATES_SORTED:
            defaults = self._sport_default_templates(slug)
            fields += [
                {
                    "id": f"_section_sport_template_{slug}",
                    "label": label,
                    "type": "info",
                    "description": f"Templates used for channel groups with Sport Template set to '{label}'.",
                },
                {
                    "id": f"sport_tpl_{slug}_channel_name",
                    "label": "Channel Name",
                    "type": "text",
                    "default": defaults["channel_name"],
                    "help_text": (
                        "Renames the auto-created channel when matched to a game. " + self._SPORT_TEMPLATE_VAR_HELP
                        + " Channel Name only: {stream_count} (number of streams on the channel), "
                        "{stream_count_tag} (' (3)' when the channel has more than one stream, otherwise nothing) "
                        "and {stream_star} (' *' when more than one stream, otherwise nothing). Handy with "
                        "'Merge duplicate game channels'; each carries its own leading space."
                    ),
                },
                {
                    "id": f"sport_tpl_{slug}_logo_url",
                    "label": "Logo URL",
                    "type": "text",
                    "default": defaults["logo_url"],
                    "help_text": "Assigned as the channel's logo when matched.",
                },
                {
                    "id": f"sport_tpl_{slug}_poster_url",
                    "label": "Program Poster URL (optional)",
                    "type": "text",
                    "default": defaults.get("poster_url", ""),
                    "placeholder": _ARTWORK_EXAMPLES["poster_url"],
                    "help_text": (
                        "Programme-level <icon> on each generated Pregame/Live/Postgame program: the main artwork "
                        "guide apps show on program cards (portrait works best). Blank = use the Logo URL, as before. "
                        "game-thumbs serves a portrait 1080x1440 matchup cover at .../cover."
                    ),
                },
                {
                    "id": f"sport_tpl_{slug}_thumb_url",
                    "label": "Program Thumb URL (optional)",
                    "type": "text",
                    "default": defaults.get("thumb_url", ""),
                    "placeholder": _ARTWORK_EXAMPLES["thumb_url"],
                    "help_text": (
                        "Written as <image type=\"still\"> on each generated program: landscape (16:9) artwork for "
                        "wide guide tiles. Blank = none. game-thumbs serves 1920x1080 at .../thumb?aspect=16-9."
                    ),
                },
                {
                    "id": f"sport_tpl_{slug}_backdrop_url",
                    "label": "Program Backdrop URL (optional)",
                    "type": "text",
                    "default": defaults.get("backdrop_url", ""),
                    "placeholder": _ARTWORK_EXAMPLES["backdrop_url"],
                    "help_text": (
                        "Written as <image type=\"backdrop\"> on each generated program: background artwork for "
                        "a program's detail view. Blank = none."
                    ),
                },
                {
                    "id": f"sport_tpl_{slug}_pre_title",
                    "label": "Pregame Title",
                    "type": "text",
                    "default": defaults["pre_title"],
                },
                {
                    "id": f"sport_tpl_{slug}_pre_desc",
                    "label": "Pregame Description",
                    "type": "text",
                    "default": defaults["pre_desc"],
                },
                {
                    "id": f"sport_tpl_{slug}_live_title",
                    "label": "Live Title",
                    "type": "text",
                    "default": defaults["live_title"],
                },
                {
                    "id": f"sport_tpl_{slug}_live_desc",
                    "label": "Live Description",
                    "type": "text",
                    "default": defaults["live_desc"],
                },
                {
                    "id": f"sport_tpl_{slug}_post_title",
                    "label": "Postgame Title",
                    "type": "text",
                    "default": defaults["post_title"],
                },
                {
                    "id": f"sport_tpl_{slug}_post_desc",
                    "label": "Postgame Description",
                    "type": "text",
                    "default": defaults["post_desc"],
                },
            ]

        return fields

    # Regex patterns used by _action_sample — one section per category shown
    _SAMPLE_PATTERNS = {
        "episode":   r"S\d+E\d+|\bE\d{2,3}\b|\b\d+x\d+\b",
        "broadcast": r"\((New|Live|Rerun|Re-run|Repeat|Encore|Premiere|Finale|Special)\)|\[LIVE\]",
        "quality":   r"\[(HD|4K|UHD|FHD|SD|HDR)\]",
        "technical": r"\((CC|SAP|DVS|Stereo|Widescreen|Subtitled)\)",
        "year":      r"\((19|20)\d{2}\)",
        "gracenote": r"\(INFO\)|\(Censored\)|\[as\]",
        "unicode":   r"ᴺᵉʷ|ᴸᶦᵛᵉ|ᴾʳᵉ|ᴿᵉᵖ|ᴵⁿᶠᵒ|ᴼᵛᵉʳ",
        "any":       r"[\(\[]",
    }

    def _build_fields(self):
        sources = []
        try:
            from apps.epg.models import EPGSource
            sources = list(EPGSource.objects.exclude(name__startswith=VIRTUAL_PREFIX).order_by("name"))
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: could not load sources for field generation: {e}")

        # ── Source rule sections ──
        fields = [
            {
                "id": "_section_sources",
                "label": "EPG Sources",
                "type": "info",
                "description": (
                    "Each non-dummy EPG source configured in Dispatcharr appears "
                    "below as its own section. Enable the sources you want to "
                    "transform and add rules for each field you want to modify.\n\n"
                    + _RULE_FORMAT_HELP
                    + "\n\nTitle Rules only:\n"
                    "  swap_subtitle::PATTERN::\n"
                    "Swaps Title and Sub-Title when the title matches PATTERN, before "
                    "any other rules run (regex/replace rules below still apply "
                    "afterward, to the swapped values). Useful when a source publishes "
                    "a generic title (e.g. 'College Football') with the real matchup "
                    "in the sub-title and you want them the other way around.\n"
                    "  Example: swap_subtitle::^College Football$::\n"
                    "  swap_description::PATTERN::[EXTRACT_REGEX]\n"
                    "For sources with NO sub-title where the real matchup is the FIRST LINE of "
                    "the description (e.g. iptv-epg.org): when the title matches PATTERN, the "
                    "description's first line becomes the new Title, the old title becomes the "
                    "Sub-Title, and the rest stays as the Description. Optional EXTRACT_REGEX "
                    "(first group = the new title) replaces 'first line' when the matchup isn't "
                    "on its own line.\n"
                    "  Example: swap_description::College Football::\n"
                    "Use Preview Rule Changes to see which titles matched and why a rule skipped some."
                ),
            }
        ]
        fields.append({
            "id": "sd_poster_base_url",
            "label": "Dispatcharr Base URL (Schedules Direct posters)",
            "type": "text",
            "default": "",
            "placeholder": "http://192.168.1.10:9191",
            "help_text": (
                "Only needed for Schedules Direct sources. The address your Plex/clients use to "
                "reach Dispatcharr (scheme + host + port, no trailing path). Programme posters "
                "on the virtual EPG are linked back to the original Schedules Direct programmes "
                "using this address. Leave blank and SD programmes on the virtual EPG will have "
                "no poster (they would otherwise be broken links)."
            ),
        })
        if sources:
            for source in sources:
                sid = source.id
                fields += [
                    {
                        "id": f"_section_src_{sid}",
                        "label": source.name,
                        "type": "info",
                        "description": (
                            f"Virtual EPG will be named '{VIRTUAL_PREFIX}{source.name}'. "
                            f"Enable the toggle below to activate transformation for this source."
                        ),
                    },
                    {
                        "id": f"src_{sid}_enabled",
                        "label": "Enable transformation",
                        "type": "boolean",
                        "default": False,
                        "help_text": (
                            f"Create and keep a virtual transformed copy of "
                            f"'{source.name}' in sync after each refresh."
                        ),
                    },
                    {
                        "id": f"src_{sid}_title_rules",
                        "label": "Title Rules",
                        "type": "text",
                        "default": "",
                        "placeholder": "regex::S\\d+E\\d+\\s*::\nreplace::[HD]::\nswap_subtitle::^College Football$::",
                        "help_text": (
                            "Rules applied to the program title. One per line. "
                            "Also supports swap_subtitle::PATTERN:: to swap Title and "
                            "Sub-Title when the title matches PATTERN — see the info "
                            "box above for details."
                        ),
                    },
                    {
                        "id": f"src_{sid}_subtitle_rules",
                        "label": "Sub-Title Rules",
                        "type": "text",
                        "default": "",
                        "placeholder": "replace::(New)::",
                        "help_text": "Rules applied to the episode sub-title. One per line.",
                    },
                    {
                        "id": f"src_{sid}_description_rules",
                        "label": "Description Rules",
                        "type": "text",
                        "default": "",
                        "placeholder": "regex::^\\[.*?\\]\\s*::",
                        "help_text": "Rules applied to the program description. One per line.",
                    },
                    {
                        "id": f"src_{sid}_force_category",
                        "label": "Force Category (Series Mode)",
                        "type": "text",
                        "default": "",
                        "placeholder": "Series",
                        "help_text": (
                            "Adds an XMLTV <category> tag to every program on this source's virtual "
                            "copy. Setting this to 'Series' tells Plex to treat repeating programs "
                            "that share a title as episodes of a show instead of duplicate movies, "
                            "so DVR can record more than one. Comma-separated for multiple "
                            "categories. Leave blank to disable."
                        ),
                    },
                    {
                        "id": f"src_{sid}_synth_episode_num",
                        "label": "Synthesize Episode Numbers From Air Date",
                        "type": "boolean",
                        "default": False,
                        "help_text": (
                            "Adds a unique <episode-num system=\"xmltv_ns\"> tag per program, derived "
                            "from its air date (year + day-of-year), so Plex sees each airing as a "
                            "distinct episode instead of collapsing same-titled programs into one "
                            "recordable movie. Pair with Force Category above."
                        ),
                    },
                ]
        else:
            fields.append({
                "id": "_no_sources_info",
                "label": "Sources unavailable",
                "type": "info",
                "description": (
                    "EPG sources could not be loaded from the database. "
                    "Ensure sources are configured in M3U & EPG Manager, "
                    "then reload the plugin."
                ),
            })

        # ── Rule Tester (dynamic: source dropdown built from live DB) ──
        source_options = [{"value": str(s.id), "label": s.name} for s in sources]
        default_source = str(sources[0].id) if sources else ""

        tester_fields = [
            {
                "id": "_section_tester",
                "label": "Rule Tester",
                "type": "info",
                "description": (
                    "Test a rule against live data from any source before adding it to the rules list. "
                    "Select a source and field, enter a pattern, then click 'Test Rule'. "
                    "A diverse sample of real values will be pulled automatically — "
                    "or paste your own text into 'Test Text' to test against that instead."
                ),
            },
            {
                "id": "test_source_id",
                "label": "Test Source",
                "type": "select",
                "options": source_options,
                "default": default_source,
                "help_text": "Which EPG source to pull live test data from.",
            },
            {
                "id": "test_field",
                "label": "Test Field",
                "type": "select",
                "options": [
                    {"value": "title", "label": "Title"},
                    {"value": "sub_title", "label": "Sub-Title"},
                    {"value": "description", "label": "Description"},
                ],
                "default": "title",
                "help_text": "Which program field to test the rule against.",
            },
            {
                "id": "test_type",
                "label": "Use Regex (OFF = literal find/replace)",
                "type": "boolean",
                "default": True,
                "help_text": "ON = regex pattern, OFF = literal text find/replace.",
            },
            {
                "id": "test_pattern",
                "label": "Pattern / Find",
                "type": "text",
                "default": "",
                "placeholder": "e.g. S\\d+E\\d+\\s*",
                "help_text": "The regex pattern or literal text to find.",
            },
            {
                "id": "test_replacement",
                "label": "Replacement",
                "type": "text",
                "default": "",
                "placeholder": "Leave empty to strip the match",
                "help_text": "What to replace the match with. Leave empty to remove it entirely.",
            },
            {
                "id": "test_input",
                "label": "Test Text (optional)",
                "type": "text",
                "default": "",
                "placeholder": "Leave empty to use live source data automatically",
                "help_text": (
                    "Optional. Paste specific text to test against. "
                    "If empty, real values are sampled automatically from the selected source and field."
                ),
            },
        ]

        all_fields = (
            fields
            + self._channel_scope_fields
            + self._fill_fields
            + self._build_sports_editor_fields()
            + self._build_sport_template_fields()
            + tester_fields
        )
        if not _modern_ui():
            return all_fields
        return _apply_sections(self._with_group_multiselects(all_fields))

    def get_fields(self, context=None):
        """Dispatcharr 0.34+ discovery hook. The field list is a snapshot taken at plugin
        load/reload (EPG sources, channel groups, sport templates) — the 'Refresh Lists'
        action asks Dispatcharr to reload the plugin so new sources/groups appear."""
        return self.fields

    # Multiselect replacements for the three comma-separated group-name text fields.
    _GROUP_FIELD_HELP = {
        "include_groups": "Only channels in the selected groups are reassigned. Leave empty to include all groups.",
        "exclude_groups": "Channels in the selected groups are skipped. Applied after Include Groups.",
        "fill_groups": "Channels in the selected groups with no EPG will get a generated schedule. Leave empty to disable.",
    }

    def _with_group_multiselects(self, fields):
        """Swap include/exclude/fill group text fields for multiselects fed by the live
        channel groups. Dispatcharr validates a save against THESE options, so a saved
        name whose group was renamed/deleted (or was hand-typed in the old text field) is
        kept as a flagged '(not found)' option rather than blocking every future save."""
        try:
            from apps.channels.models import ChannelGroup
            # de-duplicated: the UI's select refuses duplicate option values outright
            live = list(dict.fromkeys(n.strip() for n in ChannelGroup.objects.order_by("name").values_list("name", flat=True)))
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: could not load channel groups for multiselects: {e}")
            live = []
        try:
            cfg = _find_plugin_config()
            saved = (cfg.settings if cfg else None) or {}
        except Exception:
            saved = {}
        out = []
        for f in fields:
            if f.get("id") in _GROUP_NAME_KEYS:
                known = set(live)
                extra = [n for n in _as_name_list(saved.get(f["id"])) if n not in known]
                opts = [{"value": n, "label": n} for n in live] + [
                    {"value": n, "label": f"{n} (not found)"} for n in dict.fromkeys(extra)]
                f = {k: v for k, v in f.items() if k not in ("placeholder", "default")}
                f.update(type="multiselect", options=opts, default=[],
                         help_text=self._GROUP_FIELD_HELP[f["id"]])
            out.append(f)
        return out

    # ── Signal management ─────────────────────────────────────────────────
    # One signal watches all EPGSources. On each successful refresh it reads
    # current settings from the DB (so rule changes take effect immediately
    # without re-running Setup) and transforms the matching source.

    def _after_source_refresh(self, instance, via):
        """Post-refresh work for an EPG source: transform it into its virtual copy and
        run Fill EPG. Reached two ways — the EPGSource post_save signal, and
        Dispatcharr's own `epg_refresh` plugin event (the `on_epg_refresh` action). Either
        may be missing on a given install, so both call this; a short cache lock makes
        the second arrival a no-op."""
        _ensure_log_visible()
        if instance.source_type == "dummy" or instance.name.startswith(VIRTUAL_PREFIX):
            return
        from django.core.cache import cache
        try:
            if not cache.add(f"epg_sports_editor_refresh_{instance.id}", 1, 90):
                LOGGER.info(
                    f"EPG & Sports Editor: refresh of '{instance.name}' already handled (via {via} — skipping)"
                )
                return
        except Exception:
            pass   # no usable cache: worst case is one redundant, idempotent transform
        LOGGER.info(f"EPG & Sports Editor: refresh of '{instance.name}' (id {instance.id}) detected via {via}")
        self._heal_stuck_parse_counters()   # unblock any source whose refresh a killed parse left deferred
        try:
            cfg = _find_plugin_config(enabled_only=True)
            if not cfg:
                LOGGER.warning(
                    "EPG & Sports Editor: no enabled plugin settings found under keys "
                    f"{_candidate_plugin_keys()} — post-refresh processing skipped"
                )
                return
            settings = cfg.settings
        except Exception as e:
            LOGGER.warning(f"EPG & Sports Editor: could not read settings after refresh: {e}")
            return

        if settings.get(f"src_{instance.id}_enabled", False):
            self._reassign_all_enabled(settings, f"'{instance.name}' refresh")
            LOGGER.info(f"EPG & Sports Editor: '{instance.name}' refreshed — transforming")
            try:
                self._do_transform_source(instance, settings, _reparse="after_refresh")
            except Exception as e:
                LOGGER.error(f"EPG & Sports Editor: transform failed for '{instance.name}': {e}")
        else:
            LOGGER.info(
                f"EPG & Sports Editor: '{instance.name}' (id {instance.id}) refreshed but is not enabled "
                "in the plugin's settings — no virtual EPG copy made"
            )

        if _as_name_list(settings.get("fill_groups")):
            LOGGER.info(f"EPG & Sports Editor: running Fill EPG after '{instance.name}' refresh")
            try:
                self._action_fill_epg(settings, LOGGER)
            except Exception as e:
                LOGGER.error(f"EPG & Sports Editor: auto Fill EPG failed: {e}")

    def _action_on_m3u_refresh(self, settings, logger, params=None):
        """Dispatcharr's `m3u_refresh` event hook (declared in plugin.json). It fires after
        Auto Channel Sync has finished, which is when channels can land back on an
        original EPG source. Idempotent, so it is harmless if the M3U signal also ran."""
        self._reassign_all_enabled(settings, "M3U refresh event")
        return {"success": True, "message": "Checked that channels are on their virtual EPGs."}

    def _action_on_epg_refresh(self, settings, logger, params=None):
        """Dispatcharr's `epg_refresh` event hook (declared in plugin.json). The event
        payload names the source that just finished refreshing."""
        from apps.epg.models import EPGSource
        payload = (params or {}).get("payload") or {}
        name = payload.get("source_name")
        if not name:
            return {"success": True, "message": "Runs automatically after an EPG source refreshes; nothing to do when clicked."}
        source = EPGSource.objects.filter(name=name).first()
        if not source:
            LOGGER.warning(f"EPG & Sports Editor: epg_refresh event for unknown source '{name}'")
            return {"success": False, "message": f"Unknown EPG source '{name}'"}
        self._after_source_refresh(source, "epg_refresh event")
        return {"success": True, "message": f"Handled refresh of '{name}'"}

    def _connect_signal(self):
        from apps.epg.models import EPGSource
        from django.db.models.signals import post_save

        def _on_epg_refresh(sender, instance, **kwargs):
            update_fields = kwargs.get("update_fields")
            status_saved = update_fields is None or "status" in (update_fields or [])
            if not status_saved or instance.status != "success":
                return
            self._after_source_refresh(instance, "signal")

        post_save.connect(
            _on_epg_refresh,
            sender=EPGSource,
            weak=False,
            dispatch_uid=self._signal_uid,
        )
        LOGGER.info("EPG & Sports Editor: refresh signal connected")

    def _disconnect_signal(self):
        from apps.epg.models import EPGSource
        from django.db.models.signals import post_save
        post_save.disconnect(sender=EPGSource, dispatch_uid=self._signal_uid)
        LOGGER.info("EPG & Sports Editor: signal disconnected")

    # One signal watches M3UAccount. Auto Channel Sync (Dispatcharr core) already
    # runs and finishes by the time the account's status flips to "success", so
    # this fires the Sports Editor rename pass right after auto-created channels
    # exist — no dependency on Dispatcharr's newer per-action "events" hooks.
    def _connect_m3u_signal(self):
        from apps.m3u.models import M3UAccount
        from django.db.models.signals import post_save

        def _on_m3u_refresh(sender, instance, **kwargs):
            update_fields = kwargs.get("update_fields")
            status_saved = update_fields is None or "status" in (update_fields or [])
            if not status_saved or instance.status != "success":
                return
            _ensure_log_visible()       # Celery may have re-levelled logging after this module loaded
            LOGGER.info(f"EPG & Sports Editor: M3U refresh signal fired for '{instance.name}' (id {instance.id})")
            try:
                cfg = _find_plugin_config(enabled_only=True)
                if not cfg:
                    LOGGER.warning(
                        "EPG & Sports Editor: no enabled plugin settings found under keys "
                        f"{_candidate_plugin_keys()} — post-refresh processing skipped"
                    )
                    return
                settings = cfg.settings
            except Exception as e:
                LOGGER.debug(f"EPG & Sports Editor: sports editor signal could not read settings: {e}")
                return

            before_snap = self._account_snapshot(instance)
            renamed_n = 0
            try:
                result = self._run_sports_editor_rename(instance, settings)
                renamed_n = result.get("renamed") or 0
                if result.get("renamed"):
                    LOGGER.info(
                        f"EPG & Sports Editor: Sports Editor renamed {result['renamed']} channel(s) "
                        f"after '{instance.name}' refresh"
                    )
            except Exception as e:
                LOGGER.error(f"EPG & Sports Editor: Sports Editor rename failed after '{instance.name}' refresh: {e}")

            matched_n = 0
            try:
                epg_result = self._run_sports_editor_epg(instance, settings)
                matched_n = epg_result.get("matched") or 0
                if epg_result.get("matched"):
                    LOGGER.info(
                        f"EPG & Sports Editor: Sports Editor generated EPG for {epg_result['matched']} "
                        f"channel(s) after '{instance.name}' refresh"
                    )
            except Exception as e:
                LOGGER.error(f"EPG & Sports Editor: Sports Editor EPG generation failed after '{instance.name}' refresh: {e}")

            # Last, so channels the Sports Editor just gave its own EPG are left alone.
            self._reassign_all_enabled(settings, f"M3U refresh of '{instance.name}'")
            self._log_account_summary(instance, before_snap, renamed_n, matched_n)

        post_save.connect(
            _on_m3u_refresh,
            sender=M3UAccount,
            weak=False,
            dispatch_uid=self._m3u_signal_uid,
        )
        LOGGER.info("EPG & Sports Editor: sports editor M3U signal connected")

    def _disconnect_m3u_signal(self):
        from apps.m3u.models import M3UAccount
        from django.db.models.signals import post_save
        post_save.disconnect(sender=M3UAccount, dispatch_uid=self._m3u_signal_uid)
        LOGGER.info("EPG & Sports Editor: sports editor M3U signal disconnected")

    # ── Hide-flag audit (diagnostic only) ─────────────────────────────────
    # Logs whenever ANY code saves a Channel with hidden_from_output going False -> True,
    # with the process and a short call trace, so a channel that turns up hidden can be
    # traced to its writer (this plugin, Dispatcharr's UI/API, another tool). It never
    # changes anything. Limits: only ORM .save() is visible here — a queryset .update()
    # (which this plugin's own hide uses, and logs itself) fires no signal; those show up
    # in the per-pass "hidden, not ours" lines instead.
    def _connect_hide_audit_signal(self):
        from apps.channels.models import Channel
        from django.db.models.signals import pre_save, post_save
        import traceback

        def _caller_summary():
            frames = []
            for fs in traceback.extract_stack()[:-3]:
                fn = fs.filename.replace("\\", "/")
                if "/django/db/" in fn or "/django/dispatch/" in fn or "/logging/" in fn:
                    continue
                frames.append(f"{fn.rsplit('/', 1)[-1]}:{fs.lineno} {fs.name}")
            return " <- ".join(reversed(frames[-8:])) or "unknown"

        def _pre(sender, instance, **kwargs):
            try:
                if not instance.pk or not instance.hidden_from_output:
                    return
                uf = kwargs.get("update_fields")
                if uf is not None and "hidden_from_output" not in uf:
                    return
                instance._eps_prev_hidden = (
                    Channel.objects.filter(pk=instance.pk).values_list("hidden_from_output", flat=True).first()
                )
            except Exception:
                pass

        def _post(sender, instance, created, **kwargs):
            try:
                if not instance.hidden_from_output:
                    return
                if not created and getattr(instance, "_eps_prev_hidden", None) is not False:
                    return                      # not a False -> True flip
                instance._eps_prev_hidden = None
                c = getattr(instance, "created_at", None)
                u = getattr(instance, "updated_at", None)
                LOGGER.info(
                    f"EPG & Sports Editor: AUDIT hide flag set on channel {instance.pk} '{instance.name}' "
                    f"({'created hidden' if created else 'was visible'}; auto_created={instance.auto_created}; "
                    f"created {c:%Y-%m-%d %H:%M}Z; updated {u:%Y-%m-%d %H:%M}Z) "
                    f"pid={os.getpid()} thread={threading.current_thread().name} via {_caller_summary()}"
                    if c and u else
                    f"EPG & Sports Editor: AUDIT hide flag set on channel {instance.pk} '{instance.name}' "
                    f"pid={os.getpid()} via {_caller_summary()}"
                )
            except Exception:
                pass

        pre_save.connect(_pre, sender=Channel, weak=False, dispatch_uid=self._hide_audit_uid + "_pre")
        post_save.connect(_post, sender=Channel, weak=False, dispatch_uid=self._hide_audit_uid + "_post")
        LOGGER.info("EPG & Sports Editor: hide-flag audit connected")

    def _disconnect_hide_audit_signal(self):
        from apps.channels.models import Channel
        from django.db.models.signals import pre_save, post_save
        pre_save.disconnect(sender=Channel, dispatch_uid=self._hide_audit_uid + "_pre")
        post_save.disconnect(sender=Channel, dispatch_uid=self._hide_audit_uid + "_post")

    @staticmethod
    def _log_untracked_hidden(group, hidden_ids, source, merged_ids=frozenset()):
        """Diagnostic: channels in this group that are hidden but NOT hidden by the
        past-date feature (user, Dispatcharr UI/API, another tool). Newly seen ones are
        listed with created/updated times; already-seen ones are only counted, so a
        steady-state group doesn't repeat itself every pass."""
        try:
            from django.core.cache import cache
            from apps.channels.models import Channel
            rows = list(
                Channel.objects.filter(channel_group_id=group.id, auto_created=True, hidden_from_output=True)
                .exclude(id__in=list(hidden_ids) + list(merged_ids))
                .values_list("id", "name", "created_at", "updated_at")
            )
            if not rows:
                return
            seen = set(cache.get(HIDDEN_UNTRACKED_SEEN_CACHE_KEY) or ())
            new = [r for r in rows if r[0] not in seen]
            LOGGER.info(
                f"EPG & Sports Editor: [{source}] '{group.name}' (id {group.id}): {len(rows)} hidden channel(s) "
                f"NOT hidden by the past-date feature ({len(new)} newly seen)"
            )
            for cid, name, created, updated in new[:20]:
                LOGGER.info(
                    f"EPG & Sports Editor: [{source}]   hidden, not ours: {cid} '{name}' "
                    f"(created {created:%Y-%m-%d %H:%M}Z, last saved {updated:%Y-%m-%d %H:%M}Z)"
                )
            cache.set(HIDDEN_UNTRACKED_SEEN_CACHE_KEY, seen | {r[0] for r in rows}, timeout=14 * 86400)
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: untracked-hidden log skipped: {e}")

    def stop(self, context):
        self._disconnect_signal()
        self._disconnect_m3u_signal()
        self._disconnect_hide_audit_signal()

    # ── Rule engine ───────────────────────────────────────────────────────

    def _parse_rules(self, text):
        rules = []
        for line in (text or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("::")
            if len(parts) < 3:
                LOGGER.warning(f"EPG & Sports Editor: malformed rule skipped: {line!r}")
                continue
            kind, arg1, arg2 = parts[0].strip().lower(), parts[1], parts[2]
            if kind == "regex":
                try:
                    # Convert $1 $2 capture-group syntax → Python's \1 \2
                    replacement = re.sub(r'\$(\d+)', r'\\\1', arg2)
                    rules.append({
                        "type": "regex",
                        "pattern": re.compile(arg1),
                        "replacement": replacement,
                        "raw": arg1,
                    })
                except re.error as e:
                    LOGGER.warning(f"EPG & Sports Editor: bad regex '{arg1}': {e}")
            elif kind in ("replace", "find_replace"):
                rules.append({"type": "replace", "find": arg1, "replacement": arg2})
            elif kind == "swap_subtitle":
                try:
                    rules.append({
                        "type": "swap_subtitle",
                        "pattern": re.compile(arg1),
                        "raw": arg1,
                    })
                except re.error as e:
                    LOGGER.warning(f"EPG & Sports Editor: bad regex '{arg1}': {e}")
            elif kind == "swap_description":
                # swap_description::TITLE_PATTERN::[EXTRACT_REGEX]  (see _apply_cross_field_rules)
                try:
                    rules.append({
                        "type": "swap_description",
                        "pattern": re.compile(arg1),
                        "extract": re.compile(arg2, re.DOTALL) if arg2.strip() else None,
                        "raw": arg1,
                        "raw_extract": arg2,
                    })
                except re.error as e:
                    LOGGER.warning(f"EPG & Sports Editor: bad regex in swap_description '{arg1}'/'{arg2}': {e}")
            else:
                LOGGER.warning(f"EPG & Sports Editor: unknown rule type '{kind}' — skipping")
        return rules

    @staticmethod
    def _extract_title_from_description(description, extract):
        """(new_title, remaining_description) for a swap_description rule, or (None, description).

        With no EXTRACT regex the title is the FIRST LINE of the description (some sources,
        e.g. iptv-epg.org, publish "Texas at Tennessee\\nNo. 14 Tennessee hosts…" with no
        <sub-title> at all). With one, its first capture group (or whole match) is the title
        and is removed from the description. Refuses an empty result or one over 150
        characters — that is a paragraph, not a matchup line."""
        description = description or ""
        if extract is not None:
            m = extract.search(description)
            if not m:
                return None, description
            text = (m.group(1) if m.groups() else m.group(0)) or ""
            rest = (description[:m.start()] + description[m.end():]).strip()
        else:
            if "\n" not in description.strip():
                return None, description
            text, rest = description.strip().split("\n", 1)
            rest = rest.strip()
        text = " ".join(text.split())
        if not text or len(text) > 150:
            return None, description
        return text, rest

    def _apply_cross_field_rules(self, title, sub_title, description, title_rules):
        """Rules that move text BETWEEN fields (the per-field rules can't see across fields).

        Returns (title, sub_title, description, outcome) where outcome maps the rule kind to
        what happened, so Preview can explain a rule that did nothing. At most one fires:
          swap_subtitle::PATTERN::            title <-> sub-title (skipped if sub-title empty)
          swap_description::PATTERN::[REGEX]  new title = first line of the description (or
                                              REGEX's first group); old title becomes the
                                              sub-title if it had none; the rest stays as the
                                              description
        Both run before the ordinary regex/replace rules, which then apply to the new values."""
        outcome = {}
        if not title or not title_rules:
            return title, sub_title, description, outcome
        for rule in title_rules:
            if rule["type"] == "swap_subtitle" and rule["pattern"].search(title):
                if sub_title:
                    outcome["swap_subtitle"] = "swapped"
                    return sub_title, title, description, outcome
                outcome["swap_subtitle"] = "empty_sub"
        for rule in title_rules:
            if rule["type"] == "swap_description" and rule["pattern"].search(title):
                if not description:
                    outcome["swap_description"] = "no_description"
                    continue
                new_title, rest = self._extract_title_from_description(description, rule["extract"])
                if not new_title:
                    outcome["swap_description"] = "no_match"
                    continue
                outcome["swap_description"] = "applied"
                return new_title, (sub_title or title), (rest or description), outcome
        return title, sub_title, description, outcome

    def _apply_rules(self, value, rules):
        if not value or not rules:
            return value
        for rule in rules:
            if rule["type"] == "regex":
                value = rule["pattern"].sub(rule["replacement"], value)
            elif rule["type"] == "replace":
                value = value.replace(rule["find"], rule["replacement"])
            # swap_subtitle needs both title and sub_title at once — handled by
            # the caller (_do_transform_source) before per-field rules run.
        return value.strip() if value else value

    # ── Sports Editor ────────────────────────────────────────────────────

    def _enabled_sports_editor_groups(self, settings):
        """Return [(ChannelGroup, rules), ...] for every group with the Sports
        Editor enabled and at least one valid rename rule configured."""
        from apps.channels.models import ChannelGroup
        result = []
        for group in ChannelGroup.objects.all().order_by("name"):
            if not settings.get(f"sports_editor_{group.id}_enabled"):
                continue
            rules = self._parse_rules(settings.get(f"sports_editor_{group.id}_rename_rules", ""))
            if rules:
                result.append((group, rules))
        return result

    def _run_sports_editor_rename(self, m3u_account, settings):
        """Rename auto-created channels in every enabled Sports Editor group.

        Only touches channels Dispatcharr's Auto Channel Sync created for this
        M3U account (auto_created=True, auto_created_by=m3u_account) — manually-added
        channels are never renamed. Each channel group applies only its own rules.
        """
        from apps.channels.models import Channel

        enabled_groups = self._enabled_sports_editor_groups(settings)
        if not enabled_groups:
            return {"renamed": 0, "total_scanned": 0}

        renamed = 0
        scanned = 0
        with transaction.atomic():
            for group, rules in enabled_groups:
                channels = Channel.objects.filter(
                    auto_created=True,
                    auto_created_by=m3u_account,
                    channel_group=group,
                )
                for ch in channels:
                    scanned += 1
                    new_name = self._apply_rules(ch.name, rules)
                    if new_name and new_name != ch.name:
                        ch.name = new_name
                        ch.save(update_fields=["name"])
                        renamed += 1

        return {"renamed": renamed, "total_scanned": scanned}

    def _action_sports_editor_rename_now(self, settings, logger):
        from apps.channels.models import Channel

        enabled_groups = self._enabled_sports_editor_groups(settings)
        if not enabled_groups:
            return {
                "success": False,
                "message": (
                    "No channel groups have the Sports Editor enabled with rename rules "
                    "configured. Enable a channel group's section in Settings → Sports Editor."
                ),
            }

        total_renamed = 0
        total_scanned = 0
        lines = []
        with transaction.atomic():
            for group, rules in enabled_groups:
                channels = list(Channel.objects.filter(auto_created=True, channel_group=group))
                group_renamed = 0
                examples = []
                for ch in channels:
                    new_name = self._apply_rules(ch.name, rules)
                    if new_name and new_name != ch.name:
                        if len(examples) < 5:
                            examples.append(f"  '{ch.name}' -> '{new_name}'")
                        ch.name = new_name
                        ch.save(update_fields=["name"])
                        group_renamed += 1
                total_scanned += len(channels)
                total_renamed += group_renamed
                lines.append(f"{group.name}: scanned {len(channels)}, renamed {group_renamed}")
                lines.extend(examples)

        lines.insert(
            0,
            f"Sports Editor: {total_renamed} renamed across {len(enabled_groups)} "
            f"group(s), {total_scanned} auto-created channel(s) scanned.",
        )
        return {"success": True, "message": "\n".join(lines)}

    # ── Sports Editor: SDP schedule matching + EPG generation ──────────────

    def _fetch_sdp_schedule(self, settings):
        """Fetch the public sports-data-platform schedule feed (api.tickarr.com),
        cached ~30 min in Django's cache framework (Redis-backed in Dispatcharr,
        shared across worker processes) so every M3U refresh doesn't re-fetch it.
        Falls back to a stale cache (up to SDP_CACHE_STALE_TTL_SECS old) on fetch
        failure.

        Deliberately not stored in PluginConfig.settings — see SDP_CACHE_KEY."""
        import time
        from django.core.cache import cache

        cache_entry = cache.get(SDP_CACHE_KEY) or {}
        cached = cache_entry.get("events")
        updated = cache_entry.get("updated", 0) or 0
        now = time.time()
        if cached and (now - updated) < SDP_CACHE_TTL_SECS:
            return self._prepare_sdp_events(cached)

        try:
            import requests
            resp = requests.get(SDP_SCHEDULE_URL, timeout=15)
            resp.raise_for_status()
            events = resp.json().get("events", [])
        except Exception as e:
            LOGGER.warning(f"EPG & Sports Editor: SDP schedule fetch failed, using cache if available: {e}")
            return self._prepare_sdp_events(cached or [])

        cache.set(SDP_CACHE_KEY, {"events": events, "updated": now}, timeout=SDP_CACHE_STALE_TTL_SECS)
        return self._prepare_sdp_events(events)

    @staticmethod
    def _normalize_watch_orientation(events):
        """Swap away/home on espn_watch rows for leagues whose watch rows are measurably
        reversed vs the real scoreboard rows, detected per-league from paired watch/main
        rows in the feed (>= 3 pairs, reversed >= 3x same). Leagues with too few pairs to
        measure are left as-is."""
        import re
        from datetime import datetime

        def key(name):
            return re.sub(r"[^a-z0-9]+", "", (name or "").lower())

        def when(ev):
            try:
                return datetime.fromisoformat((ev.get("start_time_utc") or "").replace("Z", "+00:00"))
            except ValueError:
                return None

        main_by_pair = {}
        for ev in events:
            if ev.get("ingest_source") == "espn_watch" or not ev.get("away_team_name") or not ev.get("home_team_name"):
                continue
            t = when(ev)
            if t is not None:
                main_by_pair.setdefault((key(ev["away_team_name"]), key(ev["home_team_name"])), []).append(t)

        def has_main(away_key, home_key, t):
            return any(abs((m - t).total_seconds()) <= 10 * 3600 for m in main_by_pair.get((away_key, home_key), ()))

        votes = {}
        for ev in events:
            if ev.get("ingest_source") != "espn_watch" or not ev.get("away_team_name") or not ev.get("home_team_name"):
                continue
            t = when(ev)
            if t is None:
                continue
            a, h = key(ev["away_team_name"]), key(ev["home_team_name"])
            league = votes.setdefault(ev.get("league_slug"), [0, 0])
            if has_main(h, a, t):
                league[0] += 1          # a main row has the same game with the teams swapped -> watch row reversed
            elif has_main(a, h, t):
                league[1] += 1          # same orientation
        reversed_leagues = set()
        for league, (rev, same) in votes.items():
            if rev + same >= 3 and (rev >= 3 * max(same, 1) or (same == 0 and rev >= 3)):
                reversed_leagues.add(league)
        for ev in events:
            if (ev.get("ingest_source") == "espn_watch" and ev.get("league_slug") in reversed_leagues
                    and ev.get("away_team_name") and ev.get("home_team_name")):
                for field in _WATCH_SWAP_FIELDS:
                    a_key, h_key = "away_" + field, "home_" + field
                    if a_key in ev or h_key in ev:
                        ev[a_key], ev[h_key] = ev.get(h_key), ev.get(a_key)
        return events

    def _prepare_sdp_events(self, events):
        return self._normalize_watch_orientation(self._inherit_tournament_names(events))

    @staticmethod
    def _inherit_tournament_names(events):
        """SDP's PGA TOUR ingest (the 'pga' league_slug) puts tournament_name on a
        standalone marker row per tournament (e.g. a 'BMW Championship' row with
        round_name=null) and leaves every actual round/feed row under that
        tournament with tournament_name=null — confirmed directly against the live
        feed. Backfill it forward chronologically per league so every row can be
        matched/rendered as if it carried its own tournament name. Idempotent and
        safe to run on every call: rows that already have tournament_name (every
        other sport) are left untouched."""
        from datetime import datetime, timezone

        def _sort_key(ev):
            try:
                return datetime.fromisoformat((ev.get("start_time_utc") or "").replace("Z", "+00:00"))
            except ValueError:
                return datetime.min.replace(tzinfo=timezone.utc)

        by_league = {}
        for ev in events:
            by_league.setdefault(ev.get("league_slug"), []).append(ev)
        for league_events in by_league.values():
            current = None
            for ev in sorted(league_events, key=_sort_key):
                if ev.get("tournament_name"):
                    current = ev["tournament_name"]
                elif current:
                    ev["tournament_name"] = current
        return events

    @staticmethod
    def _strip_provider_noise(name):
        """Clean provider-specific noise (numbered feed prefixes, trailing date/
        time suffixes, channel-number tags) off a raw auto-sync channel name before
        matchup/title parsing. Only called for the sports in _NOISE_STRIP_SPORTS —
        see docs/SPORT_TEMPLATES.md for the real provider formats this was built
        and tested against."""
        s = (name or "").strip()
        s = _LEADING_PIPE_EVENT_RE.sub("", s).strip()
        s = _LEADING_FEED_TAG_RE.sub("", s).strip()
        s = _PAREN_FEED_RE.sub("", s, count=1).strip()
        s = _TRAILING_FEED_DATETIME_RE.sub("", s).strip()
        s = _TRAILING_AT_DATE_RE.sub("", s).strip()
        s = _TRAILING_ISO_DT_RE.sub("", s).strip()
        s = _TRAILING_CHANNEL_TAG_RE.sub("", s).strip()
        return s

    @staticmethod
    def _extract_feed_tag(name):
        """Pulls the HOME/AWAY/NATIONAL regional-feed marker out of a raw
        provider channel name (see _TRAILING_FEED_DATETIME_RE above), if
        present, before that text gets stripped as noise. Returns "" when the
        provider doesn't tag feeds this way — safe no-op for every other
        provider/sport."""
        m = _TRAILING_FEED_TAG_ONLY_RE.search(name or "")
        if m:
            return m.group("feed").upper()
        # Parenthetical feed name ("(Pistons In-Arena)"): keep the provider's own text.
        m = _PAREN_FEED_RE.search(name or "")
        return re.sub(r"\s+", " ", m.group("feed")).strip() if m else ""

    def _extract_matchup_teams(self, channel_name, strip_noise=False):
        """Split a channel name like 'Kansas City Chiefs @ Buffalo Bills' (already
        renamed by the group's regex rules, if any) into (away, home) text."""
        text = channel_name or ""
        if strip_noise:
            text = self._strip_provider_noise(text)
        parts = _MATCHUP_SEP_RE.split(text.strip(), maxsplit=1)
        if len(parts) != 2:
            return None
        away, home = parts[0].strip(), parts[1].strip()
        if not away or not home:
            return None
        if strip_noise:
            away, home = _clean_matchup_side(away, "away"), _clean_matchup_side(home, "home")
        return away, home

    @staticmethod
    def _extract_network_code(channel_name):
        """Find a known broadcast network embedded in a raw channel name — "ABC" in
        "NCAAF 06: ABC", or "SEC Network" in "USA | SEC Network" — for Network Channel
        matching (see _find_sdp_event_by_network). Tries ":"/"|"-delimited fragments
        first, checked from the END of the name backward, since a provider's own
        network tag is conventionally listed last, after any numeric feed-slot/league
        prefix. Falls back to short word n-grams (also from the end) for names with no
        such delimiter, e.g. a bare "ESPN2 HD". Returns a canonical code or None."""
        def try_code(frag):
            code = _normalize_network_token(frag)
            if code in _NETWORK_CODES:
                return code
            # A provider's own regional/alternate-feed marker ("BIG TEN NETWORK 2",
            # "BIG TEN NETWORK ALT") isn't a distinct network in SDP's data --
            # confirmed SDP only carries plain "BTN"/"BTN+", no "BTN2"/"BTN ALT".
            # Retry without a trailing standalone number or ALT(ERNATE) marker. Codes
            # that already end in a digit with no preceding space ("ESPN2", "FS1")
            # are untouched by this, since the regex requires whitespace before it.
            stripped = re.sub(r"\s+(?:\d+|ALT(?:ERNATE)?\s*\d*)$", "", frag, flags=re.IGNORECASE)
            if stripped != frag:
                code = _normalize_network_token(stripped)
                if code in _NETWORK_CODES:
                    return code
            return None

        name = channel_name or ""
        fragments = [f.strip() for f in _NETWORK_SPLIT_RE.split(name) if f.strip()]
        for frag in reversed(fragments):
            code = try_code(frag)
            if code:
                return code
        words = name.split()
        for n in (2, 1):
            for i in range(len(words) - n, -1, -1):
                code = try_code(" ".join(words[i:i + n]))
                if code:
                    return code
        return None

    @staticmethod
    def _team_match_score(text, *candidates):
        """How well a channel's team text matches a feed team (name/abbr/short name).

        Whole-WORD comparison, accent- and punctuation-insensitive ("Montréal" ==
        "Montreal", "D.C." == "DC", "St. Louis" == "St Louis"):
          1.0   identical word sequence
          0.85  the channel text is a whole-word prefix/suffix of the team name
                ("Tennessee" -> "Tennessee Volunteers", "Colorado State" -> "Colorado
                State Rams") — but NOT a word in the middle ("Tennessee" must not match
                "Middle Tennessee Blue Raiders")
          0.82  the team name is a whole-word prefix/suffix of the channel text
                ("Golden State Warriors" -> "Warriors", "Everton FC" -> "Everton") — the
                text has EXTRA words, so it could be a different, longer name
                ("Southeastern Louisiana" is not "Louisiana")
          0.80  only via an alias spelling (see _TEAM_TOKEN_ALIAS_PAIRS)
          else  fuzzy similarity, only for a near-identical spelling (>= 0.9, names of 8+ letters)
        One-word candidates of <= 4 letters are abbreviations (IOWA, OHIO) and match by
        equality only. The old scoring accepted 0.6 raw character similarity, which
        matched "Kennesaw State" to "Jacksonville State" and NYR to NYI."""
        import difflib

        t = _team_tokens(text)
        if not t:
            return 0.0
        t_compact = "".join(t)
        cands = [(c, "".join(c)) for c in (_team_tokens(x) for x in candidates) if c]
        best = 0.0
        for c, c_compact in cands:
            if t == c or t_compact == c_compact:
                return 1.0
            if len(c) == 1 and len(c_compact) <= 4 and len(t) > 1:
                continue
            short, long_ = (t, c) if len(t) <= len(c) else (c, t)
            if (len("".join(short)) >= 3 and len(short) < len(long_)
                    and (long_[:len(short)] == short or long_[-len(short):] == short)):
                best = max(best, 0.85 if len(t) < len(c) else 0.82)
                continue
            sm = difflib.SequenceMatcher(None, t_compact, c_compact)
            # real_quick_ratio/quick_ratio are cheap upper bounds on ratio(): most
            # unrelated names fail them, so the expensive comparison rarely runs.
            # Near-identical SPELLING only (a typo), not one-letter-different names:
            # "SC State" vs "NC State" is 6/7 = 0.857 alike but a different school, so
            # short names are excluded and the bar is 0.9.
            if min(len(t_compact), len(c_compact)) >= 8 and sm.real_quick_ratio() >= 0.9 and sm.quick_ratio() >= 0.9:
                ratio = sm.ratio()
                if ratio >= 0.9:
                    best = max(best, ratio)
        if best >= 0.85:
            return best
        for variant in _alias_variants(t):
            v_compact = "".join(variant)
            if len(v_compact) < 3:
                continue
            for c, c_compact in cands:
                if variant == c or v_compact == c_compact:
                    best = max(best, 0.8)
                    continue
                if len(c) == 1 and len(c_compact) <= 4 and len(variant) > 1:
                    continue
                # Alias matches must be a name PREFIX ("SE Louisiana" -> "SE Louisiana Lions",
                # "Grambling" -> "Grambling Tigers"): a suffix would let "Utah State" -> "Utah"
                # match "Southern Utah".
                if (len("".join(variant)) >= 3 and len(variant) < len(c) and c[:len(variant)] == variant):
                    best = max(best, 0.8)
        return best

    @classmethod
    def _person_name_score(cls, text, *candidates):
        """Like _team_match_score, but also tries the 'Last, First' -> 'First
        Last' flip that tennis providers use (SDP's player names are 'First
        Last'). Doubles pairs ('Arevalo M, Pavic M') don't cleanly flip into a
        single name either way, so they'll score low on both variants and
        correctly fail to match a singles row rather than false-positive —
        doubles disambiguation isn't supported."""
        variants = {text or ""}
        if text and ',' in text:
            parts = [p.strip() for p in text.split(',', 1)]
            if len(parts) == 2 and parts[0] and parts[1]:
                variants.add(f"{parts[1]} {parts[0]}")
        return max(cls._team_match_score(v, *candidates) for v in variants)

    def _find_sdp_event(self, away_text, home_text, league_slug, events, score_fn=None,
                        back_hours=20, forward_days=14):
        """Best-match a channel's parsed away/home team text against cached SDP
        events for the given league, within a sensible time window. Returns the
        event dict, or None if nothing scores well enough to be confident."""
        from datetime import datetime, timezone, timedelta

        score_fn = score_fn or self._team_match_score
        now = datetime.now(timezone.utc)
        # Past bound is generous — a game that aired earlier today should still
        # resolve so its Postgame template/recap can show. Duration-aware trimming
        # happens later when EPG blocks are built from the matched event's own start time.
        window_start = now - timedelta(hours=back_hours)
        window_end = now + timedelta(days=forward_days)

        best_event, best_rank = None, None
        slug_pool = _SPORT_SLUG_POOL.get(league_slug, (league_slug,))
        candidates = []          # (event, start, scores)
        away_strong = home_strong = False
        for ev in events:
            if ev.get("league_slug") not in slug_pool:
                continue
            raw_start = ev.get("start_time_utc")
            if not raw_start:
                continue
            try:
                start = datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
            except ValueError:
                continue
            if start < window_start or start > window_end:
                continue

            # ESPN+ "watch" rows are often studio/replay programming whose "team" is a
            # show title ("SEC Inside: Auburn", "SEC Storied: ...") — a partial-name hit
            # on one of these would rename a channel to a TV show instead of the game.
            # SDP now tags these explicitly as event_type "program"; fall back to the
            # colon heuristic (real team names never contain a colon) for any cached
            # events fetched before that field existed.
            event_type = ev.get("event_type")
            if event_type == "program":
                continue
            if event_type is None and (":" in (ev.get("away_team_name") or "") or ":" in (ev.get("home_team_name") or "")):
                continue

            ev_away = (ev.get("away_team_name"), ev.get("away_team_abbr"), ev.get("away_team_short_name"))
            ev_home = (ev.get("home_team_name"), ev.get("home_team_abbr"), ev.get("home_team_short_name"))
            # Try both side alignments. Team sports have a real home/away, but
            # SDP's home/away assignment for individual sports (tennis) has no
            # relationship to the order a provider lists "Player1 vs Player2" in —
            # direct-only comparison silently missed every correct match in
            # testing whenever SDP happened to list the two players the other way.
            sa_d, sh_d = score_fn(away_text, *ev_away), score_fn(home_text, *ev_home)
            sa_s, sh_s = score_fn(away_text, *ev_home), score_fn(home_text, *ev_away)
            # Remember whether each side of the channel has a REAL (>= 0.85) match to
            # some team in this window — see the alias guard below.
            away_strong = away_strong or max(sa_d, sa_s) >= 0.85
            home_strong = home_strong or max(sh_d, sh_s) >= 0.85
            candidates.append((ev, start, (sa_d, sh_d, sa_s, sh_s)))

        for ev, start, (sa_d, sh_d, sa_s, sh_s) in candidates:
            # Alias-tier matches (score 0.8: "SC State" -> "South Carolina State",
            # "Grambling State" -> "Grambling") are only trusted when that side of the
            # channel has NO real match anywhere in the window. If a real "Colorado
            # State" game exists, "Colorado State" must not be aliased onto "Colorado".
            if away_strong:
                sa_d, sa_s = (sa_d if sa_d >= 0.85 else 0.0), (sa_s if sa_s >= 0.85 else 0.0)
            if home_strong:
                sh_d, sh_s = (sh_d if sh_d >= 0.85 else 0.0), (sh_s if sh_s >= 0.85 else 0.0)
            # An alias-tier side is only accepted alongside a REAL match on the other
            # side — two weak sides together are not evidence of the right game.
            direct = min(sa_d, sh_d) if max(sa_d, sh_d) >= 0.85 else 0.0
            swapped = min(sa_s, sh_s) if max(sa_s, sh_s) >= 0.85 else 0.0
            combined = max(direct, swapped)
            # Require BOTH sides to independently match well — averaging let one
            # strong match mask a completely wrong other team, so use the weaker
            # of the two rather than the mean.
            #
            # Score ties are common: SDP carries a second "espn_watch" row per game
            # (broadcast info, no team abbreviations) whose away/home order is the
            # REVERSE of the real fixture in nearly every case, so a full-team-name
            # channel scores 1.0 against both rows and first-in-feed-order used to
            # win — occasionally producing "Home @ Away" names/logos. Break ties in
            # favor of the complete main row, then the row whose orientation matches
            # the channel's own away/home order.
            complete = bool(ev.get("away_team_abbr") and ev.get("home_team_abbr")
                            and ev.get("ingest_source") != "espn_watch")
            # Same teams meeting more than once in the window (a home-and-home, or a
            # best-of series where home/away alternates each game) must be decided by
            # TIME PROXIMITY first, not orientation — a series' home/away naturally
            # flips game-to-game, so "which row's order matches the channel text"
            # says nothing about which DATE the channel actually means (confirmed
            # bug: a WNBA series with games on 9/27, 9/29 and 10/1 matched the 9/29
            # game because its order happened to align, even though the channel's
            # own name said "SEP 27"). Orientation is now only the tiebreak for two
            # rows of the SAME game (same start time) — the case it was built for:
            # SDP's "espn_watch" duplicate row, which shares the main row's start
            # time and is reversed in nearly every case.
            rank = (combined, complete, -abs((start - now).total_seconds()), direct >= swapped)
            if best_rank is None or rank > best_rank:
                best_rank, best_event = rank, ev

        return best_event if best_rank is not None and best_rank[0] >= 0.8 else None

    # ── Single-title matching (golf, NASCAR) ────────────────────────────────
    # No away/home split exists for these — SDP puts one descriptive broadcast-
    # feed title in home_team_name and leaves away_team_name empty. Matching is
    # token-overlap + fuzzy-ratio scoring, gated by an "identity" check so generic
    # broadcast vocabulary ("Championship", "Round", "Main Feed") shared by every
    # event in the sport can't paper over a genuinely different tournament/player/
    # round — see docs/SPORT_TEMPLATES.md for the false-positive cases this gate
    # was built to catch during testing.

    @staticmethod
    def _normalize_title_tokens(text):
        text = re.sub(r'[^a-z0-9]+', ' ', (text or '').lower())
        return [t for t in text.split() if t and t not in _SINGLE_TITLE_STOPWORDS]

    @classmethod
    def _identity_tokens(cls, text):
        """Tokens specific enough to identify *which event this is* (sponsor/
        place/player names, hole numbers, distinctive product names like
        BetCast) — as opposed to generic broadcast vocabulary shared by every
        event in the sport."""
        # Length floor lowered from 4 to 3 after real testing against SDP's PGA
        # TOUR data caught a live regression: "BMW Championship" and "TOUR
        # Championship" both reduce to a single 3-letter distinguishing word once
        # generic vocabulary is stripped ("tour" itself is a hardcoded generic
        # stopword) — a 4-char floor silently dropped "BMW" from identity
        # entirely, reopening the exact cross-tournament false-positive class
        # this gate exists to catch.
        text = _ROUND_DIGIT_RE.sub('round', text or '')
        result = set()
        for t in cls._normalize_title_tokens(text):
            if t.isdigit():
                result.add(t)
            elif len(t) >= 3 and t not in _IDENTITY_EXTRA_STOPWORDS:
                result.add(t)
        return result

    @staticmethod
    def _extract_round(text):
        t = (text or "").lower()
        m = _ROUND_NUM_RE.search(t)
        if m:
            return int(m.group(1))
        for word, num in _ROUND_WORDS.items():
            if re.search(rf'\b{word}\b', t):
                return num
        return None

    @classmethod
    def _title_match_score(cls, text, candidate, candidate_round_name=None):
        import difflib
        t_tokens = set(cls._normalize_title_tokens(text))
        c_tokens = set(cls._normalize_title_tokens(candidate))
        if not t_tokens or not c_tokens:
            return 0.0
        # Asymmetric on purpose: a provider that drops the sponsor prefix
        # ("USPGA St Jude Championship" for SDP's "FedEx St. Jude Championship")
        # shouldn't be punished for having FEWER identity words than SDP's title,
        # only for having DIFFERENT ones — score against the shorter side's
        # coverage, not the union.
        t_id, c_id = cls._identity_tokens(text), cls._identity_tokens(candidate)
        identity_score = (len(t_id & c_id) / min(len(t_id), len(c_id))) if (t_id and c_id) else 1.0
        # Jaccard (intersection/union), NOT min-based, for the general token
        # overlap — min-based asymmetry belongs on identity_score only (where a
        # provider legitimately dropping a sponsor prefix shouldn't be punished).
        # Applying it here too let a short, mostly-generic SDP candidate (e.g.
        # "Main Feed" -> just {bmw, championship} once stopwords are stripped)
        # trivially score 1.0 against ANY text sharing those two words, found in
        # testing — a 6-word provider title and a 2-word candidate title are not
        # equally specific just because the shorter one is a subset.
        overlap = len(t_tokens & c_tokens) / len(t_tokens | c_tokens)
        ratio = difflib.SequenceMatcher(None, text.lower(), (candidate or '').lower()).ratio()
        base = max(overlap, ratio)
        r1 = cls._extract_round(text)
        # Prefer SDP's own structured round_name field over parsing it back out of
        # candidate text — PGA TOUR's 'pga' slug rows (e.g. "Marquee Group - R.
        # McIlroy, K. Reitan") often don't have the round written into the title
        # text at all anymore, only in round_name, so text-only parsing would miss
        # it and silently disable this check.
        r2 = cls._extract_round(candidate_round_name) if candidate_round_name else cls._extract_round(candidate)
        round_penalty = 0.3 if (r1 is not None and r2 is not None and r1 != r2) else 1.0
        return base * identity_score * round_penalty

    def _find_sdp_event_single_title(self, title_text, league_slug, events):
        """Best-match a golf/NASCAR channel's cleaned title text against cached
        SDP events for the given league. Providers rename these streams same-day
        (confirmed against real Dispatcharr auto-sync behavior), so the window is
        anchored to *now* and kept tight — unlike the away/home matcher's wide
        multi-day window, a loose window here just invites two similarly-worded
        same-tournament events from different weeks to collide.

        Window width scales with the sport's estimated event duration: PGA TOUR/
        NASCAR (single-round/single-race rows) keep the tight 30h default, but
        LPGA's SDP data is tournament-level only (one row spanning a whole 4-day
        event, not per-round) — a fixed 30h window would lose the match by the
        second day, since the row's start_time is the tournament's start, not a
        same-day marker."""
        from datetime import datetime, timezone, timedelta

        window_hrs = max(30, _LEAGUE_DURATION_HOURS.get(league_slug, 3.0) + 24)
        now = datetime.now(timezone.utc)
        window_start = now - timedelta(hours=window_hrs)
        window_end = now + timedelta(hours=window_hrs)

        best_event, best_score = None, 0.0
        for ev in events:
            if ev.get("league_slug") != league_slug:
                continue
            raw_start = ev.get("start_time_utc")
            if not raw_start:
                continue
            try:
                start = datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
            except ValueError:
                continue
            if start < window_start or start > window_end:
                continue
            # Fold the (now tournament-name-backfilled) tournament into the
            # candidate text so identity scoring has something to compare a
            # provider's "FedEx St. Jude Championship: McIlroy Group" against —
            # SDP's own per-row title alone often doesn't name the tournament.
            candidate = " ".join(x for x in [ev.get("tournament_name"), ev.get("home_team_name")] if x)
            text_score = self._title_match_score(title_text, candidate, candidate_round_name=ev.get("round_name"))
            hours_off = abs((start - now).total_seconds()) / 3600.0
            time_score = max(0.0, 1.0 - hours_off / window_hrs)
            combined = (text_score * 0.7) + (time_score * 0.3)
            if combined > best_score:
                best_score, best_event = combined, ev

        return best_event if best_score >= 0.55 else None

    @staticmethod
    def _event_has_network(event, network_code):
        """True if `event` is broadcast on `network_code` (a canonical code — see
        _NETWORK_CODES). Prefers SDP's structured `broadcast_networks` field when
        present; falls back to parsing the legacy comma-joined `broadcast` string the
        same way, for events fetched/cached before SDP added that field."""
        networks = event.get("broadcast_networks")
        if networks:
            return any(
                _normalize_network_token(n.get("code") or n.get("name") or "") == network_code
                for n in networks if isinstance(n, dict)
            )
        broadcast = event.get("broadcast") or ""
        return any(_normalize_network_token(part) == network_code for part in broadcast.split(","))

    def _find_sdp_event_by_network(self, network_code, league_slug, events):
        """Match a "Network Channel" (names a broadcast network instead of two teams —
        a bare "ESPN2", or a provider's numbered regional-feed slot like "NCAAF 06: ABC")
        against the SDP event currently/soon airing on that network. `league_slug`
        restricts candidates to one sport's events as usual, or pass _ANY_SPORT_VALUE to
        search every sport — for a channel that's just a network and could carry any
        sport during the day, as opposed to a network channel inside a specific-league
        group (which only ever shows that league's games on that network).

        Prefers an event live right now; otherwise the one closest to now within the
        window (soonest upcoming, or most recently started). A real tie — two
        simultaneous games on the same network, common for ABC/CBS regional Saturday
        windows — can't be told apart from SDP's data (it doesn't carry regional-feed
        assignment), so a genuine tie is left unmatched rather than guessed at."""
        from datetime import datetime, timezone, timedelta

        now = datetime.now(timezone.utc)
        window_start = now - timedelta(hours=20)
        window_end = now + timedelta(days=10)

        candidates = []
        for ev in events:
            if league_slug != _ANY_SPORT_VALUE:
                if ev.get("league_slug") not in _SPORT_SLUG_POOL.get(league_slug, (league_slug,)):
                    continue
            if ev.get("event_type") == "program":
                continue        # ESPN+ studio/replay rows, not a real game on this network
            raw_start = ev.get("start_time_utc")
            if not raw_start:
                continue
            try:
                start = datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
            except ValueError:
                continue
            if start < window_start or start > window_end:
                continue
            if not self._event_has_network(ev, network_code):
                continue
            candidates.append((ev, start))

        if not candidates:
            return None

        def rank_key(item):
            ev, start = item
            duration_hours = _LEAGUE_DURATION_HOURS.get(ev.get("league_slug"), 3.0)
            live = start <= now <= start + timedelta(hours=duration_hours)
            return (live, -abs((start - now).total_seconds()))

        ranked = [(rank_key(c), c) for c in candidates]
        best_rank = max(r for r, _ in ranked)
        tied = [c for r, c in ranked if r == best_rank]
        return tied[0][0] if len(tied) == 1 else None

    @staticmethod
    def _slugify_team(text):
        return re.sub(r'[^a-z0-9]+', '-', (text or '').lower()).strip('-')

    @staticmethod
    def _us_time_strs(dt_utc):
        """Return (start_short, start_day, start_date, start_time_et_ct) for a UTC
        datetime, formatted for US sports audiences (Eastern + Central)."""
        from datetime import timedelta
        _DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        _MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        et_zone, ct_zone = _provider_zone("America/New_York"), _provider_zone("America/Chicago")
        if et_zone is not None and ct_zone is not None:
            et, ct = dt_utc.astimezone(et_zone), dt_utc.astimezone(ct_zone)
        else:
            # No tz database: hand-rolled US rule (decided on the standard-time wall clock).
            std_et = dt_utc + timedelta(hours=-5)
            is_dst = _us_dst_active(std_et.year, std_et.month, std_et.day, std_et.hour)
            et = dt_utc + timedelta(hours=-4 if is_dst else -5)
            ct = dt_utc + timedelta(hours=-5 if is_dst else -6)

        def fmt(d):
            hour = d.hour % 12 or 12
            ampm = "AM" if d.hour < 12 else "PM"
            return f"{hour}:{d.minute:02d} {ampm}"

        start_short = fmt(et)
        start_day = _DAYS[et.weekday()]
        start_date = f"{_MONTHS[et.month - 1]} {et.day}"
        start_time_et_ct = f"{fmt(et)} ET / {fmt(ct)} CT"
        return start_short, start_day, start_date, start_time_et_ct

    @staticmethod
    def _utc_time_strs(dt_utc):
        """Return (start_short_utc, start_day_utc, start_date_utc, start_time_utc) —
        the UTC-only counterparts to _us_time_strs, for templates that want a
        timezone-neutral alternative to the US Eastern/Central variables."""
        _DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        _MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

        def fmt(d):
            hour = d.hour % 12 or 12
            ampm = "AM" if d.hour < 12 else "PM"
            return f"{hour}:{d.minute:02d} {ampm}"

        start_short_utc = fmt(dt_utc)
        start_day_utc = _DAYS[dt_utc.weekday()]
        start_date_utc = f"{_MONTHS[dt_utc.month - 1]} {dt_utc.day}"
        start_time_utc = f"{fmt(dt_utc)} UTC"
        return start_short_utc, start_day_utc, start_date_utc, start_time_utc

    @staticmethod
    def _local_time_strs(dt_utc, tz_name):
        """Return (start_short_local, start_day_local, start_date_local,
        start_time_local, start_time_local_24h) converted from UTC into the instance-configured
        `tz_name` (an IANA zone, e.g. "Europe/London") via the stdlib zoneinfo
        module — DST-correct, unlike a fixed numeric offset. Returns four blank
        strings if `tz_name` is unset or not a recognized zone, so templates
        using these variables degrade gracefully rather than erroring."""
        if not tz_name:
            return "", "", "", "", ""
        try:
            from zoneinfo import ZoneInfo
            local = dt_utc.astimezone(ZoneInfo(tz_name))
        except Exception:
            return "", "", "", "", ""

        _DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        _MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

        def fmt(d):
            hour = d.hour % 12 or 12
            ampm = "AM" if d.hour < 12 else "PM"
            return f"{hour}:{d.minute:02d} {ampm}"

        tz_label = local.tzname() or tz_name
        start_short_local = fmt(local)
        start_day_local = _DAYS[local.weekday()]
        start_date_local = f"{_MONTHS[local.month - 1]} {local.day}"
        start_time_local = f"{fmt(local)} {tz_label}"
        start_time_local_24h = f"{local.hour:02d}:{local.minute:02d}"
        return start_short_local, start_day_local, start_date_local, start_time_local, start_time_local_24h

    def _build_sdp_template_vars(self, event, gamethumbs_base, league_label, phase, feed_tag="", display_tz=""):
        from datetime import datetime

        away_name = event.get("away_team_name") or event.get("away_team_abbr") or "Away"
        home_name = event.get("home_team_name") or event.get("home_team_abbr") or "Home"
        # game-thumbs identifies a team by name or by ITS OWN abbreviation. For most
        # leagues the feed's ESPN abbreviation matches, but for college football ESPN's
        # abbreviations don't always (MTSU/JVST, AFA/NEV -> HTTP 400 "Team not found"
        # while the full names resolve), leaving matched channels with no logo. Use the
        # full name slug for those leagues (60/60 college games resolved by name vs 59/60
        # by abbreviation); every other league keeps the abbreviation (which resolves
        # better for e.g. MLS, where names like "CF Montréal" fail).
        if event.get("league_slug") in _LOGO_NAME_SLUG_LEAGUES:
            away_slug = self._slugify_team(away_name)
            home_slug = self._slugify_team(home_name)
        else:
            away_slug = self._slugify_team(event.get("away_team_abbr") or away_name)
            home_slug = self._slugify_team(event.get("home_team_abbr") or home_name)

        start = datetime.fromisoformat(event["start_time_utc"].replace("Z", "+00:00"))
        start_short, start_day, start_date, start_time_et_ct = self._us_time_strs(start)
        start_short_utc, start_day_utc, start_date_utc, start_time_utc = self._utc_time_strs(start)
        start_short_local, start_day_local, start_date_local, start_time_local, start_time_local_24h = self._local_time_strs(start, display_tz)

        game_number = event.get("game_number")
        game_number_suffix = f" (Game {game_number})" if game_number else ""

        broadcast = event.get("broadcast") or ""
        broadcast_line = f" on {broadcast}" if broadcast else ""

        venue = ", ".join(v for v in [event.get("venue_name") or "", event.get("venue_city") or ""] if v)
        venue_line = f" at {venue}" if venue else ""

        away_score, home_score = event.get("away_score"), event.get("home_score")
        winner = loser = score_line = ""
        if away_score is not None and home_score is not None:
            score_line = f"Final: {away_name} {away_score} - {home_name} {home_score}"
            if away_score > home_score:
                winner, loser = away_name, home_name
            elif home_score > away_score:
                winner, loser = home_name, away_name

        # Tennis-only (populated by SDP's per-match ATP/WTA ingest). Blank for
        # every other sport — safe no-ops in templates that don't reference them.
        tournament_name = event.get("tournament_name") or ""
        round_name = event.get("round_name") or ""
        court = event.get("court") or ""
        court_line = f" on {court}" if court else ""
        # Tennis scores arrive as free text in `notes` (e.g. "Djokovic bt Tirante
        # 6-2 6-4"), not the numeric away_score/home_score team sports use.
        result = event.get("notes") or ""
        result_line = f" — {result}" if result else ""

        # Golf/NASCAR/motorsport-only (single_title mode): the one descriptive
        # broadcast-feed title IS the event, stored in home_team_name since
        # there's no away side. PGA TOUR's rows ("Marquee Group - R. McIlroy,
        # K. Reitan") don't repeat the tournament name themselves — SDP puts that
        # on a separate marker row per tournament, backfilled by
        # _inherit_tournament_names onto every row under it — so prepend it here
        # when present (tournament_name is "" for sports that never had one, and
        # for F1/NASCAR it already equals home_team_name, so this is a harmless
        # no-op there rather than a duplicate).
        home_title = event.get("home_team_name") or ""
        event_title = (
            f"{tournament_name}: {home_title}"
            if tournament_name and tournament_name != home_title and tournament_name not in home_title
            else home_title
        )

        # Some providers (see _extract_feed_tag) run separate HOME/AWAY/NATIONAL
        # regional-broadcast channels for the same game — without this, both
        # feeds would render to an identical Channel Name. Blank for every
        # provider that doesn't tag feeds this way.
        # HOME/AWAY/NATIONAL read as "(Home Feed)"; a provider's own feed name such as
        # "Pistons In-Arena" is already descriptive, so it is shown as-is.
        if feed_tag in ("HOME", "AWAY", "NATIONAL"):
            feed_line = f" ({feed_tag.title()} Feed)"
        else:
            feed_line = f" ({feed_tag})" if feed_tag else ""

        return {
            "away_team": away_slug,
            "home_team": home_slug,
            "away_team_pascal": away_name,
            "home_team_pascal": home_name,
            "start_short": start_short,
            "start_day": start_day,
            "start_date": start_date,
            "start_time_et_ct": start_time_et_ct,
            "start_short_utc": start_short_utc,
            "start_day_utc": start_day_utc,
            "start_date_utc": start_date_utc,
            "start_time_utc": start_time_utc,
            "start_short_local": start_short_local,
            "start_day_local": start_day_local,
            "start_date_local": start_date_local,
            "start_time_local": start_time_local,
            "start_time_local_24h": start_time_local_24h,
            "game_number_suffix": game_number_suffix,
            "broadcast": broadcast,
            "broadcast_line": broadcast_line,
            "venue": venue,
            "venue_line": venue_line,
            "winner": winner,
            "loser": loser,
            "score_line": score_line,
            "league": event.get("league_name") or league_label,
            "league_slug": _GAMETHUMBS_SLUG_ALIASES.get(event.get("league_slug"), event.get("league_slug") or ""),
            "gamethumbs_base": (gamethumbs_base or "").rstrip("/"),
            "phase": phase,
            "tournament_name": tournament_name,
            "round_name": round_name,
            "court": court,
            "court_line": court_line,
            "result": result,
            "result_line": result_line,
            "event_title": event_title,
            "feed_tag": feed_tag,
            "feed_line": feed_line,
        }

    @staticmethod
    def _stream_count_vars(ch):
        """Template variables describing how many streams `ch` has right now (Channel Name only):
        {stream_count} is the number; {stream_count_tag} is " (3)" and {stream_star} is " *",
        both EMPTY when the channel has just one stream, and both carry their own leading space,
        so "{away_team_pascal} @ {home_team_pascal}{stream_count_tag}" never leaves a trailing
        space. Read from the database each pass: a merged channel (see
        _merge_duplicate_channels) counts the streams that feature added. On any error the
        count is treated as 1, so a failure here can only ever hide the marker, never break
        the rename."""
        try:
            from apps.channels.models import ChannelStream
            n = ChannelStream.objects.filter(channel_id=ch.id).count()
        except Exception:
            n = 1
        n = max(int(n), 1)
        return {
            "stream_count": str(n),
            "stream_count_tag": f" ({n})" if n > 1 else "",
            "stream_star": " *" if n > 1 else "",
        }

    def _rehide_released_duplicates(self, settings, sport_groups, events, epg_source):
        """The merge pass runs after the past-date hide, and un-hides the duplicates it releases.
        Past-date hide only visits the account that is syncing, so a released duplicate whose
        game is already past (e.g. the postgame window just ended) would sit visible with its
        raw provider name until its own provider next synced. Re-run the past-date hide check on
        just those channels, right after the release. Channels still tied to a current game are
        left visible."""
        released = getattr(self, "_merge_released", None) or set()
        self._merge_released = set()
        if not released:
            return False
        from apps.channels.models import Channel
        hidden_ids, persisted = self._load_hidden_past_state(epg_source)
        merged_ids = _merged_dup_ids(epg_source)
        grace_hours = _past_grace_hours(settings)
        changed = False
        for group, sport in sport_groups:
            if not settings.get(f"sports_editor_{group.id}_hide_past"):
                continue
            for ch in Channel.objects.filter(auto_created=True, channel_group=group, id__in=released):
                try:
                    stale_when = self._stale_game_start(ch, sport, events) if events else None
                    no_game = bool(events) and self._no_scheduled_game(ch, sport, events)
                    if self._apply_past_date_hide(ch, False, True, hidden_ids, grace_hours, None,
                                                  stale_when=stale_when, merged_ids=merged_ids, no_game=no_game):
                        changed = True
                except Exception as exc:
                    LOGGER.warning(f"EPG & Sports Editor: past-date hide of released duplicate '{ch.name}' failed: {exc}")
        if changed or hidden_ids != persisted:
            self._save_hidden_past_state(epg_source, hidden_ids, persisted)
        return changed

    def _rename_after_merge(self, settings, sport_groups, events, epg_source):
        """The merge pass runs AFTER the per-channel rename, so a channel it just gave extra
        streams (or took them back from) was named with the old stream count. When any saved
        Channel Name template uses a stream-count variable, re-process just the channels the
        merge touched so the name, and the generated guide that carries the same name, show
        the current count. Does nothing otherwise, so existing setups never pay for it."""
        touched = getattr(self, "_merge_touched", None) or set()
        self._merge_touched = set()
        if not touched or not events:
            return
        uses = any(
            isinstance(v, str) and "{stream_" in v
            for k, v in (settings or {}).items()
            if str(k).startswith("sport_tpl_") and str(k).endswith("_channel_name")
        )
        if not uses:
            return
        from apps.channels.models import Channel
        for group, sport in sport_groups:
            for ch in Channel.objects.filter(auto_created=True, channel_group=group, id__in=touched):
                try:
                    self._process_sports_editor_channel(ch, sport, events, settings, epg_source)
                except Exception as exc:
                    LOGGER.warning(f"EPG & Sports Editor: re-naming merged channel '{ch.name}' failed: {exc}")

    @staticmethod
    def _render_sports_template(template_str, vars_dict):
        if not template_str:
            return ""
        class _SafeDict(dict):
            def __missing__(self, key):
                return ""
        try:
            return template_str.format_map(_SafeDict(vars_dict))
        except Exception as e:
            LOGGER.warning(f"EPG & Sports Editor: sport template render failed ({e}): {template_str!r}")
            return template_str

    def _sports_editor_epg_source(self):
        # source_type is deliberately "xmltv", not "dummy" — Dispatcharr's EPGGridAPIView
        # unconditionally generates its own on-the-fly placeholder programming (ignoring
        # any real ProgramData rows) for every channel whose assigned EPG source is
        # source_type="dummy", and the frontend hardcodes dummy sources' Status to "idle"
        # with no refresh button. "xmltv" with no url sidesteps both — Dispatcharr's own
        # refresh task just fails gracefully (status="error", no data loss) if a user ever
        # clicks Refresh on it, since we write ProgramData ourselves and never rely on
        # Dispatcharr's fetch/parse cycle for this source. Matches the same source_type
        # EDM's Sports Engine and Ticker use for their own generated EPG sources.
        from apps.epg.models import EPGSource
        source, created = EPGSource.objects.get_or_create(
            name=SPORTS_EPG_SOURCE_NAME,
            defaults={"source_type": "xmltv", "custom_properties": {"epg_and_sports_editor_sports": True}},
        )
        if not created and source.source_type != "xmltv":
            EPGSource.objects.filter(pk=source.pk).update(source_type="xmltv")
            source.source_type = "xmltv"
        return source

    @staticmethod
    def _mark_epg_source_success(epg_source, message):
        # Dispatcharr's core pre_save signal for EPGSource unconditionally forces
        # dummy-type sources' status back to "idle" with no message on every
        # instance.save() call ("Dummy EPGs should always be idle..." — apps/epg/
        # signals.py). A queryset-level .update() bypasses model signals entirely,
        # so it's the only way to make a dummy source's Status/Updated columns in
        # M3U & EPG Manager reflect that it actually ran and wrote real data.
        from django.utils import timezone
        from apps.epg.models import EPGSource
        EPGSource.objects.filter(pk=epg_source.pk).update(
            status="success", last_message=message, updated_at=timezone.now()
        )

    def _enabled_sport_template_groups(self, settings):
        """Return [(ChannelGroup, sport_slug), ...] for every group with the Sports
        Editor enabled AND a Sport Template (or Any Sport / Network Channel) selected."""
        from apps.channels.models import ChannelGroup
        result = []
        for group in ChannelGroup.objects.all().order_by("name"):
            if not settings.get(f"sports_editor_{group.id}_enabled"):
                continue
            sport = (settings.get(f"sports_editor_{group.id}_sport") or "").strip()
            if sport in _SPORT_TEMPLATES or sport == _ANY_SPORT_VALUE:
                result.append((group, sport))
        return result

    def _merge_duplicate_channels(self, settings, sport_groups, epg_source):
        """"Merge duplicate game channels from different providers" (opt-in per group, GH #35).

        Channels matched to the SAME game (same GAME_KEY_PROP_KEY on their generated EPG)
        are collapsed onto one primary channel: the other providers' streams are COPIED
        onto it as lower-priority backups, and the duplicate channels are only HIDDEN —
        never deleted and their streams never moved. That is deliberate: Dispatcharr's
        auto channel sync re-creates any stream that is no longer on a channel owned by its
        own M3U account (so deleting/moving would bring the duplicate straight back), but
        it leaves hidden channels alone and never strips extra streams from a channel.

        Each pass recomputes the full desired state from the database and reconciles the
        saved state (MERGED_DUPES_PROP_KEY) against it: duplicates that stop qualifying
        (game over, slot reused by the provider for another game, setting turned off) are
        un-hidden and the streams this feature copied are removed again. Channels from the
        same M3U account are never merged (a stream shared by two channels of one account
        would confuse that account's own sync), and a channel hidden by anything else is
        never touched. Returns True if anything changed."""
        from django.db import transaction
        from apps.epg.models import EPGSource, ProgramData
        from apps.channels.models import Channel, ChannelStream

        on_groups = [g for g, _ in sport_groups if settings.get(f"sports_editor_{g.id}_merge_dupes")]
        changed = False
        self._merge_released = set()
        with transaction.atomic():
            src = EPGSource.objects.select_for_update().get(pk=epg_source.pk)
            props = dict(src.custom_properties or {})
            old_state = props.get(MERGED_DUPES_PROP_KEY) or {}
            prev_dups = _merged_dup_ids(src)
            prev_primaries = set()
            for k in old_state:
                try:
                    prev_primaries.add(int(k))
                except (TypeError, ValueError):
                    pass

            desired = {}
            names = {}
            if on_groups:
                channels = list(Channel.objects.filter(auto_created=True, channel_group__in=on_groups))
                names = {c.id: c.name for c in channels}
                by_tvg = {f"epg-and-sports-editor-sports-{c.id}": c for c in channels}
                keys = {}
                # Only games whose generated guide still has an unfinished block qualify: once a
                # game's Pregame/Live/Postgame window has fully ended its duplicates are released
                # (Dispatcharr never cleans up hidden channels, so they would otherwise stay
                # merged and hidden forever).
                from datetime import datetime, timezone
                rows = ProgramData.objects.filter(
                    epg__tvg_id__in=list(by_tvg), custom_properties__has_key=GAME_KEY_PROP_KEY,
                    end_time__gt=datetime.now(timezone.utc),
                ).values_list("epg__tvg_id", "epg__name", "custom_properties")
                for tid, ename, cp in rows:
                    ch = by_tvg[tid]
                    # Only trust a key while the channel still has the name we wrote.
                    if ename == ch.name and ch.id not in keys:
                        keys[ch.id] = (cp or {}).get(GAME_KEY_PROP_KEY)

                by_key = {}
                for c in channels:
                    key = keys.get(c.id)
                    if not key:
                        continue
                    if c.hidden_from_output and c.id not in prev_dups:
                        continue            # hidden by the user/something else: leave it alone
                    by_key.setdefault(key, []).append(c)

                big = float("inf")
                for key, members in by_key.items():
                    if len(members) < 2:
                        continue
                    members.sort(key=lambda c: (
                        c.id in prev_dups, c.id not in prev_primaries,
                        c.channel_number if c.channel_number is not None else big, c.id,
                    ))
                    primary = members[0]
                    dups = [c for c in members[1:] if c.auto_created_by_id != primary.auto_created_by_id]
                    if not dups:
                        continue
                    old_copied = set((old_state.get(str(primary.id)) or {}).get("streams") or ())
                    own = set(
                        ChannelStream.objects.filter(channel_id=primary.id).values_list("stream_id", flat=True)
                    ) - old_copied
                    copied = []
                    for d in dups:
                        for sid in ChannelStream.objects.filter(channel_id=d.id).order_by("order").values_list(
                                "stream_id", flat=True):
                            if sid not in own and sid not in copied:
                                copied.append(sid)
                    desired[primary.id] = {"dups": [d.id for d in dups], "streams": copied}

            # 1) Release whatever no longer qualifies (before hiding, so a duplicate that
            #    moved to another primary is not un-hidden after being re-hidden).
            for pid_s, entry in old_state.items():
                try:
                    pid = int(pid_s)
                except (TypeError, ValueError):
                    continue
                new = desired.get(pid) or {}
                release = set(int(x) for x in (entry or {}).get("dups") or ()) - set(new.get("dups") or ())
                if release:
                    n = Channel.objects.filter(pk__in=release, hidden_from_output=True).update(hidden_from_output=False)
                    if n:
                        changed = True
                        self._merge_released |= release
                        LOGGER.info(f"EPG & Sports Editor: duplicate merge: un-hid {n} channel(s) previously merged into channel {pid}")
                stale = set(int(x) for x in (entry or {}).get("streams") or ()) - set(new.get("streams") or ())
                if stale:
                    n, _ = ChannelStream.objects.filter(channel_id=pid, stream_id__in=stale).delete()
                    if n:
                        changed = True
                        LOGGER.info(f"EPG & Sports Editor: duplicate merge: removed {n} added stream(s) from channel {pid}")

            # 2) Apply: copy streams onto each primary, then hide its duplicates.
            for pid, entry in desired.items():
                existing = list(ChannelStream.objects.filter(channel_id=pid).values_list("stream_id", "order"))
                have = {sid for sid, _ in existing}
                order = max([o for _, o in existing] or [-1]) + 1
                added = 0
                for sid in entry["streams"]:
                    if sid not in have:
                        ChannelStream.objects.create(channel_id=pid, stream_id=sid, order=order)
                        order += 1
                        added += 1
                n = Channel.objects.filter(pk__in=entry["dups"], hidden_from_output=False).update(hidden_from_output=True)
                if added or n:
                    changed = True
                    LOGGER.info(
                        f"EPG & Sports Editor: duplicate merge: channel {pid} '{names.get(pid, '')}' now has "
                        f"{added} added backup stream(s); hid {n} duplicate channel(s) {entry['dups']}"
                    )

            # Primaries whose stream count may have changed (merged now, or released now), so the
            # caller can refresh their names when a Channel Name template shows the count.
            self._merge_touched = set(desired) | set(prev_primaries)

            new_state = {str(pid): {"dups": sorted(e["dups"]), "streams": e["streams"]} for pid, e in desired.items()}
            if new_state != old_state:
                if new_state:
                    props[MERGED_DUPES_PROP_KEY] = new_state
                else:
                    props.pop(MERGED_DUPES_PROP_KEY, None)
                EPGSource.objects.filter(pk=src.pk).update(custom_properties=props)
                epg_source.custom_properties = props
        return changed

    def _raw_names_are_network_only(self, ch, strip_noise):
        """True when every provider stream name on `ch` has a network code but no 'Team @ Team'
        shape — i.e. the channel is a NETWORK feed (ESPN, ESPN2, 'NCAAF 06: ABC'), whatever it
        has since been renamed to. Such channels are never merged: two networks carrying the
        same game are different channels. On any error this answers True (treat as a network
        channel), so a failure here can only ever skip a merge, never merge channels wrongly."""
        try:
            names = list(ch.streams.values_list("name", flat=True))
            return bool(names) and all(
                self._extract_matchup_teams(n, strip_noise=strip_noise) is None and self._extract_network_code(n)
                for n in names
            )
        except Exception:
            return True

    def _release_merges_if_any(self, settings):
        """Called when a pass finds NO Sports Editor group enabled with a Sport Template. The
        normal merge pass never runs then (the callers return early), so merged duplicates
        would stay hidden with their added streams still on the primary and no UI path to
        undo it. Reconcile against an empty set of groups, which releases everything.
        Never creates the Sports Editor EPG source and does nothing if no merge is recorded."""
        try:
            from apps.epg.models import EPGSource
            src = EPGSource.objects.filter(name=SPORTS_EPG_SOURCE_NAME).first()
            if src is None or not (src.custom_properties or {}).get(MERGED_DUPES_PROP_KEY):
                return False
            return bool(self._merge_duplicate_channels(settings, [], src))
        except Exception as e:
            LOGGER.warning(f"EPG & Sports Editor: could not release merged duplicates: {e}")
            return False

    def _load_hidden_past_state(self, epg_source):
        """(working_set, persisted_snapshot). `working_set` is mutated by
        _apply_past_date_hide; `persisted_snapshot` is what the DB held at load time,
        so _save_hidden_past_state can write only this pass's additions/removals. Ids
        still in the pre-v0.5.15 cache key are folded into the working set so they get
        migrated into the DB on the next save."""
        from django.core.cache import cache
        persisted = set((epg_source.custom_properties or {}).get(HIDDEN_PAST_CHANNELS_PROP_KEY) or ())
        working = set(persisted)
        try:
            working |= set(cache.get(HIDDEN_PAST_CHANNELS_CACHE_KEY) or ())
        except Exception:
            pass
        return working, persisted

    def _save_hidden_past_state(self, epg_source, working, persisted):
        """Persist this pass's delta (not the whole set) under a row lock, so two
        passes running at once (several M3U refreshes finishing together, or a manual
        run) can't overwrite each other's additions. Drops ids of deleted channels."""
        from django.core.cache import cache
        from django.db import transaction
        from apps.epg.models import EPGSource
        from apps.channels.models import Channel

        added, removed = working - persisted, persisted - working
        with transaction.atomic():
            src = EPGSource.objects.select_for_update().get(pk=epg_source.pk)
            props = dict(src.custom_properties or {})
            current = set(props.get(HIDDEN_PAST_CHANNELS_PROP_KEY) or ())
            merged = (current | added) - removed
            if merged:
                merged = set(Channel.objects.filter(pk__in=merged).values_list("pk", flat=True))
            if merged != current:
                props[HIDDEN_PAST_CHANNELS_PROP_KEY] = sorted(merged)
                EPGSource.objects.filter(pk=src.pk).update(custom_properties=props)
                epg_source.custom_properties = props
        try:
            cache.delete(HIDDEN_PAST_CHANNELS_CACHE_KEY)
        except Exception:
            pass

    @staticmethod
    def _apply_past_date_hide(ch, matched, hide_setting_on, hidden_ids, grace_hours=PAST_CHANNEL_GRACE_HOURS,
                              provider_tz=None, stale_when=None, merged_ids=frozenset(), no_game=False):
        """"Hide auto-created channels with a past date in their name" — opt-in per
        group. `hidden_ids` is the persistent set of Channel ids THIS feature has
        hidden (see HIDDEN_PAST_CHANNELS_PROP_KEY); mutated in place. Never hides a
        channel that is already hidden, and un-hides a channel outside that set only in
        one case: it was just matched to a current game while the group's setting is on
        (v0.5.19, orphaned hides from before durable tracking). Returns True if
        `hidden_ids` changed, so the caller knows to persist it."""
        from datetime import datetime, timezone, timedelta
        from apps.channels.models import Channel

        if matched:
            # A real Sport Template match this run always means "currently relevant"
            # — un-hide unconditionally if we were the one holding it hidden.
            if ch.id in hidden_ids:
                if ch.hidden_from_output:
                    Channel.objects.filter(pk=ch.pk).update(hidden_from_output=False)
                    LOGGER.info(f"EPG & Sports Editor: un-hid channel {ch.id} '{ch.name}' (past-date hide: now matches a current game)")
                hidden_ids.discard(ch.id)
                return True
            if hide_setting_on and ch.hidden_from_output and ch.id not in merged_ids:
                # Hidden, but not by us as far as our records go: typically a channel hidden
                # under an old game's name before hides were tracked durably (<= v0.5.14),
                # whose provider slot was later reused for a live game (Dispatcharr's auto
                # sync renames the existing row and keeps the hidden flag). It has just been
                # matched to a current game, so showing it is the intent of this feature.
                Channel.objects.filter(pk=ch.pk).update(hidden_from_output=False)
                ch.hidden_from_output = False
                LOGGER.info(
                    f"EPG & Sports Editor: un-hid channel {ch.id} '{ch.name}' (it was hidden by something "
                    f"other than this plugin's tracking, but it now matches a current game)"
                )
            return False

        if not hide_setting_on:
            # Setting turned off (or never on) -- release anything WE hid while it was on,
            # otherwise those channels stay hidden forever with no way to un-hide them.
            if ch.id in hidden_ids:
                if ch.hidden_from_output:
                    Channel.objects.filter(pk=ch.pk).update(hidden_from_output=False)
                    LOGGER.info(f"EPG & Sports Editor: un-hid channel {ch.id} '{ch.name}' (past-date hide setting is off for its group)")
                hidden_ids.discard(ch.id)
                return True
            return False

        # Exact kickoff this plugin stored when it matched the channel (zone-proof) beats
        # parsing a time out of free text; the name parse is only for raw provider names.
        when = _generated_game_start(ch) or _parse_embedded_datetime(ch.name, provider_tz) or stale_when
        now = datetime.now(timezone.utc)
        # With no date anywhere, "the schedule has no game for these teams" also counts.
        is_past = no_game if when is None else when < now - timedelta(hours=grace_hours)
        if is_past and _has_current_generated_epg(ch, now):
            # The name's date says "past", but this plugin's own Pregame/Live/Postgame
            # blocks for the channel haven't finished yet — the game is still current
            # as far as the guide is concerned. Trust that over a date parsed out of
            # free text (a provider timezone/format we misread must never hide a
            # channel that was just matched, renamed and given EPG).
            is_past = False

        if is_past:
            if ch.id in hidden_ids:
                return False       # already tracked, nothing to change
            if ch.hidden_from_output:
                # Already hidden for some other reason (most likely a user hid it
                # manually) -- never adopt it into our tracked set. We don't know WHY
                # it's hidden, and adopting it here would let us wrongly un-hide it
                # later on the user's behalf once it stops looking like a past event.
                return False
            Channel.objects.filter(pk=ch.pk).update(hidden_from_output=True)
            hidden_ids.add(ch.id)
            if when is None:
                reason = "no date in the name, and the schedule has no recent or upcoming game for these teams"
            else:
                reason = (f"game start {when:%Y-%m-%d %H:%M}Z (from the name, or the past schedule game it matches) "
                          f"is more than {grace_hours:g}h ago, no current game match")
            LOGGER.info(f"EPG & Sports Editor: hid channel {ch.id} '{ch.name}' (past-date hide: {reason})")
            return True

        if ch.id in hidden_ids:
            # We'd hidden it before; its name no longer parses as a past date (the
            # provider refreshed it to a new game) even though it still didn't match
            # this run — un-hide it, since we know WE were the one keeping it hidden.
            if ch.hidden_from_output:
                Channel.objects.filter(pk=ch.pk).update(hidden_from_output=False)
                LOGGER.info(f"EPG & Sports Editor: un-hid channel {ch.id} '{ch.name}' (past-date hide: name no longer parses as a past date)")
            hidden_ids.discard(ch.id)
            return True
        return False

    @staticmethod
    def _account_snapshot(account):
        """{id: (name, hidden, group_name)} for every channel this M3U account auto-created.
        Diagnostic only; diffed around a post-refresh pass for the per-account summary."""
        try:
            from apps.channels.models import Channel
            return {
                i: (n, bool(h), g or "")
                for i, n, h, g in Channel.objects.filter(auto_created=True, auto_created_by=account)
                .values_list("id", "name", "hidden_from_output", "channel_group__name")
            }
        except Exception:
            return None

    def _log_account_summary(self, account, before, renamed, matched):
        """One line per refreshed account saying what its refresh and our pass did, plus
        the channels created since the last pass with their creation time and hidden flag.
        Never raises: this is logging only."""
        try:
            from apps.channels.models import Channel
            from datetime import datetime, timedelta, timezone
            if before is None:
                return
            after = self._account_snapshot(account)
            if after is None:
                return
            try:
                hidden_ids, _ = self._load_hidden_past_state(self._sports_editor_epg_source())
            except Exception:
                hidden_ids = set()
            newly_hidden = [i for i, v in after.items() if v[1] and not before.get(i, (None, False))[1]]
            newly_shown = [i for i, v in before.items() if v[1] and i in after and not after[i][1]]
            hidden_now = [i for i, v in after.items() if v[1]]
            ours = [i for i in hidden_now if i in hidden_ids]
            recent = datetime.now(timezone.utc) - timedelta(minutes=30)
            created = list(
                Channel.objects.filter(auto_created=True, auto_created_by=account, created_at__gte=recent)
                .values_list("id", "name", "hidden_from_output", "created_at")
            )
            gone = [i for i in before if i not in after]
            LOGGER.info(
                f"EPG & Sports Editor: ACCOUNT SUMMARY '{account.name}' (id {account.id}): "
                f"auto-created channels={len(after)}, created in last 30 min={len(created)}, "
                f"removed during pass={len(gone)}, renamed={renamed}, matched={matched}, "
                f"hidden now={len(hidden_now)} (by past-date hide={len(ours)}, not ours={len(hidden_now) - len(ours)}), "
                f"newly hidden this pass={len(newly_hidden)}, newly un-hidden={len(newly_shown)}"
            )
            for i, n, h, c in created[:20]:
                LOGGER.info(
                    f"EPG & Sports Editor: ACCOUNT SUMMARY '{account.name}':   new channel {i} '{n}' "
                    f"created {c:%Y-%m-%d %H:%M:%S}Z, {'HIDDEN' if h else 'visible'}"
                )
            for i in newly_hidden[:20]:
                LOGGER.info(
                    f"EPG & Sports Editor: ACCOUNT SUMMARY '{account.name}':   hidden this pass {i} '{after[i][0]}' "
                    f"({'by past-date hide' if i in hidden_ids else 'NOT by plugin past-date hide'})"
                )
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: account summary failed: {e}")

    @staticmethod
    def _hidden_channel_snapshot(group_id, **extra_filters):
        """{id: name} of the group's channels currently hidden_from_output=True.
        Diagnostic only: diffed around a Sports Editor pass to show whether
        channels got hidden (or un-hidden) during it, and by whom."""
        from apps.channels.models import Channel
        return dict(
            Channel.objects.filter(channel_group_id=group_id, hidden_from_output=True, **extra_filters)
            .values_list("id", "name")
        )

    @staticmethod
    def _log_hidden_diff(group, hide_setting_on, before, after, hidden_ids, source, merged_ids=frozenset()):
        """Log hidden_from_output changes across one group's pass. A channel that
        became hidden without this plugin's past-date feature doing it (setting off,
        or not in our tracked set) points at something outside the plugin."""
        newly_hidden = {i: n for i, n in after.items() if i not in before}
        newly_shown = {i: n for i, n in before.items() if i not in after}
        LOGGER.info(
            f"EPG & Sports Editor: [{source}] hide-state '{group.name}' (id {group.id}): "
            f"past-date hide setting={'ON' if hide_setting_on else 'OFF'}, "
            f"hidden before={len(before)}, after={len(after)}, "
            f"newly hidden={len(newly_hidden)}, newly un-hidden={len(newly_shown)}, "
            f"tracked-as-ours={len(hidden_ids)}"
        )
        for i, n in list(newly_hidden.items())[:20]:
            LOGGER.info(
                f"EPG & Sports Editor: [{source}]   hidden during pass: {i} '{n}' "
                f"({'by past-date hide' if (hide_setting_on and i in hidden_ids) else 'by duplicate merge' if i in merged_ids else 'NOT by plugin past-date hide'})"
            )

    STALE_LOOKBACK_DAYS = 14

    def _stale_game_start(self, ch, sport_slug, events):
        """UTC start of the PAST game a channel's team names point at, or None. For channels
        that matched no current game and whose name carries no date (a provider's
        "NFL 03: Texans @ Browns 1:00 PM"): once the game has aged out of the live matching
        window nothing else says the channel is stale, so the past-date hide could never
        fire. The schedule feed keeps about two weeks of finished games, so look back there
        for the same two teams. Only called for unmatched channels, so no current or upcoming
        game exists for these teams — a past hit means the channel is showing an old game."""
        from datetime import datetime, timezone
        if sport_slug == _ANY_SPORT_VALUE or _SPORT_MATCH_MODE.get(sport_slug, "matchup") != "matchup":
            return None
        try:
            matchup = self._extract_matchup_teams(ch.name, strip_noise=sport_slug in _NOISE_STRIP_SPORTS)
            if not matchup:
                return None
            score_fn = self._person_name_score if sport_slug in _PERSON_VS_PERSON_SPORTS else None
            event = self._find_sdp_event(matchup[0], matchup[1], sport_slug, events, score_fn=score_fn,
                                         back_hours=self.STALE_LOOKBACK_DAYS * 24, forward_days=0)
            if not event:
                return None
            return datetime.fromisoformat(event["start_time_utc"].replace("Z", "+00:00")).astimezone(timezone.utc)
        except Exception:
            return None

    NO_GAME_LOOKAHEAD_DAYS = 14

    def _no_scheduled_game(self, ch, sport_slug, events):
        """True when both of a channel's team names are recognised in the league's schedule
        but the two have no game from STALE_LOOKBACK_DAYS ago to NO_GAME_LOOKAHEAD_DAYS
        ahead. Covers a dateless name left over from a game too old for _stale_game_start to
        find. Deliberately conservative: an unrecognised name, or a league with nothing
        upcoming in the feed (off-season, or a stale feed), is never treated as "no game"."""
        from datetime import datetime, timezone
        if sport_slug == _ANY_SPORT_VALUE or _SPORT_MATCH_MODE.get(sport_slug, "matchup") != "matchup":
            return False
        try:
            matchup = self._extract_matchup_teams(ch.name, strip_noise=sport_slug in _NOISE_STRIP_SPORTS)
            if not matchup:
                return False
            score_fn = self._person_name_score if sport_slug in _PERSON_VS_PERSON_SPORTS else self._team_match_score
            if self._find_sdp_event(matchup[0], matchup[1], sport_slug, events, score_fn=score_fn,
                                    back_hours=self.STALE_LOOKBACK_DAYS * 24,
                                    forward_days=self.NO_GAME_LOOKAHEAD_DAYS):
                return False
            now = datetime.now(timezone.utc)
            pool = _SPORT_SLUG_POOL.get(sport_slug, (sport_slug,))
            unrecognised = list(matchup)
            upcoming = False
            for ev in events:
                if ev.get("league_slug") not in pool or not ev.get("start_time_utc"):
                    continue
                if datetime.fromisoformat(ev["start_time_utc"].replace("Z", "+00:00")) > now:
                    upcoming = True
                teams = [(ev.get(f"{side}_team_name"), ev.get(f"{side}_team_abbr"), ev.get(f"{side}_team_short_name"))
                         for side in ("away", "home")]
                unrecognised = [t for t in unrecognised if not any(score_fn(t, *team) >= 0.85 for team in teams)]
            return upcoming and not unrecognised
        except Exception:
            return False

    def _process_sports_editor_channel(self, ch, sport_slug, events, settings, epg_source):
        """Try to match `ch` (already renamed by regex rules, if any) to a live SDP
        event for `sport_slug`. On a match: rename the channel via the sport's
        Channel Name template, assign its Logo URL, and (re)generate Pregame/Live/
        Postgame ProgramData blocks around the real game time. Returns True if matched."""
        from apps.epg.models import EPGData, ProgramData
        from apps.channels.models import Logo
        from datetime import datetime, timedelta, timezone

        mode = _SPORT_MATCH_MODE.get(sport_slug, "matchup")
        strip_noise = sport_slug in _NOISE_STRIP_SPORTS
        # Captured from the raw name before any noise-stripping removes it —
        # see _extract_feed_tag / _TRAILING_FEED_DATETIME_RE.
        feed_tag = self._extract_feed_tag(ch.name) if strip_noise else ""

        event = None
        # True when the match came from the channel's NETWORK rather than its two teams: ESPN
        # and ESPN2 carrying the same game are different channels, so a network match must
        # never be merged with another provider's (see _event_merge_key use below).
        by_network = False
        if sport_slug == _ANY_SPORT_VALUE:
            # "Any Sport" groups are for channels that are just a network (a bare
            # "ESPN2" or "ABC"), not tied to one league — see _find_sdp_event_by_network.
            network_code = self._extract_network_code(ch.name)
            if network_code:
                event = self._find_sdp_event_by_network(network_code, sport_slug, events)
                by_network = True
        elif mode == "single_title":
            title_text = self._strip_provider_noise(ch.name)
            if not title_text:
                return False
            event = self._find_sdp_event_single_title(title_text, sport_slug, events)
        else:
            matchup = self._extract_matchup_teams(ch.name, strip_noise=strip_noise)
            if matchup:
                away_text, home_text = matchup
                # _person_name_score only kicks in its "Last, First" flip when a comma
                # is actually present, so it's a strict superset of _team_match_score —
                # safe default for every person-vs-person (rather than team-vs-team)
                # sport, not just tennis.
                score_fn = self._person_name_score if sport_slug in _PERSON_VS_PERSON_SPORTS else None
                event = self._find_sdp_event(away_text, home_text, sport_slug, events, score_fn=score_fn)
            else:
                # No "Team @ Team" shape at all (e.g. "NCAAF 06: ABC") — likely a
                # provider's numbered network-affiliate channel rather than a per-game
                # one. Try matching it by network instead, still scoped to this
                # group's league.
                network_code = self._extract_network_code(ch.name)
                if network_code:
                    event = self._find_sdp_event_by_network(network_code, sport_slug, events)
                    by_network = True
        if not event:
            return False

        # A Network Channel match can land on any league (an "Any Sport" group has no
        # fixed one, and even a league-scoped group's network match could technically
        # span the pooled slugs in _SPORT_SLUG_POOL) — use the MATCHED event's own
        # league for templates/duration/label from here on, not the group's setting.
        template_slug = sport_slug
        if sport_slug == _ANY_SPORT_VALUE:
            template_slug = event.get("league_slug")
            template_slug = _EVENT_SLUG_TEMPLATE.get(template_slug, template_slug)
        if template_slug not in _SPORT_TEMPLATES:
            # Matched to a league SDP added after this plugin's _SPORT_TEMPLATES list
            # (or one with no scoreboard slug at all) — nothing to render it with.
            return False

        start = datetime.fromisoformat(event["start_time_utc"].replace("Z", "+00:00"))

        # If the channel's own raw name states a specific date/time (most provider
        # formats do: "SEP 25 - 7:30 PM ET", "Sep 26 7:00 PM", etc.), and the matched
        # event's date disagrees with it by more than a day and a half, reject the
        # match outright rather than trust it. This catches a real, reported failure
        # mode: a channel whose own named game has aged out of the 20h-back/14-day-
        # forward matching window (it's stale — never got reprocessed while that game
        # was still current) has no correct candidate left, but the SAME two teams
        # often play again later in the window/season — that unrelated future
        # rematch then wins by default, silently renaming the channel to the wrong
        # date's game. A generous 36h tolerance easily covers _parse_embedded_
        # datetime's own DST/timezone approximation; every real mismatch reported
        # so far has been multiple days off, not hours.
        embedded_dt = _parse_embedded_datetime(ch.name)
        if embedded_dt is not None and abs((start - embedded_dt).total_seconds()) > 36 * 3600:
            return False

        # A game whose entire Pregame/Live/Postgame window has already elapsed is
        # useless to match — it would rename the channel and write EPG blocks that
        # are already 100% in the past by the time anyone looks at the guide. Treat
        # it as no match so the group's Rename Rules fallback (or no-op) applies instead.
        duration_hours = _LEAGUE_DURATION_HOURS.get(template_slug, 3.0)
        est_end = start + timedelta(hours=duration_hours)
        # Pregame defaults to "all day" (from midnight on game day) rather than just an
        # hour before — a channel dedicated to one game should show as "pregame" all
        # day, not sit on generic/no-data content until an hour prior. Configurable via
        # the "Pregame Window" setting (see _pregame_start).
        pre_start = _pregame_start(start, settings)
        post_end = est_end + timedelta(hours=_postgame_hours(settings))
        if post_end < datetime.now(timezone.utc):
            return False

        gamethumbs_base = settings.get("sports_editor_gamethumbs_url") or "https://game-thumbs.tickarr.com"
        display_tz = settings.get("sports_editor_display_tz") or ""
        league_label = _SPORT_TEMPLATES.get(template_slug, template_slug)
        defaults = self._sport_default_templates(template_slug)
        vars_base = self._build_sdp_template_vars(
            event, gamethumbs_base, league_label, "pregame", feed_tag=feed_tag, display_tz=display_tz
        )
        # Channel Name only: how many streams this channel has right now (own + any added by
        # the duplicate-merge feature). See _stream_count_vars.
        vars_base.update(self._stream_count_vars(ch))

        channel_name_tpl = settings.get(f"sport_tpl_{template_slug}_channel_name") or defaults["channel_name"]
        new_name = self._render_sports_template(channel_name_tpl, vars_base)
        if new_name and new_name != ch.name:
            ch.name = new_name
            ch.save(update_fields=["name"])

        # Computed here (rather than down by the Logo assignment below) so the same
        # matchup image can also go on each generated ProgramData row as a program-
        # level <icon> — Dispatcharr already exports custom_properties["icon"] as an
        # XMLTV <icon> on the <programme> element (apps/output/epg.py), so clients
        # like Jellyfin/Plex that prefer programme-level artwork over the channel
        # logo show the matchup image instead of generic placeholder art.
        logo_url_tpl = settings.get(f"sport_tpl_{template_slug}_logo_url") or defaults["logo_url"]
        logo_url = self._render_sports_template(logo_url_tpl, vars_base)
        # Optional programme artwork per image slot (blank = off): Poster replaces the Logo URL
        # as the programme <icon> (Primary); Thumb and Backdrop are exported by Dispatcharr from
        # custom_properties["images"] as <image type="still"> / <image type="backdrop">.
        artwork = {
            key: self._render_sports_template(
                settings.get(f"sport_tpl_{template_slug}_{key}") or defaults.get(key, ""), vars_base
            )
            for key in ("poster_url", "thumb_url", "backdrop_url")
        }
        program_icon = artwork["poster_url"] or logo_url
        program_images = [
            img for img in (
                {"type": "still", "orient": "L", "url": artwork["thumb_url"]},
                {"type": "backdrop", "orient": "L", "url": artwork["backdrop_url"]},
            ) if img["url"]
        ]

        if not by_network:
            # The first pass renames a network channel ("NCAAF 06: ABC") to the game name, so on
            # every later pass it looks like a team-matched channel. Its provider's raw stream
            # name still tells the truth: no team matchup, only a network.
            by_network = self._raw_names_are_network_only(ch, strip_noise)
        game_key = None if by_network else _event_merge_key(event, feed_tag)

        tvg_id = f"epg-and-sports-editor-sports-{ch.id}"
        epg_entry, _ = EPGData.objects.get_or_create(
            tvg_id=tvg_id, epg_source=epg_source, defaults={"name": ch.name, "icon_url": ""},
        )
        if epg_entry.name != ch.name:
            epg_entry.name = ch.name
            epg_entry.save(update_fields=["name"])
        if ch.epg_data_id != epg_entry.id:
            _link_channel_epg(ch, epg_entry)

        # This EPGData is created and owned exclusively for this one channel (tvg_id
        # is keyed off the channel's own id), so it's always safe to wipe and rebuild
        # its whole timeline each run — otherwise a channel that gets re-matched to a
        # different game than a previous run leaves orphaned stale blocks behind.
        ProgramData.objects.filter(epg=epg_entry).delete()

        batch = []
        for b_start, b_end, title_key, desc_key, phase in [
            (pre_start, start, "pre_title", "pre_desc", "pregame"),
            (start, est_end, "live_title", "live_desc", "live"),
            (est_end, post_end, "post_title", "post_desc", "postgame"),
        ]:
            if b_end <= b_start:
                continue        # e.g. Postgame Window set to 0 hours
            default_title, default_desc = defaults[title_key], defaults[desc_key]
            v = self._build_sdp_template_vars(
                event, gamethumbs_base, league_label, phase, feed_tag=feed_tag, display_tz=display_tz
            )
            title = self._render_sports_template(
                settings.get(f"sport_tpl_{template_slug}_{title_key}") or default_title, v
            )
            desc = self._render_sports_template(
                settings.get(f"sport_tpl_{template_slug}_{desc_key}") or default_desc, v
            )
            batch.append(ProgramData(
                epg=epg_entry, start_time=b_start, end_time=b_end,
                title=title or ch.name, sub_title=None, description=desc or None,
                tvg_id=tvg_id,
                # game_start_utc is the exact kickoff (from the schedule feed, always UTC), so a
                # later hide decision never has to re-parse the local time this plugin rendered
                # into the channel name (zone abbreviations like CET/JST/"+03" can't be read back).
                custom_properties={**({"icon": program_icon} if program_icon else {}),
                                   **({"images": program_images} if program_images else {}),
                                   GAME_START_PROP_KEY: start.isoformat(),
                                   **({GAME_KEY_PROP_KEY: game_key} if game_key else {})},
            ))
        ProgramData.objects.bulk_create(batch)

        # Logo is deliberately the LAST step, so nothing else in this pass can
        # override it, and it's written with a direct UPDATE (no full-model save,
        # no signals). Falls back to the sport's default template like every other
        # template: the automatic (signal) path reads raw PluginConfig.settings,
        # which lacks any field the user never saved, so a bare "" default left the
        # stream's own logo in place until the manual action (which receives
        # defaults-merged settings) ran.
        if logo_url:
            logo_obj, _ = Logo.objects.get_or_create(url=logo_url, defaults={"name": ch.name})
            if ch.logo_id != logo_obj.id:
                type(ch).objects.filter(pk=ch.pk).update(logo=logo_obj)
                ch.logo = logo_obj
        return True

    def _run_sports_editor_epg(self, m3u_account, settings):
        """Automatic path — runs right after _run_sports_editor_rename for the same
        M3U refresh, scoped to that account's newly auto-created channels."""
        from apps.channels.models import Channel

        sport_groups = self._enabled_sport_template_groups(settings)
        if not sport_groups:
            if self._release_merges_if_any(settings):
                _invalidate_epg_output_cache()
            return {"matched": 0, "scanned": 0}

        events = self._fetch_sdp_schedule(settings)
        if not events:
            return {"matched": 0, "scanned": 0}

        epg_source = self._sports_editor_epg_source()
        hidden_ids, hidden_persisted = self._load_hidden_past_state(epg_source)
        hidden_ids_changed = False
        merged_ids = _merged_dup_ids(epg_source)
        grace_hours = _past_grace_hours(settings)
        provider_tz = None
        matched = scanned = 0
        with transaction.atomic():
            for group, sport in sport_groups:
                hide_setting_on = bool(settings.get(f"sports_editor_{group.id}_hide_past"))
                channels = Channel.objects.filter(
                    auto_created=True, auto_created_by=m3u_account, channel_group=group,
                )
                hidden_before = self._hidden_channel_snapshot(group.id)
                self._log_untracked_hidden(group, hidden_ids, "auto", merged_ids)
                for ch in channels:
                    scanned += 1
                    try:
                        is_matched = self._process_sports_editor_channel(ch, sport, events, settings, epg_source)
                        if is_matched:
                            matched += 1
                        stale_when = None if is_matched or not hide_setting_on else self._stale_game_start(ch, sport, events)
                        no_game = bool(hide_setting_on and not is_matched) and self._no_scheduled_game(ch, sport, events)
                        if self._apply_past_date_hide(ch, is_matched, hide_setting_on, hidden_ids, grace_hours, provider_tz,
                                                      stale_when=stale_when, merged_ids=merged_ids,
                                                      no_game=no_game):
                            hidden_ids_changed = True
                    except Exception as e:
                        LOGGER.warning(f"EPG & Sports Editor: sports editor EPG match failed for '{ch.name}': {e}")
                self._log_hidden_diff(
                    group, hide_setting_on, hidden_before, self._hidden_channel_snapshot(group.id),
                    hidden_ids, "auto", merged_ids,
                )
            # Same transaction as the hide/un-hide UPDATEs above, so the ownership marker
            # and hidden_from_output can never disagree after a crash mid-pass.
            if hidden_ids_changed or hidden_ids != hidden_persisted:
                self._save_hidden_past_state(epg_source, hidden_ids, hidden_persisted)
            try:
                merged_changed = self._merge_duplicate_channels(settings, sport_groups, epg_source)
                if merged_changed:
                    self._rename_after_merge(settings, sport_groups, events, epg_source)
                    self._rehide_released_duplicates(settings, sport_groups, events, epg_source)
            except Exception as e:
                merged_changed = False
                LOGGER.warning(f"EPG & Sports Editor: duplicate-channel merge failed: {e}")
        if matched or merged_changed:
            _invalidate_epg_output_cache()
        self._mark_epg_source_success(
            epg_source, f"Sports Editor: {matched} channel(s) matched, {scanned} scanned"
        )
        return {"matched": matched, "scanned": scanned}

    def _action_sports_editor_epg_now(self, settings, logger):
        """Manual path — scans every enabled+sport-selected group's auto-created
        channels right now, without waiting for the next M3U refresh."""
        from apps.channels.models import Channel

        sport_groups = self._enabled_sport_template_groups(settings)
        if not sport_groups:
            if self._release_merges_if_any(settings):
                _invalidate_epg_output_cache()
            return {
                "success": False,
                "message": (
                    "No channel groups have both the Sports Editor enabled and a Sport "
                    "Template selected. Configure a group's section in Settings → Sports Editor."
                ),
            }

        events = self._fetch_sdp_schedule(settings)
        if not events:
            return {
                "success": False,
                "message": (
                    "Could not fetch the sports schedule from sports-data-platform "
                    "(api.tickarr.com). Check network access from this container and try again."
                ),
            }

        epg_source = self._sports_editor_epg_source()
        hidden_ids, hidden_persisted = self._load_hidden_past_state(epg_source)
        hidden_ids_changed = False
        merged_ids = _merged_dup_ids(epg_source)
        grace_hours = _past_grace_hours(settings)
        provider_tz = None
        lines = []
        total_matched = total_scanned = total_hidden = 0
        with transaction.atomic():
            for group, sport in sport_groups:
                hide_setting_on = bool(settings.get(f"sports_editor_{group.id}_hide_past"))
                channels = list(Channel.objects.filter(auto_created=True, channel_group=group))
                hidden_before = self._hidden_channel_snapshot(group.id)
                self._log_untracked_hidden(group, hidden_ids, "manual", merged_ids)
                group_matched = group_hidden = 0
                examples = []
                for ch in channels:
                    old_name = ch.name
                    was_hidden_by_us = ch.id in hidden_ids
                    try:
                        is_matched = self._process_sports_editor_channel(ch, sport, events, settings, epg_source)
                        if is_matched:
                            group_matched += 1
                            if len(examples) < 5:
                                examples.append(f"  '{old_name}' -> '{ch.name}'")
                        stale_when = None if is_matched or not hide_setting_on else self._stale_game_start(ch, sport, events)
                        no_game = bool(hide_setting_on and not is_matched) and self._no_scheduled_game(ch, sport, events)
                        if self._apply_past_date_hide(ch, is_matched, hide_setting_on, hidden_ids, grace_hours, provider_tz,
                                                      stale_when=stale_when, merged_ids=merged_ids,
                                                      no_game=no_game):
                            hidden_ids_changed = True
                            if not was_hidden_by_us and ch.id in hidden_ids:
                                group_hidden += 1
                    except Exception as e:
                        LOGGER.warning(f"EPG & Sports Editor: sports editor EPG match failed for '{ch.name}': {e}")
                self._log_hidden_diff(
                    group, hide_setting_on, hidden_before, self._hidden_channel_snapshot(group.id),
                    hidden_ids, "manual", merged_ids,
                )
                total_scanned += len(channels)
                total_matched += group_matched
                total_hidden += group_hidden
                sport_label = _SPORT_TEMPLATES.get(sport) or (_ANY_SPORT_LABEL if sport == _ANY_SPORT_VALUE else sport)
                lines.append(
                    f"{group.name} ({sport_label}): "
                    f"scanned {len(channels)}, matched {group_matched}"
                    + (f", newly hidden {group_hidden}" if hide_setting_on else "")
                )
                lines.extend(examples)
            if hidden_ids_changed or hidden_ids != hidden_persisted:
                self._save_hidden_past_state(epg_source, hidden_ids, hidden_persisted)
            try:
                merged_changed = self._merge_duplicate_channels(settings, sport_groups, epg_source)
                if merged_changed:
                    self._rename_after_merge(settings, sport_groups, events, epg_source)
                    self._rehide_released_duplicates(settings, sport_groups, events, epg_source)
            except Exception as e:
                merged_changed = False
                LOGGER.warning(f"EPG & Sports Editor: duplicate-channel merge failed: {e}")
        if total_matched or merged_changed:
            _invalidate_epg_output_cache()
        self._mark_epg_source_success(
            epg_source, f"Sports Editor: {total_matched} channel(s) matched, {total_scanned} scanned"
        )
        lines.insert(
            0,
            f"Sports Editor EPG: {total_matched} channel(s) matched to live games across "
            f"{len(sport_groups)} group(s), {total_scanned} auto-created channel(s) scanned"
            + (f", {total_hidden} newly hidden (past date, no match)." if total_hidden else "."),
        )
        return {"success": True, "message": "\n".join(lines)}

    def _action_release_orphaned_hidden(self, settings, logger):
        """One-time cleanup for channels hidden by "Hide auto-created channels with a past
        date" in plugin versions before v0.5.15, whose ownership record lived in Redis and
        was lost on a Dispatcharr restart — leaving matched, EPG'd channels hidden with no
        way to un-hide them. Un-hides every hidden auto-created channel in a Sports-Editor
        group that carries THIS plugin's generated EPG and isn't tracked as hidden by the
        date feature. Manual because a user could have hidden such a channel on purpose."""
        from apps.channels.models import Channel

        sport_groups = self._enabled_sport_template_groups(settings)
        if not sport_groups:
            return {"success": True, "message": "No channel groups have the Sports Editor enabled with a Sport Template — nothing to release."}
        epg_source = self._sports_editor_epg_source()
        tracked, _persisted = self._load_hidden_past_state(epg_source)
        tracked |= _merged_dup_ids(epg_source)      # hidden on purpose by the duplicate-merge feature
        group_ids = [g.id for g, _ in sport_groups]
        orphans = list(
            Channel.objects.filter(
                auto_created=True, channel_group_id__in=group_ids, hidden_from_output=True,
                epg_data__tvg_id__startswith="epg-and-sports-editor-sports-",
            ).exclude(pk__in=tracked).order_by("channel_group_id", "channel_number")
        )
        if not orphans:
            return {"success": True, "message": "No orphaned hidden channels found."}
        Channel.objects.filter(pk__in=[c.pk for c in orphans]).update(hidden_from_output=False)
        for c in orphans:
            LOGGER.info(f"EPG & Sports Editor: released orphaned hidden channel {c.id} '{c.name}'")
        names = [f"  {c.name}" for c in orphans[:25]]
        more = [f"  …and {len(orphans) - 25} more"] if len(orphans) > 25 else []
        return {"success": True, "message": "\n".join(
            [f"Un-hid {len(orphans)} channel(s) the past-date hide feature had left hidden:"] + names + more
        )}

    def _get_source_field_rules(self, source_id, settings):
        return {
            "title": self._parse_rules(settings.get(f"src_{source_id}_title_rules", "")),
            "sub_title": self._parse_rules(settings.get(f"src_{source_id}_subtitle_rules", "")),
            "description": self._parse_rules(settings.get(f"src_{source_id}_description_rules", "")),
        }

    def _rule_summary_for_source(self, source_id, settings):
        lines = []
        for label, key in [
            ("Title", f"src_{source_id}_title_rules"),
            ("Sub-Title", f"src_{source_id}_subtitle_rules"),
            ("Description", f"src_{source_id}_description_rules"),
        ]:
            rules = self._parse_rules(settings.get(key, ""))
            if rules:
                descs = []
                for r in rules:
                    if r["type"] == "regex":
                        descs.append(f"regex({r['raw']!r} → {r['replacement']!r})")
                    elif r["type"] == "replace":
                        descs.append(f"replace({r['find']!r} → {r['replacement']!r})")
                    elif r["type"] == "swap_description":
                        descs.append(
                            f"swap_description({r['raw']!r}"
                            + (f", extract {r['raw_extract']!r}" if r.get("raw_extract") else ", first line")
                            + ")"
                        )
                    else:
                        descs.append(f"swap_subtitle({r['raw']!r})")
                lines.append(f"    {label}: " + ", ".join(descs))
        force_category = (settings.get(f"src_{source_id}_force_category", "") or "").strip()
        if force_category:
            lines.append(f"    Force Category: {force_category}")
        if settings.get(f"src_{source_id}_synth_episode_num", False):
            lines.append("    Synthesized Episode Numbers: on")
        return "\n".join(lines) if lines else "    (no rules configured)"

    # ── EPG helpers ───────────────────────────────────────────────────────

    def _get_enabled_sources(self, settings):
        """Return list of EPGSource instances that have been enabled in settings."""
        from apps.epg.models import EPGSource
        results = []
        for source in EPGSource.objects.exclude(name__startswith=VIRTUAL_PREFIX).order_by("name"):
            if settings.get(f"src_{source.id}_enabled", False):
                results.append(source)
        return results

    def _get_or_create_virtual(self, source):
        # source_type="xmltv" (not "dummy") — see _sports_editor_epg_source for why.
        from apps.epg.models import EPGSource
        virtual_name = f"{VIRTUAL_PREFIX}{source.name}"
        virtual, created = EPGSource.objects.get_or_create(
            name=virtual_name,
            defaults={
                "source_type": "xmltv",
                "custom_properties": {"epg_and_sports_editor_source_id": source.id},
            },
        )
        if not created:
            fields_to_update = {}
            props = dict(virtual.custom_properties or {})
            if props.get("epg_and_sports_editor_source_id") != source.id:
                props["epg_and_sports_editor_source_id"] = source.id
                fields_to_update["custom_properties"] = props
            if virtual.source_type != "xmltv":
                fields_to_update["source_type"] = "xmltv"
            if fields_to_update:
                EPGSource.objects.filter(pk=virtual.pk).update(**fields_to_update)
                for k, v in fields_to_update.items():
                    setattr(virtual, k, v)
        return virtual, created

    def _sync_epgdata(self, source, virtual):
        """Ensure virtual EPGSource has an EPGData entry for every entry in source."""
        from apps.epg.models import EPGData
        source_entries = list(EPGData.objects.filter(epg_source=source))
        existing = {e.tvg_id: e for e in EPGData.objects.filter(epg_source=virtual)}
        to_create = [
            EPGData(tvg_id=se.tvg_id, name=se.name, icon_url=se.icon_url, epg_source=virtual)
            for se in source_entries
            if se.tvg_id not in existing
        ]
        if to_create:
            EPGData.objects.bulk_create(to_create, ignore_conflicts=True)
        return {e.tvg_id: e for e in EPGData.objects.filter(epg_source=virtual)}

    # ── Keeping the SOURCE's own programs fresh ───────────────────────────
    # Dispatcharr only parses programs for EPGData that a channel is mapped to ON
    # THAT SOURCE. Once Setup moves every channel onto the virtual source, the main
    # source has nothing mapped: its refresh logs "No channels mapped", parses
    # nothing, still reports success, and its old ProgramData just sits there —
    # which this plugin then copies, unchanged, until it all ends (about a week
    # later) and the guide goes empty. So the plugin asks Dispatcharr to re-parse
    # those unmapped-but-still-needed entries itself (force=True parses an entry
    # whether or not a channel maps to it) before copying.
    REPARSE_IF_ENDS_WITHIN_HOURS = 12
    APPLY_WAIT_SECS = 35                  # stay under nginx's ~50s before answering the UI
    _reparse_in_flight = set()
    _reparse_lock = threading.Lock()      # one background re-parse at a time per process

    @staticmethod
    def _source_entries_needing_reparse(source, entries, only_if_stale):
        """ids of `entries` (EPGData of `source`) that Dispatcharr won't refresh on its
        own — no channel maps to them on `source` — and, if only_if_stale, whose
        programs end within REPARSE_IF_ENDS_WITHIN_HOURS (or don't exist)."""
        from django.db.models import Max
        from apps.channels.models import Channel
        from apps.epg.models import ProgramData
        from datetime import datetime, timedelta, timezone

        try:
            from apps.channels.managers import epg_ids_mapped_to_channels
            mapped = set(epg_ids_mapped_to_channels(epg_source=source))
        except ImportError:        # older Dispatcharr: no overrides, plain channel mapping
            mapped = set(Channel.objects.filter(epg_data__epg_source=source).values_list("epg_data_id", flat=True))
        ids = [e.id for e in entries if e.id not in mapped]
        if not ids or not only_if_stale:
            return ids
        horizon = datetime.now(timezone.utc) + timedelta(hours=Plugin.REPARSE_IF_ENDS_WITHIN_HOURS)
        latest = dict(
            ProgramData.objects.filter(epg_id__in=ids).values_list("epg_id").annotate(m=Max("end_time"))
        )
        return [i for i in ids if latest.get(i) is None or latest[i] < horizon]

    @staticmethod
    def _reparse_source_entries(epg_ids):
        """Run Dispatcharr's own per-entry program parse inline for each id. Returns
        how many it actually parsed (a source mid-refresh makes it defer instead)."""
        from apps.epg.tasks import parse_programs_for_tvg_id

        with Plugin._sd_treat_as_mapped(epg_ids):
            return Plugin._reparse_source_entries_inner(epg_ids, parse_programs_for_tvg_id)

    @staticmethod
    @contextlib.contextmanager
    def _sd_treat_as_mapped(epg_ids):
        """Schedules Direct only downloads guide data for stations whose EPG entry is
        mapped to a channel (apps.epg.sd_tasks calls epg_ids_mapped_to_channels). Once
        our virtual EPG owns the channels, the SD entries are unmapped, so the re-parse
        is skipped ("No channels mapped to this SD source") and the guide goes stale.
        While re-parsing, report our SD entries as mapped too. XMLTV entries unaffected."""
        try:
            from apps.epg.models import EPGData
            import apps.channels.managers as managers
            sd_ids = set(EPGData.objects.filter(
                id__in=list(epg_ids), epg_source__source_type="schedules_direct"
            ).values_list("id", flat=True))
            original = managers.epg_ids_mapped_to_channels
        except Exception:
            sd_ids, original, managers = set(), None, None
        if not sd_ids:
            yield
            return

        def patched(*args, **kwargs):
            return set(original(*args, **kwargs)) | sd_ids
        managers.epg_ids_mapped_to_channels = patched
        try:
            yield
        finally:
            managers.epg_ids_mapped_to_channels = original

    @staticmethod
    def _reparse_source_entries_inner(epg_ids, parse_programs_for_tvg_id):
        done = 0
        for eid in epg_ids:
            try:
                # .apply() runs the task eagerly and stores a raised exception on the
                # result instead of raising it, so failures have to be read off `res`.
                res = parse_programs_for_tvg_id.apply(args=[eid], kwargs={"force": True})
                if res.failed() and isinstance(res.result, TypeError):   # older Dispatcharr without the force kwarg
                    res = parse_programs_for_tvg_id.apply(args=[eid])
                if res.failed():
                    LOGGER.warning(f"EPG & Sports Editor: re-parse of EPG entry {eid} failed: {res.result}")
                elif res.result is None or (isinstance(res.result, str)
                                            and res.result.strip().lower().startswith("sd guide fetch complete")):
                    # XMLTV parses return None; Schedules Direct entries return
                    # "SD guide fetch complete" on success (issue #34)
                    done += 1
                elif res.result is not None:
                    # anything else is a skip reason
                    # ("Deferred", "Task already running", "EPG not found", ...)
                    LOGGER.warning(f"EPG & Sports Editor: re-parse of EPG entry {eid} did not run: {res.result}")
                else:
                    done += 1
            except Exception as e:
                LOGGER.warning(f"EPG & Sports Editor: re-parse of EPG entry {eid} failed: {e}")
        return done

    @staticmethod
    def _source_refresh_running(source_id):
        try:
            from core.utils import is_task_lock_held
            return bool(is_task_lock_held("refresh_epg_data", source_id))
        except Exception:
            return False

    def _reparse_and_retransform(self, source_id, epg_ids, wait_for_refresh):
        """Re-parse `epg_ids`, then redo the copy. When called from the post-refresh
        signal (still inside Dispatcharr's refresh task) it first waits for that
        refresh to release its lock — a parse started earlier would only defer."""
        import time
        from django.db import connection
        from apps.epg.models import EPGSource
        try:
            with self._reparse_lock:
                if wait_for_refresh:
                    deadline = time.time() + 900
                    while time.time() < deadline and self._source_refresh_running(source_id):
                        time.sleep(3)
                n = self._reparse_source_entries(epg_ids)
                cfg = _find_plugin_config(enabled_only=True)
                if not cfg:
                    return
                source = EPGSource.objects.get(pk=source_id)
                LOGGER.info(
                    f"EPG & Sports Editor: '{source.name}' — re-parsed {n}/{len(epg_ids)} EPG entries Dispatcharr "
                    "no longer refreshes on its own (their channels moved to the virtual EPG); re-copying"
                )
                self._do_transform_source(source, cfg.settings, _reparse="never")
        except Exception as e:
            LOGGER.error(f"EPG & Sports Editor: re-parse/re-transform failed for source {source_id}: {e}")
        finally:
            self._reparse_in_flight.discard(source_id)
            connection.close()      # this ran on our own thread — don't leak its DB connection

    # ── Dispatcharr's per-source parse counter ────────────────────────────
    # Dispatcharr defers a source's refresh ("per-channel program parses in progress")
    # while the Redis counter epg_source_tvg_parse_<id> is above zero. It is raised when a
    # per-entry parse starts and lowered in that parse's `finally`, with no expiry — so a
    # parse killed mid-run (worker recycled or restarted, request torn down) leaves it
    # raised and the source's refreshes defer until Redis is cleared. A counter is stale
    # when no parse holds a lock for any of the source's entries.
    PARSE_COUNTER_PATTERN = "epg_source_tvg_parse_*"

    @staticmethod
    def _heal_stuck_parse_counters(recheck_secs=5, waiting=None):
        """Delete parse counters nothing is working on. Returns [(source_id, value)] cleared.
        Raised counters that still have a live parse/refresh lock are appended to `waiting`
        if given — a killed parse's lock lingers up to ~5 min, so they may clear later."""
        import time
        try:
            from core.utils import RedisClient
            from apps.epg.models import EPGData
            client = RedisClient.get_client()
            if client is None:
                return []

            def stale_ids(busy_out=None):
                out = {}
                for key in client.scan_iter(match=Plugin.PARSE_COUNTER_PATTERN):
                    key = key.decode() if isinstance(key, bytes) else key
                    try:
                        sid = int(key.rsplit("_", 1)[1])
                        value = int(client.get(key) or 0)
                    except (ValueError, TypeError):
                        continue
                    if value <= 0:
                        continue
                    locks = [
                        f"task_lock_parse_epg_programs_{eid}"
                        for eid in EPGData.objects.filter(epg_source_id=sid).values_list("id", flat=True)
                    ]
                    busy = bool(client.exists(f"task_lock_refresh_epg_data_{sid}")) or any(
                        client.exists(*locks[i:i + 500]) for i in range(0, len(locks), 500)
                    )
                    if not busy:
                        out[sid] = (key, value)
                    elif busy_out is not None:
                        busy_out.append((sid, value))
                return out

            first = stale_ids(waiting)
            if not first:
                return []
            time.sleep(recheck_secs)        # a parse is between its counter raise and lock grab for ms only
            healed = []
            for sid, (key, value) in stale_ids().items():
                if sid in first:
                    client.delete(key)
                    healed.append((sid, value))
                    LOGGER.warning(
                        f"EPG & Sports Editor: cleared stuck parse counter for EPG source {sid} "
                        f"(was {value}, no parse running) — its refreshes can proceed again"
                    )
            return healed
        except Exception as e:
            LOGGER.warning(f"EPG & Sports Editor: could not check parse counters: {e}")
            return []

    def _action_clear_parse_counters(self, settings, logger):
        waiting = []
        healed = self._heal_stuck_parse_counters(waiting=waiting)
        if not healed and waiting:
            return {"success": True, "message": (
                f"{len(waiting)} source(s) have a raised parse counter, but a parse or refresh lock is still held, "
                "so it isn't safe to clear yet. If a parse was killed, its lock expires on its own within about "
                "5 minutes — run this again then (or just wait: it is also cleared automatically after the "
                "next refresh or Apply Rules)."
            )}
        if not healed:
            return {"success": True, "message": "No stuck parse counters found — nothing to clear."}
        from apps.epg.models import EPGSource
        names = dict(EPGSource.objects.filter(pk__in=[sid for sid, _ in healed]).values_list("pk", "name"))
        lines = [f"Cleared {len(healed)} stuck parse counter(s):"]
        lines += [f"  {names.get(sid, sid)} (was {value})" for sid, value in healed]
        lines.append("Deferred EPG refreshes retry every 15 seconds and will proceed on their own.")
        return {"success": True, "message": "\n".join(lines)}

    def _reassign_channels_to_virtual(self, source, settings):
        """Point channels still mapped to the ORIGINAL `source` (within the configured
        include/exclude groups) at its virtual EPG. Returns (reassigned, skipped).

        Setup does this once, but Dispatcharr's Auto Channel Sync re-resolves the EPG of
        every auto-synced channel on each M3U refresh by tvg_id across ALL sources, so
        channels can land back on the original source — where none of the rules apply.
        Channels the plugin gave its own Sports Editor / Fill EPG sit on those sources,
        not on `source`, so they are never touched."""
        if not settings.get("auto_reassign", True):
            return 0, 0
        qs = self._channel_qs(source, settings)
        if not qs.exists():
            return 0, 0
        virtual, _ = self._get_or_create_virtual(source)
        virtual_map = self._sync_epgdata(source, virtual)
        reassigned, skipped = 0, 0
        for ch in qs.select_related("epg_data"):
            ve = virtual_map.get(ch.epg_data.tvg_id if ch.epg_data else None)
            if ve:
                _link_channel_epg(ch, ve)
                reassigned += 1
            else:
                skipped += 1
        if reassigned:
            _invalidate_epg_output_cache()
        return reassigned, skipped

    def _reassign_all_enabled(self, settings, via):
        """Run _reassign_channels_to_virtual for every enabled source (after an M3U refresh)."""
        for source in self._get_enabled_sources(settings):
            try:
                n, skipped = self._reassign_channels_to_virtual(source, settings)
                if n or skipped:
                    LOGGER.info(
                        f"EPG & Sports Editor: moved {n} channel(s) back onto '{VIRTUAL_PREFIX}{source.name}' "
                        f"({skipped} skipped, no matching EPG entry) after {via}"
                    )
            except Exception as e:
                LOGGER.error(f"EPG & Sports Editor: re-assigning channels to '{source.name}' virtual EPG failed: {e}")

    def _channel_qs(self, source, settings):
        from apps.channels.models import Channel
        qs = Channel.objects.filter(epg_data__epg_source=source)
        include = _as_name_list(settings.get("include_groups"))
        exclude = _as_name_list(settings.get("exclude_groups"))
        if include:
            # A non-empty Include list that resolves to no real group must still match
            # nothing (not everything) — so test the RAW list, filter on the resolved one.
            qs = qs.filter(channel_group__name__in=_resolve_group_names(include))
        if exclude:
            qs = qs.exclude(channel_group__name__in=_resolve_group_names(exclude))
        return qs

    def _channel_tvg_id(self, channel_name):
        slug = re.sub(r'[^a-z0-9]+', '-', channel_name.lower()).strip('-')
        return f"epg-and-sports-editor-fill-{slug}"

    def _get_fill_channels(self, settings):
        """Return Channel objects eligible for fill EPG (in fill groups, no EPG or on a dummy source)."""
        from django.db.models import Q
        from apps.channels.models import Channel
        from apps.epg.models import EPGSource

        if not _as_name_list(settings.get('fill_groups')):
            return []
        fill_group_names = _resolve_group_names(settings.get('fill_groups'))

        # Include channels with no EPG, already on our fill, or on any (other) dummy
        # source (covers Dispatcharr's built-in dummy fill so we can replace it). Our
        # own Fill source is deliberately typed "xmltv" (see _action_fill_epg), so it's
        # named explicitly here rather than relying on source_type='dummy' to catch it.
        qs = Channel.objects.filter(channel_group__name__in=fill_group_names).filter(
            Q(epg_data__isnull=True)
            | Q(epg_data__epg_source__source_type='dummy')
            | Q(epg_data__epg_source__name=FILL_SOURCE_NAME)
        )

        skip = {n.strip().lower() for n in (settings.get('fill_skip_channels') or '').splitlines() if n.strip()}
        return [c for c in qs.select_related('channel_group') if c.name.lower() not in skip]

    def _generate_fill_blocks(self, epg_entry, title, description, block_hours, days_ahead):
        """Return list of unsaved ProgramData objects covering days_ahead days in block_hours slots."""
        from apps.epg.models import ProgramData
        from datetime import datetime, timedelta, timezone

        programs = []
        now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        end_dt = now + timedelta(days=days_ahead)
        delta = timedelta(hours=block_hours)
        current = now

        while current < end_dt:
            programs.append(ProgramData(
                epg=epg_entry,
                start_time=current,
                end_time=current + delta,
                title=title,
                sub_title=None,
                description=description or None,
                tvg_id=epg_entry.tvg_id,
                custom_properties={},
            ))
            current += delta

        return programs

    # ── Transform ─────────────────────────────────────────────────────────

    @staticmethod
    def _rewrite_sd_poster(custom_props, program_id, origin, warn_state):
        """Make a copied Schedules Direct programme's poster work on the virtual EPG.

        Dispatcharr's XMLTV output turns `sd_icon` into a poster link using the COPY's
        programme id, and its poster endpoint 404s unless the programme's source is
        `schedules_direct` — the virtual source is `xmltv`, so every such link is dead.
        Instead, point `icon` at the ORIGINAL programme's poster (which does work) and drop
        `sd_icon` from the copy. Mutates custom_props in place."""
        sd_icon = custom_props.get("sd_icon")
        if not sd_icon:
            return
        custom_props.pop("sd_icon", None)
        custom_props.pop("sd_icon_missing", None)
        if custom_props.get("icon"):
            return  # an explicit icon already wins in Dispatcharr's output
        if not origin:
            warn_state["missing_origin"] += 1
            return
        try:
            from apps.epg.utils import sd_poster_proxy_path
        except Exception:
            warn_state["no_helper"] = True
            return
        custom_props["icon"] = f"{origin}{sd_poster_proxy_path(program_id, sd_icon)}"

    def _do_transform_source(self, source, settings, _reparse="stale"):
        """Copy ProgramData from source into its virtual EPG, applying rules.
        Only processes channels actually mapped to user channels (pre- or post-setup).
        Returns the number of programs written.

        `_reparse` controls refreshing the SOURCE's own programs first (see "Keeping the
        SOURCE's own programs fresh"): "after_refresh" (the source was just refreshed —
        always re-parse entries Dispatcharr skipped), "stale" (manual runs — only when
        they're about to run out), "never" (the re-copy that follows a re-parse)."""
        from apps.epg.models import EPGData, EPGSource, ProgramData
        from apps.channels.models import Channel

        virtual, _ = self._get_or_create_virtual(source)
        virtual_map = self._sync_epgdata(source, virtual)
        field_rules = self._get_source_field_rules(source.id, settings)
        series_categories = [
            c.strip() for c in (settings.get(f"src_{source.id}_force_category", "") or "").split(",") if c.strip()
        ]
        synth_episode_num = bool(settings.get(f"src_{source.id}_synth_episode_num", False))
        poster_origin = (settings.get("sd_poster_base_url") or "").strip().rstrip("/")
        warn_state = {"missing_origin": 0, "no_helper": False}

        # Channels may be on the original source (pre-setup) or virtual (post-setup).
        # Checking both ensures we always find the right set regardless of state.
        assigned_tvg_ids = set(
            Channel.objects.filter(
                epg_data__epg_source__in=[source, virtual]
            ).values_list("epg_data__tvg_id", flat=True).distinct()
        )

        if assigned_tvg_ids:
            source_entries = EPGData.objects.filter(
                epg_source=source, tvg_id__in=assigned_tvg_ids
            )
        else:
            source_entries = EPGData.objects.filter(epg_source=source)

        if assigned_tvg_ids and _reparse != "never":
            self._heal_stuck_parse_counters()
            need = self._source_entries_needing_reparse(
                source, list(source_entries), only_if_stale=(_reparse != "after_refresh")
            )
            if need and source.id not in self._reparse_in_flight:
                # Never parse inline: a manual run is an HTTP request that nginx cuts off
                # after ~50s, and an interrupted parse leaves Dispatcharr's per-source
                # parse counter raised, which defers that source's refreshes. Copy what
                # exists now; a worker re-parses (waiting out any refresh in progress),
                # then re-copies.
                self._reparse_in_flight.add(source.id)
                import threading
                threading.Thread(
                    target=self._reparse_and_retransform, args=(source.id, need, True),
                    name=f"epg-sports-editor-reparse-{source.id}", daemon=True,
                ).start()

        # An entry whose source programs are gone (Dispatcharr's orphan cleanup drops
        # them for entries no channel maps to; a re-parse may not have landed yet) must
        # not blank its virtual copy: leave what's there until it ages out naturally.
        with_programs = set(
            ProgramData.objects.filter(epg__in=source_entries).values_list("epg_id", flat=True).distinct()
        )
        kept_virtual_ids = {
            virtual_map[se.tvg_id].id
            for se in source_entries
            if se.id not in with_programs and se.tvg_id in virtual_map
        }
        if kept_virtual_ids:
            LOGGER.warning(
                f"EPG & Sports Editor: '{source.name}' — {len(kept_virtual_ids)} EPG entries have no programs "
                "in the source right now; keeping their existing virtual EPG programs"
            )

        total = 0
        with transaction.atomic():
            ProgramData.objects.filter(epg__epg_source=virtual).exclude(epg_id__in=kept_virtual_ids).delete()
            batch = []
            for se in source_entries.iterator(chunk_size=200):
                ve = virtual_map.get(se.tvg_id)
                if not ve:
                    continue
                for prog in ProgramData.objects.filter(epg=se).iterator(chunk_size=500):
                    custom_props = dict(prog.custom_properties or {})
                    self._rewrite_sd_poster(custom_props, prog.id, poster_origin, warn_state)
                    if series_categories:
                        existing_cats = custom_props.get("categories") or []
                        custom_props["categories"] = list(dict.fromkeys([*existing_cats, *series_categories]))
                    if synth_episode_num:
                        custom_props["season"] = prog.start_time.year
                        custom_props["episode"] = prog.start_time.timetuple().tm_yday

                    # swap_subtitle / swap_description run before the normal per-field
                    # rules below, so those still get a chance to clean up the moved
                    # values (see _apply_cross_field_rules for when each one fires).
                    title_src, subtitle_src, desc_src, _ = self._apply_cross_field_rules(
                        prog.title, prog.sub_title, prog.description, field_rules["title"]
                    )

                    batch.append(ProgramData(
                        epg=ve,
                        start_time=prog.start_time,
                        end_time=prog.end_time,
                        title=self._apply_rules(title_src, field_rules["title"]) or title_src,
                        sub_title=(
                            self._apply_rules(subtitle_src, field_rules["sub_title"])
                            if subtitle_src is not None else None
                        ),
                        description=(
                            self._apply_rules(desc_src, field_rules["description"])
                            if desc_src is not None else None
                        ),
                        tvg_id=prog.tvg_id,
                        custom_properties=custom_props,
                    ))
                    if len(batch) >= 1000:
                        ProgramData.objects.bulk_create(batch)
                        total += len(batch)
                        batch = []
            if batch:
                ProgramData.objects.bulk_create(batch)
                total += len(batch)

        if warn_state["missing_origin"]:
            LOGGER.warning(
                f"EPG & Sports Editor: '{source.name}' — {warn_state['missing_origin']:,} Schedules Direct "
                "programs have posters but no poster was linked: set 'Dispatcharr Base URL (Schedules "
                "Direct posters)' in the plugin settings to enable them."
            )
        if warn_state["no_helper"]:
            LOGGER.warning(
                f"EPG & Sports Editor: '{source.name}' — this Dispatcharr has no Schedules Direct poster "
                "proxy; Schedules Direct posters were skipped."
            )

        _invalidate_epg_output_cache()
        # Visible proof in Dispatcharr's EPG Sources list that the copy ran (and when) —
        # a queryset update, so it fires no signals.
        try:
            from django.utils import timezone as _tz
            EPGSource.objects.filter(pk=virtual.pk).update(
                status="success", updated_at=_tz.now(),
                last_message=f"Copied {total:,} programs from '{source.name}' at {_tz.now():%Y-%m-%d %H:%M} UTC",
            )
        except Exception as e:
            LOGGER.debug(f"EPG & Sports Editor: could not stamp virtual source status: {e}")
        n_channels = len(assigned_tvg_ids) if assigned_tvg_ids else "all"
        LOGGER.info(
            f"EPG & Sports Editor: '{source.name}' — {total} programs written "
            f"({n_channels} channel(s) scoped)"
        )
        return total

    # ── Action dispatch ───────────────────────────────────────────────────

    def run(self, action, params, context):
        settings = context.get("settings", {})
        logger = context.get("logger", LOGGER)
        # Dispatcharr 0.34+: actions flagged "async" in plugin.json run on the task queue
        # (no HTTP timeout) and can report progress. Older hosts supply neither.
        progress = context.get("report_progress") or (lambda *a, **k: None)
        background = bool(((context.get("actions") or {}).get(action) or {}).get("async"))
        handlers = {
            "setup":                  lambda st, lg: self._action_setup(st, lg, progress),
            "apply_now":              lambda st, lg: self._action_apply_now(st, lg, progress, background),
            "sample":                 self._action_sample,
            "preview":                self._action_preview,
            "status":                 self._action_status,
            "teardown":               lambda st, lg: self._action_teardown(st, lg, progress),
            "test_rule":              self._action_test_rule,
            "scan":                   self._action_scan,
            "fill_epg":               self._action_fill_epg,
            "sports_editor_rename_now": self._action_sports_editor_rename_now,
            "sports_editor_epg_now":  self._action_sports_editor_epg_now,
            "release_orphaned_hidden": self._action_release_orphaned_hidden,
            "refresh_settings":       self._action_refresh_settings,
            "clear_parse_counters":   self._action_clear_parse_counters,
            "on_epg_refresh":         lambda st, lg: self._action_on_epg_refresh(st, lg, params),
            "on_m3u_refresh":         lambda st, lg: self._action_on_m3u_refresh(st, lg, params),
        }
        handler = handlers.get(action)
        if not handler:
            return {"success": False, "message": f"Unknown action: {action}"}
        try:
            result = handler(settings, logger)
            if action == "refresh_settings" and isinstance(result, dict) and result.get("success"):
                # Settings pickers (EPG sources, channel groups) are a snapshot taken when the
                # plugin loads; ask Dispatcharr 0.34+ to reload just this plugin so they
                # reflect the current sources/groups. Older hosts ignore the directive.
                result["_dispatcharr"] = {"refresh": "plugin"}
            return result
        except Exception as e:
            LOGGER.exception(f"EPG & Sports Editor: action '{action}' raised an exception")
            return {"success": False, "message": f"Error: {e}"}

    # ── Actions ───────────────────────────────────────────────────────────

    def _action_setup(self, settings, logger, progress=None):
        progress = progress or (lambda *a, **k: None)
        enabled = self._get_enabled_sources(settings)
        if not enabled:
            return {"success": False, "message": "No sources enabled. Toggle at least one source on and try again."}

        lines = []
        for i, source in enumerate(enabled):
            progress(int(100 * i / len(enabled)), f"Setting up '{source.name}' ({i + 1}/{len(enabled)})")
            virtual, created = self._get_or_create_virtual(source)
            virtual_map = self._sync_epgdata(source, virtual)
            total = self._do_transform_source(source, settings)

            lines.append(f"── {source.name} ──")
            lines.append(f"  Virtual EPG : '{virtual.name}' ({'created' if created else 'already exists'})")
            lines.append(f"  Programs    : {total:,} transformed and written")

            if settings.get("auto_reassign", True):
                reassigned, skipped = self._reassign_channels_to_virtual(source, settings)
                lines.append(f"  Channels    : {reassigned} reassigned ({skipped} skipped)")
            lines.append("")

        lines.append("Auto-sync active — transforms run automatically after every EPG refresh.")
        progress(100, "Setup complete")
        return {"success": True, "message": "\n".join(lines)}

    def _action_apply_now(self, settings, logger, progress=None, background=False):
        progress = progress or (lambda *a, **k: None)
        enabled = self._get_enabled_sources(settings)
        if not enabled:
            return {"success": False, "message": "No sources enabled."}
        if background:
            # Running as a Dispatcharr 0.34+ async task: no HTTP timeout to race, so do the
            # work inline with progress (the thread/handoff below is for hosts without it).
            lines = ["Transform complete:\n"]
            for i, source in enumerate(enabled):
                progress(int(100 * i / len(enabled)), f"Transforming '{source.name}' ({i + 1}/{len(enabled)})")
                total = self._do_transform_source(source, settings)
                lines.append(f"  {source.name}: {total:,} programs written")
            progress(100, "Apply Rules complete")
            return {"success": True, "message": "\n".join(lines)}
        # This is an HTTP request and nginx cuts it off at ~50s (a 504 in the UI) however
        # long the work takes, so do it on a worker and report back only if it finishes in
        # time; otherwise it carries on and the result goes to the log.
        lines = ["Transform complete:\n"]
        failure = []

        def work():
            from django.db import connection
            try:
                for source in enabled:
                    total = self._do_transform_source(source, settings)
                    lines.append(f"  {source.name}: {total:,} programs written")
            except Exception as e:
                failure.append(e)
                LOGGER.exception("EPG & Sports Editor: Apply Rules failed")
            finally:
                connection.close()

        worker = threading.Thread(target=work, name="epg-sports-editor-apply", daemon=True)
        worker.start()
        worker.join(self.APPLY_WAIT_SECS)
        if failure:
            raise failure[0]
        if worker.is_alive():
            return {"success": True, "message": (
                "Apply Rules is taking a while, so it is finishing in the background — no need to run it again. "
                "Progress and the final per-source counts are in the Dispatcharr log."
            )}
        return {"success": True, "message": "\n".join(lines)}

    def _action_sample(self, settings, logger):
        """Show 4 example programs per tag category for each enabled source."""
        import random
        from django.db.models import Q
        from apps.epg.models import ProgramData

        enabled = self._get_enabled_sources(settings)
        if not enabled:
            return {"success": False, "message": "No sources enabled."}

        _LABELS = {
            "episode":   "Episode Codes  (S##E##, E##, ##x##)",
            "broadcast": "Broadcast Flags  (New, Live, Rerun, Premiere...)",
            "quality":   "Quality Tags  ([HD], [4K], [UHD])",
            "technical": "Technical Tags  (CC, SAP, DVS, Stereo...)",
            "year":      "Year Tags  (1951), (2023)",
            "gracenote": "Gracenote Tags  (INFO, Censored, [as])",
            "unicode":   "Unicode Broadcast Flags  (ᴺᵉʷ, ᴸᶦᵛᵉ — Gracenote/Jesmann style)",
        }
        categories = [(k, v) for k, v in self._SAMPLE_PATTERNS.items() if k != "any"]

        lines = []
        for source in enabled:
            total_in_db = ProgramData.objects.filter(epg__epg_source=source).count()
            raw_titles = list(
                ProgramData.objects.filter(epg__epg_source=source)
                .values_list("title", flat=True)[:3]
            )
            lines.append(f"{'═' * 60}")
            lines.append(f"  {source.name}  (id={source.id})")
            lines.append(f"{'═' * 60}")
            lines.append(f"  Total programs in DB : {total_in_db:,}")
            if raw_titles:
                lines.append(f"  Sample raw titles    : {raw_titles}")
            lines.append("")

            for cat_key, pattern in categories:
                if cat_key == "unicode":
                    # iregex doesn't reliably match Unicode modifier letters;
                    # use contains (LIKE) queries for each known flag literal
                    flags = ["ᴺᵉʷ", "ᴸᶦᵛᵉ", "ᴾʳᵉ", "ᴿᵉᵖ", "ᴵⁿᶠᵒ", "ᴼᵛᵉʳ"]
                    tag_q = Q()
                    for flag in flags:
                        tag_q |= (
                            Q(title__contains=flag) |
                            Q(sub_title__contains=flag) |
                            Q(description__contains=flag)
                        )
                else:
                    tag_q = (
                        Q(title__iregex=pattern) |
                        Q(sub_title__iregex=pattern) |
                        Q(description__iregex=pattern)
                    )
                tagged_ids = list(
                    ProgramData.objects.filter(epg__epg_source=source)
                    .filter(tag_q)
                    .values_list("id", flat=True)[:5000]
                )
                total = len(tagged_ids)
                label = _LABELS.get(cat_key, cat_key)

                if total == 0:
                    lines.append(f"── {label}: no matches ──\n")
                    continue

                sample_ids = random.sample(tagged_ids, min(4, total))
                programs = list(
                    ProgramData.objects.filter(id__in=sample_ids).select_related("epg")
                )
                lines.append(f"── {label}  ({total:,} matches) ──")
                for prog in programs:
                    lines.append(f"  Channel : {prog.epg.name}")
                    lines.append(f"  Title   : {prog.title}")
                    if prog.sub_title:
                        lines.append(f"  SubTitle: {prog.sub_title}")
                    if prog.description:
                        desc = prog.description[:200]
                        if len(prog.description) > 200:
                            desc += "…"
                        lines.append(f"  Desc    : {desc}")
                    lines.append("")

            lines.append("")

        return {"success": True, "message": "\n".join(lines)}

    def _action_preview(self, settings, logger):
        """Dry run: show change counts and before/after examples for each enabled source."""
        from apps.epg.models import ProgramData
        enabled = self._get_enabled_sources(settings)
        if not enabled:
            return {"success": False, "message": "No sources enabled."}

        all_lines = []
        for source in enabled:
            field_rules = self._get_source_field_rules(source.id, settings)
            if not any(field_rules.values()):
                all_lines.append(f"── {source.name}: no rules configured — skipping ──\n")
                continue

            counts = {"title": 0, "sub_title": 0, "description": 0}
            examples = []
            scanned = 0
            # swap_subtitle needs Title AND Sub-Title together, so the per-field loop below can
            # never see it (a plain preview always reported "0 changes"). Mirror what the real
            # transform does — swap first, then run the ordinary rules on the swapped values —
            # and keep counts that explain WHY a swap rule did nothing.
            swap_sub_rules = [r for r in field_rules["title"] if r["type"] == "swap_subtitle"]
            swap_desc_rules = [r for r in field_rules["title"] if r["type"] == "swap_description"]
            swap_stats = {"swap_subtitle": collections.Counter(), "swap_description": collections.Counter()}
            title_seen = {}
            empty_sub_with_desc_lines = 0

            for prog in ProgramData.objects.filter(
                epg__epg_source=source
            ).select_related("epg")[:PREVIEW_MAX_PROGRAMS]:
                scanned += 1
                title_seen[prog.title] = title_seen.get(prog.title, 0) + 1
                title_src, sub_src, desc_src, outcome = self._apply_cross_field_rules(
                    prog.title, prog.sub_title, prog.description, field_rules["title"]
                )
                for kind, what in outcome.items():
                    swap_stats[kind][what] += 1
                if outcome.get("swap_subtitle") == "empty_sub" and "\n" in (prog.description or "").strip():
                    empty_sub_with_desc_lines += 1
                moved = bool(outcome) and any(v in ("swapped", "applied") for v in outcome.values())
                for field_name, rules in field_rules.items():
                    if not rules and not moved:
                        continue
                    if field_name == "title":
                        original, source_value = prog.title or "", title_src or ""
                    elif field_name == "sub_title":
                        original, source_value = prog.sub_title or "", sub_src or ""
                    else:
                        original, source_value = prog.description or "", desc_src or ""
                    transformed = self._apply_rules(source_value, rules) if rules else source_value
                    if transformed != original:
                        counts[field_name] += 1
                        if len(examples) < 10:
                            examples.append(
                                f"  [{field_name}]{' (moved by a swap rule)' if moved else ''} {prog.epg.name}\n"
                                f"    BEFORE: {original[:100]}\n"
                                f"     AFTER: {transformed[:100]}"
                            )

            all_lines.append(f"── {source.name} ({scanned} programs scanned) ──")
            for field_name, count in counts.items():
                if field_rules[field_name]:
                    all_lines.append(f"  {field_name}: {count} program(s) would change")
            common = sorted(title_seen.items(), key=lambda kv: -kv[1])[:6]
            common_txt = ", ".join(f"{t!r} x{n}" for t, n in common)
            if swap_sub_rules:
                st = swap_stats["swap_subtitle"]
                all_lines.append(
                    f"  swap_subtitle: {st['swapped'] + st['empty_sub']} title(s) matched the pattern — "
                    f"{st['swapped']} would be swapped, {st['empty_sub']} skipped because their "
                    f"Sub-Title is empty (nothing to swap in)"
                )
                if st["swapped"] + st["empty_sub"] == 0:
                    all_lines.append(
                        "  ⚠ No program title matched the swap_subtitle pattern. A pattern with ^ and $ must "
                        "match the WHOLE title (a trailing space or extra words prevents it) — try removing "
                        "the anchors, e.g. swap_subtitle::College Football::. Most common titles in this "
                        "source (quoted so spaces are visible): " + common_txt
                    )
                elif st["swapped"] == 0 and st["empty_sub"] > 0:
                    hint = (
                        f" {empty_sub_with_desc_lines} of them have the matchup on the FIRST LINE OF THE "
                        f"DESCRIPTION — use swap_description::PATTERN:: instead (it takes the description's "
                        f"first line as the new title)." if empty_sub_with_desc_lines else ""
                    )
                    all_lines.append(
                        "  ⚠ Every matching program has an empty Sub-Title, so swap_subtitle can never swap "
                        "this source (its Sub-Title is not populated)." + hint
                    )
            if swap_desc_rules:
                sd = swap_stats["swap_description"]
                matched = sum(sd.values())
                all_lines.append(
                    f"  swap_description: {matched} title(s) matched the pattern — {sd['applied']} would get a "
                    f"new title from their description, {sd['no_description']} skipped (no description), "
                    f"{sd['no_match']} skipped (no usable first line / extract regex found nothing)"
                )
                if matched == 0:
                    all_lines.append(
                        "  ⚠ No program title matched the swap_description pattern. Most common titles in "
                        "this source (quoted so spaces are visible): " + common_txt
                    )
            if examples:
                all_lines.append("")
                all_lines.extend(examples)
            elif any(field_rules.values()):
                all_lines.append("  No programs would be changed by current rules.")
            all_lines.append("")

        return {"success": True, "message": "\n".join(all_lines)}

    def _action_status(self, settings, logger):
        from apps.epg.models import EPGSource, EPGData, ProgramData

        sources = list(EPGSource.objects.exclude(name__startswith=VIRTUAL_PREFIX).order_by("name"))
        if not sources:
            return {"success": True, "message": "No EPG sources found in Dispatcharr."}

        lines = ["EPG Sources:\n"]
        for source in sources:
            enabled = settings.get(f"src_{source.id}_enabled", False)
            tag = "ENABLED" if enabled else "disabled"
            lines.append(f"  [{tag}] {source.name}")
            if enabled:
                virtual_name = f"{VIRTUAL_PREFIX}{source.name}"
                try:
                    virtual = EPGSource.objects.get(name=virtual_name)
                    src_count = ProgramData.objects.filter(epg__epg_source=source).count()
                    virt_count = ProgramData.objects.filter(epg__epg_source=virtual).count()
                    lines.append(f"    Source: {src_count:,} programs  →  Virtual: {virt_count:,} programs")
                except EPGSource.DoesNotExist:
                    lines.append("    Virtual EPG not created yet — run Setup")
                lines.append(self._rule_summary_for_source(source.id, settings))
            lines.append("")

        # Fill EPG status
        try:
            fill_src = EPGSource.objects.get(name=FILL_SOURCE_NAME)
            fill_epg_count = EPGData.objects.filter(epg_source=fill_src).count()
            fill_prog_count = ProgramData.objects.filter(epg__epg_source=fill_src).count()
            lines.append(f"Fill EPG: ACTIVE — {fill_epg_count:,} channel(s), {fill_prog_count:,} program blocks")
        except EPGSource.DoesNotExist:
            lines.append("Fill EPG: not created — run Fill EPG")

        return {"success": True, "message": "\n".join(lines)}

    def _action_test_rule(self, settings, logger):
        """Test a rule against live source data or manually supplied text."""
        import random

        test_pattern = (settings.get("test_pattern") or "").strip()
        test_replacement = settings.get("test_replacement") or ""
        use_regex = settings.get("test_type", True)
        test_input = (settings.get("test_input") or "").strip()
        test_field = settings.get("test_field") or "title"
        test_source_id = (settings.get("test_source_id") or "").strip()

        if not test_pattern:
            return {"success": False, "message": "No pattern provided. Enter a pattern to test."}

        # Compile regex up front so we can report errors before doing any DB work
        compiled = None
        if use_regex:
            try:
                compiled = re.compile(test_pattern)
            except re.error as e:
                return {"success": False, "message": f"Invalid regex: {e}"}

        # ── Determine values to test against ─────────────────────────────
        if test_input:
            values = [l for l in test_input.splitlines() if l.strip()]
            source_label = "manually supplied text"
        else:
            # Pull a diverse sample from the real EPG source
            if not test_source_id:
                return {"success": False, "message": "Select a source in 'Test Source' or paste text into 'Test Text'."}
            try:
                from apps.epg.models import EPGSource, EPGData, ProgramData
                source = EPGSource.objects.get(id=int(test_source_id))
            except Exception:
                return {"success": False, "message": f"Source ID {test_source_id!r} not found."}

            source_label = f"'{source.name}' ({test_field})"

            # Sample across many channels to get diverse values
            epg_ids = list(EPGData.objects.filter(epg_source=source).values_list("id", flat=True))
            if not epg_ids:
                return {"success": False, "message": f"No EPG data found for '{source.name}'. Has it been refreshed?"}

            sampled_ids = random.sample(epg_ids, min(100, len(epg_ids)))
            raw_values = list(
                ProgramData.objects.filter(epg__id__in=sampled_ids)
                .exclude(**{f"{test_field}__isnull": True})
                .exclude(**{f"{test_field}__exact": ""})
                .values_list(test_field, flat=True)[:500]
            )
            random.shuffle(raw_values)
            values = raw_values[:200]

            if not values:
                return {"success": False, "message": f"No {test_field} values found in '{source.name}'."}

        # ── Apply rule to each value ──────────────────────────────────────
        matched, unmatched = [], []
        for val in values:
            if use_regex:
                if compiled.search(val):
                    result = compiled.sub(test_replacement, val).strip()
                    matched.append((val, result))
                else:
                    unmatched.append(val)
            else:
                if test_pattern in val:
                    result = val.replace(test_pattern, test_replacement).strip()
                    matched.append((val, result))
                else:
                    unmatched.append(val)

        # ── Format output ─────────────────────────────────────────────────
        rule_str = (
            f"regex::{test_pattern}::{test_replacement}"
            if use_regex else
            f"replace::{test_pattern}::{test_replacement}"
        )
        lines = [
            f"Tested against {source_label} — {len(values)} values sampled",
            f"Matches: {len(matched)} of {len(values)}  |  Unchanged: {len(unmatched)}",
            "",
        ]

        if matched:
            lines.append(f"── Matching (showing up to 15) ──")
            for before, after in matched[:15]:
                lines.append(f"  BEFORE: {before[:120]}")
                lines.append(f"   AFTER: {after[:120]}")
                lines.append("")
        else:
            lines.append("  No matches found in sample.")
            lines.append("")

        if unmatched:
            lines.append(f"── Unchanged examples (showing up to 5) ──")
            for val in unmatched[:5]:
                lines.append(f"  {val[:120]}")
            lines.append("")

        lines.append(f"── Rule to copy ──")
        lines.append(f"  {rule_str}")

        return {"success": True, "message": "\n".join(lines)}

    def _action_scan(self, settings, logger):
        from collections import defaultdict
        from apps.channels.models import Channel
        from apps.epg.models import EPGSource

        fill_group_names = set(_resolve_group_names(settings.get('fill_groups')))

        from django.db.models import Q

        fill_src = None
        try:
            fill_src = EPGSource.objects.get(name=FILL_SOURCE_NAME)
        except EPGSource.DoesNotExist:
            pass

        fill_count = Channel.objects.filter(epg_data__epg_source=fill_src).count() if fill_src else 0

        # Channels with no EPG or only Dispatcharr's built-in dummy (excludes our fill source)
        dummy_q = Q(epg_data__isnull=True) | Q(epg_data__epg_source__source_type='dummy')
        if fill_src:
            dummy_q &= ~Q(epg_data__epg_source=fill_src)

        channels_no_epg = (
            Channel.objects
            .filter(dummy_q)
            .select_related('channel_group')
            .order_by('channel_group__name', 'name')
        )

        by_group = defaultdict(list)
        for ch in channels_no_epg:
            gname = ch.channel_group.name if ch.channel_group else '(no group)'
            by_group[gname].append(ch.name)

        if not by_group and not fill_count:
            return {"success": True, "message": "No channels without EPG found. All channels have EPG data assigned."}

        total = sum(len(v) for v in by_group.values())
        in_fill = sum(len(v) for g, v in by_group.items() if g in fill_group_names)

        lines = ["── Channels with no EPG ──\n"]
        for gname in sorted(by_group.keys()):
            names = sorted(by_group[gname])
            tag = "✓ Fill Group" if gname in fill_group_names else "not targeted"
            lines.append(f"{gname}  ({len(names)} channels)  [{tag}]")
            for n in names:
                lines.append(f"  {n}")
            lines.append("")

        lines.append("─" * 55)
        lines.append(f"Total: {total:,} channels across {len(by_group)} group(s) have no EPG")
        if fill_group_names:
            lines.append(f"In Fill Groups: {in_fill:,} channel(s) will be filled")
        if fill_count:
            lines.append(f"Already on Fill EPG: {fill_count:,} channel(s)")
        lines.append("\nPaste channel names into 'Skip Channels' to exclude them from Fill EPG.")

        return {"success": True, "message": "\n".join(lines)}

    def _action_fill_epg(self, settings, logger):
        from apps.epg.models import EPGSource, EPGData, ProgramData

        fill_group_names = _as_name_list(settings.get('fill_groups'))
        if not fill_group_names:
            return {"success": False, "message": "No Fill Groups configured. Add group names in Settings → EPG Fill."}

        fill_group_names = _resolve_group_names(fill_group_names) or fill_group_names
        block_hours = int(settings.get('fill_block_hours') or 1)
        days_ahead = int(settings.get('fill_days_ahead') or 14)

        channels = self._get_fill_channels(settings)
        if not channels:
            return {
                "success": False,
                "message": (
                    f"No channels found in Fill Groups {fill_group_names!r} with no EPG "
                    f"(or all are in Skip Channels). Run Scan to see what's available."
                ),
            }

        # source_type="xmltv" (not "dummy") — see _sports_editor_epg_source for why.
        fill_source, created = EPGSource.objects.get_or_create(
            name=FILL_SOURCE_NAME,
            defaults={"source_type": "xmltv", "custom_properties": {"epg_and_sports_editor_fill": True}},
        )
        if not created and fill_source.source_type != "xmltv":
            EPGSource.objects.filter(pk=fill_source.pk).update(source_type="xmltv")
            fill_source.source_type = "xmltv"

        existing_epgdata = {e.tvg_id: e for e in EPGData.objects.filter(epg_source=fill_source)}
        total_programs = 0
        tvg_ids_to_fill = [self._channel_tvg_id(ch.name) for ch in channels]

        with transaction.atomic():
            ProgramData.objects.filter(epg__epg_source=fill_source, epg__tvg_id__in=tvg_ids_to_fill).delete()

            batch = []
            for ch in channels:
                tvg_id = self._channel_tvg_id(ch.name)

                if tvg_id in existing_epgdata:
                    epg_entry = existing_epgdata[tvg_id]
                else:
                    epg_entry = EPGData.objects.create(
                        tvg_id=tvg_id, name=ch.name, icon_url='', epg_source=fill_source,
                    )
                    existing_epgdata[tvg_id] = epg_entry

                if ch.epg_data_id != epg_entry.id:
                    _link_channel_epg(ch, epg_entry)

                programs = self._generate_fill_blocks(epg_entry, ch.name, '', block_hours, days_ahead)
                batch.extend(programs)
                total_programs += len(programs)

                if len(batch) >= 2000:
                    ProgramData.objects.bulk_create(batch)
                    batch = []

            if batch:
                ProgramData.objects.bulk_create(batch)

        _invalidate_epg_output_cache()
        self._mark_epg_source_success(
            fill_source, f"Fill EPG: {len(channels):,} channels, {total_programs:,} program blocks"
        )

        skip_count = len({n.strip().lower() for n in (settings.get('fill_skip_channels') or '').splitlines() if n.strip()})
        lines = [
            f"Fill EPG complete\n",
            f"  Channels filled : {len(channels):,}",
            f"  Programs written: {total_programs:,}  ({block_hours}h blocks × {days_ahead} days)",
            f"  Groups targeted : {', '.join(fill_group_names)}",
        ]
        if skip_count:
            lines.append(f"  Channels skipped: {skip_count:,}")

        return {"success": True, "message": "\n".join(lines)}

    @staticmethod
    def _format_game_time_et(dt_utc):
        """Format a UTC datetime as Eastern Time string, e.g. 'Sun, May 17 12:15 PM EDT'."""
        from datetime import timedelta
        _DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        _MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                   "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        is_edt = 3 <= dt_utc.month <= 11
        local = dt_utc + timedelta(hours=-4 if is_edt else -5)
        tz = "EDT" if is_edt else "EST"
        hour = local.hour % 12 or 12
        ampm = "AM" if local.hour < 12 else "PM"
        return f"{_DAYS[local.weekday()]}, {_MONTHS[local.month - 1]} {local.day} {hour}:{local.minute:02d} {ampm} {tz}"

    @staticmethod
    def _build_sports_segments(ch_name, fill_desc, ev_list, window_start, window_end, block_delta):
        """Build the full EPG segment list for a sports channel over the fill window.

        Block sequence around each game:
          [generic fill] → [Upcoming: title — Day, Mon D H:MM AM/PM TZ] → [LIVE: title] → [Post-game: title] → ...

        The Upcoming block starts at the block boundary 1 full block_delta before game start,
        so there is always at least ~1 block of pre-game announcement.
        The Post-game block runs for 1 block_delta after the game ends (or until the next
        game's Upcoming window starts, whichever is sooner).
        """
        from datetime import timedelta

        sorted_evs = sorted(ev_list, key=lambda x: x[1])
        segments = []   # (start, end, title, description)
        current = window_start

        for i, (ev, start_dt, end_dt) in enumerate(sorted_evs):
            if start_dt >= window_end:
                break

            # Clamp end to window
            end_dt = min(end_dt, window_end)

            # upcoming_anchor: last block boundary at least 1 block_delta before game start
            elapsed_s = (start_dt - window_start).total_seconds()
            block_s = block_delta.total_seconds()
            n_before_upcoming = max(0, int(elapsed_s / block_s) - 1)
            upcoming_anchor = window_start + timedelta(seconds=n_before_upcoming * block_s)
            if upcoming_anchor < current:
                upcoming_anchor = current

            # Generic fill from current to upcoming_anchor
            slot = current
            while slot < upcoming_anchor:
                slot_end = min(slot + block_delta, upcoming_anchor)
                segments.append((slot, slot_end, ch_name, fill_desc or None))
                slot = slot_end
            current = slot

            # Upcoming block(s): from upcoming_anchor to game start
            if current < start_dt:
                time_str = Plugin._format_game_time_et(start_dt)
                up_title = f"Upcoming: {ev['title']} — {time_str}"
                up_desc = f"Upcoming on {ch_name}: {ev['title']} — {time_str}"
                slot = current
                while slot < start_dt:
                    slot_end = min(slot + block_delta, start_dt)
                    segments.append((slot, slot_end, up_title, up_desc))
                    slot = slot_end
                current = slot

            # LIVE block (exact game times)
            if start_dt < window_end:
                live_desc = ev.get("description") or f"Live coverage on {ch_name}"
                segments.append((start_dt, end_dt, f"LIVE: {ev['title']}", live_desc or None))
                current = end_dt

            # Post-game block — 1 block_delta, capped at next game's upcoming_anchor
            next_ev = sorted_evs[i + 1] if i + 1 < len(sorted_evs) else None
            if next_ev:
                next_start = next_ev[1]
                next_elapsed_s = (next_start - window_start).total_seconds()
                next_n = max(0, int(next_elapsed_s / block_s) - 1)
                next_upcoming = window_start + timedelta(seconds=next_n * block_s)
                post_end = min(current + block_delta, next_upcoming, window_end)
            else:
                post_end = min(current + block_delta, window_end)

            if post_end > current:
                pg_title = f"Post-game: {ev['title']}"
                pg_desc = f"Post-game coverage following {ev['title']} on {ch_name}"
                segments.append((current, post_end, pg_title, pg_desc))
                current = post_end

        # Generic fill for the remainder of the window
        while current < window_end:
            slot_end = min(current + block_delta, window_end)
            segments.append((current, slot_end, ch_name, fill_desc or None))
            current = slot_end

        return segments

    def _action_teardown(self, settings, logger, progress=None):
        progress = progress or (lambda *a, **k: None)
        from apps.epg.models import EPGSource, EPGData
        from apps.channels.models import Channel

        enabled = self._get_enabled_sources(settings)
        from apps.epg.models import EPGSource as _ES
        has_fill = _ES.objects.filter(name=FILL_SOURCE_NAME).exists()
        if not enabled and not has_fill:
            return {"success": False, "message": "No virtual EPGs found to remove."}

        lines = ["Teardown complete:\n"]
        for i, source in enumerate(enabled):
            progress(int(100 * i / max(len(enabled), 1)), f"Removing virtual EPG for '{source.name}' ({i + 1}/{len(enabled)})")
            virtual_name = f"{VIRTUAL_PREFIX}{source.name}"
            try:
                virtual = EPGSource.objects.get(name=virtual_name)
            except EPGSource.DoesNotExist:
                lines.append(f"  {source.name}: virtual EPG not found — skipped")
                continue

            source_map = {e.tvg_id: e for e in EPGData.objects.filter(epg_source=source)}
            channels = Channel.objects.filter(
                epg_data__epg_source=virtual
            ).select_related("epg_data")
            reassigned = 0
            for ch in channels:
                tvg_id = ch.epg_data.tvg_id if ch.epg_data else None
                se = source_map.get(tvg_id)
                if se:
                    ch.epg_data = se
                    ch.save(update_fields=["epg_data"])
                    reassigned += 1

            virtual.delete()
            lines.append(f"  {source.name}: virtual EPG deleted, {reassigned} channel(s) reassigned back")

        try:
            from apps.epg.models import EPGSource
            fill_src = EPGSource.objects.get(name=FILL_SOURCE_NAME)
            from apps.channels.models import Channel as _Ch
            cleared = _Ch.objects.filter(epg_data__epg_source=fill_src).count()
            _Ch.objects.filter(epg_data__epg_source=fill_src).update(epg_data=None)
            fill_src.delete()
            lines.append(f"  Fill EPG: virtual source deleted, {cleared} channel(s) cleared")
        except EPGSource.DoesNotExist:
            pass

        self._disconnect_signal()
        progress(100, "Teardown complete")
        return {"success": True, "message": "\n".join(lines)}

    def _action_refresh_settings(self, settings, logger):
        return {"success": True, "message": (
            "Reloading the plugin so the settings lists pick up the current EPG sources, "
            "channel groups and sport templates. Reopen this page if the lists look unchanged.")}

