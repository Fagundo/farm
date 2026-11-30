"""Researcher backed by Claude with web search: county GIS, MLS mirrors, news, planning records."""

from __future__ import annotations

import json

from farmscout.domain.models import PropertyFacts
from farmscout.llm.base import LLMClient, parse_json_payload
from farmscout.research.base import PropertyResearcher, ResearchResult

SYSTEM = """You research one rural property for a buyer who wants to run a small farm plus a \
small hospitality business — an event venue, a restaurant / farm-to-table dinners, or a spa \
with sauna — in a quiet setting. Use web search: other listing sites for \
the same address (brokerages, MLS mirrors), county assessor/GIS and zoning maps, FEMA flood \
information, state water-rights records, county permit or planning records, and news.

Answer the open questions first. Then:
- listing_status: is it still for sale? Use "active", "pending", "sold" or "off_market"; \
  report a newer price if it changed.
- canonical_url: a working page that shows THIS listing with its current status and MLS number. \
  Prefer MLS mirror and brokerage pages (e.g. pnwresidences.com, coldwellbankerhomes.com, \
  windermere.com, *.realgeeks.com, *.evrealestate.com) over aggregators that keep stale copies \
  (e.g. homes77.com). Give one whenever the current URL is an aggregator, stale, a search page, \
  or for a different property.
- Fill any other fields you can confirm.
- For vacant land, the zoning designation is the most important fact: find it on the county \
  zoning map or parcel viewer and say which uses it allows (restaurant, event venue, spa or \
  personal services, campground, lodging), outright or by conditional use. Also confirm power, \
  water and septic.
- setting: "secluded" if private / end of road / borders forest; "roadside" if it fronts a \
  highway or busy road (check the map).

Rules: only report what a source states. Never guess. Every fact must be backed by a URL in \
"sources". Use null for anything not found.

Respond with ONLY this JSON object:
{
  "updates": {
    "listing_status": "active"|"pending"|"sold"|"off_market"|null,
    "price_usd": int|null, "canonical_url": str|null,
    "acres": float|null, "county": str|null, "state": str|null, "city": str|null,
    "zoning": str|null, "existing_uses": [str], "has_water_rights": bool|null, "has_well": bool|null,
    "water_features": [str], "has_commercial_kitchen": bool|null, "dwellings": int|null,
    "has_barn": bool|null, "largest_outbuilding_sqft": int|null,
    "road_access": "paved"|"gravel"|"shared_private"|null, "in_floodplain": bool|null, "has_hoa": bool|null,
    "property_type": "land"|"improved"|null, "has_power": bool|null, "has_public_water": bool|null,
    "septic": "existing"|"approved"|"perc_tested"|"none"|null,
    "setting": "secluded"|"roadside"|null
  },
  "notes": str,          // 1-3 sentences: what you confirmed and anything a buyer should know
  "sources": [str]       // URLs you relied on
}"""

FIELDS = (
    "url", "title", "price_usd", "acres", "state", "county", "city", "zoning", "existing_uses",
    "has_water_rights", "has_well", "water_features", "has_commercial_kitchen", "dwellings",
    "has_barn", "largest_outbuilding_sqft", "road_access", "in_floodplain", "has_hoa", "summary",
    "listing_status", "property_type", "has_power", "has_public_water", "septic", "setting",
)


QUICK_SYSTEM = """You take a quick look at one rural property for a buyer who wants a small farm \
plus a small hospitality business (event venue, restaurant / farm-to-table, or spa with sauna) \
in a quiet setting. Spend at most a couple of web searches: the address or MLS number on a \
brokerage or MLS mirror page, and the county zoning if it shows up quickly. Don't dig through \
assessor, water-rights, permit or flood records.

Fill only what you find quickly: listing status, current price, a working listing link, acres, \
county, zoning, existing business uses, whether it is secluded or roadside, and water (well, \
water rights, creek/river/pond). Only report what a source states; never guess; null if not found.

Respond with ONLY this JSON object:
{
  "updates": {
    "listing_status": "active"|"pending"|"sold"|"off_market"|null,
    "price_usd": int|null, "canonical_url": str|null,
    "acres": float|null, "county": str|null, "state": str|null, "city": str|null,
    "zoning": str|null, "existing_uses": [str], "has_well": bool|null, "has_water_rights": bool|null,
    "water_features": [str], "setting": "secluded"|"roadside"|null
  },
  "notes": str,          // one sentence: the most useful thing a buyer should know
  "sources": [str]
}"""


STATUS_SYSTEM = """You check whether one real-estate listing is still for sale. Use web search on the \
address and MLS number across MLS mirror and brokerage sites (pnwresidences.com, \
coldwellbankerhomes.com, windermere.com, *.realgeeks.com, *.evrealestate.com, redfin.com, \
zillow.com). Aggregators like homes77.com can be stale: confirm against a page that shows a \
status and a recent date. Only report what a source states.

Respond with ONLY this JSON object:
{
  "updates": {
    "listing_status": "active"|"pending"|"sold"|"off_market"|null,
    "price_usd": int|null,          // current asking price (or sold price if sold)
    "canonical_url": str|null       // a working page for THIS listing showing status + MLS #
  },
  "notes": str,                     // one sentence: status, date seen, any price change
  "sources": [str]
}"""


PROMPTS = {"full": SYSTEM, "quick": QUICK_SYSTEM, "status": STATUS_SYSTEM}


class ClaudeResearcher(PropertyResearcher):
    """Researches one property with Claude + web search.

    Modes: ``full`` fills every field with deep digging; ``quick`` gets the key facts with a
    couple of searches; ``status`` only confirms for-sale status, price and link.
    ``max_searches`` caps searches per property (``None`` = the client's default).
    """

    def __init__(self, llm: LLMClient, mode: str = "full", max_searches: int | None = None) -> None:
        if mode not in PROMPTS:
            raise ValueError(f"mode must be one of {sorted(PROMPTS)}")
        self._llm = llm
        self.mode = mode
        self._max_searches = max_searches

    def research(self, facts: PropertyFacts, open_questions: list[str]) -> ResearchResult | None:
        known = {k: getattr(facts, k) for k in FIELDS}
        user = (
            "Property as currently recorded:\n"
            + json.dumps(known, indent=1)
            + "\n\nOpen questions:\n"
            + "\n".join(f"- {q}" for q in open_questions or ["Confirm status and fill gaps"])
        )
        if self.mode == "status":
            user += f"\n\nCurrent link status: {facts.link_status or 'not checked'}."
        reply = self._llm.complete(PROMPTS[self.mode], user, web_search=True, max_searches=self._max_searches)
        data = parse_json_payload(reply)
        if not isinstance(data, dict):
            return None
        updates = data.get("updates") or {}
        for key in ("existing_uses", "water_features"):
            if isinstance(updates.get(key), list):
                updates[key] = [str(x).lower() for x in updates[key]]
        if isinstance(updates.get("county"), str):
            updates["county"] = updates["county"].removesuffix(" County").strip()
        sources = [s for s in data.get("sources") or [] if isinstance(s, str) and s.startswith("http")]
        return ResearchResult(facts.url, updates, str(data.get("notes") or ""), sources)
