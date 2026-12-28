#!/usr/bin/env python3
"""Fetch and normalize ALL TI4 card & component text from AsyncTI4/TI4_map_generator_bot.

Caches raw JSON files in scratch/jolnar/cards_raw/ and writes normalized records to
scratch/jolnar/cards_normalized.json.

Strict scope separation:
  - official: base, pok, codex1, codex2, codex3, codex4, thunders_edge
  - homebrew: ds (Discordant Stars)
  - all other fan mods and Twilight's Fall are excluded.

Note: AsyncTI4's informal `notes` field is intentionally NOT ingested into official
card text so every card record stays strictly faithful to printed FFG wording.

Usage:
    python3 tools/jolnar/fetch_cards.py [--refresh]
"""
import argparse
import collections
import concurrent.futures
import json
import os
import re
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_DIR = os.path.join(ROOT, "scratch", "jolnar")
RAW_DIR = os.path.join(OUT_DIR, "cards_raw")
MANIFEST_FILE = os.path.join(OUT_DIR, "asyncti4_manifest.json")
OUT_FILE = os.path.join(OUT_DIR, "cards_normalized.json")

RAW_BASE = "https://raw.githubusercontent.com/AsyncTI4/TI4_map_generator_bot/master/src/main/resources/"
API_PLANETS_URL = "https://api.github.com/repos/AsyncTI4/TI4_map_generator_bot/contents/src/main/resources/planets"

FILES = {
    "abilities": ["base.json", "pok.json", "te_abilities.json", "ds.json", "other.json"],
    "action_cards": ["action_cards.json", "te_actioncards.json"],
    "agendas": ["base.json", "pok.json"],
    "attachments": ["attachments.json", "thundersEdge.json", "ds.json"],
    "breakthroughs": ["te_breakthroughs.json", "ds_breakthroughs.json"],
    "explores": ["explores.json", "codex3.json"],
    "factions": ["base.json", "pok.json", "keleres.json", "te_factions.json", "ds.json"],
    "galactic_events": ["te_galactic_events.json"],
    "genericcards": ["firmament_plots.json", "lizhotraps.json"],
    "leaders": ["pok.json", "te_leaders.json", "ds.json"],
    "promissory_notes": ["promissory_notes.json", "color.json", "thunders_edge.json", "ds.json"],
    "public_objectives": ["public_objectives.json"],
    "relics": ["pok.json", "codexii.json", "codexiv.json", "te_relics.json", "ds.json"],
    "rules": ["thundersedge.json"],
    "secret_objectives": ["secret_objectives.json"],
    "strategy_cards": ["pok.json", "te.json"],
    "technologies": ["pok.json", "te_techs.json", "ds.json"],
    "units": ["baseUnits.json", "pok.json", "keleres.json", "te_units.json", "ds.json"],
}

OFFICIAL_SOURCES = {
    "base": 1,
    "pok": 2,
    "codex1": 3,
    "codex2": 4,
    "codex3": 5,
    "codex4": 6,
    "thunders_edge": 7,
}
HOMEBREW_SOURCES = {"ds"}

ERA_LABELS = {
    "base": "Base Game",
    "pok": "Prophecy of Kings",
    "codex1": "Codex I: Ordinian",
    "codex2": "Codex II: Affinity",
    "codex3": "Codex III: Vigil",
    "codex4": "Codex IV: Liberation",
    "thunders_edge": "Thunder's Edge",
    "ds": "Discordant Stars (Homebrew)",
}

# Placeholder records in AsyncTI4 that are not real game components
SKIP_UNIT_IDS = {"warsun_placeholder"}
SKIP_UNIT_NAMES = {"not a war sun yet"}

# Friendly display names for shared faction aliases not represented as a single faction sheet
EXTRA_FACTION_NAMES = {
    "keleres": "The Council Keleres",
    "keleresa": "The Council Keleres - Argent",
    "keleresm": "The Council Keleres - Mentak",
    "keleresx": "The Council Keleres - Xxcha",
}


def download(rel_url: str, dest: str, refresh: bool) -> bool:
    """Download rel_url to dest. Returns True if downloaded, False if cached."""
    if os.path.exists(dest) and not refresh:
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    req = urllib.request.Request(RAW_BASE + rel_url, headers={"User-Agent": "tirules-jolnar"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
    with open(dest, "wb") as f:
        f.write(data)
    return True


def list_planet_files(refresh: bool) -> list[str]:
    """Return all planet JSON filenames from cached manifest or GitHub API."""
    if not refresh and os.path.exists(MANIFEST_FILE):
        try:
            manifest = json.load(open(MANIFEST_FILE, encoding="utf-8"))
            planets = manifest.get("planets")
            if planets and isinstance(planets, list):
                return sorted(planets)
        except Exception:
            pass
    req = urllib.request.Request(API_PLANETS_URL, headers={"User-Agent": "tirules-jolnar"})
    items = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))
    planets = sorted(x["name"] for x in items if x.get("type") == "file" and x["name"].endswith(".json"))
    # Update manifest cache if present
    manifest = {}
    if os.path.exists(MANIFEST_FILE):
        try:
            manifest = json.load(open(MANIFEST_FILE, encoding="utf-8"))
        except Exception:
            manifest = {}
    manifest["planets"] = planets
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(MANIFEST_FILE, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    return planets


def classify_source(src):
    if src in OFFICIAL_SOURCES:
        return "official", src
    if src in HOMEBREW_SOURCES:
        return "homebrew", src
    return None, None


def clean_str(val) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        return " ".join(str(x) for x in val if x is not None)
    return str(val).strip()


def clean_emoji_tags(text: str) -> str:
    """Strip AsyncTI4 Discord emoji tags like <misc:ingress> or <Tech:SynergyBioticLeft>."""
    text = re.sub(r"<[A-Za-z0-9_]+:[A-Za-z0-9_]+>", "", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def join_lines(parts) -> str:
    return "\n".join(p.strip() for p in parts if p and p.strip())


def faction_label(alias: str, faction_names: dict[str, str]) -> str:
    if not alias:
        return ""
    display = faction_names.get(alias)
    if display and display.lower() != alias.lower():
        return f"{display} ({alias})"
    return alias


def format_ability(item: dict, faction_names: dict[str, str]) -> str:
    parts = [f"Faction ability: {item.get('name', '')}"]
    if item.get("faction"):
        parts.append(f"Faction: {faction_label(item['faction'], faction_names)}")
    if item.get("permanentEffect"):
        parts.append(clean_str(item["permanentEffect"]))
    w = clean_str(item.get("window"))
    we = clean_str(item.get("windowEffect"))
    if w and we:
        parts.append(f"{w}: {we}")
    elif we:
        parts.append(we)
    return join_lines(parts)


def format_action_card(item: dict, _faction_names: dict[str, str]) -> str:
    parts = [f"Action Card: {item.get('name', '')}"]
    meta = []
    if item.get("phase"):
        meta.append(f"Phase: {item['phase']}")
    if item.get("window"):
        meta.append(f"Window: {item['window']}")
    if meta:
        parts.append(" | ".join(meta))
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    if item.get("wildWildWindow") or item.get("wildWildText"):
        ww_w = clean_str(item.get("wildWildWindow"))
        ww_t = clean_str(item.get("wildWildText"))
        ww = f"{ww_w}: {ww_t}".strip(": ").strip()
        if ww:
            parts.append(f"Wild, Wild Galaxy alternate text: {ww}")
    return join_lines(parts)


def format_agenda(item: dict, _faction_names: dict[str, str]) -> str:
    parts = [f"Agenda ({item.get('type', '')}): {item.get('name', '')}"]
    if item.get("target"):
        parts.append(f"Elect: {item['target']}")
    if item.get("text1"):
        parts.append(clean_str(item["text1"]))
    if item.get("text2"):
        parts.append(clean_str(item["text2"]))
    if item.get("mapText") and clean_str(item["mapText"]) not in clean_str(item.get("text1", "")):
        parts.append(f"Map effect: {clean_str(item['mapText'])}")
    return join_lines(parts)


def format_attachment(item: dict, _faction_names: dict[str, str]) -> str:
    name = item.get("name") or item.get("id", "")
    parts = [f"Attachment: {name}"]
    stats = []
    res = item.get("resourcesModifier") if item.get("resourcesModifier") is not None else item.get("resources")
    inf = item.get("influenceModifier") if item.get("influenceModifier") is not None else item.get("influence")
    if res:
        stats.append(f"+{res} resources" if isinstance(res, (int, float)) and res > 0 else f"{res} resources")
    if inf:
        stats.append(f"+{inf} influence" if isinstance(inf, (int, float)) and inf > 0 else f"{inf} influence")
    if item.get("techSpeciality"):
        stats.append("Tech specialty: " + ", ".join(item["techSpeciality"]))
    if item.get("planetTypes"):
        stats.append("Trait: " + ", ".join(item["planetTypes"]))
    if item.get("spaceCannonHitsOn") is not None:
        dice = item.get("spaceCannonDieCount", 1)
        stats.append(f"SPACE CANNON {item['spaceCannonHitsOn']}x{dice}")
    if item.get("isLegendary"):
        stats.append("Legendary")
    if stats:
        parts.append(" | ".join(stats))
    if item.get("legendaryAbilityName") or item.get("legendaryAbilityText"):
        parts.append(
            f"Ability ({item.get('legendaryAbilityName', '')}): {clean_str(item.get('legendaryAbilityText'))}"
        )
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_breakthrough(item: dict, faction_names: dict[str, str]) -> str:
    parts = [f"Breakthrough: {item.get('name', '')}"]
    meta = []
    if item.get("faction"):
        meta.append(f"Faction: {faction_label(item['faction'], faction_names)}")
    if item.get("synergy"):
        meta.append("Synergy: " + " / ".join(item["synergy"]))
    if meta:
        parts.append(" | ".join(meta))
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_explore(item: dict, _faction_names: dict[str, str]) -> str:
    parts = [f"Exploration Card ({item.get('type', '')}, {item.get('resolution', '')}): {item.get('name', '')}"]
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


_FLEET_UNIT_NAMES = {
    "cv": ("Carrier", "Carriers"),
    "dn": ("Dreadnought", "Dreadnoughts"),
    "cr": ("Cruiser", "Cruisers"),
    "dd": ("Destroyer", "Destroyers"),
    "ff": ("Fighter", "Fighters"),
    "ws": ("War Sun", "War Suns"),
    "fs": ("Flagship", "Flagships"),
    "inf": ("Infantry", "Infantry"),
    "sd": ("Space Dock", "Space Docks"),
    "pds": ("PDS", "PDS"),
    "mf": ("Mech", "Mechs"),
}


def _humanize_fleet_list(raw_fleet: str) -> str:
    parts: list[str] = []
    for token in str(raw_fleet or "").split(","):
        tok = token.strip()
        if not tok:
            continue
        m = re.match(r"^(\d*)\s*([a-z]{2,3})(?:\s+[a-z0-9]+)?$", tok, re.I)
        if not m:
            return str(raw_fleet)
        cnt = int(m.group(1)) if m.group(1) else 1
        names = _FLEET_UNIT_NAMES.get(m.group(2).lower())
        if not names:
            return str(raw_fleet)
        parts.append(f"{cnt} {names[0] if cnt == 1 else names[1]}")
    return ", ".join(parts) if parts else str(raw_fleet)


def format_faction(item: dict, _faction_names: dict[str, str], id_maps: dict[str, dict[str, str]] | None = None) -> str:
    def resolve_list(cat_key: str, ids) -> str:
        if not ids:
            return ""
        m = (id_maps or {}).get(cat_key, {})
        return ", ".join(m.get(str(i), str(i)) for i in ids)

    parts = [f"Faction Sheet: {item.get('factionName', item.get('alias', ''))}"]
    if item.get("commodities") is not None:
        parts.append(f"Commodities: {item['commodities']}")
    if item.get("startingFleet"):
        parts.append(f"Starting fleet: {_humanize_fleet_list(item['startingFleet'])}")
    if item.get("startingTech"):
        parts.append("Starting tech: " + resolve_list("technologies", item["startingTech"]))
    if item.get("factionTech"):
        parts.append("Faction tech: " + resolve_list("technologies", item["factionTech"]))
    if item.get("homePlanets"):
        parts.append("Home planets: " + resolve_list("planets", item["homePlanets"]))
    if item.get("abilities"):
        parts.append("Abilities: " + resolve_list("abilities", item["abilities"]))
    if item.get("leaders"):
        parts.append("Leaders: " + resolve_list("leaders", item["leaders"]))
    if item.get("promissoryNotes"):
        parts.append("Promissory notes: " + resolve_list("promissory_notes", item["promissoryNotes"]))
    if item.get("units"):
        parts.append("Units: " + resolve_list("units", item["units"]))
    return join_lines(parts)


def format_galactic_event(item: dict, _faction_names: dict[str, str]) -> str:
    parts = [f"Galactic Event: {item.get('name', '')}"]
    if item.get("complexity"):
        parts.append(f"Complexity: {item['complexity']}")
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_generic_card(item: dict, _faction_names: dict[str, str]) -> str:
    ctype = (item.get("cardType") or "card").strip()
    label = f"{ctype.capitalize()} Card"
    parts = [f"{label}: {item.get('name', '')}"]
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_leader(item: dict, faction_names: dict[str, str]) -> str:
    ltype = (item.get("type") or "leader").capitalize()
    title = f" ({item['title']})" if item.get("title") else ""
    ab_name = f" — {item['abilityName']}" if item.get("abilityName") else ""
    parts = [f"{ltype}: {item.get('name', '')}{title}{ab_name}"]
    if item.get("faction"):
        parts.append(f"Faction: {faction_label(item['faction'], faction_names)}")
    if item.get("unlockCondition"):
        parts.append(f"Unlock: {clean_str(item['unlockCondition'])}")
    w = clean_str(item.get("abilityWindow"))
    t = clean_str(item.get("abilityText"))
    if w or t:
        parts.append(f"{w} {t}".strip())
    return join_lines(parts)


def format_promissory(item: dict, faction_names: dict[str, str]) -> str:
    parts = [f"Promissory Note: {item.get('name', '')}"]
    meta = []
    if item.get("faction"):
        meta.append(f"Faction: {faction_label(item['faction'], faction_names)}")
    if item.get("color"):
        meta.append("Generic faction color note")
    if item.get("playArea"):
        meta.append("Placed in play area")
    if item.get("playImmediately"):
        meta.append("Play immediately when received")
    if item.get("attachment"):
        meta.append(f"Attachment: {item['attachment']}")
    if meta:
        parts.append(" | ".join(meta))
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_objective(item: dict, kind: str) -> str:
    phase = f", {item['phase']} Phase" if item.get("phase") else ""
    pts = f", {item['points']} VP" if item.get("points") is not None else ""
    parts = [f"{kind} ({kind}{phase}{pts}): {item.get('name', '')}"]
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_relic(item: dict, _faction_names: dict[str, str]) -> str:
    parts = [f"Relic: {item.get('name', '')}"]
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_rule(item: dict, _faction_names: dict[str, str]) -> str:
    title = clean_emoji_tags(clean_str(item.get("title", "")))
    parts = [f"Rule Card: {title}"]
    desc = item.get("description", "")
    if isinstance(desc, list):
        desc = "".join(str(x) for x in desc)
    desc = clean_emoji_tags(str(desc).strip())
    if desc:
        parts.append(desc)
    for field in item.get("fields") or []:
        if not isinstance(field, dict):
            continue
        ftitle = clean_emoji_tags(clean_str(field.get("title", "")))
        ftext = field.get("text", "")
        if isinstance(ftext, list):
            ftext = "".join(str(x) for x in ftext)
        ftext = clean_emoji_tags(str(ftext).strip())
        if ftitle and ftext:
            parts.append(f"{ftitle}: {ftext}")
        elif ftext:
            parts.append(ftext)
    return join_lines(parts)


def format_strategy_card(item: dict, _faction_names: dict[str, str]) -> str:
    parts = [f"Strategy Card ({item.get('initiative', '')}): {item.get('name', '')}"]
    prim = item.get("primaryTexts") or []
    sec = item.get("secondaryTexts") or []
    if prim:
        parts.append("Primary: " + " ".join(f"- {p}" for p in prim))
    if sec:
        parts.append("Secondary: " + " ".join(f"- {s}" for s in sec))
    return join_lines(parts)


def format_technology(item: dict, faction_names: dict[str, str]) -> str:
    types = ", ".join(item.get("types") or [])
    req = item.get("requirements") or "none"
    fac = f" | Faction: {faction_label(item['faction'], faction_names)}" if item.get("faction") else ""
    parts = [f"Technology: {item.get('name', '')} ({types}; Prerequisites: {req}{fac})"]
    if item.get("text"):
        parts.append(clean_str(item["text"]))
    return join_lines(parts)


def format_unit(item: dict, faction_names: dict[str, str]) -> str:
    subtitle = f" — {item['subtitle']}" if item.get("subtitle") else ""
    parts = [f"Unit: {item.get('name', '')}{subtitle} (type: {item.get('baseType', '')})"]
    if item.get("faction"):
        parts.append(f"Faction: {faction_label(item['faction'], faction_names)}")
    stats = []
    if item.get("cost") is not None:
        cost_str = str(item["cost"])
        if item.get("producesMultiple") or item.get("cost") == 0.5:
            cost_str = f"{item['cost']} (pair for 1)"
        stats.append(f"Cost {cost_str}")
    if item.get("combatHitsOn") is not None:
        dice = item.get("combatDieCount", 1)
        stats.append(f"Combat {item['combatHitsOn']}" + (f"x{dice}" if dice and dice > 1 else ""))
    if item.get("moveValue") is not None:
        stats.append(f"Move {item['moveValue']}")
    if item.get("capacityValue") is not None:
        stats.append(f"Capacity {item['capacityValue']}")
    if item.get("productionValue") is not None:
        stats.append(f"PRODUCTION {item['productionValue']}")
    if item.get("sustainDamage"):
        stats.append("SUSTAIN DAMAGE")
    if item.get("planetaryShield"):
        stats.append("PLANETARY SHIELD")
    if item.get("disablesPlanetaryShield"):
        stats.append("Ignores PLANETARY SHIELD")
    if item.get("afbHitsOn") is not None:
        stats.append(f"ANTI-FIGHTER BARRAGE {item['afbHitsOn']}x{item.get('afbDieCount', 1)}")
    if item.get("bombardHitsOn") is not None:
        stats.append(f"BOMBARDMENT {item['bombardHitsOn']}x{item.get('bombardDieCount', 1)}")
    if item.get("spaceCannonHitsOn") is not None:
        stats.append(f"SPACE CANNON {item['spaceCannonHitsOn']}x{item.get('spaceCannonDieCount', 1)}")
    if item.get("deepSpaceCannon"):
        stats.append("DEEP SPACE CANNON")
    if item.get("isShip"):
        stats.append("Ship")
    if item.get("isGroundForce"):
        stats.append("Ground Force")
    if item.get("isStructure"):
        stats.append("Structure")
    if item.get("isSpaceOnly"):
        stats.append("Space only")
    if item.get("requiredTechId"):
        stats.append(f"Requires tech: {item['requiredTechId']}")
    if item.get("upgradesFromUnitId"):
        stats.append(f"Upgrades from: {item['upgradesFromUnitId']}")
    if item.get("upgradesToUnitId"):
        stats.append(f"Upgrades to: {item['upgradesToUnitId']}")
    if stats:
        parts.append(" | ".join(stats))
    ability = clean_str(item.get("ability"))
    if ability:
        parts.append(ability)
    if item.get("sustainDamage") and item.get("canBeDirectHit") is False and "direct hit" not in ability.lower():
        parts.append("Cannot be destroyed by Direct Hit.")
    return join_lines(parts)


def format_planet(item: dict, faction_names: dict[str, str]) -> str:
    pid = str(item.get("id") or "")
    name = clean_str(item.get("name") or pid)
    ptypes = [str(t) for t in (item.get("planetTypes") or []) if t]
    is_ocean = pid.lower().startswith("ocean") and item.get("source") == "thunders_edge"
    label = f"Ocean Card / Planet: {name}" if is_ocean else f"Planet: {name}"
    parts = [label]
    stats = [f"Resources {item.get('resources', 0)}", f"Influence {item.get('influence', 0)}"]
    visible_traits = [t for t in ptypes if t.upper() not in ("FAKE",)]
    if visible_traits:
        stats.append("Trait: " + ", ".join(visible_traits))
    if item.get("techSpecialties"):
        stats.append("Tech specialty: " + ", ".join(item["techSpecialties"]))
    if item.get("spaceStation") or "SPACESTATION" in [t.upper() for t in ptypes]:
        stats.append("Space Station")
    if item.get("factionHomeworld"):
        stats.append("Homeworld: " + faction_label(item["factionHomeworld"], faction_names))
    if item.get("legendaryAbilityName") or item.get("legendaryAbilityText"):
        stats.append("Legendary")
    if re.fullmatch(r"\d+[A-Za-z]?", str(item.get("tileId") or "")):
        stats.append(f"Tile {item['tileId']}")  # players name draft slices by tile number
    parts.append(" | ".join(stats))
    if is_ocean:
        parts.append("Deepwrought Scholarate ocean card.")
    if item.get("legendaryAbilityName") or item.get("legendaryAbilityText"):
        parts.append(
            f"Legendary Ability — {item.get('legendaryAbilityName', '')}: {clean_str(item.get('legendaryAbilityText'))}"
        )
    return join_lines(parts)


FORMATTERS = {
    "abilities": format_ability,
    "action_cards": format_action_card,
    "agendas": format_agenda,
    "attachments": format_attachment,
    "breakthroughs": format_breakthrough,
    "explores": format_explore,
    "factions": format_faction,
    "galactic_events": format_galactic_event,
    "genericcards": format_generic_card,
    "leaders": format_leader,
    "promissory_notes": format_promissory,
    "public_objectives": lambda x, fn: format_objective(x, "Public Objective"),
    "relics": format_relic,
    "rules": format_rule,
    "secret_objectives": lambda x, fn: format_objective(x, "Secret Objective"),
    "strategy_cards": format_strategy_card,
    "technologies": format_technology,
    "units": format_unit,
}


def base_card_name(name: str) -> str:
    n = name.strip()
    n = re.sub(r"\s*(?:Ω+|omega|te)\s*$", "", n, flags=re.I)
    n = re.sub(r"\s+", " ", n).lower()
    return n


def build_faction_names() -> dict[str, str]:
    faction_names = dict(EXTRA_FACTION_NAMES)
    for fn in FILES["factions"]:
        path = os.path.join(RAW_DIR, "factions", fn)
        if not os.path.exists(path):
            continue
        data = json.load(open(path, encoding="utf-8"))
        if not isinstance(data, list):
            continue
        for item in data:
            scope, _ = classify_source(item.get("source"))
            if scope is None:
                continue
            alias = clean_str(item.get("alias"))
            fname = clean_str(item.get("factionName"))
            if alias and fname:
                faction_names[alias] = fname
    return faction_names


def build_id_maps(planet_items: list[dict]) -> dict[str, dict[str, str]]:
    """Map component IDs/aliases -> human-readable names for resolving faction sheet references."""
    maps = collections.defaultdict(dict)
    for cat in ("abilities", "leaders", "promissory_notes", "technologies", "units"):
        for fn in FILES[cat]:
            path = os.path.join(RAW_DIR, cat, fn)
            if not os.path.exists(path):
                continue
            data = json.load(open(path, encoding="utf-8"))
            if not isinstance(data, list):
                continue
            for item in data:
                scope, _ = classify_source(item.get("source"))
                if scope is None:
                    continue
                cid = clean_str(item.get("id") or item.get("alias"))
                name = clean_str(item.get("name"))
                if cid and name:
                    maps[cat][cid] = name
    for item in planet_items:
        pid = clean_str(item.get("id"))
        name = clean_str(item.get("name"))
        if pid and name:
            maps["planets"][pid] = name
    return maps


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="Re-download raw JSON files from GitHub")
    ap.add_argument("--skip-planet-download", action="store_true", help="Use only already-cached planet JSONs")
    args = ap.parse_args()

    # 1. Ensure raw category JSON files are downloaded
    for cat, names in FILES.items():
        for name in names:
            dest = os.path.join(RAW_DIR, cat, name)
            download(f"data/{cat}/{name}", dest, args.refresh)

    # 2. Download ALL planets from src/main/resources/planets/ concurrently
    planet_dir = os.path.join(RAW_DIR, "planets")
    os.makedirs(planet_dir, exist_ok=True)
    if args.skip_planet_download:
        planet_files = sorted(fn for fn in os.listdir(planet_dir) if fn.endswith(".json"))
    else:
        planet_files = list_planet_files(args.refresh)
        to_fetch = [
            pf for pf in planet_files
            if args.refresh or not os.path.exists(os.path.join(planet_dir, pf))
        ]
        if to_fetch:
            print(f"Downloading {len(to_fetch)} planet JSON files ({len(planet_files) - len(to_fetch)} cached)...")
            errors = []

            def _fetch_one(pf: str):
                download(f"planets/{pf}", os.path.join(planet_dir, pf), args.refresh)

            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                futs = {pool.submit(_fetch_one, pf): pf for pf in to_fetch}
                for fut in concurrent.futures.as_completed(futs):
                    pf = futs[fut]
                    try:
                        fut.result()
                    except Exception as e:
                        errors.append((pf, str(e)))
            if errors:
                print(f"WARN: {len(errors)} planet downloads failed (first 5): {errors[:5]}", file=sys.stderr)

    # Pre-load valid planets for ID resolution + normalization
    planet_items = []
    for pf in planet_files:
        path = os.path.join(planet_dir, pf)
        if not os.path.exists(path):
            continue
        item = json.load(open(path, encoding="utf-8"))
        scope, src = classify_source(item.get("source"))
        if scope is None:
            continue
        item["_pf"] = pf
        planet_items.append(item)

    faction_names = build_faction_names()
    id_maps = build_id_maps(planet_items)

    # 3. Normalize records
    records = []
    seen_ids = set()

    for cat, names in FILES.items():
        fmt = FORMATTERS[cat]
        for fn in names:
            path = os.path.join(RAW_DIR, cat, fn)
            data = json.load(open(path, encoding="utf-8"))
            if not isinstance(data, list):
                continue
            for item in data:
                scope, src = classify_source(item.get("source"))
                if scope is None:
                    continue
                item_id = clean_str(item.get("id") or item.get("alias"))
                name = clean_emoji_tags(
                    clean_str(item.get("name") or item.get("factionName") or item.get("title") or item_id or "")
                )
                if not name:
                    continue
                if cat == "units" and (item_id.lower() in SKIP_UNIT_IDS or name.lower() in SKIP_UNIT_NAMES):
                    continue
                rid = f"{cat}:{item_id or name}"
                if rid in seen_ids:
                    rid = f"{rid}:{src}"
                counter = 2
                base_rid = rid
                while rid in seen_ids:
                    rid = f"{base_rid}_{counter}"
                    counter += 1
                seen_ids.add(rid)

                if cat == "factions":
                    text = format_faction(item, faction_names, id_maps)
                else:
                    text = fmt(item, faction_names)
                era = ERA_LABELS.get(src, src)
                fac_alias = clean_str(item.get("faction") or (item.get("alias") if cat == "factions" else ""))
                fac_name = faction_names.get(fac_alias, "") if fac_alias else ""
                records.append({
                    "id": rid,
                    "name": name,
                    "category": cat,
                    "faction": fac_alias,
                    "faction_name": fac_name,
                    "source_era": era,
                    "source_key": src,
                    "scope": scope,
                    "text": f"[{era}] {text}",
                })

    # Normalize ALL official + Discordant Stars planets (including ocean cards & space stations)
    for item in planet_items:
        scope, src = classify_source(item.get("source"))
        if scope is None:
            continue
        pid = clean_str(item.get("id") or item.get("_pf", "").removesuffix(".json"))
        name = clean_str(item.get("name") or pid)
        if not name:
            continue
        rid = f"planets:{pid}"
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        era = ERA_LABELS.get(src, src)
        fac_alias = clean_str(item.get("factionHomeworld"))
        fac_name = faction_names.get(fac_alias, "") if fac_alias else ""
        is_ocean = pid.lower().startswith("ocean") and src == "thunders_edge"
        cat = "ocean_cards" if is_ocean else "planets"
        records.append({
            "id": rid,
            "name": name,
            "category": cat,
            "faction": fac_alias,
            "faction_name": fac_name,
            "source_era": era,
            "source_key": src,
            "scope": scope,
            "text": f"[{era}] {format_planet(item, faction_names)}",
        })

    # 4. Mark superseded official cards (e.g., X-89 Base & Ω -> ΩΩ, Iconoclast & Omega -> TE, PoK Strategy Cards -> TE)
    groups = collections.defaultdict(list)
    for rec in records:
        if rec["scope"] == "official" and rec["category"] in (
            "technologies", "strategy_cards", "promissory_notes", "action_cards",
            "relics", "leaders", "abilities", "units",
        ):
            key = (rec["category"], rec["faction"], base_card_name(rec["name"]))
            groups[key].append(rec)

    superseded_count = 0
    for key, group in groups.items():
        if len(group) <= 1:
            continue

        def rank(r):
            omegas = r["name"].count("Ω") + (1 if re.search(r"\bomega\b", r["name"], re.I) else 0)
            is_te = 1 if re.search(r"\bte\b", r["name"], re.I) or r["source_key"] == "thunders_edge" else 0
            return (OFFICIAL_SOURCES.get(r["source_key"], 0), is_te, omegas)

        best = max(group, key=rank)
        best_rank = rank(best)
        for r in group:
            if r is not best and rank(r) < best_rank:
                r["superseded_by"] = best["name"]
                r["text"] = f"[SUPERSEDED by {best['name']} ({best['source_era']})] " + r["text"]
                superseded_count += 1

    # 5. Cross-link official flip-breakthrough pairs so retrieving either side includes both.
    flip_pairs = (
        (("breakthroughs", "The Table's Grace"), ("units", "Corsair")),
        (("breakthroughs", "Absolute Synergy"), ("units", "Eidolon Maximum")),
        (("breakthroughs", "The Sowing"), ("breakthroughs", "The Reaping")),
    )
    by_cat_name = {
        (r["category"], r["name"]): r
        for r in records
        if r["scope"] == "official" and not r.get("superseded_by")
    }
    linked_count = 0
    for front_key, back_key in flip_pairs:
        front = by_cat_name.get(front_key)
        back = by_cat_name.get(back_key)
        if not front or not back:
            continue
        front_orig = front["text"]
        back_orig = back["text"]
        front["text"] = f"{front_orig}\nFlips to: {back['name']}\n{back_orig}"
        back["text"] = f"{back_orig}\nFlipped side of breakthrough: {front['name']}\n{front_orig}"
        linked_count += 1
    if linked_count:
        print(f"Cross-linked {linked_count} flip-breakthrough pair(s)")

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=1)

    # Print summary
    by_scope = collections.Counter(r["scope"] for r in records)
    by_cat = collections.Counter((r["scope"], r["category"]) for r in records)
    print(f"Wrote {len(records)} cards/components to {OUT_FILE} ({superseded_count} marked superseded)")
    print("By scope:", dict(by_scope))
    for scope in ("official", "homebrew"):
        print(f"\n{scope.upper()}:")
        for (sc, cat), n in sorted(by_cat.items()):
            if sc == scope:
                print(f"  {cat:20s}: {n}")


if __name__ == "__main__":
    main()
