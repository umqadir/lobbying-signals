"""Compute trends and generate alerts from lobbying data."""

import calendar
import json
import re
from datetime import datetime, timedelta, timezone
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from db import get_db, query_to_dicts, normalize_covered_position
from clients_norm import canonical_client_key, display_client_name, display_person_name, EXCLUDED_CLIENT_KEYS
from bill_reference import BILL_TYPES, load_reference, load_public_laws

RULES_PATH = Path("rules/topic_rules.json")

# Structural noise, not lobbying targets: every filing that mentions lobbying
# "the Congress" tags both chambers, so these show up as the top "agency"
# movers on every window regardless of what's actually happening. Executive
# Office of the President / White House stay in, since executive-branch
# orientation is a real, meaningful signal.
EXCLUDED_ENTITY_CHAMBERS = {
    "HOUSE OF REPRESENTATIVES",
    "U.S. HOUSE OF REPRESENTATIVES",
    "SENATE",
    "U.S. SENATE",
    "CONGRESS",
    "U.S. CONGRESS",
}

COARSE_TOPIC_LABELS = {
    "trade": "Trade",
    "healthcare": "Healthcare",
    "technology": "Technology",
    "energy_environment": "Energy and Environment",
    "defense_security": "Defense and Security",
    "agriculture_food": "Agriculture and Food",
    "labor_immigration": "Labor and Immigration",
    "finance_tax": "Finance and Tax",
    "transportation": "Transportation",
    "education_social": "Education and Social Policy",
    "housing_urban": "Housing and Urban Development",
    "government_budget": "Government and Budget",
    "industry_business": "Industry and Business",
    "other": "Other",
    "unknown": "Unknown",
}


def _humanize_slug(value: str) -> str:
    return " ".join(part for part in value.replace("_", " ").split()).title()


def _load_topic_labels() -> dict[str, str]:
    try:
        data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    labels = {}
    for topic in data.get("topics", []):
        topic_id = topic.get("id")
        label = topic.get("label")
        if topic_id and label:
            labels[topic_id] = label
    return labels


TOPIC_LABELS = _load_topic_labels()

LEGISLATION_NOISE_EXACT = {
    "a",
    "an",
    "the",
    "and",
    "or",
    "to",
    "for",
    "of",
    "extensions",
    "and extensions",
    "related agencies appropriations",
}


@dataclass
class _Agg:
    counts: Counter
    income: defaultdict
    income_seen_filing_ids: defaultdict
    # Client tracking, keyed by canonical_client_key (folds name variants):
    client_keys: defaultdict          # tag -> set(canonical_key) — for client_count
    client_income: defaultdict        # tag -> Counter(canonical_key -> allocated tag amount)
    client_raw_names: defaultdict     # tag -> canonical_key -> Counter(raw_name), for display_client_name


def normalize_tag(value: str) -> str:
    """Normalize extracted tag spacing."""
    if value is None:
        return ''
    return ' '.join(str(value).split()).strip()


# Bill numbers are only unique within a Congress ("H.R. 1" has been the Tax
# Cuts and Jobs Act, the For the People Act, the Lower Energy Costs Act, and
# the One Big Beautiful Bill Act in four consecutive Congresses), so a bare
# number tag conflates unrelated laws across years. Numbers are therefore
# scoped to a Congress, and well-known scoped numbers / public-law numbers are
# folded into the act's name so one law isn't split across number, name, and
# P.L. variants.

# Named acts detected inside a tag string take priority over any number in the
# same string ("H.R. 1 - Lower Energy Costs Act" is about that act, whatever
# the filing year). Patterns are matched case-insensitively and tried in order,
# so specific names precede short-form truncations that resolve unambiguously.
# A match only counts when it starts the name: if the word right before it is
# another title word ("Honoring Our Fallen Heroes Act", "SAFE Chips Act",
# "Sound Science Act"), the tag is a different, longer act that merely ends
# with a landmark law's short name (see _known_act).
KNOWN_ACT_PATTERNS = [
    # 119th Congress
    (re.compile(r'\b(?:one,?\s+big,?\s+)?beautiful\s+(?:bill\s+)?act\b', re.I), 'One Big Beautiful Bill Act'),
    # 118th
    (re.compile(r'\bfiscal responsibility act\b', re.I), 'Fiscal Responsibility Act of 2023'),
    (re.compile(r'\blower energy costs act\b', re.I), 'Lower Energy Costs Act'),
    # 117th landmark laws
    (re.compile(r'\binfrastructure investment and jobs act\b', re.I), 'Infrastructure Investment and Jobs Act'),
    (re.compile(r'\bbipartisan infrastructure (?:law|deal|framework)\b', re.I), 'Infrastructure Investment and Jobs Act'),
    (re.compile(r'\binflation reduction act\b', re.I), 'Inflation Reduction Act'),
    (re.compile(r'\bbuild back better\b', re.I), 'Build Back Better Act'),
    (re.compile(r'\bchips\b[\s+&/.,-]{0,4}(?:and\s+|for\s+america\s+)?science\b', re.I), 'CHIPS and Science Act'),
    (re.compile(r'\bchips act(?:,?\s+(?:of\s+)?2022)?$', re.I), 'CHIPS and Science Act'),
    (re.compile(r'\bamerican rescue plan\b', re.I), 'American Rescue Plan Act'),
    (re.compile(r'\bfamilies first coronavirus\b', re.I), 'Families First Coronavirus Response Act'),
    (re.compile(r'\bheroes act\b', re.I), 'Heroes Act'),
    (re.compile(r'\b(?:u\.?s\.?|united states) innovation and competition act\b', re.I), 'U.S. Innovation and Competition Act'),
    (re.compile(r'\bamerica competes act\b', re.I), 'America COMPETES Act'),
    (re.compile(r'\bfor the people act\b', re.I), 'For the People Act'),
    (re.compile(r'\bclean future act\b', re.I), 'CLEAN Future Act'),
    # 116th
    (re.compile(r'\bmoving forward act\b', re.I), 'Moving Forward Act'),
    (re.compile(r'\blower drug costs now act\b', re.I), 'Lower Drug Costs Now Act'),
    (re.compile(r'\bcoronavirus aid,? (?:relief|response),? and economic security\b', re.I), 'CARES Act'),
    (re.compile(r'\bcares act\b', re.I), 'CARES Act'),
    (re.compile(r'^economic security act$', re.I), 'CARES Act'),  # common truncation
    (re.compile(r'\baffordable care act\b', re.I), 'Affordable Care Act'),
    (re.compile(r'\bpatient protection and affordable care\b', re.I), 'Affordable Care Act'),
    # 115th
    (re.compile(r'\btax cuts (?:and|&) jobs act\b', re.I), 'Tax Cuts and Jobs Act'),
    # Unambiguous short-form truncations (only one federal law each matches).
    # Anchored at the end so only the bare truncation (optionally with the
    # law's own year) folds; "Science Act of 2026" is some other act.
    (re.compile(r'\bscience act(?:,?\s+(?:of\s+)?2022)?$', re.I), 'CHIPS and Science Act'),
    (re.compile(r'\binnovation and competition act of 2021\b', re.I), 'U.S. Innovation and Competition Act'),
    (re.compile(r'^competition act of 2021$', re.I), 'U.S. Innovation and Competition Act'),
    (re.compile(r'^competes act$', re.I), 'America COMPETES Act'),
]

# Generic truncations that map to several different laws depending on context
# ("Jobs Act" = Tax Cuts and Jobs / IIJA / American Jobs / American Innovation
# and Jobs; "America Act" = INVEST in America / Made in America / CHIPS for
# America / …). They carry no identity on their own and, in the data, almost
# always co-occur with the real bill number or full name on the same activity,
# so they are dropped as noise rather than misattributed.
LEGISLATION_DROP_FRAGMENTS = {
    'jobs act', 'america act', 'competes', 'act', 'bill', 'legislation',
    'appropriations', 'appropriations act', 'reconciliation', 'reconciliation act',
    'tax act', 'energy act', 'health act', 'defense act', 'budget act',
    # Tail of "Full-Year Continuing Appropriations and Extensions Act, 20XX"
    # (and successors) — co-occurs with the real H.R./P.L. number on the same
    # activity, so the fragment carries no identity of its own.
    'extensions act',
    # Tail of every "<Subcommittee>, and Related Agencies Appropriations Act"
    # title — the subject (Interior, Agriculture, CJS, ...) is cut off.
    'related agencies appropriations act',
}

# Fragment shapes too varied for the exact set above. Any tag that STARTS
# with "Related Agencies" lost its subcommittee subject ("Related Agencies
# Act", "Related Agencies Subcommittee Appropriations Act", ...), and a bare
# code-section / U.S.C. / C.F.R. citation ("Section 232", "49 USC 22907") is a
# provision of some statute, not a bill: without the statute's name it is
# ambiguous ("Section 301" exists in dozens of laws), and the statute itself,
# when named, is extracted as its own tag.
LEGISLATION_DROP_PATTERNS = [
    re.compile(r'^related\s+agenc(?:y|ies)\b', re.I),
    re.compile(r'^(?:section|sec\.?)\s+[0-9][0-9A-Za-z\-()]*$', re.I),
    re.compile(r'^\d+\s+(?:U\.?\s*S\.?\s*C|C\.?\s*F\.?\s*R)\.?\s+\S+$', re.I),
]

# Congress-scoped bill numbers and public-law numbers that are the same law as
# a named act above. Kept deliberately to landmark, unambiguous laws; recurring
# titles (appropriations, NDAA) stay as scoped numbers since their bare names
# are year-ambiguous; trends group them by vehicle instead (_load_vehicles).
# NOTE: H.R. 5376 (117th) is intentionally absent — it was the vehicle for
# BOTH Build Back Better and the Inflation Reduction Act, so the bare number is
# genuinely ambiguous; only the enacted P.L. 117-169 maps to IRA.
LEGISLATION_ALIASES = {
    # One Big Beautiful Bill Act (119th)
    'H.R. 1 (119th Congress)': 'One Big Beautiful Bill Act',
    'P.L. 119-21': 'One Big Beautiful Bill Act',
    # Lower Energy Costs Act (118th) / For the People Act (117th) — H.R. 1 reuse
    'H.R. 1 (118th Congress)': 'Lower Energy Costs Act',
    'H.R. 1 (117th Congress)': 'For the People Act',
    'H.R. 1 (116th Congress)': 'For the People Act',  # original 2019 version, same title
    # Fiscal Responsibility Act of 2023 (118th)
    'H.R. 3746 (118th Congress)': 'Fiscal Responsibility Act of 2023',
    'P.L. 118-5': 'Fiscal Responsibility Act of 2023',
    # Inflation Reduction Act (117th) — enacted P.L. only
    'P.L. 117-169': 'Inflation Reduction Act',
    # Infrastructure Investment and Jobs Act (117th)
    'H.R. 3684 (117th Congress)': 'Infrastructure Investment and Jobs Act',
    'P.L. 117-58': 'Infrastructure Investment and Jobs Act',
    # CHIPS and Science Act (117th)
    'H.R. 4346 (117th Congress)': 'CHIPS and Science Act',
    'P.L. 117-167': 'CHIPS and Science Act',
    # American Rescue Plan Act (117th)
    'H.R. 1319 (117th Congress)': 'American Rescue Plan Act',
    'P.L. 117-2': 'American Rescue Plan Act',
    # U.S. Innovation and Competition Act / America COMPETES (117th)
    'S. 1260 (117th Congress)': 'U.S. Innovation and Competition Act',
    'H.R. 4521 (117th Congress)': 'America COMPETES Act',
    # CLEAN Future Act (117th) — H.R. 1512, Pallone's House climate bill, never
    # enacted; folds the bare number and spelling variants into the name.
    'H.R. 1512 (117th Congress)': 'CLEAN Future Act',
    # Moving Forward Act (116th) — ~$1.5T infrastructure bill, H.R. 2, passed
    # the House 2020, never enacted; folds the bare number into the name.
    'H.R. 2 (116th Congress)': 'Moving Forward Act',
    # Lower Drug Costs Now Act (116th) — H.R. 3, the Elijah E. Cummings
    # drug-pricing bill, passed the House in 2019, never enacted.
    'H.R. 3 (116th Congress)': 'Lower Drug Costs Now Act',
    # CARES Act & Families First (116th)
    'H.R. 748 (116th Congress)': 'CARES Act',
    'S. 3548 (116th Congress)': 'CARES Act',  # original Senate CARES vehicle
    'P.L. 116-136': 'CARES Act',
    'H.R. 6201 (116th Congress)': 'Families First Coronavirus Response Act',
    'P.L. 116-127': 'Families First Coronavirus Response Act',
    'H.R. 6800 (116th Congress)': 'Heroes Act',
    # Tax Cuts and Jobs Act (115th)
    'H.R. 1 (115th Congress)': 'Tax Cuts and Jobs Act',
    'P.L. 115-97': 'Tax Cuts and Jobs Act',
}


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f"{n}{suffix}"


# Recurring annual legislation (the NDAA, intelligence authorization, the
# twelve regular appropriations bills, continuing resolutions, omnibus
# packages) gets new House and Senate numbers every fiscal year, so a
# year-over-year comparison by bill identity reads each renumbering as one
# bill collapsing and another surging. Trends, alerts and their series
# therefore count these as one vehicle per kind: rules/legislation_vehicles.json
# lists each fiscal year's bill numbers and the name forms filers use.
# Unlisted identities are unchanged.
VEHICLES_PATH = Path(__file__).resolve().parent / "rules" / "legislation_vehicles.json"
# Around each listed name: chamber / fiscal-year prefixes ("Senate FY2027
# National Defense Authorization Act") and a year suffix ("..., 2026",
# "... of 2026", "... for Fiscal Year 2027").
_VEHICLE_PREFIX = r"(?:(?:House|Senate|FY\d{4}|Fiscal Year \d{4})\s+)*"
_VEHICLE_SUFFIX = (r"(?:,?\s+(?:of\s+)?(?:FY\s*)?(?:19|20)\d\d"
                   r"|\s+for\s+Fiscal\s+Years?\s+(?:19|20)\d\d(?:(?:,\s*|,?\s+and\s+)(?:19|20)\d\d)*)?")


@lru_cache(maxsize=None)
def _load_vehicles(path: Path = VEHICLES_PATH) -> tuple[dict, tuple]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    vehicles = data["vehicles"]
    bills = {}
    for bill, congress, _fiscal_year, vehicle, *_note in data["bills"]:
        identity = f"{bill} ({_ordinal(congress)} Congress)"
        bills[LEGISLATION_ALIASES.get(identity, identity)] = vehicles[vehicle]["label"]
    names = tuple((re.compile(f"{_VEHICLE_PREFIX}(?:{pattern}){_VEHICLE_SUFFIX}", re.I), v["label"])
                  for v in vehicles.values() for pattern in v.get("names", []))
    return bills, names


@lru_cache(maxsize=None)
def legislation_vehicle(identity: str, path: Path = VEHICLES_PATH) -> str:
    """The recurring vehicle a normalized identity belongs to, else itself."""
    bills, names = _load_vehicles(path)
    if identity in bills:
        return bills[identity]
    for pattern, label in names:
        if pattern.fullmatch(identity):
            return label
    return identity


def group_vehicles(identities, path: Path = VEHICLES_PATH) -> list[str]:
    """One activity's identities with recurring bills folded into their
    vehicle, each counted once."""
    out = []
    for identity in identities:
        vehicle = legislation_vehicle(identity, path) if identity else identity
        if vehicle and vehicle not in out:
            out.append(vehicle)
    return out


def _congress_for_year(year: int) -> int:
    # The Nth Congress convenes in odd year 1789 + 2(N-1).
    return (year - 1789) // 2 + 1


# A capitalized title word immediately before a landmark-law match means the
# tag names a different act that only ends with the landmark's short name.
_TITLE_WORD_RE = re.compile(r"^(?:[A-Z][a-z'’]+|[A-Z]{2,})$")


def _known_act(tag: str) -> str | None:
    for pattern, canonical in KNOWN_ACT_PATTERNS:
        for match in pattern.finditer(tag):
            prev = re.search(r'(\S+)\s*$', tag[:match.start()])
            if (prev and _TITLE_WORD_RE.match(prev.group(1))
                    and prev.group(1).lower() not in ('the', 'a', 'an')):
                continue
            return canonical
    return None


# ── Bill-title index ──
# The rules extractor (12_extract_rules.py) captures a legislation name as a
# run of up to eight Capitalized tokens ending in "Act" — copied verbatim here.
# A title containing a lowercase word or longer than eight words is therefore
# captured only as its TAIL ("Farm, Food, and National Security Act of 2026"
# -> "National Security Act of 2026"; "21st Century ROAD to Housing Act" ->
# "Housing Act"), and consecutive names in an unpunctuated list run together
# ("REPORT Act GUARD Act"). Replaying the same regex over every official title
# in bill_reference gives, per name key, the bills whose title the name is
# (exact) or is the extractor-truncated tail of (tails). A name cited after an
# article inside a title ("to amend the Clean Water Act") is an existing law,
# not a truncation, and is skipped.
EXTRACTOR_ACT_RE = re.compile(
    r"\b[A-Z][A-Za-z0-9'&,\-]+(?:\s+[A-Z][A-Za-z0-9'&,\-]+){0,7}\s+Act(?:\s+of\s+\d{4})?\b")
_YEAR_TAIL_RE = re.compile(r'(?:,\s*|\s+of\s+|\s+)((?:19|20)\d\d)$', re.I)
_ARTICLE_BEFORE_RE = re.compile(r'\b(?:the|an?)\s+(?:\S+\s+)?$', re.I)
_TITLE_REST_RE = re.compile(r'[\s.]*(?:,?\s*(?:of\s+)?((?:19|20)\d\d))?[\s.]*$', re.I)


def _name_key(text: str) -> tuple[str, str | None]:
    """(case/punctuation-free core, trailing year) of an act name."""
    text = (text or '').replace('’', "'").strip(' .,;:')
    year = None
    match = _YEAR_TAIL_RE.search(text)
    if match:
        year, text = match.group(1), text[:match.start()]
    text = re.sub(r'^(?:the|an?)\s+', '', text, flags=re.I)
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text.lower()).split()), year


class _TitleIndex:
    def __init__(self, reference: dict):
        self.exact = defaultdict(set)    # name key -> {(congress, kind, number, year)}
        self.tails = defaultdict(set)
        self.titles = {}                 # (congress, kind, number) -> title
        self.cache = {}
        for (congress, kind, number), value in reference.items():
            title = (value[1] if value else '') or ''
            if not title or title.endswith('…'):
                continue
            title = title.replace('’', "'")
            bill = (congress, kind, number)
            key, year = _name_key(title)
            self.exact[key].add(bill + (year,))
            self.titles[bill] = title
            for match in EXTRACTOR_ACT_RE.finditer(title):
                before = title[:match.start()]
                rest = _TITLE_REST_RE.fullmatch(title[match.end():])
                if not before.strip() or not rest or _ARTICLE_BEFORE_RE.search(before):
                    continue
                capture_key, capture_year = _name_key(match.group(0))
                self.tails[capture_key].add(bill + (capture_year or rest.group(1),))

    def names_bill(self, name: str, bill: tuple) -> bool:
        """True when `name` is bill's title, or the extractor's truncation of it."""
        cache_key = (name, bill)
        if cache_key not in self.cache:
            key, year = _name_key(name)
            self.cache[cache_key] = any(
                b[:3] == bill and not (year and b[3] and b[3] != year)
                for table in (self.exact, self.tails) for b in table.get(key, ()))
        return self.cache[cache_key]

    def spelling(self, name: str, congress: int | None) -> str:
        """The official spelling of a name that is the full title of a bill
        in `congress` (else the one before)."""
        key, year = _name_key(name)
        for c in ((congress, congress - 1) if congress else ()):
            titles = sorted(self.titles[b[:3]] for b in self.exact.get(key, ())
                            if b[0] == c and b[3] == year)
            if titles:
                return Counter(titles).most_common(1)[0][0]
        return name


_TITLE_INDEXES: dict = {}


def _title_index(reference: dict) -> _TitleIndex:
    entry = _TITLE_INDEXES.get(id(reference))
    if entry is None or entry[0] is not reference:
        if len(_TITLE_INDEXES) > 8:
            _TITLE_INDEXES.clear()
        entry = _TITLE_INDEXES[id(reference)] = (reference, _TitleIndex(reference))
    return entry[1]


def _bill_of(identity: str) -> tuple | None:
    match = BILL_IDENTITY_RE.fullmatch(identity)
    if not match:
        return None
    prefix, number, congress = match.groups()
    return int(congress), next(k for k, v in BILL_TYPES.items() if v == prefix), int(number)


# Words that continue an act's own name after an inner "Act" ("Endangered
# Species Act Amendments Act", "No Surprises Act Enforcement Act").
_ACT_COMPOUND_WORDS = {
    'amendment', 'amendments', 'reauthorization', 'enforcement', 'modernization',
    'improvement', 'improvements', 'extension', 'implementation', 'restoration',
    'repeal', 'compliance', 'clarification', 'technical', 'expansion',
}
_LIST_LEAD_RE = re.compile(r'^(?:(?:and|or|&|the|act|acts|bill|bills)\s+)+', re.I)


def split_legislation_tag(raw: str, *, reference: dict | None = None) -> list[str]:
    """Split one raw extracted tag into the act names it actually contains.

    The extractor's capitalized-run regex glues unpunctuated lists together
    ("Report Act Guard Act", "Act ENFORCE Act", "Bill CONSENT Act") and
    comma lists of capitalized non-act items onto an act ("Amtrak Funding,
    SBA Funding, CHIPS Act"). Split after every inner "Act" unless the joined
    span is a known title or landmark law, or the next word continues the same
    name (_ACT_COMPOUND_WORDS); within a piece keep only the comma item that
    carries the act; drop leading leftovers ("Act", "Bill", "and", "the").
    """
    tag = normalize_tag(raw)
    if not tag:
        return []
    tokens = tag.split(' ')
    ends = [i for i, t in enumerate(tokens[:-1])
            if t.rstrip(',;').lower() == 'act'
            and tokens[i + 1].rstrip(',;').lower() not in _ACT_COMPOUND_WORDS | {'of'}
            and not re.match(r'^(?:19|20)\d\d\b', tokens[i + 1])]
    if not ends and ',' not in tag and not _LIST_LEAD_RE.match(tag):
        return [tag]
    index = _title_index(load_reference() if reference is None else reference)
    segments, start = [], 0
    while start < len(tokens):
        candidates = [e for e in ends if e >= start] + [len(tokens) - 1]
        stop = candidates[0]
        for later in candidates[1:]:  # inner "Act"s of one longer known name
            span = ' '.join(tokens[start:later + 1]).rstrip(',;')
            if _name_key(span)[0] in index.exact or _known_act(span):
                stop = later
        segments.append(' '.join(tokens[start:stop + 1]).strip(' ,;'))
        start = stop + 1
    out = []
    for segment in segments:
        if ',' in segment and not (_known_act(segment) or _name_key(segment)[0] in index.exact):
            pieces = [p.strip() for p in segment.split(',')]
            # Keep a trailing year qualifier ("...Act, 2026") with its act.
            if len(pieces) > 1 and re.fullmatch(r'(?:19|20)\d\d', pieces[-1]):
                pieces = pieces[:-2] + [pieces[-2] + ', ' + pieces[-1]]
            segment = pieces[-1]
        segment = _LIST_LEAD_RE.sub('', segment).strip(' ,;')
        if segment:
            out.append(segment)
    return out


# Name -> bill folding learned from the filings themselves. A name-only tag
# ("SPEED Act", "Housing Act", "National Security Act of 2026") folds into a
# numbered bill B of the same Congress when B's official title is that name
# or truncates to it (_TitleIndex), and at least half of the name's
# occurrences in that Congress sit on activities that also cite B by number.
# Titles alone can't decide: four 119th-Congress bills are titled "SPEED Act"
# and dozens of titles end in "Housing Act", while statutes such as "Higher
# Education Act" also end many titles but are cited on their own — they never
# reach the co-citation share, so they are left alone.
NAME_ALIAS_MIN_OCCURRENCES = 5
NAME_ALIAS_MIN_SHARE = 0.5


def learn_name_aliases(rows, reference: dict) -> dict:
    """rows: (report year, raw legislation tag list) per activity.
    Returns {(name, congress): numbered identity}.

    Bare numbers are scoped by report year alone here (no posted-date
    check), which keeps the pass to one cached normalization per distinct
    tag; a mis-scoped number would also have to carry the name's title to
    count, so the approximation can't create an alias on its own."""
    index = _title_index(reference)
    totals, co = Counter(), defaultdict(Counter)
    normalized = {}
    for year, raw_tags in rows:
        if not year:
            continue
        legs = []
        for raw in raw_tags or []:
            cache_key = (raw, year)
            if cache_key not in normalized:
                normalized[cache_key] = [
                    leg for part in split_legislation_tag(raw, reference=reference)
                    if (leg := normalize_legislation(part, year, reference=reference))]
            legs.extend(leg for leg in normalized[cache_key] if leg not in legs)
        bills = [(leg, _bill_of(leg)) for leg in legs]
        congress = _congress_for_year(year)
        for leg, bill in bills:
            if bill:
                continue
            totals[(leg, congress)] += 1
            for other, other_bill in bills:
                if other_bill and other_bill[0] == congress and index.names_bill(leg, other_bill):
                    co[(leg, congress)][other] += 1
    aliases = {}
    for name_congress, counts in co.items():
        ranked = counts.most_common(2)
        top, hits = ranked[0]
        total = totals[name_congress]
        if (total >= NAME_ALIAS_MIN_OCCURRENCES and hits >= NAME_ALIAS_MIN_SHARE * total
                and (len(ranked) == 1 or ranked[1][1] < hits)):
            aliases[name_congress] = top
    return aliases


_LEARNED_ALIASES = None


def _learned_name_aliases() -> dict:
    """Aliases learned once per process from all current filings."""
    global _LEARNED_ALIASES
    if _LEARNED_ALIASES is None:
        with get_db() as conn:
            rows = conn.execute("""
                SELECT f.year, e.legislation
                FROM activity_extractions_rules e
                JOIN activities a ON e.activity_id = a.id
                JOIN filings f ON a.filing_id = f.id
                WHERE f.is_current = 1 AND e.legislation IS NOT NULL
                  AND e.legislation != '[]'
            """).fetchall()
        _LEARNED_ALIASES = learn_name_aliases(
            ((y, json.loads(leg)) for y, leg in rows), load_reference())
    return _LEARNED_ALIASES


def normalize_legislation_tags(raw_tags, year: int | None = None,
                               filing_date: str | None = None, *,
                               reference: dict | None = None,
                               unresolved: Counter | None = None,
                               aliases: dict | None = None) -> list[str]:
    """One activity's raw legislation tags -> distinct canonical identities.

    Splits mashed tags, normalizes each name, folds name-only tags through
    the learned aliases (production default; pass aliases={} to disable),
    and drops a name that only repeats (or truncates) the title of a bill the
    same activity cites by number ("H.R. 6644 21st Century ROAD to Housing
    Act" counts once, as H.R. 6644).
    """
    ref = load_reference() if reference is None else reference
    if aliases is None:
        aliases = _learned_name_aliases() if reference is None else {}
    congress = _congress_for_year(year) if year else None
    out = []
    for raw in raw_tags or []:
        for part in split_legislation_tag(raw, reference=ref):
            leg = normalize_legislation(part, year, filing_date, reference=reference,
                                        unresolved=unresolved)
            leg = aliases.get((leg, congress), leg)
            if leg and leg not in out:
                out.append(leg)
    index = _title_index(ref)
    bills = [b for b in map(_bill_of, out) if b]
    if not bills:
        return out
    return [leg for leg in out
            if _bill_of(leg) or not any(index.names_bill(leg, b) for b in bills)]


def public_law(number: str, reference: dict | None = None) -> str:
    """A public law is the same law as the bill that enacted it, so it folds
    into that bill's identity ("P.L. 119-4" -> H.R. 1968, 119th Congress)
    when the GovInfo law record is held (bill_reference.public_law_reference).
    Curated aliases win; an unknown law keeps its P.L. number. Like bill
    numbers, laws are looked up only on the production path (reference None);
    a caller-supplied bill reference means no law table."""
    pl = f"P.L. {number}"
    if pl in LEGISLATION_ALIASES:
        return LEGISLATION_ALIASES[pl]
    congress, law = (int(part) for part in number.split('-'))
    bill = (load_public_laws() if reference is None else {}).get((congress, law))
    if bill and bill[1] in BILL_TYPES:
        return _bill_identity(bill)
    return pl


def _bill_identity(bill: tuple) -> str:
    congress, kind, number = bill
    base = f"{BILL_TYPES[kind]} {number} ({_ordinal(congress)} Congress)"
    return LEGISLATION_ALIASES.get(base, base)


def normalize_legislation(value: str, year: int | None = None,
                          filing_date: str | None = None, *,
                          reference: dict | None = None,
                          unresolved: Counter | None = None) -> str:
    """Normalize legislation tags to stable, non-colliding identities.

    year: the filing's report year, used to scope bare bill numbers to a
    Congress C. For bare numbers, keep C only if introduced by filing_date
    (the posted date); otherwise use C-1 when that number exists there, else
    keep C and count an unresolved occurrence by posted month. Missing dates
    retain C and are unresolved. Explicit "of 20XX" / "(NNNth Congress)"
    qualifiers win, and a recognized act NAME wins over any number.
    Reference absence/outages retain scoped identities and remain auditable.
    """
    tag = normalize_tag(value)
    if not tag:
        return ''

    tag = re.sub(r'^[`"\']+|[`"\']+$', '', tag).strip()
    tag = re.sub(r'\s+', ' ', tag).strip(' ,;:.()[]{}')
    tag = re.sub(r'^(?:issues?\s+related\s+to\s+)(?:the\s+)?', '', tag, flags=re.IGNORECASE).strip()
    tag = re.sub(r'^(?:related\s+to\s+)(?:the\s+)?', '', tag, flags=re.IGNORECASE).strip()
    # Strip a leading article so "the Equality Act" folds with "Equality Act"
    # rather than being dropped by the bare-article noise rule below.
    tag = re.sub(r'^(?:the|an?)\s+', '', tag, flags=re.IGNORECASE).strip()
    tag = re.sub(r'^year\s+(continuing appropriations and extensions)$', r'\1', tag, flags=re.IGNORECASE)
    tag = tag.strip(' ,;:.()[]{}')
    if not tag:
        return ''

    # 1) A recognized act NAME in the tag beats any number in the same tag.
    canonical = _known_act(tag)
    if canonical:
        return canonical

    # 2) Generic truncation fragments carry no identity — drop as noise.
    # A trailing year qualifier doesn't rescue a fragment ("Extensions Act of
    # 2025", "Appropriations Act, 2025" are as identity-free as the bare
    # forms), so strip it before the lookup.
    fragment_probe = tag.lower().strip(' .,;:')
    fragment_probe_no_year = re.sub(
        r'[,\s]+(?:of\s+)?(?:19|20)\d\d$', '', fragment_probe
    ).strip(' .,;:')
    if fragment_probe in LEGISLATION_DROP_FRAGMENTS or \
            fragment_probe_no_year in LEGISLATION_DROP_FRAGMENTS:
        return ''
    if any(p.search(tag) for p in LEGISLATION_DROP_PATTERNS):
        return ''

    # Explicit qualifiers override the filing year for number scoping.
    scope_year = year
    year_qual = re.search(r'\bof\s+(19|20)(\d\d)\b', tag)
    if year_qual:
        scope_year = int(year_qual.group(1) + year_qual.group(2))
    congress_qual = re.search(r'\b(\d{2,3})(?:st|nd|rd|th)\s+Congress\b', tag, flags=re.IGNORECASE)
    congress = int(congress_qual.group(1)) if congress_qual else (
        _congress_for_year(scope_year) if scope_year else None)

    def scoped(prefix: str, number: str) -> str:
        selected = congress
        number = str(int(number))
        if congress and not (year_qual or congress_qual):
            ref = load_reference() if reference is None else reference
            kind = next(k for k, v in BILL_TYPES.items() if v == prefix)
            current = ref.get((congress, kind, int(number)))
            posted = str(filing_date or '')[:10]
            try:
                datetime.strptime(posted, '%Y-%m-%d')
            except ValueError:
                posted = ''
            if posted and current and current[0] <= posted:
                pass
            elif posted and (congress - 1, kind, int(number)) in ref:
                selected = congress - 1
            elif unresolved is not None:
                unresolved[posted[:7] if posted else 'unknown'] += 1
        base = f"{prefix} {number}"
        if selected:
            base = f"{base} ({_ordinal(selected)} Congress)"
        return LEGISLATION_ALIASES.get(base, base)

    # Resolutions must be tested before H.R./S. bill forms. Accept dotted,
    # spaced and compact chamber/type spellings, including trailing titles.
    resolution = re.search(
        r'\b([HS])\.?\s*(?:(J|Con)\.?\s*)?Res\.?\s*(\d{1,5})\b',
        tag, flags=re.IGNORECASE)
    if resolution:
        chamber, variant, number = resolution.groups()
        kind = chamber.lower() + (variant or '').lower() + 'res'
        return scoped(BILL_TYPES[kind], number)

    hr_any = re.search(r'\bH\.?\s*R\.?\s*(\d{1,5})\b', tag, flags=re.IGNORECASE)
    if hr_any:
        return scoped("H.R.", hr_any.group(1))

    senate_any = re.search(r'(?<![A-Za-z])S\.?\s*(\d{1,5})\b', tag, flags=re.IGNORECASE)
    if senate_any:
        return scoped("S.", senate_any.group(1))

    pl_any = re.search(r'\bP\.?\s*L\.?\s*(\d{1,3}-\d{1,5})\b', tag, flags=re.IGNORECASE)
    if pl_any:
        return public_law(pl_any.group(1), reference)

    compact = re.sub(r'[^A-Za-z0-9-]', '', tag).upper()

    hr_match = re.match(r'^HR(\d+)$', compact)
    if hr_match:
        return scoped("H.R.", hr_match.group(1))

    senate_match = re.match(r'^S(\d+)$', compact)
    if senate_match:
        return scoped("S.", senate_match.group(1))

    pl_match = re.match(r'^PL(\d+-\d+)$', compact)
    if pl_match:
        return public_law(pl_match.group(1), reference)

    lower = tag.lower()
    if lower in LEGISLATION_NOISE_EXACT:
        return ''
    if lower.startswith('and '):  # leftover conjunction fragment ("and extensions")
        return ''
    if lower.endswith(' and extensions') and 'appropriations' not in lower:
        return ''

    words = re.findall(r"[A-Za-z0-9']+", tag)
    if len(words) == 1 and len(words[0]) <= 2:
        return ''

    # Unify fiscal-year spellings so "FY27 NDAA" and "FY2027 NDAA" are one tag
    tag = re.sub(r'\bFY\s*(\d{2})\b(?!\d)', lambda m: f"FY20{m.group(1)}", tag, flags=re.IGNORECASE)
    tag = re.sub(r'\bFY\s*(20\d\d)\b', r'FY\1', tag, flags=re.IGNORECASE)

    # A name that is some bill's full official title takes the official
    # spelling, so "Report Act" and "REPORT Act" are one identity.
    if re.search(r'\bact\b', tag, flags=re.IGNORECASE):
        tag = _title_index(load_reference() if reference is None else reference).spelling(tag, congress)

    return tag


def display_topic(value: str) -> str:
    tag = normalize_tag(value)
    if not tag:
        return ""
    if tag in TOPIC_LABELS:
        return TOPIC_LABELS[tag]
    if tag.startswith("general_"):
        return f"General: {_humanize_slug(tag.removeprefix('general_'))}"
    return _humanize_slug(tag)


def is_general_topic(value: str) -> bool:
    return normalize_tag(value).startswith("general_")


def display_domain(value: str) -> str:
    tag = normalize_tag(value)
    if not tag:
        return ""
    return COARSE_TOPIC_LABELS.get(tag, _humanize_slug(tag))


def _as_of_filter(alias: str = 'f') -> str:
    """SQL predicate selecting the filing that was CURRENT AS OF a cutoff
    date: the latest filing (filing_date, then id — mirroring
    recompute_is_current's ordering) within its (registrant, client, year,
    quarter) supersession group among filings posted on or before the
    cutoff. Bind the cutoff date TWICE.

    Plain `is_current = 1 AND filing_date <= cutoff` is wrong for dated
    legs: a filing amended AFTER the cutoff has is_current=0 (dropped)
    while its amendment fails the date cap — so organizations whose
    filings were later amended vanish from the leg entirely (Meta's $5.8M
    Q2 2025 filing, amended that October, read as ~$40K)."""
    return f'''substr({alias}.filing_date, 1, 10) <= ?
            AND NOT EXISTS (
                SELECT 1 FROM filings f2
                WHERE f2.registrant_id = {alias}.registrant_id
                  AND f2.client_id = {alias}.client_id
                  AND f2.year = {alias}.year AND f2.quarter = {alias}.quarter
                  AND substr(f2.filing_date, 1, 10) <= ?
                  AND (f2.filing_date > {alias}.filing_date
                       OR (f2.filing_date = {alias}.filing_date AND f2.id > {alias}.id))
            )'''


# ─── Dollar-total conventions ───
#
# Every exported dollar figure (headline, stats, time series, organization
# movers, tag "associated income", organization detail) is built from the
# same per-filing amounts under the same three rules:
#
# 1. Verified-erroneous filers (clients_norm.EXCLUDED_CLIENT_KEYS) are left
#    out entirely — their filings and their amounts.
# 2. Self-filer de-duplication (OpenSecrets' convention). An organization
#    that files its own report (is_self_filer = 1) reports total lobbying
#    EXPENSES, which under the LDA already include what it paid outside
#    firms; those firms' reports for the same client and report quarter
#    restate part of the same money. So for each canonical client and
#    report quarter with a self-filed report in the snapshot, the outside
#    filings' amounts are not added (they still count as filings and still
#    list as the client's firms, flagged included_in_self_report).
# 3. Dated (quarter-to-date) legs choose WHICH filings count as of their
#    cutoff, but take the amount — and self-filer flag — from the group's
#    current row, so a later amendment's corrected figure applies to both
#    legs of a comparison alike.

_client_key = lru_cache(maxsize=None)(canonical_client_key)


def self_filed_duplicate_ids(filings) -> set:
    """Outside-firm filings whose amount is already inside the client's
    own (self-filed) report for the same period.

    filings: (filing_id, canonical client key, period, is_self_filer) for
    ONE snapshot of counted filings (a leg, or all current filings); period
    is any hashable report-quarter label. Filings with no client key never
    match."""
    filings = list(filings)
    self_filed = {(key, period) for _, key, period, is_self in filings
                  if key and is_self == 1}
    return {fid for fid, key, period, is_self in filings
            if key and is_self != 1 and (key, period) in self_filed}


def _excluded_client_filter(conn, alias: str = 'f') -> str:
    """SQL predicate dropping verified-erroneous filers (rule 1 above)."""
    ids = [row[0] for row in conn.execute('SELECT id, name FROM clients')
           if _client_key(row[1] or '') in EXCLUDED_CLIENT_KEYS]
    if not ids:
        return '1 = 1'
    return f"{alias}.client_id NOT IN ({','.join(str(int(i)) for i in ids)})"


def _snapshot_filings(conn, year: int | None = None, quarter: int | None = None,
                      through: str | None = None) -> dict:
    """{filing id: row} for the filings one snapshot counts — every current
    filing (year/quarter None), one report quarter's current filings, or one
    quarter as of `through` — with the dollar conventions above applied.

    Each row carries year, quarter, client_name, key (canonical client),
    is_self_filer, income (the amount as filed, from the group's current
    row; None when unknown), included_in_self_report, and counted_income
    (the amount every dollar total uses: 0 when included_in_self_report)."""
    where = ['f.year IS NOT NULL', 'f.quarter BETWEEN 1 AND 4', _excluded_client_filter(conn)]
    params: list = []
    if year is not None:
        where.append('f.year = ? AND f.quarter = ?')
        params += [year, quarter]
    if through:
        where.append(_as_of_filter('f'))
        params += [through, through]
        amounts = '''CASE WHEN cur.id IS NOT NULL THEN cur.income ELSE f.income END AS income,
                     CASE WHEN cur.id IS NOT NULL THEN cur.is_self_filer ELSE f.is_self_filer END AS is_self_filer'''
        join = '''LEFT JOIN filings cur ON cur.registrant_id = f.registrant_id
                    AND cur.client_id = f.client_id AND cur.year = f.year
                    AND cur.quarter = f.quarter AND cur.is_current = 1'''
    else:
        where.append('f.is_current = 1')
        amounts = 'f.income AS income, f.is_self_filer AS is_self_filer'
        join = ''
    rows = conn.execute(f'''
        SELECT f.id, f.year, f.quarter, c.name, {amounts}
        FROM filings f JOIN clients c ON c.id = f.client_id {join}
        WHERE {' AND '.join(where)}
    ''', params).fetchall()
    out = {}
    for fid, y, q, client_name, income, is_self in rows:
        out[fid] = {'year': y, 'quarter': q, 'client_name': client_name,
                    'key': _client_key(client_name or ''), 'income': income,
                    'is_self_filer': is_self}
    duplicates = self_filed_duplicate_ids(
        (fid, r['key'], (r['year'], r['quarter']), r['is_self_filer']) for fid, r in out.items())
    for fid, r in out.items():
        r['included_in_self_report'] = fid in duplicates
        r['counted_income'] = 0.0 if fid in duplicates else (r['income'] or 0.0)
    return out


def _quarter_ended(year: int, quarter: int, anchor: datetime) -> bool:
    """A report period has ended once its last calendar day is before the
    data-through date (anchor is max filing_date + 1 day). Only termination
    reports can exist for a period still running, so such stubs are never a
    quarter's total."""
    return _quarter_end_date(year, quarter) < anchor - timedelta(days=1)


def _quarter_totals(conn) -> tuple[datetime, dict]:
    """(anchor, {(year, quarter): {'filings', 'income'}}) over every ENDED
    report quarter — the one source for stats.json and timeseries.json
    quarter figures, so the two always agree."""
    anchor = _anchor_today(conn)
    totals = defaultdict(lambda: {'filings': 0, 'income': 0.0})
    for row in _snapshot_filings(conn).values():
        if not _quarter_ended(row['year'], row['quarter'], anchor):
            continue
        t = totals[(row['year'], row['quarter'])]
        t['filings'] += 1
        t['income'] += row['counted_income']
    return anchor, dict(totals)


def get_extraction_counts(year: int, quarter: int, through: str = None) -> dict:
    """Get counts of topics, entities, legislation from extractions for one
    report quarter — the filings labeled (year, quarter), regardless of when
    they were submitted. `through` optionally caps by filing_date (inclusive)
    for quarter-to-date legs, so a partial quarter can be compared like-for-
    like against the same point in the prior year's filing cycle."""
    with get_db() as conn:
        params: list = [year, quarter]
        if through:
            # Dated leg: reconstruct the state AS OF the cutoff (day
            # granularity — the through-date's filings are included on both
            # legs) rather than filtering today's is_current by date, which
            # drops any filing amended after the cutoff.
            current_filter = _as_of_filter('f')
            params.extend([through, through])
        else:
            current_filter = 'f.is_current = 1'

        sql = f'''
            SELECT f.id as filing_id, f.sopr_filing_id as filing_uuid, f.year as filing_year,
                   e.topics, e.entities, e.legislation,
                   f.filing_date, c.name as client_name, r.name as registrant_name
            FROM activity_extractions_rules e
            JOIN activities a ON e.activity_id = a.id
            JOIN filings f ON a.filing_id = f.id
            JOIN clients c ON f.client_id = c.id
            JOIN registrants r ON f.registrant_id = r.id
            WHERE e.coarse_topic IS NOT NULL
            AND f.year = ? AND f.quarter = ?
            AND {current_filter}
        '''
        # The leg's counted filings, with the shared dollar conventions
        # (exclusions, self-filer de-duplication, current-row amounts). A
        # row whose filing isn't in it belongs to a verified-erroneous filer:
        # its activities and non-dollar "income" would pollute every tag
        # they brush against.
        snapshot = _snapshot_filings(conn, year, quarter, through)
        rows = [r for r in query_to_dicts(conn, sql, tuple(params)) if r['filing_id'] in snapshot]

    # Tagged activities per filing: a filing's counted amount is spread
    # evenly over them to rank organizations by the money attached to a
    # tag's activities, not by their whole report (which put the largest
    # all-issue filer at the top of every topic).
    tagged_activities = Counter(r['filing_id'] for r in rows)

    def make_agg() -> _Agg:
        return _Agg(
            counts=Counter(),
            income=defaultdict(float),
            income_seen_filing_ids=defaultdict(set),
            client_keys=defaultdict(set),
            client_income=defaultdict(Counter),
            client_raw_names=defaultdict(lambda: defaultdict(Counter)),
        )

    # Count occurrences (counts are "mentions"/activity-level, not filings)
    topics = make_agg()
    entities = make_agg()
    legislation = make_agg()
    topic_examples = defaultdict(dict)
    entity_examples = defaultdict(dict)
    legislation_examples = defaultdict(dict)

    def add_example(bucket: defaultdict, tag: str, filing_id: int, filing_date: str, client_name: str, registrant_name: str, filing_uuid: str = None):
        if not tag or not filing_id:
            return
        if filing_id in bucket[tag]:
            return
        example = {
            'id': filing_id,
            'uuid': filing_uuid,  # official LDA filing UUID — links to the Senate record
            'date': filing_date,
            'client': client_name,
            'registrant': registrant_name,
            'income': snapshot[filing_id]['income'] or 0,
        }
        if snapshot[filing_id]['included_in_self_report']:
            # Amount as filed, but already inside the client's own report.
            example['included_in_self_report'] = True
        bucket[tag][filing_id] = example

    def record(agg: _Agg, tag: str, client_name: str, filing_id: int, share: float):
        """One activity's mention of a tag: the filing's counted income
        joins the tag's associated income once per filing; the activity's
        allocated share joins the organization's tag amount (ranking); the
        organization is keyed by its canonical (name-variant-folded)
        identity."""
        agg.counts[tag] += 1
        if filing_id not in agg.income_seen_filing_ids[tag]:
            agg.income[tag] += snapshot[filing_id]['counted_income']
            agg.income_seen_filing_ids[tag].add(filing_id)
        key = snapshot[filing_id]['key'] if client_name else ''
        if key:
            agg.client_keys[tag].add(key)
            agg.client_raw_names[tag][key][client_name] += 1
            agg.client_income[tag][key] += share

    for row in rows:
        filing_id = row['filing_id']
        filing_uuid = row.get('filing_uuid')
        client = row.get('client_name')
        registrant = row.get('registrant_name')
        filing_date = row.get('filing_date')
        share = snapshot[filing_id]['counted_income'] / tagged_activities[filing_id]

        seen_topics = set()
        for topic in json.loads(row['topics'] or '[]'):
            if is_general_topic(topic):
                continue
            topic = display_topic(topic)
            if not topic:
                continue
            if topic in seen_topics:
                topics.counts[topic] += 1
                continue
            seen_topics.add(topic)
            record(topics, topic, client, filing_id, share)
            add_example(topic_examples, topic, filing_id, filing_date, client, registrant, filing_uuid)

        seen_entities = set()
        for entity in json.loads(row['entities'] or '[]'):
            entity = normalize_tag(entity)
            if not entity:
                continue
            if entity.upper() in EXCLUDED_ENTITY_CHAMBERS:
                # Structural noise — every filing tags the chamber(s) it
                # lobbied, so "Congress"/"Senate"/"House" swamp every window
                # without telling readers anything about what's moving.
                continue
            if entity in seen_entities:
                entities.counts[entity] += 1
                continue
            seen_entities.add(entity)
            record(entities, entity, client, filing_id, share)
            add_example(entity_examples, entity, filing_id, filing_date, client, registrant, filing_uuid)

        seen_leg = set()
        for leg in group_vehicles(normalize_legislation_tags(
                json.loads(row['legislation'] or '[]'), row.get('filing_year'), filing_date)):
            if not leg or leg in seen_leg:
                # Aliases of one law (number, name, P.L.) collapse to a single
                # canonical tag; count it once per activity.
                continue
            seen_leg.add(leg)
            record(legislation, leg, client, filing_id, share)
            add_example(legislation_examples, leg, filing_id, filing_date, client, registrant, filing_uuid)

    def top_clients(agg: _Agg, limit: int = 10) -> dict:
        """Top clients per tag, ranked by the counted income allocated to
        their activities that carry the tag, rendered as display names with
        name-variant fragmentation folded."""
        result = {}
        for tag, income_counter in agg.client_income.items():
            ranked = sorted(income_counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
            names = []
            for key, _ in ranked:
                raw_counter = agg.client_raw_names[tag].get(key) or Counter()
                names.append(display_client_name(list(raw_counter.elements())))
            result[tag] = names
        return result

    def client_counts_by_tag(agg: _Agg) -> dict:
        return {tag: len(keys) for tag, keys in agg.client_keys.items()}

    def finalize_examples(buckets: defaultdict, limit: int = 8) -> dict:
        result = {}
        for tag, filings in buckets.items():
            ordered = sorted(
                filings.values(),
                key=lambda x: (x.get('date') or '', x.get('income') or 0),
                reverse=True
            )
            result[tag] = ordered[:limit]
        return result

    return {
        'topics': topics.counts,
        'entities': entities.counts,
        'legislation': legislation.counts,
        'topic_clients': top_clients(topics),
        'topic_income': dict(topics.income),
        'topic_client_count': client_counts_by_tag(topics),
        'entity_clients': top_clients(entities),
        'entity_income': dict(entities.income),
        'entity_client_count': client_counts_by_tag(entities),
        'legislation_clients': top_clients(legislation),
        'legislation_income': dict(legislation.income),
        'legislation_client_count': client_counts_by_tag(legislation),
        'topic_examples': finalize_examples(topic_examples),
        'entity_examples': finalize_examples(entity_examples),
        'legislation_examples': finalize_examples(legislation_examples),
        'total_rows': len(rows)
    }


def _anchor_today(conn) -> datetime:
    """The dashboard's "as of" date: the newest filing in the DB, not the wall
    clock. Anchoring windows and quarter math here (rather than to
    date('now')) keeps them consistent with stats.date_range.end and avoids
    silently emptying the dashboard if ingestion stalls."""
    max_date = conn.execute(
        'SELECT MAX(filing_date) FROM filings WHERE filing_date IS NOT NULL'
    ).fetchone()[0]
    if max_date:
        # +1 day so lexicographic BETWEEN covers the whole as-of day
        return datetime.strptime(max_date[:10], '%Y-%m-%d') + timedelta(days=1)
    return datetime.now()


def _quarter_end_date(year: int, quarter: int) -> datetime:
    month = quarter * 3
    last_day = calendar.monthrange(year, month)[1]
    return datetime(year, month, last_day)


def _prev_quarter(year: int, quarter: int) -> tuple[int, int]:
    if quarter == 1:
        return year - 1, 4
    return year, quarter - 1


def _latest_complete_quarter(anchor: datetime) -> tuple[int, int]:
    """A report quarter counts as "complete" once the anchor date is more
    than 40 days past its calendar end. The statutory LDA deadline is the
    20th of the following month, but late filers keep trickling in for
    another few weeks after that, so the newest quarter is still filling in
    right up to (and a bit past) its deadline."""
    year = anchor.year
    quarter = (anchor.month - 1) // 3 + 1
    while True:
        end = _quarter_end_date(year, quarter)
        if anchor > end + timedelta(days=40):
            return year, quarter
        year, quarter = _prev_quarter(year, quarter)


def _quarters_back_list(end_year: int, end_quarter: int, count: int) -> list[tuple[int, int]]:
    """The `count` report quarters ending at (end_year, end_quarter),
    oldest first."""
    out = []
    y, q = end_year, end_quarter
    for _ in range(count):
        out.append((y, q))
        y, q = _prev_quarter(y, q)
    out.reverse()
    return out


def _next_quarter(year: int, quarter: int) -> tuple[int, int]:
    if quarter == 4:
        return year + 1, 1
    return year, quarter + 1


# A quarter-to-date frame with fewer current filings than this is flagged
# thin_data so the UI can note "early in the filing cycle". A full quarter
# runs ~20k filings; the weeks right after a quarter closes see a few hundred
# to a couple thousand early filers.
THIN_DATA_MIN_FILINGS = 2000


def _frame_specs(conn) -> dict:
    """The two comparison frames every dashboard view shares. Both are
    year-over-year and report-quarter based (never rolling filing-date
    windows, which measure filing-clerk timing in a quarterly regime):

    - quarter: latest COMPLETE report quarter vs the same quarter a year
      earlier. The headline frame.
    - qtd: the current PARTIAL report quarter so far (filings labeled with
      that quarter, posted on or before the data-through date) vs the same
      quarter last year capped at the same point in its filing cycle
      (data-through minus 365 days — same month/day). Like-for-like even
      mid-cycle, because both legs are equally early.

    Each leg is a (year, quarter, through) triple consumable by
    get_extraction_counts.
    """
    anchor = _anchor_today(conn)
    through = anchor - timedelta(days=1)  # _anchor_today is max filing_date + 1
    cy, cq = _latest_complete_quarter(anchor)
    ny, nq = _next_quarter(cy, cq)
    through_str = through.strftime('%Y-%m-%d')
    baseline_through_str = (through - timedelta(days=365)).strftime('%Y-%m-%d')
    return {
        'quarter': {
            'key': 'quarter',
            'label': f'Q{cq} {cy}',
            'baseline_label': f'Q{cq} {cy - 1}',
            'complete': True,
            'current': (cy, cq, None),
            'baseline': (cy - 1, cq, None),
        },
        'qtd': {
            'key': 'qtd',
            'label': f'Q{nq} {ny} so far',
            'baseline_label': f'same point in Q{nq} {ny - 1}',
            'complete': False,
            'through': through_str,
            'current': (ny, nq, through_str),
            'baseline': (ny - 1, nq, baseline_through_str),
        },
    }


def _filing_count(conn, year: int, quarter: int, through: str = None) -> int:
    # is_current = 1: a superseded original shouldn't inflate the filing
    # count for a period whose real latest-word filing is its amendment.
    # Verified-erroneous filers are left out, as from every other figure.
    excluded = _excluded_client_filter(conn, 'f')
    if through:
        # Day-granularity, as-of-cutoff reconstruction (see _as_of_filter).
        return conn.execute(
            f'SELECT COUNT(*) FROM filings f WHERE f.year = ? AND f.quarter = ? '
            f'AND {_as_of_filter("f")} AND {excluded}',
            (year, quarter, through, through),
        ).fetchone()[0]
    return conn.execute(
        f'SELECT COUNT(*) FROM filings f WHERE f.year = ? AND f.quarter = ? '
        f'AND f.is_current = 1 AND {excluded}',
        (year, quarter),
    ).fetchone()[0]


def confidence_label(count: int, baseline_count: int, share_delta_pp: float) -> str:
    # Wave-1 thresholds required agreement across two baselines (prior
    # period + year-ago). With one YoY baseline the volume gates stay and
    # the delta gate uses the yoy leg's old threshold. abs() because big
    # decliners are now first-class stories, not noise — so the medium
    # volume gate reads the larger leg: a tag falling from 300 mentions to
    # none is as well-evidenced as one rising from none to 300.
    if count >= 50 and baseline_count >= 50 and abs(share_delta_pp) >= 0.35:
        return 'high'
    if max(count, baseline_count) >= 25 and abs(share_delta_pp) >= 0.15:
        return 'medium'
    return 'low'


# Maps a calc_change `key` to the get_extraction_counts dict key holding
# per-tag distinct-organization counts (irregular suffixes: "topics" ->
# "topic_client_count", not "topics_client_count").
CLIENT_COUNT_KEYS = {
    'topics': 'topic_client_count',
    'entities': 'entity_client_count',
    'legislation': 'legislation_client_count',
}


def calc_change(
    current: dict,
    baseline: dict,
    key: str,
    min_count: int = 1,
    max_items: int = 500
) -> tuple[list, dict]:
    """Year-over-year share change per tag over BOTH legs' tags, so a tag
    that fell to zero ranks as a decliner instead of vanishing. min_count
    applies to the larger leg."""
    current_counts = current[key]
    baseline_counts = baseline[key]
    current_total = current.get('total_rows', 0)
    baseline_total = baseline.get('total_rows', 0)

    client_count_key = CLIENT_COUNT_KEYS.get(key)
    current_client_counts = current.get(client_count_key, {}) or {} if client_count_key else {}
    baseline_client_counts = baseline.get(client_count_key, {}) or {} if client_count_key else {}

    results = []
    dropped_min = 0
    for item in set(current_counts) | set(baseline_counts):
        count = current_counts.get(item, 0)
        baseline_count = baseline_counts.get(item, 0)
        if max(count, baseline_count) < min_count:
            dropped_min += 1
            continue

        current_share = (count / current_total * 100) if current_total else 0
        baseline_share = (baseline_count / baseline_total * 100) if baseline_total else 0
        share_delta_pp = current_share - baseline_share
        ratio = (count / baseline_count) if baseline_count > 0 else None
        confidence = confidence_label(count, baseline_count, share_delta_pp)

        # Change + a small scale term so a big tag edges out a tiny one at
        # equal delta. Ranking uses |score| so collapses surface alongside
        # surges — a topic losing half its share is as much a story as one
        # doubling.
        score = share_delta_pp + min(count / 2000, 1) * 0.1

        results.append({
            'name': item,
            'count': count,
            'baseline_count': baseline_count,
            'client_count': current_client_counts.get(item, 0),
            'baseline_client_count': baseline_client_counts.get(item, 0),
            'current_share_pct': round(current_share, 3),
            'baseline_share_pct': round(baseline_share, 3),
            'share_delta_pp': round(share_delta_pp, 3),
            'ratio': round(ratio, 3) if ratio is not None else None,
            'score': round(score, 4),
            'confidence': confidence,
        })

    sorted_results = sorted(
        results,
        key=lambda x: (-abs(x['score']), -x['count'], x['name'])
    )
    capped_results = sorted_results[:max_items]
    meta = {
        'unique_current': len(current_counts),
        'unique_baseline_only': len(set(baseline_counts) - set(current_counts)),
        'min_count': min_count,
        'dropped_min_count': dropped_min,
        'ranked': len(sorted_results),
        'exported': len(capped_results),
    }
    return capped_results, meta


def compute_trends() -> dict:
    """Compute year-over-year trend data for the two report-quarter frames."""
    with get_db() as conn:
        specs = _frame_specs(conn)
        frame_meta = {}
        for frame_key, spec in specs.items():
            frame_meta[frame_key] = {
                'key': spec['key'],
                'label': spec['label'],
                'baseline_label': spec['baseline_label'],
                'complete': spec['complete'],
                'current_filings': _filing_count(conn, *spec['current']),
                'baseline_filings': _filing_count(conn, *spec['baseline']),
            }
            if not spec['complete']:
                frame_meta[frame_key]['through'] = spec['through']
                frame_meta[frame_key]['thin_data'] = (
                    frame_meta[frame_key]['current_filings'] < THIN_DATA_MIN_FILINGS
                )

    datasets = {
        frame_key: {
            'current': get_extraction_counts(*spec['current']),
            'baseline': get_extraction_counts(*spec['baseline']),
        }
        for frame_key, spec in specs.items()
    }

    def keep_for(top_list: list[dict], mapping: dict) -> dict:
        if not mapping:
            return {}
        names = {x.get('name') for x in (top_list or []) if x.get('name')}
        return {k: mapping[k] for k in names if k in mapping}

    result = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'frames': frame_meta,
        'topics': {},
        'entities': {},
        'legislation': {},
        'topic_clients': {},
        'topic_income': {},
        'topic_examples': {},
        'entity_clients': {},
        'entity_income': {},
        'entity_examples': {},
        'legislation_clients': {},
        'legislation_income': {},
        'legislation_examples': {},
        'selection_meta': {},
    }

    for frame_key, parts in datasets.items():
        current = parts['current']
        baseline = parts['baseline']

        topics, topics_meta = calc_change(current, baseline, 'topics', min_count=1, max_items=500)
        entities, entities_meta = calc_change(current, baseline, 'entities', min_count=1, max_items=500)
        legislation, legislation_meta = calc_change(current, baseline, 'legislation', min_count=5, max_items=500)

        result['frames'][frame_key]['current_total_mentions'] = current.get('total_rows', 0)
        result['frames'][frame_key]['baseline_total_mentions'] = baseline.get('total_rows', 0)

        result['topics'][frame_key] = topics
        result['entities'][frame_key] = entities
        result['legislation'][frame_key] = legislation
        result['selection_meta'][frame_key] = {
            'topics': topics_meta,
            'entities': entities_meta,
            'legislation': legislation_meta,
        }

        result['topic_clients'][frame_key] = keep_for(topics, current.get('topic_clients', {}))
        result['topic_income'][frame_key] = keep_for(topics, current.get('topic_income', {}))
        result['topic_examples'][frame_key] = keep_for(topics, current.get('topic_examples', {}))

        result['entity_clients'][frame_key] = keep_for(entities, current.get('entity_clients', {}))
        result['entity_income'][frame_key] = keep_for(entities, current.get('entity_income', {}))
        result['entity_examples'][frame_key] = keep_for(entities, current.get('entity_examples', {}))

        result['legislation_clients'][frame_key] = keep_for(legislation, current.get('legislation_clients', {}))
        result['legislation_income'][frame_key] = keep_for(legislation, current.get('legislation_income', {}))
        result['legislation_examples'][frame_key] = keep_for(legislation, current.get('legislation_examples', {}))

    return result


def generate_alerts(
    trends: dict,
    frame: str = 'quarter',
    min_share_delta_pp: float = 0.25,
    min_count: int = 25
) -> list:
    """Generate alerts from the complete-quarter frame's YoY share changes."""
    alerts = []
    categories = [
        ('topics', 'topic', 'topic_clients', 'topic_income'),
        ('entities', 'entity', 'entity_clients', 'entity_income'),
        ('legislation', 'legislation', 'legislation_clients', 'legislation_income'),
    ]
    baseline_label = trends.get('frames', {}).get(frame, {}).get('baseline_label', 'same quarter last year')

    for trend_key, category, client_key, income_key in categories:
        for item in trends.get(trend_key, {}).get(frame, []):
            count = item.get('count', 0)
            delta = item.get('share_delta_pp', 0) or 0
            # Volume gate on the larger leg, so a collapse to zero alerts.
            if max(count, item.get('baseline_count', 0) or 0) < min_count:
                continue
            if abs(delta) < min_share_delta_pp:
                continue

            clients = trends.get(client_key, {}).get(frame, {}).get(item['name'], [])[:5]
            income = trends.get(income_key, {}).get(frame, {}).get(item['name'], 0)
            alerts.append({
                'type': 'signal',
                'category': category,
                'name': item['name'],
                'current_count': count,
                'baseline_count': item.get('baseline_count', 0),
                'share_delta_pp': round(delta, 3),
                'signal_confidence': item.get('confidence', 'low'),
                'top_clients': clients,
                'total_income': income,
                'headline': generate_headline(item, category, baseline_label),
            })

    confidence_rank = {'high': 0, 'medium': 1, 'low': 2}
    alerts.sort(
        key=lambda x: (
            confidence_rank.get(x.get('signal_confidence', 'low'), 2),
            -abs(x.get('share_delta_pp', 0)),
            -x.get('current_count', 0),
        )
    )
    return alerts[:20]


def generate_headline(item: dict, category: str, baseline_label: str) -> str:
    """Generate a readable headline for a YoY quarter alert."""
    name = item['name']
    delta = item.get('share_delta_pp', 0) or 0
    direction = 'up' if delta >= 0 else 'down'
    magnitude = abs(delta)
    count = item.get('count', 0)

    if category == 'topic':
        return f"'{name}' share {direction} {magnitude:.2f} pp vs {baseline_label} ({count} mentions)"
    if category == 'entity':
        return f"{name} attention {direction} {magnitude:.2f} pp vs {baseline_label} ({count} mentions)"
    return f"{name} share {direction} {magnitude:.2f} pp vs {baseline_label} ({count} mentions)"


def get_stats() -> dict:
    """Get summary statistics."""
    with get_db() as conn:
        total_filings = conn.execute('SELECT COUNT(*) FROM filings').fetchone()[0]
        total_activities = conn.execute('SELECT COUNT(*) FROM activities').fetchone()[0]
        total_extracted = conn.execute('SELECT COUNT(*) FROM activity_extractions_rules').fetchone()[0]

        date_range = conn.execute('''
            SELECT MIN(filing_date), MAX(filing_date) FROM filings
            WHERE filing_date IS NOT NULL
        ''').fetchone()

        # Per-quarter filings and income under the shared dollar conventions
        # (current filings only, verified-erroneous filers out, self-filer
        # de-duplication), ended report periods only — the same figures as
        # timeseries.json and the organization-mover quarter totals.
        anchor, totals = _quarter_totals(conn)

    # Latest COMPLETE report quarter vs the same quarter a year ago — the
    # headline "$X.XB, +Y% vs Qn last year" figure. The `quarters` breakdown
    # also includes the still-filling newest quarter.
    complete_year, complete_quarter = _latest_complete_quarter(anchor)
    baseline_year = complete_year - 1
    # The partial quarter is the one FOLLOWING the latest complete quarter
    # by the calendar — not max(year, quarter) in the data, which a
    # handful of legitimate early termination reports for future periods
    # would skew (e.g. a 3T filed in April).
    partial_year, partial_quarter = _next_quarter(complete_year, complete_quarter)
    empty = {'filings': 0, 'income': 0.0}
    current = totals.get((complete_year, complete_quarter), empty)
    baseline = totals.get((baseline_year, complete_quarter), empty)
    current_income = round(current['income'], 2)
    baseline_income = round(baseline['income'], 2)
    current_filings = current['filings']
    baseline_filings = baseline['filings']
    quarters = [
        (y, q, totals[(y, q)]['filings'], round(totals[(y, q)]['income'], 2))
        for y, q in sorted(totals, reverse=True)[:8]
    ]

    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'total_filings': total_filings,
        'total_activities': total_activities,
        'total_extracted': total_extracted,
        'extracted_pct': round(total_extracted / total_activities * 100, 1) if total_activities > 0 else 0,
        'extraction_source': 'deterministic_rules',
        'date_range': {
            'start': date_range[0] if date_range else None,
            'end': date_range[1] if date_range else None
        },
        'quarters': [
            {'year': q[0], 'quarter': q[1], 'filings': q[2], 'income': q[3]}
            for q in quarters
        ],
        'latest_complete_quarter': {
            'year': complete_year,
            'quarter': complete_quarter,
            'label': f'Q{complete_quarter} {complete_year}',
            'income': current_income,
            'filings': current_filings,
            'yoy_income': baseline_income,
            'yoy_filings': baseline_filings,
            'income_change_pct': _pct_change(current_income, baseline_income),
        },
        'current_partial_quarter': {
            'year': partial_year,
            'quarter': partial_quarter,
            'label': f'Q{partial_quarter} {partial_year}',
            'filings': totals.get((partial_year, partial_quarter), empty)['filings'],
        },
    }


def get_recent_filings(limit: int = 300) -> list:
    """Get recent filings with extractions."""
    with get_db() as conn:
        sql = '''
            WITH recent AS (
                SELECT id, sopr_filing_id, filing_date, income, year, quarter, client_id, registrant_id
                FROM filings
                WHERE filing_date IS NOT NULL AND is_current = 1
                ORDER BY filing_date DESC
                LIMIT ?
            )
            SELECT
                f.id, f.sopr_filing_id AS filing_uuid, f.filing_date, f.income, f.year, f.quarter,
                c.name as client_name, r.name as registrant_name,
                e.coarse_topic AS domain, e.topics, e.entities, e.legislation
            FROM recent f
            JOIN clients c ON f.client_id = c.id
            JOIN registrants r ON f.registrant_id = r.id
            LEFT JOIN activities a ON a.filing_id = f.id
            LEFT JOIN activity_extractions_rules e ON e.activity_id = a.id
        '''
        rows = query_to_dicts(conn, sql, (limit,))

    by_filing = {}
    for row in rows:
        fid = row['id']
        client_name = row.get('client_name')
        if client_name and canonical_client_key(client_name) in EXCLUDED_CLIENT_KEYS:
            continue
        if fid not in by_filing:
            by_filing[fid] = {
                'id': fid,
                'uuid': row.get('filing_uuid'),
                'date': row['filing_date'],
                'client': row['client_name'],
                'registrant': row['registrant_name'],
                'income': row['income'],
                'year': row['year'],
                'quarter': row['quarter'],
                'domain_counts': Counter(),
                'topics': Counter(),
                'general_topics': Counter(),
                'entities': Counter(),
                'legislation': Counter(),
            }

        rec = by_filing[fid]
        domain = display_domain(row.get('domain'))
        if domain:
            rec['domain_counts'][domain] += 1

        for t in json.loads(row.get('topics') or '[]'):
            topic = display_topic(t)
            if topic:
                if is_general_topic(t):
                    rec['general_topics'][topic] += 1
                else:
                    rec['topics'][topic] += 1
        for e in json.loads(row.get('entities') or '[]'):
            entity = normalize_tag(e)
            if entity:
                rec['entities'][entity] += 1
        for legislation in normalize_legislation_tags(json.loads(row.get('legislation') or '[]'),
                                                      row.get('year'), row.get('filing_date')):
            if legislation:
                rec['legislation'][legislation] += 1

    filings = []
    for rec in by_filing.values():
        domain = rec['domain_counts'].most_common(1)[0][0] if rec['domain_counts'] else None
        topic_counts = rec['topics'] if rec['topics'] else rec['general_topics']
        filings.append({
            'id': rec['id'],
            'uuid': rec.get('uuid'),
            'date': rec['date'],
            'client': rec['client'],
            'registrant': rec['registrant'],
            'income': rec['income'],
            'year': rec['year'],
            'quarter': rec['quarter'],
            'domain': domain,
            'domains': [d for d, _ in rec['domain_counts'].most_common(3)],
            'topics': [t for t, _ in topic_counts.most_common(12)],
            'entities': [e for e, _ in rec['entities'].most_common(12)],
            'legislation': [l for l, _ in rec['legislation'].most_common(12)],
        })

    filings.sort(key=lambda f: f.get('date') or '', reverse=True)
    return filings[:limit]



# CPI-U (all urban consumers, SA) monthly index from FRED's public CSV
# endpoint — no API key. Used to offer constant-dollar figures in the UI.
CPI_CSV_URL = 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=CPIAUCSL'


def fetch_cpi_deflators(quarters: list[dict], prior: dict | None = None) -> dict | None:
    """Constant-dollar multipliers for the exported quarters:
    {'base_year': 2025, 'factors': {'2020 Q1': 1.27, ...}}.

    Base = the latest calendar year with a full 12 months of CPI prints, so
    the "constant N dollars" label advances by itself each year. A quarter
    with no CPI print yet (the one still being reported) carries the latest
    monthly value forward. On any fetch/parse failure the previous export's
    deflators are reused so the dashboard feature never flickers off."""
    import urllib.request
    try:
        with urllib.request.urlopen(CPI_CSV_URL, timeout=30) as resp:
            text = resp.read().decode('utf-8')
        monthly = {}
        for line in text.splitlines()[1:]:
            date_s, _, val = line.partition(',')
            val = val.strip()
            if not val or val == '.':
                continue
            y, m, _ = date_s.split('-')
            monthly[(int(y), int(m))] = float(val)
        if not monthly:
            raise ValueError('empty CPI series')

        base_year = max(y for (y, m) in monthly if m == 12)
        # Average over the months that exist: CPI months can genuinely be
        # missing (October 2025 was never published due to the government
        # shutdown), and that must not disable the whole feature.
        base_vals = [monthly[(base_year, m)] for m in range(1, 13) if (base_year, m) in monthly]
        base = sum(base_vals) / len(base_vals)
        latest_print = monthly[max(monthly)]

        def quarter_cpi(year: int, quarter: int) -> float:
            vals = [monthly.get((year, m)) for m in range(quarter * 3 - 2, quarter * 3 + 1)]
            vals = [v for v in vals if v]
            return sum(vals) / len(vals) if vals else latest_print

        return {
            'base_year': base_year,
            'series': 'CPIAUCSL',
            'factors': {
                q['label']: round(base / quarter_cpi(q['year'], q['quarter']), 4)
                for q in quarters
            },
        }
    except Exception as e:
        print(f'  Warning: CPI fetch failed ({e}); '
              f'{"carrying forward prior deflators" if prior else "no deflators exported"}')
        return prior


def get_time_series(quarters_back: int = 20, topics_to_track: set[str] | None = None,
                    track_names: dict | None = None) -> dict:
    """Get report-quarter time series data for charts.

    track_names: optional {'entities': set, 'legislation': set}
    of names to emit quarterly series for (in addition to topics).
    """
    def percentile(values: list[int], q: float) -> int:
        if not values:
            return 0
        ordered = sorted(values)
        idx = int(round((len(ordered) - 1) * q))
        idx = max(0, min(idx, len(ordered) - 1))
        return int(ordered[idx])

    def pct_change(current: float, baseline: float) -> float | None:
        if baseline == 0:
            return None
        return round((current - baseline) / baseline * 100, 1)

    with get_db() as conn:
        # Ended report quarters under the shared dollar conventions — the
        # same figures as stats.json (see _quarter_totals).
        anchor, totals = _quarter_totals(conn)
        excluded = _excluded_client_filter(conn, 'f')
    quarter_rows = [
        {'year': y, 'quarter': q, 'q_index': y * 4 + q,
         'filings': totals[(y, q)]['filings'], 'income': round(totals[(y, q)]['income'], 2)}
        for y, q in sorted(totals)[-quarters_back:]
    ]

    if not quarter_rows:
        return {
            'quarters': [],
            'top_topics': [],
            'tracked_topics': [],
            'topic_series': {},
            'entity_series': {},
            'legislation_series': {},
            'context': {
                'period_count': 0,
                'reporting_note': 'Each point represents a report quarter from filing metadata.',
            },
        }

    min_q_index = int(quarter_rows[0]['q_index'])
    max_q_index = int(quarter_rows[-1]['q_index'])

    with get_db() as conn:
        topic_rows = query_to_dicts(
            conn,
            f'''
            SELECT
                (f.year * 4 + f.quarter) AS q_index,
                f.year AS filing_year,
                f.filing_date,
                e.topics, e.entities, e.legislation
            FROM activity_extractions_rules e
            JOIN activities a ON e.activity_id = a.id
            JOIN filings f ON a.filing_id = f.id
            WHERE f.year IS NOT NULL
              AND f.quarter BETWEEN 1 AND 4
              AND f.is_current = 1
              AND (f.year * 4 + f.quarter) BETWEEN ? AND ?
              AND {excluded}
            ''',
            (min_q_index, max_q_index),
        )

        # Tagged-activity totals per quarter — the same denominator the
        # frame "share" stat uses (coarse_topic IS NOT NULL), so the UI can
        # render any mention series as a share of its quarter's volume.
        tagged_rows = query_to_dicts(
            conn,
            f'''
            SELECT (f.year * 4 + f.quarter) AS q_index, COUNT(*) AS n
            FROM activity_extractions_rules e
            JOIN activities a ON e.activity_id = a.id
            JOIN filings f ON a.filing_id = f.id
            WHERE e.coarse_topic IS NOT NULL
              AND f.is_current = 1
              AND f.year IS NOT NULL
              AND f.quarter BETWEEN 1 AND 4
              AND (f.year * 4 + f.quarter) BETWEEN ? AND ?
              AND {excluded}
            GROUP BY 1
            ''',
            (min_q_index, max_q_index),
        )
    tagged_by_quarter = {int(r['q_index']): int(r['n']) for r in tagged_rows}

    topic_by_quarter = defaultdict(Counter)
    entity_by_quarter = defaultdict(Counter)
    legislation_by_quarter = defaultdict(Counter)
    unresolved_bills = Counter()
    for row in topic_rows:
        q_index = int(row.get('q_index') or 0)
        if not q_index:
            continue
        for topic in json.loads(row.get('topics') or '[]'):
            if is_general_topic(topic):
                continue
            topic = display_topic(topic)
            if topic:
                topic_by_quarter[q_index][topic] += 1
        for entity in json.loads(row.get('entities') or '[]'):
            entity = normalize_tag(entity)
            if entity:
                entity_by_quarter[q_index][entity] += 1
        seen_leg = set()
        for leg in group_vehicles(normalize_legislation_tags(
                json.loads(row.get('legislation') or '[]'), row.get('filing_year'),
                row.get('filing_date'), unresolved=unresolved_bills)):
            if leg and leg not in seen_leg:
                seen_leg.add(leg)
                legislation_by_quarter[q_index][leg] += 1

    if unresolved_bills:
        print('  Unresolved bill references by posted month (tag occurrences): ' +
              json.dumps(dict(sorted(unresolved_bills.items()))))

    all_topics = Counter()
    for quarter_topics in topic_by_quarter.values():
        all_topics.update(quarter_topics)
    top_topics = [t[0] for t in all_topics.most_common(10)]

    tracked_topics = []
    if topics_to_track:
        for topic in sorted(topics_to_track):
            if topic in all_topics:
                tracked_topics.append(topic)
    for topic in top_topics:
        if topic not in tracked_topics:
            tracked_topics.append(topic)

    quarters = []
    q_indexes = []
    for row in quarter_rows:
        year = int(row.get('year') or 0)
        quarter = int(row.get('quarter') or 0)
        q_indexes.append(int(row.get('q_index') or 0))
        quarters.append({
            'year': year,
            'quarter': quarter,
            'label': f'{year} Q{quarter}',
            'short': f'{str(year)[-2:]}Q{quarter}',
            'filings': int(row.get('filings') or 0),
            'income': float(row.get('income') or 0),
            'mentions': tagged_by_quarter.get(int(row.get('q_index') or 0), 0),
        })

    topic_series = {}
    for topic in tracked_topics:
        topic_series[topic] = [topic_by_quarter[q].get(topic, 0) for q in q_indexes]

    # Quarterly series for the other categories, bounded to the names the
    # trends windows actually surface (so every drawer gets history without
    # exporting the long tail).
    def build_series(by_quarter: defaultdict, names: set[str] | None) -> dict:
        out = {}
        for name in (names or set()):
            series = [by_quarter[q].get(name, 0) for q in q_indexes]
            if any(series):
                out[name] = series
        return out

    track = track_names or {}
    entity_series = build_series(entity_by_quarter, track.get('entities'))
    legislation_series = build_series(legislation_by_quarter, track.get('legislation'))

    quarterly_filings = [int(q.get('filings') or 0) for q in quarters]
    top_quarters = sorted(quarters, key=lambda x: x.get('filings', 0), reverse=True)[:3]

    # Trailing-year comparison over COMPLETE quarters only: the newest
    # quarter is still filling in, and a partial quarter against a full one
    # reads as a false decline.
    cy, cq = _latest_complete_quarter(anchor)
    complete_filings = [int(q['filings']) for q in quarters if (q['year'], q['quarter']) <= (cy, cq)]
    latest_4q_filings = sum(complete_filings[-4:]) if complete_filings else 0
    prior_4q_filings = sum(complete_filings[-8:-4]) if len(complete_filings) >= 8 else 0

    return {
        'quarters': quarters,
        'top_topics': top_topics,
        'tracked_topics': tracked_topics,
        'topic_series': topic_series,
        'entity_series': entity_series,
        'legislation_series': legislation_series,
        'context': {
            'period_count': len(quarters),
            'start_label': quarters[0]['label'],
            'end_label': quarters[-1]['label'],
            'reporting_note': 'Each point is a report quarter from filing metadata (year/quarter), not filing submission date.',
            'quarterly_filings_min': min(quarterly_filings) if quarterly_filings else 0,
            'quarterly_filings_median': percentile(quarterly_filings, 0.5),
            'quarterly_filings_p90': percentile(quarterly_filings, 0.9),
            'quarterly_filings_max': max(quarterly_filings) if quarterly_filings else 0,
            'latest_4q_filings': latest_4q_filings,
            'latest_4q_end_label': f'{cy} Q{cq}',
            'prior_4q_filings': prior_4q_filings if len(complete_filings) >= 8 else None,
            'latest_4q_change_pct': (
                pct_change(latest_4q_filings, prior_4q_filings)
                if len(complete_filings) >= 8 else None
            ),
            'top_report_quarters': [
                {'label': q['label'], 'filings': q['filings']}
                for q in top_quarters
            ],
        },
    }


def compute_client_movers(quarters_back: int = 200) -> dict:
    """Organization-level spend movers: which clients ramped reported
    lobbying income up or down in dollars, under the same two YoY frames as
    the tag views — the latest COMPLETE report quarter vs the same quarter a
    year earlier ('quarter'), and the current partial quarter so far vs the
    same point in last year's filing cycle ('qtd'). This is the story tag
    mention-counts can't tell — mentions are activity-level and don't say who
    is behind them or how much they spent.

    Name-variant fragmentation ("ANTHROPIC" / "ANTHROPIC PBC" / an on-behalf-
    of filer) is folded via clients_norm.canonical_client_key before ranking.
    """
    with get_db() as conn:
        specs = _frame_specs(conn)
        cy, cq, _ = specs['quarter']['current']
        ny, nq, qtd_through = specs['qtd']['current']
        _, _, qtd_baseline_through = specs['qtd']['baseline']

        # Clamp the history window to quarters the DB actually holds — the
        # default quarters_back is deliberately "everything", and padding
        # back past the first ingested quarter would emit decades of zeros.
        first_q_index = conn.execute(
            'SELECT MIN(year * 4 + quarter) FROM filings '
            'WHERE is_current = 1 AND year IS NOT NULL AND quarter BETWEEN 1 AND 4'
        ).fetchone()[0]
        window_quarters = _quarters_back_list(cy, cq, quarters_back)
        if first_q_index is not None:
            window_quarters = [
                (y, q) for y, q in window_quarters if y * 4 + q >= first_q_index
            ]

        def pre_baseline_quarters(year: int, quarter: int) -> list[tuple[int, int]]:
            """The four report quarters immediately before (year, quarter)."""
            out = []
            py, pq = year, quarter
            for _ in range(4):
                py, pq = _prev_quarter(py, pq)
                out.append((py, pq))
            return out

        # New-entrant screens look at the four FULL quarters before each
        # frame's baseline quarter, so "new" means genuinely new, not
        # cyclical.
        frame_pre_baseline = {
            'quarter': {y * 4 + q for y, q in pre_baseline_quarters(cy - 1, cq)},
            'qtd': {y * 4 + q for y, q in pre_baseline_quarters(ny - 1, nq)},
        }

        needed = set(window_quarters) | {
            (cy, cq), (cy - 1, cq), (ny, nq), (ny - 1, nq)
        }
        needed |= set(pre_baseline_quarters(cy - 1, cq)) | set(pre_baseline_quarters(ny - 1, nq))
        q_indexes_needed = [y * 4 + q for y, q in needed]
        min_index, max_index = min(q_indexes_needed), max(q_indexes_needed)

        # Superseded filings included: the qtd legs reconstruct which filing
        # was current AS OF their cutoff dates, which may be a filing that
        # has since been amended (is_current = 0 today). Full-quarter
        # aggregates below still use only is_current rows.
        rows = query_to_dicts(
            conn,
            '''
            SELECT f.id AS filing_id, f.sopr_filing_id AS filing_uuid,
                   f.year, f.quarter, f.income, f.filing_date, f.is_current, f.filing_type,
                   f.registrant_id, f.client_id, f.is_self_filer,
                   c.name AS client_name, r.name AS registrant_name
            FROM filings f
            JOIN clients c ON f.client_id = c.id
            JOIN registrants r ON f.registrant_id = r.id
            WHERE (f.year * 4 + f.quarter) BETWEEN ? AND ?
            ''',
            (min_index, max_index),
        )

        # Per-frame topic profiles, from each frame's CURRENT leg.
        topic_rows_by_frame = {}
        for frame_key, spec in specs.items():
            y, q, through = spec['current']
            params: list = [y, q]
            if through:
                current_filter = _as_of_filter('f')
                params.extend([through, through])
            else:
                current_filter = 'f.is_current = 1'
            sql = f'''
                SELECT c.name AS client_name, e.topics
                FROM activity_extractions_rules e
                JOIN activities a ON e.activity_id = a.id
                JOIN filings f ON a.filing_id = f.id
                JOIN clients c ON f.client_id = c.id
                WHERE f.year = ? AND f.quarter = ? AND {current_filter}
            '''
            topic_rows_by_frame[frame_key] = query_to_dicts(conn, sql, tuple(params))

    FRAME_KEYS = ('quarter', 'qtd')
    current_q_index = {'quarter': cy * 4 + cq, 'qtd': ny * 4 + nq}
    baseline_q_index = {'quarter': (cy - 1) * 4 + cq, 'qtd': (ny - 1) * 4 + nq}

    income_by_key_q = defaultdict(lambda: defaultdict(float))
    filings_by_key_q = defaultdict(lambda: defaultdict(int))
    raw_names = defaultdict(Counter)  # key -> Counter(raw client name)
    # Per-frame leg aggregates. The quarter frame's legs are full-quarter
    # sums; the qtd frame's legs are additionally capped by filing_date so
    # both years are cut at the same point in the filing cycle.
    leg_income = {fk: {'current': defaultdict(float), 'baseline': defaultdict(float)} for fk in FRAME_KEYS}
    leg_filings = {fk: {'current': defaultdict(int), 'baseline': defaultdict(int)} for fk in FRAME_KEYS}
    registrants_current = {fk: defaultdict(Counter) for fk in FRAME_KEYS}
    examples_current = {fk: defaultdict(list) for fk in FRAME_KEYS}

    # As-of winners for the qtd legs: within each (registrant, client)
    # supersession group of the leg's quarter, the latest filing posted on
    # or before the leg's cutoff — the filing that was current at that
    # point in the cycle, even if it has since been amended.
    def as_of_winner_ids(q_index: int, cutoff: str) -> set:
        best = {}
        for row in rows:
            if int(row['year']) * 4 + int(row['quarter']) != q_index:
                continue
            fd = row.get('filing_date')
            if not fd or fd[:10] > cutoff:
                continue
            group = (row['registrant_id'], row['client_id'])
            rank = (fd, int(row['filing_id']))
            if group not in best or rank > best[group][0]:
                best[group] = (rank, int(row['filing_id']))
        return {fid for _, fid in best.values()}

    qtd_current_ids = as_of_winner_ids(current_q_index['qtd'], qtd_through)
    qtd_baseline_ids = as_of_winner_ids(baseline_q_index['qtd'], qtd_baseline_through)

    def leg_membership(row, q_index: int) -> list[tuple[str, str]]:
        legs = []
        if row['is_current']:
            if q_index == current_q_index['quarter']:
                legs.append(('quarter', 'current'))
            if q_index == baseline_q_index['quarter']:
                legs.append(('quarter', 'baseline'))
        fid = int(row['filing_id'])
        if fid in qtd_current_ids:
            legs.append(('qtd', 'current'))
        if fid in qtd_baseline_ids:
            legs.append(('qtd', 'baseline'))
        return legs

    # Rows this view can attribute: a named, non-excluded canonical client.
    rows = [dict(row, key=_client_key(row['client_name'])) for row in rows
            if row.get('client_name')]
    rows = [row for row in rows if row['key'] and row['key'] not in EXCLUDED_CLIENT_KEYS]

    # Each supersession group's CURRENT row supplies the amount and
    # self-filer flag for whichever of its filings a leg counts (rule 3 of
    # the dollar conventions): the qtd legs choose filings as of their
    # cutoffs, but a later amendment's corrected figure applies to both
    # years alike.
    def group_of(row) -> tuple:
        return (row['registrant_id'], row['client_id'], row['year'], row['quarter'])

    current_by_group = {group_of(row): row for row in rows if row['is_current']}

    def amount_row(row) -> dict:
        return current_by_group.get(group_of(row), row)

    leg_rows = {(fk, leg): [] for fk in FRAME_KEYS for leg in ('current', 'baseline')}
    for row in rows:
        q_index = int(row['year']) * 4 + int(row['quarter'])
        for frame_key, leg in leg_membership(row, q_index):
            leg_rows[(frame_key, leg)].append(row)

    def duplicates_in(snapshot: list) -> set:
        """Self-filer de-duplication within one snapshot (rule 2)."""
        return self_filed_duplicate_ids(
            (int(r['filing_id']), r['key'], (r['year'], r['quarter']), amount_row(r)['is_self_filer'])
            for r in snapshot)

    # History series and shared aggregates stay latest-word only.
    current_rows = [row for row in rows if row['is_current']]
    history_duplicates = duplicates_in(current_rows)
    for row in current_rows:
        key = row['key']
        q_index = int(row['year']) * 4 + int(row['quarter'])
        if int(row['filing_id']) not in history_duplicates:
            income_by_key_q[key][q_index] += row.get('income') or 0
        filings_by_key_q[key][q_index] += 1
        raw_names[key][row['client_name']] += 1

    for (frame_key, leg), members in leg_rows.items():
        duplicates = duplicates_in(members)
        for row in members:
            key = row['key']
            amount = amount_row(row).get('income') or 0
            included = int(row['filing_id']) in duplicates
            leg_income[frame_key][leg][key] += 0 if included else amount
            leg_filings[frame_key][leg][key] += 1
            if leg == 'current':
                registrant_name = row.get('registrant_name')
                if registrant_name:
                    registrants_current[frame_key][key][registrant_name] += 1
                example = {
                    'uuid': row.get('filing_uuid'),
                    'date': row.get('filing_date'),
                    'client': row['client_name'],
                    'registrant': registrant_name,
                    'income': amount,
                    'type': row.get('filing_type'),
                }
                if included:
                    # Amount as filed, already inside the client's own report.
                    example['included_in_self_report'] = True
                examples_current[frame_key][key].append(example)

    topics_by_frame_key = {fk: defaultdict(Counter) for fk in FRAME_KEYS}
    for frame_key, topic_rows in topic_rows_by_frame.items():
        for row in topic_rows:
            client_name = row.get('client_name')
            if not client_name:
                continue
            key = canonical_client_key(client_name)
            if not key:
                continue
            for topic in json.loads(row.get('topics') or '[]'):
                if is_general_topic(topic):
                    continue
                label = display_topic(topic)
                if label:
                    topics_by_frame_key[frame_key][key][label] += 1

    FLOOR = 100_000
    NEW_ENTRANT_FLOOR = 250_000

    def build_frame(frame_key: str) -> dict:
        cur_income = leg_income[frame_key]['current']
        base_income = leg_income[frame_key]['baseline']
        cur_filings = leg_filings[frame_key]['current']
        base_filings = leg_filings[frame_key]['baseline']
        pre_baseline_indexes = frame_pre_baseline[frame_key]

        # Frame-level totals across ALL clients (not just exported movers) —
        # for the headline "$1.63B, +10.7% vs Q1 2025" framing.
        quarter_totals = {
            'current_income': round(sum(cur_income.values()), 2),
            'baseline_income': round(sum(base_income.values()), 2),
            'change_pct': _pct_change(sum(cur_income.values()), sum(base_income.values())),
            'current_filings': sum(cur_filings.values()),
            'baseline_filings': sum(base_filings.values()),
            'current_clients': len(cur_filings),
            'baseline_clients': len(base_filings),
        }

        # Per-client current / baseline / pre-baseline aggregates.
        candidates = {}
        for key in set(cur_income) | set(base_income):
            current_income = cur_income.get(key, 0.0)
            baseline_income = base_income.get(key, 0.0)
            if current_income == 0 and baseline_income == 0:
                continue
            pre_baseline_sum = sum(income_by_key_q[key].get(qi, 0.0) for qi in pre_baseline_indexes)
            candidates[key] = {
                'current': current_income,
                'baseline': baseline_income,
                'pre_baseline_sum': pre_baseline_sum,
                'filings_current': cur_filings.get(key, 0),
                'filings_baseline': base_filings.get(key, 0),
            }

        def build_mover(key: str, m: dict) -> dict:
            current_income = m['current']
            baseline_income = m['baseline']
            series = [round(income_by_key_q[key].get(y * 4 + q, 0.0), 2) for y, q in window_quarters]
            registrant_names = [n for n, _ in registrants_current[frame_key][key].most_common(3)]
            examples = sorted(
                examples_current[frame_key].get(key, []),
                key=lambda x: x.get('income') or 0,
                reverse=True,
            )[:5]
            display_name = display_client_name(list(raw_names[key].elements()))
            examples = [dict(ex) for ex in examples]  # legs can share example dicts
            for ex in examples:
                ex['client'] = display_name
                if ex.get('registrant'):
                    ex['registrant'] = display_client_name([ex['registrant']])
            return {
                'key': key,
                'name': display_name,
                'current': round(current_income, 2),
                'baseline': round(baseline_income, 2),
                'delta': round(current_income - baseline_income, 2),
                'ratio': round(current_income / baseline_income, 3) if baseline_income > 0 else None,
                'filings_current': m['filings_current'],
                'filings_baseline': m['filings_baseline'],
                'topics': [t for t, _ in topics_by_frame_key[frame_key].get(key, Counter()).most_common(4)],
                'registrants': [display_client_name([n]) for n in registrant_names],
                'series': series,
                'examples': examples,
            }

        new_entrant_keys = {
            key for key, m in candidates.items()
            if m['baseline'] == 0 and m['pre_baseline_sum'] == 0 and m['current'] >= NEW_ENTRANT_FLOOR
        }

        riser_candidates = [
            (key, m) for key, m in candidates.items()
            if key not in new_entrant_keys
            and max(m['current'], m['baseline']) >= FLOOR
            and (m['current'] - m['baseline']) > 0
        ]
        faller_candidates = [
            (key, m) for key, m in candidates.items()
            if max(m['current'], m['baseline']) >= FLOOR
            and (m['current'] - m['baseline']) < 0
        ]
        new_entrant_candidates = [(key, candidates[key]) for key in new_entrant_keys]

        riser_candidates.sort(key=lambda kv: kv[1]['current'] - kv[1]['baseline'], reverse=True)
        faller_candidates.sort(key=lambda kv: kv[1]['current'] - kv[1]['baseline'])
        new_entrant_candidates.sort(key=lambda kv: kv[1]['current'], reverse=True)

        spec = specs[frame_key]
        curr_y, curr_q, _ = spec['current']
        base_y, base_q, _ = spec['baseline']
        frame = {
            'current_quarter': {
                'year': curr_y, 'quarter': curr_q,
                'label': f'Q{curr_q} {curr_y}',
            },
            'baseline_quarter': {
                'year': base_y, 'quarter': base_q,
                'label': f'Q{base_q} {base_y}',
            },
            'quarter_totals': quarter_totals,
            'risers': [build_mover(k, m) for k, m in riser_candidates[:25]],
            'fallers': [build_mover(k, m) for k, m in faller_candidates[:15]],
            'new_entrants': [build_mover(k, m) for k, m in new_entrant_candidates[:10]],
        }
        # Top spenders by the frame's current leg regardless of movement,
        # minus orgs already exported above — so household names always have
        # drawer data and search hits, mover or not.
        exported_keys = (
            {k for k, _ in riser_candidates[:25]}
            | {k for k, _ in faller_candidates[:15]}
            | {k for k, _ in new_entrant_candidates[:10]}
        )
        major_candidates = sorted(candidates.items(), key=lambda kv: kv[1]['current'], reverse=True)
        frame['majors'] = [
            build_mover(k, m) for k, m in major_candidates[:150] if k not in exported_keys
        ]
        if not spec['complete']:
            frame['through'] = spec['through']
        return frame

    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'frames': {fk: build_frame(fk) for fk in FRAME_KEYS},
        # Shared complete-quarter history for the per-org drawer chart —
        # identical under both frames.
        'quarters': [f'{y} Q{q}' for y, q in window_quarters],
    }


def _pct_change(current: float, baseline: float) -> float | None:
    if baseline is None or baseline == 0:
        return None
    return round((current - baseline) / baseline * 100, 1)


def compute_data_checks(trends: dict, stats: dict | None = None) -> dict:
    """Compute diagnostics to contextualize anomaly detection outputs.

    Mention/share diagnostics read from the complete-quarter frame (the
    dashboard's headline comparison). The rolling 90/180-day filing-date
    windows below are deliberately kept: they measure INGEST health (is the
    pipeline still receiving filings at the expected rate?), which is a
    filing-date question, not a report-quarter comparison.
    """
    today = datetime.now()
    current_end = today.strftime('%Y-%m-%d')
    current_start = (today - timedelta(days=90)).strftime('%Y-%m-%d')
    prev_start = (today - timedelta(days=180)).strftime('%Y-%m-%d')
    prev_end = (today - timedelta(days=90)).strftime('%Y-%m-%d')
    yoy_start = (today - timedelta(days=455)).strftime('%Y-%m-%d')
    yoy_end = (today - timedelta(days=365)).strftime('%Y-%m-%d')

    with get_db() as conn:
        # is_current = 1 throughout: a superseded original was still received
        # on its filing_date, but counting it alongside the amendment/
        # termination that replaced it would double-count one report period's
        # worth of real activity as two, inflating every volume metric below.
        current_filings = conn.execute(
            "SELECT COUNT(*) FROM filings WHERE filing_date BETWEEN ? AND ? AND is_current = 1",
            (current_start, current_end),
        ).fetchone()[0]
        prev_filings = conn.execute(
            "SELECT COUNT(*) FROM filings WHERE filing_date BETWEEN ? AND ? AND is_current = 1",
            (prev_start, prev_end),
        ).fetchone()[0]
        yoy_filings = conn.execute(
            "SELECT COUNT(*) FROM filings WHERE filing_date BETWEEN ? AND ? AND is_current = 1",
            (yoy_start, yoy_end),
        ).fetchone()[0]

        annual_rows = query_to_dicts(
            conn,
            """
            SELECT CAST(strftime('%Y', filing_date) AS INTEGER) AS year, COUNT(*) AS filings
            FROM filings
            WHERE filing_date IS NOT NULL AND is_current = 1
            GROUP BY year
            ORDER BY year
            """,
            (),
        )
        monthly_rows = query_to_dicts(
            conn,
            """
            SELECT
                CAST(strftime('%Y', filing_date) AS INTEGER) AS year,
                CAST(strftime('%m', filing_date) AS INTEGER) AS month,
                COUNT(*) AS filings
            FROM filings
            WHERE filing_date IS NOT NULL
              AND filing_date >= date('now', '-4 years')
              AND is_current = 1
            GROUP BY year, month
            ORDER BY year, month
            """,
            (),
        )
        recent_coverage_row = query_to_dicts(
            conn,
            """
            SELECT
                COUNT(DISTINCT a.id) AS total_activities,
                COUNT(DISTINCT e.activity_id) AS extracted_activities
            FROM activities a
            JOIN filings f ON a.filing_id = f.id
            LEFT JOIN activity_extractions_rules e ON e.activity_id = a.id
            WHERE f.filing_date BETWEEN ? AND ? AND f.is_current = 1
            """,
            (current_start, current_end),
        )
        leg_rows = query_to_dicts(
            conn,
            """
            SELECT e.legislation, f.year AS filing_year, f.filing_date
            FROM activity_extractions_rules e
            JOIN activities a ON e.activity_id = a.id
            JOIN filings f ON a.filing_id = f.id
            WHERE f.filing_date BETWEEN ? AND ?
              AND e.legislation IS NOT NULL
              AND f.is_current = 1
            """,
            (current_start, current_end),
        )

    quarter_frame = trends.get('frames', {}).get('quarter', {})
    frame_label = quarter_frame.get('label', 'latest complete quarter')
    baseline_label = quarter_frame.get('baseline_label', 'same quarter last year')
    current_mentions = quarter_frame.get('current_total_mentions', 0) or 0
    baseline_mentions = quarter_frame.get('baseline_total_mentions', 0) or 0

    monthly_by_month = defaultdict(list)
    for row in monthly_rows:
        month = int(row.get('month') or 0)
        filings = int(row.get('filings') or 0)
        if month:
            monthly_by_month[month].append(filings)

    month_avg = {}
    for month in range(1, 13):
        values = monthly_by_month.get(month, [])
        month_avg[month] = (sum(values) / len(values)) if values else 0

    due_months = {1, 4, 7, 10}
    total_month_avg = sum(month_avg.values())
    due_month_share_pct = round(
        (sum(month_avg[m] for m in due_months) / total_month_avg * 100), 1
    ) if total_month_avg else None
    due_values = [month_avg[m] for m in due_months if month_avg[m] > 0]
    non_due_values = [month_avg[m] for m in range(1, 13) if m not in due_months and month_avg[m] > 0]
    due_month_avg = (sum(due_values) / len(due_values)) if due_values else None
    non_due_month_avg = (sum(non_due_values) / len(non_due_values)) if non_due_values else None
    due_vs_non_due_ratio = round(due_month_avg / non_due_month_avg, 2) if due_month_avg and non_due_month_avg else None

    current_year = today.year
    complete_years = [
        (int(row['year']), int(row['filings']))
        for row in annual_rows
        if row.get('year') is not None and int(row['year']) < current_year
    ]
    secular_change_pct = None
    cagr_pct = None
    secular_start_year = None
    secular_end_year = None
    if len(complete_years) >= 2:
        secular_start_year, start_filings = complete_years[0]
        secular_end_year, end_filings = complete_years[-1]
        if start_filings > 0:
            secular_change_pct = round((end_filings - start_filings) / start_filings * 100, 1)
        span = secular_end_year - secular_start_year
        if start_filings > 0 and span > 0:
            cagr_pct = round((((end_filings / start_filings) ** (1 / span)) - 1) * 100, 2)

    coverage_recent_pct = None
    coverage_all_time_pct = stats.get('extracted_pct') if stats else None
    if recent_coverage_row:
        row = recent_coverage_row[0]
        total_activities = int(row.get('total_activities') or 0)
        extracted_activities = int(row.get('extracted_activities') or 0)
        coverage_recent_pct = round(extracted_activities / total_activities * 100, 1) if total_activities else None

    total_leg_tags = 0
    dropped_leg_tags = 0
    normalized_leg_tags = 0
    for row in leg_rows:
        values = json.loads(row.get('legislation') or '[]')
        for raw in values:
            source = normalize_tag(raw)
            if not source:
                continue
            total_leg_tags += 1
            normalized = normalize_legislation(source, row.get('filing_year'), row.get('filing_date'))
            if not normalized:
                dropped_leg_tags += 1
                continue
            if normalized != source:
                normalized_leg_tags += 1
    dropped_leg_pct = round(dropped_leg_tags / total_leg_tags * 100, 1) if total_leg_tags else None
    normalized_leg_pct = round(normalized_leg_tags / total_leg_tags * 100, 1) if total_leg_tags else None

    # Top-topic concentration in the complete-quarter frame. The exported
    # list is ranked by |score| (decliners surface too), so take the max
    # share rather than assuming the first item has it.
    quarter_topics = trends.get('topics', {}).get('quarter', [])
    top_topic_share = round(max((x.get('current_share_pct', 0) for x in quarter_topics), default=0), 2) if quarter_topics else None
    top5_topic_share = round(
        sum(sorted((x.get('current_share_pct', 0) for x in quarter_topics), reverse=True)[:5]), 2
    ) if quarter_topics else None

    # Latest drift-audit result (01_ingest.py audit-sample): random stored
    # filings re-fetched from the live API. Nonzero missing/mismatch counts
    # are the evidence that would justify building re-verification sweeps;
    # so far none has been observed.
    audit_last = None
    with get_db() as conn:
        try:
            row = conn.execute(
                "SELECT ts, sampled, missing, income_mismatch, activity_mismatch, errors "
                "FROM audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row:
                audit_last = {
                    'ts': row[0], 'sampled': row[1], 'missing': row[2],
                    'income_mismatch': row[3], 'activity_mismatch': row[4],
                    'errors': row[5],
                }
        except Exception:
            pass  # table absent until the first audit runs

    flags = []

    if audit_last and (audit_last['missing'] > 0 or audit_last['income_mismatch'] > 0
                       or audit_last['activity_mismatch'] > 0):
        flags.append({
            'severity': 'high',
            'title': 'Drift between stored filings and live API',
            'detail': (
                f"Audit checked {audit_last['sampled']}: "
                f"{audit_last['missing']} missing from the API, "
                f"{audit_last['income_mismatch']} income mismatches, "
                f"{audit_last['activity_mismatch']} activity-count mismatches."
            ),
        })
    if audit_last and audit_last['errors'] > max(audit_last['sampled'], 1) * 0.1:
        flags.append({
            'severity': 'medium',
            'title': 'Drift audit inconclusive',
            'detail': (
                f"{audit_last['errors']} fetch errors vs {audit_last['sampled']} "
                f"successful checks — the sample may not be trustworthy."
            ),
        })

    mentions_yoy_change = _pct_change(current_mentions, baseline_mentions)
    if mentions_yoy_change is not None and abs(mentions_yoy_change) >= 30:
        severity = 'high' if abs(mentions_yoy_change) >= 50 else 'medium'
        flags.append({
            'severity': severity,
            'title': 'Large quarter-volume shift',
            'detail': f"{frame_label} extracted mentions are {mentions_yoy_change:+.1f}% vs {baseline_label} ({current_mentions:,} vs {baseline_mentions:,}).",
        })

    filings_yoy_change = _pct_change(current_filings, yoy_filings)
    if filings_yoy_change is not None and abs(filings_yoy_change) >= 20:
        severity = 'medium' if abs(filings_yoy_change) >= 35 else 'low'
        flags.append({
            'severity': severity,
            'title': 'Filing-volume baseline drift',
            'detail': f"90d filing count is {filings_yoy_change:+.1f}% vs year-ago ({current_filings:,} vs {yoy_filings:,}).",
        })

    if due_vs_non_due_ratio is not None and due_vs_non_due_ratio >= 1.8:
        severity = 'high' if due_vs_non_due_ratio >= 3 else 'medium'
        flags.append({
            'severity': severity,
            'title': 'Strong seasonal pattern',
            'detail': f"Due-cycle months average {due_vs_non_due_ratio:.2f}x filing volume vs other months.",
        })

    if due_month_share_pct is not None and due_month_share_pct >= 60:
        flags.append({
            'severity': 'medium',
            'title': 'Quarter-cycle concentration',
            'detail': f"{due_month_share_pct:.1f}% of average monthly volume falls in Jan/Apr/Jul/Oct.",
        })

    if (
        coverage_recent_pct is not None
        and coverage_all_time_pct is not None
        and coverage_recent_pct + 3 < coverage_all_time_pct
    ):
        flags.append({
            'severity': 'medium',
            'title': 'Extraction coverage dip',
            'detail': f"Recent 90d coverage is {coverage_recent_pct:.1f}% vs {coverage_all_time_pct:.1f}% all-time.",
        })

    if dropped_leg_pct is not None and dropped_leg_pct >= 5:
        severity = 'high' if dropped_leg_pct >= 10 else 'medium'
        flags.append({
            'severity': severity,
            'title': 'Legislation label noise',
            'detail': f"{dropped_leg_pct:.1f}% of recent legislation tags were dropped as malformed/noise.",
        })

    if top_topic_share is not None and top_topic_share >= 15:
        flags.append({
            'severity': 'low',
            'title': 'Top-topic concentration',
            'detail': f"Top topic accounts for {top_topic_share:.2f}% of {frame_label} extracted mentions (top 5 = {top5_topic_share:.2f}%).",
        })

    severity_counts = {
        'high': sum(1 for f in flags if f.get('severity') == 'high'),
        'medium': sum(1 for f in flags if f.get('severity') == 'medium'),
        'low': sum(1 for f in flags if f.get('severity') == 'low'),
    }
    if severity_counts['high'] > 0:
        status = 'needs_attention'
    elif severity_counts['medium'] > 0:
        status = 'review'
    else:
        status = 'ok'

    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'frame': 'quarter',
        'frame_label': frame_label,
        'status': status,
        'severity_counts': severity_counts,
        'audit_last': audit_last,
        'metrics': {
            'mentions_current_quarter': current_mentions,
            'mentions_baseline_quarter': baseline_mentions,
            'mentions_vs_yoy_pct': mentions_yoy_change,
            'filings_current_90d': current_filings,
            'filings_prev_90d': prev_filings,
            'filings_yoy_90d': yoy_filings,
            'filings_vs_prev_pct': _pct_change(current_filings, prev_filings),
            'filings_vs_yoy_pct': filings_yoy_change,
            'due_vs_non_due_ratio_4y': due_vs_non_due_ratio,
            'due_month_avg_filings': round(due_month_avg, 1) if due_month_avg is not None else None,
            'non_due_month_avg_filings': round(non_due_month_avg, 1) if non_due_month_avg is not None else None,
            'quarter_due_month_share_pct': due_month_share_pct,
            'coverage_recent_90d_pct': coverage_recent_pct,
            'coverage_all_time_pct': coverage_all_time_pct,
            'legislation_dropped_pct': dropped_leg_pct,
            'legislation_normalized_pct': normalized_leg_pct,
            'top_topic_share_pct': top_topic_share,
            'top5_topic_share_pct': top5_topic_share,
            'secular_change_pct': secular_change_pct,
            'secular_cagr_pct': cagr_pct,
            'secular_start_year': secular_start_year,
            'secular_end_year': secular_end_year,
        },
        'flags': flags,
    }


BILL_IDENTITY_RE = re.compile(
    r'^(H\.R\.|S\.|H\.Res\.|S\.Res\.|H\.J\.Res\.|S\.J\.Res\.|H\.Con\.Res\.|S\.Con\.Res\.) '
    r'(\d+) \((\d+)(?:st|nd|rd|th) Congress\)$')


def display_legislation(identity: str) -> str:
    """Enrich labels while retaining the scoped number; curated names win."""
    if identity in LEGISLATION_ALIASES:
        return LEGISLATION_ALIASES[identity]
    match = BILL_IDENTITY_RE.fullmatch(identity)
    if not match:
        return identity
    prefix, number, congress = match.groups()
    kind = next(k for k, v in BILL_TYPES.items() if v == prefix)
    ref = load_reference().get((int(congress), kind, int(number)))
    return f'{identity} — {ref[1]}' if ref and ref[1] else identity


def _export_bill_labels(value):
    """Use the curated-title path (name strings) without adding JSON fields.

    Rewrite both names and keyed series/examples together so every export
    uses the same label and the dashboard can still join details by name.
    Normalization/aggregation identities remain independent of title changes.
    """
    if isinstance(value, str):
        return display_legislation(value)
    if isinstance(value, list):
        return [_export_bill_labels(v) for v in value]
    if isinstance(value, dict):
        return {display_legislation(k): _export_bill_labels(v) for k, v in value.items()}
    return value

# Keep the lazy payload bounded even for organizations with many firms/issues.
CLIENT_DETAIL_LIMIT = 30
CLIENT_ISSUE_TEXT_LIMIT = 2400
CLIENT_POSITION_TEXT_LIMIT = 1200
POSITION_CLASSES = ('Member of Congress', 'congressional staff', 'executive branch', 'military', 'other')


def classify_covered_position(text: str | None) -> str | None:
    """Keyword classes for raw disclosures; staff roles precede member titles."""
    text = normalize_covered_position(text)
    if text is None:
        return None
    text = ' '.join(text.casefold().replace('.', '').split())
    # These uses of House/Representative refer to the executive branch.
    congress_text = re.sub(r'\b(white house|trade representative)\b', '', text)
    congress_text = re.sub(r'\bstate (senator|senate|representative|house)\b', '', congress_text)
    congress = re.search(r'\b(congress\w*|senate|senator|sen|house|representative|rep)\b', congress_text)
    executive = re.search(
        r'\b(white house|trade representative|omb|eop|executive|president|department|dept|'
        r'agency|administration|schedule c|federal|epa|fda|doj|dod|dhs|dot|doe|hhs|'
        r'usda|fcc|ftc|cms|nasa|nih|nist|sec|gsa|ustr|cia|fbi)\b', text)
    committee = re.search(r'\b(subcommittee|committee)\b', congress_text) and (congress or not executive)
    staff = re.search(
        r'\b(staff|aide|assistant|counsel|director|advisor|adviser|clerk|ld|la|'
        r'legislative correspondent|press secretary|scheduler|caseworker|fellow)\b', text)
    office = congress and re.search(r'\boffice\b', congress_text)
    leadership = re.search(
        r'\b(speaker|majority leader|minority leader|majority whip|minority whip)\b', congress_text)
    if ((congress or committee) and staff) or office or (leadership and (congress or re.search(r'\boffice\b', text))):
        return 'congressional staff'
    # Diplomatic representatives are not elected members of Congress.
    if re.search(r'\brepresentative to (the )?(united nations|un|nato)\b', text):
        return 'executive branch'
    if re.search(
        r'\bmember of congress\b|\b(us|united states) (representative|senator)\b|'
        r'\bmember[, ]+(of (the )?)?(us|united states) (house|senate)\b|'
        r'^(former )?(senator|congressman|congresswoman|congressperson)\b', congress_text):
        return 'Member of Congress'
    if committee or (leadership and congress):
        return 'congressional staff'
    # Civilian executive roles can mention military departments. Likewise,
    # "General Counsel" and "Attorney General" are not military ranks.
    if re.search(r'\b(secretary|administrator|commissioner|attorney general|inspector general)\b', text):
        if not re.search(r'\b(city|county|secretary general)\b', text):
            return 'executive branch'
    military_text = re.sub(r'\b(general counsel|general services administration|attorney general|inspector general|secretary general|lt governor)\b', '', text)
    if re.search(
        r'\b(military|army|navy|usn|air force|marines?|marine corps|usmc|coast guard|'
        r'space force|armed forces|colonel|lt|lieutenant|captain|general|admiral)\b', military_text):
        return 'military'
    if executive:
        return 'executive branch'
    if congress:
        return 'congressional staff'
    return 'other'


def _lobbyist_identity_key(text: str | None) -> str:
    """Ignore case, spacing, and punctuation when matching reported identities."""
    return ' '.join(re.findall(r'\w+', (text or '').casefold()))


def _deduplicate_lobbyists(lobbyists: list[dict]) -> list[dict]:
    """Merge ID/name and name/position pairs, including transitive links.

    An ID/name pair can cover several positions; the same name/position can
    connect IDs assigned by different registrants. Different normalized
    names never merge, even when they share an ID.
    """
    rows = [p for p in lobbyists if p.get('lda_lobbyist_id') is not None or _lobbyist_identity_key(p.get('name'))]
    parents = list(range(len(rows)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def merge(left, right):
        left, right = root(left), root(right)
        parents[max(left, right)] = min(left, right)

    by_id, by_disclosure = {}, {}
    for index, person in enumerate(rows):
        name = _lobbyist_identity_key(person.get('name'))
        identity = person.get('lda_lobbyist_id')
        if identity is not None:
            merge(index, by_id.setdefault((identity, name), index))
        if name:
            position = normalize_covered_position(person.get('covered_position'))
            pair = (name, _lobbyist_identity_key(position))
            merge(index, by_disclosure.setdefault(pair, index))
    # Missing-ID rows can join a known person by name if all known IDs for
    # that name have already resolved to a single identity.
    known_by_name = defaultdict(set)
    for index, person in enumerate(rows):
        if person.get('lda_lobbyist_id') is not None:
            known_by_name[_lobbyist_identity_key(person.get('name'))].add(root(index))
    for index, person in enumerate(rows):
        known = {root(known_root) for known_root in known_by_name[_lobbyist_identity_key(person.get('name'))]}
        if person.get('lda_lobbyist_id') is None and len(known) == 1:
            merge(index, next(iter(known)))
    groups = {}
    for index, person in enumerate(rows):
        group = groups.setdefault(root(index), {'name': '', 'positions': {}})
        if not group['name']:
            group['name'] = (person.get('name') or '').strip()
        text = normalize_covered_position(person.get('covered_position'))
        if text is not None:
            group['positions'].setdefault(_lobbyist_identity_key(text), text)
    return list(groups.values())


def _detail_text_key(text: str) -> str:
    return ' '.join((text or '').split()).casefold()


def _bounded_text(text: str, limit: int) -> dict:
    return {'text': text[:limit], 'truncated': len(text) > limit}


def summarize_client_quarter(filings: list[dict], lobbyists: list[dict], activities: list[dict]) -> dict:
    """Aggregate one selected leg without treating unfetched detail as zero.

    income is the existing income-or-expenses measure used by mover totals.
    Historical self-filers retain that amount, with inference made explicit.
    Counts describe all rows; only displayed lists/text are capped.

    filings are one organization's filings for one report quarter. When it
    self-filed, its reported expenses already include what it paid outside
    firms, so the firms stay listed with their amounts as filed but are
    flagged included_in_self_report and left out of split['total'] — the
    figure the mover totals count (see self_filed_duplicate_ids).
    """
    included_ids = self_filed_duplicate_ids(
        (f['filing_id'], 'client', 'quarter', f.get('is_self_filer')) for f in filings)
    split = {}
    for name, flag in (('self', 1), ('outside', 0), ('unknown', None)):
        group = [f for f in filings if f.get('is_self_filer') == flag]
        amounts = [f['income'] for f in group if f.get('income') is not None]
        split[name] = round(sum(amounts), 2) if amounts or not group else None
        split[name + '_filings'] = len(group)
        split[name + '_amounts_missing'] = len(group) - len(amounts)
    split['outside_included_in_self'] = bool(included_ids)
    split['total'] = round(sum(f['income'] for f in filings
                               if f.get('income') is not None and f['filing_id'] not in included_ids), 2)
    self_filings = [f for f in filings if f.get('is_self_filer') == 1]
    methods = sorted({str(f.get('expenses_method') or '').strip().upper()
                      for f in self_filings} & {'A', 'B', 'C'})
    method_missing = sum(str(f.get('expenses_method') or '').strip().upper() not in {'A', 'B', 'C'}
                         for f in self_filings)
    firms = {}
    for f in filings:
        if f.get('is_self_filer') != 0:
            continue
        key = canonical_client_key(f['registrant_name']) or str(f['registrant_id'])
        firm = firms.setdefault(key, {'key': key, 'name': display_client_name([f['registrant_name']]),
                                     'income': 0, 'amounts_missing': 0, 'amounts_known': 0,
                                     'included_in_self_report': f['filing_id'] in included_ids})
        if f.get('income') is None:
            firm['amounts_missing'] += 1
        else:
            firm['income'] += f['income']
            firm['amounts_known'] += 1
    for firm in firms.values():
        firm['income'] = round(firm['income'], 2) if firm.pop('amounts_known') else None
    fetched = sum(bool(f.get('details_fetched_at')) for f in filings)
    people = _deduplicate_lobbyists(lobbyists)
    covered = [person for person in people if person['positions']]
    positions = []
    classes = {name: 0 for name in POSITION_CLASSES}
    for person in covered:
        texts = sorted(person['positions'].values(), key=_lobbyist_identity_key)
        kinds = {classify_covered_position(text) for text in texts}
        for kind in kinds:
            classes[kind] += 1
        positions.append({
            'name': display_person_name(person['name']) or 'Unnamed lobbyist',
            'class': ', '.join(kind for kind in POSITION_CLASSES if kind in kinds),
            **_bounded_text('\n\n'.join(texts), CLIENT_POSITION_TEXT_LIMIT),
        })
    issues = {}
    for activity in activities:
        text = (activity.get('description') or '').strip()
        if not text:
            continue
        code = activity.get('issue_code') or '—'
        issues.setdefault((code, _detail_text_key(text)), {
            'code': code, **_bounded_text(text, CLIENT_ISSUE_TEXT_LIMIT),
        })
    filing_list = sorted(filings, key=lambda f: (-(f.get('income') or 0), f['filing_id']))
    position_list = sorted(positions, key=lambda p: (p['name'].casefold(), p['text']))
    issue_list = sorted(issues.values(), key=lambda a: (a['code'], a['text']))
    return {
        'filing_count': len(filings), 'details_fetched': fetched,
        'split': split, 'methods': methods, 'methods_missing': method_missing,
        'self_inferred': sum(not f.get('details_fetched_at') for f in self_filings),
        'firms': sorted(firms.values(), key=lambda f: (-(f['income'] or 0), f['key'])),
        'firm_count': len(firms),
        'lobbyist_count': len(people) if fetched or people or not filings else None,
        'covered_count': len(covered) if fetched or people or not filings else None,
        'position_classes': classes if fetched or people or not filings else None,
        'positions': position_list[:CLIENT_DETAIL_LIMIT],
        'positions_more': max(0, len(position_list) - CLIENT_DETAIL_LIMIT),
        'issues': issue_list[:CLIENT_DETAIL_LIMIT],
        'issues_more': max(0, len(issue_list) - CLIENT_DETAIL_LIMIT),
        'filings': [{
            'uuid': f['filing_uuid'], 'date': f['filing_date'],
            'registrant': display_client_name([f['registrant_name']]),
            'amount': f['income'], 'type': f.get('filing_type'),
            'self_filer': f.get('is_self_filer'),
            'included_in_self_report': f['filing_id'] in included_ids,
        } for f in filing_list[:CLIENT_DETAIL_LIMIT]],
        'filings_more': max(0, len(filing_list) - CLIENT_DETAIL_LIMIT),
    }


def compare_client_quarters(current: dict, baseline: dict) -> dict:
    """Mark firm arrivals/departures before capping either displayed list."""
    current_keys = {f['key'] for f in current['firms']}
    baseline_keys = {f['key'] for f in baseline['firms']}
    for quarter, other, status in ((current, baseline_keys, 'new'), (baseline, current_keys, 'dropped')):
        for firm in quarter['firms']:
            firm['status'] = status if firm['key'] not in other else None
        quarter['firms_more'] = max(0, len(quarter['firms']) - CLIENT_DETAIL_LIMIT)
        quarter['firms'] = quarter['firms'][:CLIENT_DETAIL_LIMIT]
    # Unknown methods cannot establish a change. Different known disclosures
    # do warrant a warning even when some other self-filings are unfetched.
    changed = bool(current['methods'] and baseline['methods'] and current['methods'] != baseline['methods'])
    return {'current': current, 'baseline': baseline, 'method_changed': changed}


def compute_client_details(clients_data: dict) -> dict:
    """Lazy detail for exported movers/majors, using the same frame cutoffs."""
    details = {'generated_at': clients_data['generated_at'], 'frames': {}}
    with get_db() as conn:
        specs = _frame_specs(conn)
        # Canonicalize client identities once; avoid a full activity/lobbyist
        # scan or a query per mover against the production-size database.
        all_clients = query_to_dicts(conn, 'SELECT id, name FROM clients')
        conn.execute('CREATE TEMP TABLE _detail_clients (id INTEGER PRIMARY KEY, key TEXT)')
        conn.execute('CREATE TEMP TABLE _detail_filings (id INTEGER PRIMARY KEY)')
        for frame_key, frame in clients_data['frames'].items():
            movers = {m['key']: m for group in ('risers', 'fallers', 'new_entrants', 'majors')
                      for m in frame.get(group, [])}
            conn.execute('DELETE FROM _detail_clients')
            conn.executemany('INSERT INTO _detail_clients VALUES (?, ?)', [
                (c['id'], key) for c in all_clients
                if (key := canonical_client_key(c['name'])) in movers
            ])
            legs = {}
            for leg in ('current', 'baseline'):
                year, quarter, through = specs[frame_key][leg]
                predicate = _as_of_filter('f') if through else 'f.is_current = 1'
                params = (year, quarter, through, through) if through else (year, quarter)
                # Dated legs list the filings current as of the cutoff, with
                # the amount and self-filer flag of each group's current row
                # (the same amounts the mover totals use).
                rows = query_to_dicts(conn, f'''
                    SELECT f.id AS filing_id, f.sopr_filing_id AS filing_uuid,
                           f.registrant_id, r.name AS registrant_name, dc.key,
                           CASE WHEN cur.id IS NULL THEN f.income ELSE cur.income END AS income,
                           f.filing_date, f.filing_type,
                           CASE WHEN cur.id IS NULL THEN f.is_self_filer
                                ELSE cur.is_self_filer END AS is_self_filer,
                           f.expenses_method, f.details_fetched_at
                    FROM filings f JOIN _detail_clients dc ON dc.id = f.client_id
                    JOIN registrants r ON r.id = f.registrant_id
                    LEFT JOIN filings cur ON cur.registrant_id = f.registrant_id
                         AND cur.client_id = f.client_id AND cur.year = f.year
                         AND cur.quarter = f.quarter AND cur.is_current = 1
                    WHERE f.year = ? AND f.quarter = ? AND {predicate}
                ''', params)
                conn.execute('DELETE FROM _detail_filings')
                conn.executemany('INSERT INTO _detail_filings VALUES (?)', [(r['filing_id'],) for r in rows])
                people = query_to_dicts(conn, '''
                    SELECT l.* FROM _detail_filings d JOIN filing_lobbyists l ON l.filing_id = d.id
                ''')
                activities = query_to_dicts(conn, '''
                    SELECT a.filing_id, a.issue_code, a.description
                    FROM _detail_filings d JOIN activities a ON a.filing_id = d.id
                ''')
                rows_by_key, people_by_id, activities_by_id = defaultdict(list), defaultdict(list), defaultdict(list)
                for row in rows:
                    rows_by_key[row['key']].append(row)
                for person in people:
                    people_by_id[person['filing_id']].append(person)
                for activity in activities:
                    activities_by_id[activity['filing_id']].append(activity)
                legs[leg] = {key: summarize_client_quarter(
                    rows_by_key[key],
                    [p for f in rows_by_key[key] for p in people_by_id[f['filing_id']]],
                    [a for f in rows_by_key[key] for a in activities_by_id[f['filing_id']]],
                ) for key in movers}
            details['frames'][frame_key] = {}
            for key, mover in movers.items():
                detail = compare_client_quarters(legs['current'][key], legs['baseline'][key])
                details['frames'][frame_key][key] = detail
                # Only the comparability warning belongs on the compact card.
                mover['method_changed'] = detail['method_changed']
    return details


def _write_client_exports(clients_data: dict, output_dir: str):
    details = compute_client_details(clients_data)
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    with open(f'{output_dir}/client_details.json', 'w') as f:
        json.dump(details, f, separators=(',', ':'), ensure_ascii=False)
    with open(f'{output_dir}/clients.json', 'w') as f:
        json.dump(clients_data, f, indent=2)


def export_clients_json(output_dir: str = 'docs/data'):
    """Re-export organization movers after the bounded detail backfill."""
    clients_data = compute_client_movers()
    _write_client_exports(clients_data, output_dir)


def export_json(output_dir: str = 'docs/data'):
    """Export all data as JSON files for the dashboard."""
    import os
    os.makedirs(output_dir, exist_ok=True)

    print("Computing trends...")
    trends = compute_trends()

    print("Generating alerts...")
    alerts = generate_alerts(trends)

    print("Getting stats...")
    stats = get_stats()

    print("Computing data checks...")
    checks = compute_data_checks(trends, stats)

    print("Getting recent filings...")
    recent = get_recent_filings(300)

    print("Getting time series...")
    def names_for(cat: str) -> set:
        return {
            item.get('name')
            for frame in ('quarter', 'qtd')
            for item in trends.get(cat, {}).get(frame, [])
            if item.get('name')
        }
    tracked_topics = names_for('topics')
    # 200 quarters = "all history": the SQL LIMIT clamps to quarters that
    # exist, and the drawer charts should never silently drop early years
    # as the dataset ages.
    timeseries = get_time_series(200, topics_to_track=tracked_topics, track_names={
        'entities': names_for('entities'),
        'legislation': names_for('legislation'),
    })

    print("Fetching CPI deflators...")
    prior_deflators = None
    try:
        with open(f'{output_dir}/timeseries.json') as f:
            prior_deflators = json.load(f).get('deflators')
    except Exception:
        pass
    timeseries['deflators'] = fetch_cpi_deflators(timeseries['quarters'], prior=prior_deflators)

    print("Computing organization spend movers...")
    clients_data = None
    try:
        clients_data = compute_client_movers()
    except Exception as e:
        # Non-fatal: the dashboard falls back to hiding the Organizations
        # view when clients.json is absent, so a bug here shouldn't take
        # down the rest of the daily refresh.
        print(f"  Warning: organization movers failed: {e}")

    # Titles use the existing name/string path, including keyed detail data.
    trends = _export_bill_labels(trends)
    alerts = _export_bill_labels(alerts)
    recent = _export_bill_labels(recent)
    timeseries = _export_bill_labels(timeseries)

    # Write files
    with open(f'{output_dir}/trends.json', 'w') as f:
        json.dump(trends, f, indent=2)

    with open(f'{output_dir}/alerts.json', 'w') as f:
        json.dump({
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'alerts': alerts
        }, f, indent=2)

    with open(f'{output_dir}/stats.json', 'w') as f:
        json.dump(stats, f, indent=2)

    with open(f'{output_dir}/checks.json', 'w') as f:
        json.dump(checks, f, indent=2)

    with open(f'{output_dir}/recent.json', 'w') as f:
        json.dump({
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'filings': recent
        }, f, indent=2)

    with open(f'{output_dir}/timeseries.json', 'w') as f:
        json.dump({
            'generated_at': datetime.now(timezone.utc).isoformat(),
            **timeseries
        }, f, indent=2)

    if clients_data is not None:
        _write_client_exports(clients_data, output_dir)

    print(f"Exported JSON files to {output_dir}/")
    print(f"  - {len(alerts)} alerts")
    for frame_key in ('quarter', 'qtd'):
        meta = trends['frames'][frame_key]
        print(f"  - {frame_key}: {meta['label']} vs {meta['baseline_label']} — "
              f"{len(trends['topics'][frame_key])} topics, "
              f"{meta['current_filings']:,} filings vs {meta['baseline_filings']:,}")
    print(f"  - {len(recent)} recent filings")
    print(f"  - {len(timeseries['quarters'])} quarters of time series")
    if clients_data is not None:
        for frame_key in ('quarter', 'qtd'):
            frame = clients_data['frames'][frame_key]
            print(f"  - orgs [{frame_key}]: {len(frame['risers'])} risers, {len(frame['fallers'])} fallers, "
                  f"{len(frame['new_entrants'])} new entrants ({frame['current_quarter']['label']} "
                  f"vs {frame['baseline_quarter']['label']})")


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        cmd = sys.argv[1]
        if cmd == "export":
            export_json()
        elif cmd == "alerts":
            trends = compute_trends()
            alerts = generate_alerts(trends)
            for a in alerts[:10]:
                print(f"[{a['type']}] {a['headline']}")
        elif cmd == "trends":
            trends = compute_trends()
            meta = trends['frames']['quarter']
            print(f"\nTop Moving Topics ({meta['label']} vs {meta['baseline_label']}):")
            for t in trends['topics']['quarter'][:15]:
                delta = t.get('share_delta_pp', 0)
                print(f"  {delta:+6.2f}pp yoy  {t['count']:5d} mentions  {t['client_count']:5d} orgs  {t['name']}")
    else:
        print("Usage:")
        print("  python 08_trends.py export  - Export JSON for dashboard")
        print("  python 08_trends.py alerts  - Show current alerts")
        print("  python 08_trends.py trends  - Show trending topics")
