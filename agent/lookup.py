"""Find a business's phone number and opening hours.

1. Google Places API (New) Text Search, if GOOGLE_PLACES_API_KEY is set: name, address, phone, hours.
2. OpenStreetMap (Nominatim): free, no key; many restaurants and shops have their phone and hours there.
3. Fallback: a web search (DuckDuckGo's HTML page), then the top result pages; phone numbers found there
   are handed to the LLM, which picks the business's number (or says it isn't sure).

    python -m agent.lookup "Trattoria Il Girasole Trastevere"
"""

from __future__ import annotations

import html as htmllib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from urllib.parse import parse_qs, unquote, urlparse

import httpx

PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
DEBUG = False  # python -m agent.lookup "..." --debug
PLACES_FIELDS = ",".join(
    "places." + f for f in (
        "id", "displayName", "formattedAddress", "nationalPhoneNumber", "internationalPhoneNumber",
        "regularOpeningHours", "currentOpeningHours", "businessStatus", "googleMapsUri", "websiteUri",
        "primaryTypeDisplayName",
    )
)
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"


@dataclass
class Business:
    name: str
    phone: str  # E.164, e.g. +39065550101 ("" if unknown)
    address: str = ""
    hours: list[str] = field(default_factory=list)  # "Monday: 12:30-15:00, 19:00-23:00"
    open_now: bool | None = None
    next_open: str = ""  # ISO time when it next opens, if closed now
    status: str = ""  # OPERATIONAL | CLOSED_TEMPORARILY | CLOSED_PERMANENTLY
    maps_url: str = ""
    website: str = ""
    kind: str = ""  # "Restaurant", "Dentist"...
    source: str = ""  # "google" | "web"
    note: str = ""  # e.g. "picked from 3 pages, not 100% sure"

    def to_dict(self) -> dict:
        return asdict(self)


def e164(raw: str, default_cc: str = "39") -> str:
    """'+39 06 555 0101' / '06 5550101' / '0039 06...' -> '+39065550101'."""
    if not raw:
        return ""
    s = re.sub(r"[^\d+]", "", raw)
    if s.startswith("00"):
        s = "+" + s[2:]
    if not s.startswith("+"):
        s = f"+{default_cc}{s}"
    return s if 8 <= len(s) <= 16 else ""


# ----------------------------------------------------------------------------- Google Places
def places_search(query: str, api_key: str, *, language: str = "it", region: str = "IT",
                  near: tuple[float, float] | None = None, client: httpx.Client | None = None,
                  max_results: int = 5) -> list[Business]:
    body: dict = {"textQuery": query, "languageCode": language, "regionCode": region, "pageSize": max_results}
    if near:
        body["locationBias"] = {"circle": {"center": {"latitude": near[0], "longitude": near[1]}, "radius": 30000.0}}
    c = client or httpx.Client(timeout=12)
    headers = {"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": PLACES_FIELDS, "Content-Type": "application/json"}
    r = c.post(PLACES_URL, json=body, headers=headers)
    if r.status_code == 400:  # older API versions: no pageSize / primaryTypeDisplayName. Retry the basics.
        body.pop("pageSize", None)
        headers["X-Goog-FieldMask"] = PLACES_FIELDS.replace(",places.primaryTypeDisplayName", "")
        r = c.post(PLACES_URL, json=body, headers=headers)
    if r.status_code != 200:
        try:
            msg = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            msg = r.text
        if DEBUG:
            print(f"  Google Places said: {r.text[:1500]}")
        hint = ""
        if r.status_code == 403:
            hint = (" (enable \"Places API (New)\" in the Google Cloud project, allow it in the key's API "
                    "restrictions, and check billing is active)")
        raise LookupError(f"Google Places: HTTP {r.status_code}: {msg[:200]}{hint}")
    out = []
    for p in r.json().get("places", [])[:max_results]:
        cur = p.get("currentOpeningHours") or {}
        reg = p.get("regularOpeningHours") or {}
        out.append(Business(
            name=(p.get("displayName") or {}).get("text", ""),
            phone=e164(p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber") or ""),
            address=p.get("formattedAddress", ""),
            hours=reg.get("weekdayDescriptions") or cur.get("weekdayDescriptions") or [],
            open_now=cur.get("openNow", reg.get("openNow")),
            next_open=cur.get("nextOpenTime", ""),
            status=p.get("businessStatus", ""),
            maps_url=p.get("googleMapsUri", ""),
            website=p.get("websiteUri", ""),
            kind=(p.get("primaryTypeDisplayName") or {}).get("text", ""),
            source="google",
        ))
    return out


# ----------------------------------------------------------------------------- OpenStreetMap (free, no key)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"


def osm_search(query: str, *, region: str = "IT", near: tuple[float, float] | None = None,
               client: httpx.Client | None = None, max_results: int = 5) -> list[Business]:
    """OpenStreetMap's Nominatim: many restaurants and shops have phone and opening_hours tags.
    Free, no account; the usage policy asks for a real User-Agent and at most one request per second."""
    params: dict = {"q": query, "format": "jsonv2", "extratags": 1, "addressdetails": 1, "limit": max_results,
                    "countrycodes": region.lower(), "accept-language": "it" if region == "IT" else "en"}
    if near:
        lat, lng = near
        params["viewbox"] = f"{lng - 0.35},{lat + 0.25},{lng + 0.35},{lat - 0.25}"  # ~30 km around home
    contact = os.getenv("OSM_CONTACT", "").strip()
    c = client or httpx.Client(timeout=12)
    r = c.get(NOMINATIM_URL, params=params,
              headers={"User-Agent": f"callagent/0.1 (personal booking assistant{'; ' + contact if contact else ''})"})
    r.raise_for_status()
    out = []
    for p in r.json():
        tags = p.get("extratags") or {}
        phone = tags.get("phone") or tags.get("contact:phone") or tags.get("contact:mobile") or ""
        phone = e164(phone.split(";")[0], "351" if region == "PT" else "39")
        a = p.get("address") or {}
        street = " ".join(x for x in (a.get("road", ""), a.get("house_number", "")) if x)
        town = a.get("city") or a.get("town") or a.get("village") or ""
        out.append(Business(
            name=p.get("name") or (p.get("display_name") or "").split(",")[0],
            phone=phone,
            address=", ".join(x for x in (street, a.get("suburb", ""), town) if x) or p.get("display_name", ""),
            hours=[tags["opening_hours"]] if tags.get("opening_hours") else [],
            website=tags.get("website") or tags.get("contact:website") or "",
            maps_url=f"https://www.openstreetmap.org/{p.get('osm_type', 'node')}/{p.get('osm_id', '')}",
            kind=(p.get("type") or "").replace("_", " "),
            source="openstreetmap",
            note="" if phone else "no phone number on OpenStreetMap",
        ))
    return out


# ----------------------------------------------------------------------------- web fallback
PHONE_RE = re.compile(
    r"(?:(?:\+|00)\s?(?:39|351|44|34|33|49)[\s./-]?)?"  # optional country code
    r"(?:\(?0\d{1,3}\)?[\s./-]?\d{2,4}[\s./-]?\d{2,4}(?:[\s./-]?\d{1,4})?"  # landline (0...)
    r"|3\d{2}[\s./-]?\d{3}[\s./-]?\d{3,4}"  # Italian mobile (3xx)
    r"|[29]\d{2}[\s./-]?\d{3}[\s./-]?\d{3})"  # Portuguese numbers (2xx / 9xx)
)


def _text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", page)
    page = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", page)
    page = re.sub(r"<[^>]+>", " ", page)
    return re.sub(r"[ \t\r\f\v]+", " ", htmllib.unescape(page))


def _ddg(c: httpx.Client, query: str, max_results: int) -> list[dict]:
    r = c.get("https://html.duckduckgo.com/html/", params={"q": query})
    r.raise_for_status()
    results = []
    for m in re.finditer(r'(?is)<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]+class="result__a"|$)',
                         r.text):
        href, title, rest = m.group(1), _text(m.group(2)).strip(), m.group(3)
        if "uddg=" in href:  # DuckDuckGo redirect link
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        snip = re.search(r'(?is)class="result__snippet"[^>]*>(.*?)</a>', rest)
        results.append({"url": htmllib.unescape(href), "title": title,
                        "snippet": _text(snip.group(1)).strip() if snip else ""})
        if len(results) >= max_results:
            break
    return results


def _bing_url(href: str) -> str:
    """Bing wraps results as bing.com/ck/a?...&u=a1<base64url of the real URL>."""
    import base64

    href = htmllib.unescape(href)
    if "bing.com/ck/a" in href:
        u = parse_qs(urlparse(href).query).get("u", [""])[0]
        if u.startswith("a1"):
            try:
                raw = u[2:] + "=" * (-len(u[2:]) % 4)
                return base64.urlsafe_b64decode(raw).decode()
            except (ValueError, UnicodeDecodeError):
                pass
    return href


def _bing(c: httpx.Client, query: str, max_results: int) -> list[dict]:
    r = c.get("https://www.bing.com/search", params={"q": query, "setlang": "it"})
    r.raise_for_status()
    results = []
    for m in re.finditer(r'(?is)<li class="b_algo[^"]*".*?<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)</li>', r.text):
        snip = re.search(r"(?is)<p[^>]*>(.*?)</p>", m.group(3))
        results.append({"url": _bing_url(m.group(1)), "title": _text(m.group(2)).strip(),
                        "snippet": _text(snip.group(1)).strip() if snip else ""})
        if len(results) >= max_results:
            break
    return results


SEARCH_ENGINES = [("DuckDuckGo", _ddg), ("Bing", _bing)]


def web_search(query: str, client: httpx.Client | None = None, max_results: int = 5) -> list[dict]:
    """DuckDuckGo, then Bing if DuckDuckGo fails or finds nothing (VPNs and networks block one or the other)."""
    c = client or httpx.Client(timeout=12, headers={"User-Agent": UA}, follow_redirects=True)
    errors = []
    for name, engine in SEARCH_ENGINES:
        try:
            results = engine(c, query, max_results)
            if results:
                return results
            errors.append(f"{name}: no results")
        except httpx.HTTPError as e:
            errors.append(f"{name}: {e.__class__.__name__}: {e}"[:160])
    raise httpx.HTTPError("; ".join(errors))


def phone_candidates(text: str, default_cc: str = "39") -> list[dict]:
    """Phone numbers in a page with a bit of surrounding text, most frequent first."""
    seen: dict[str, dict] = {}
    for m in PHONE_RE.finditer(text):
        num = e164(m.group(0), default_cc)
        digits = re.sub(r"\D", "", m.group(0))
        if not num or len(digits) < 8 or re.fullmatch(r"(19|20)\d{6}", digits):  # skip dates like 20261129
            continue
        ctx = text[max(0, m.start() - 80): m.end() + 40].replace("\n", " ").strip()
        d = seen.setdefault(num, {"phone": num, "count": 0, "context": ctx})
        d["count"] += 1
    return sorted(seen.values(), key=lambda d: -d["count"])


PHONE_WORD = {"39": "telefono", "351": "telefone"}
# Words that don't identify a business: a page must mention at least one of the OTHER words of the query.
GENERIC = set("""pastificio ristorante trattoria osteria pizzeria bar caffe caffè enoteca forno pasticceria gelateria
hotel albergo studio dentistico dentista medico clinica centro negozio farmacia parrucchiere barbiere
restaurant cafe shop salon dentist clinic the and of in at da di del della dei al alla la il lo le i a e
roma rome milano milan lisboa lisbon porto london trastevere centro italy italia portugal""".split())


def key_words(query: str) -> list[str]:
    words = [w for w in re.findall(r"[\wàèéìòù']+", query.lower()) if len(w) > 2]
    keys = [w for w in words if w not in GENERIC]
    return keys or words


def web_lookup(query: str, *, llm=None, cfg=None, client: httpx.Client | None = None,
               default_cc: str = "39", notes: list[str] | None = None) -> list[Business]:
    from concurrent.futures import ThreadPoolExecutor

    notes = notes if notes is not None else []
    c = client or httpx.Client(timeout=8, headers={"User-Agent": UA, "Accept-Language": "it,en;q=0.8"},
                               follow_redirects=True)
    # "<name> telefono" makes search snippets show the number; the plain name finds the official site.
    results, seen, errors = [], set(), []
    for q in (f"{query} {PHONE_WORD.get(default_cc, 'phone')}", query):
        try:
            for res in web_search(q, client=c, max_results=6):
                if res["url"] not in seen:
                    seen.add(res["url"])
                    results.append(res)
        except httpx.HTTPError as e:
            errors.append(str(e))
    if not results:
        raise httpx.HTTPError("; ".join(errors) or "no results")
    results = results[:8]

    def read(res: dict) -> dict:
        cands = phone_candidates(res["title"] + " " + res["snippet"], default_cc)
        page_text, status = "", ""
        try:
            pg = c.get(res["url"])
            status = str(pg.status_code)
            if pg.status_code == 200 and "html" in pg.headers.get("content-type", "html"):
                tel_links = re.findall(r'href="tel:([^"]+)"', pg.text)
                page_text = _text(pg.text)
                cands += phone_candidates(" ".join(tel_links) + "\n" + page_text, default_cc)
        except httpx.HTTPError as e:
            status = e.__class__.__name__
        merged: dict[str, dict] = {}
        for x in cands:
            m = merged.setdefault(x["phone"], {**x, "count": 0})
            m["count"] += x["count"]
        return {"url": res["url"], "title": res["title"], "snippet": res["snippet"], "status": status,
                "phones": sorted(merged.values(), key=lambda d: -d["count"])[:6], "page_excerpt": page_text[:1500]}

    with ThreadPoolExecutor(max_workers=6) as pool:
        evidence = list(pool.map(read, results))
    # Drop pages that never mention the business ("Pastificio Aurora": the page must say "aurora").
    keys = key_words(query)
    for e in evidence:
        hay = f"{e['title']} {e['snippet']} {e['url']} {e['page_excerpt']}".lower()
        e["relevant"] = any(k in hay for k in keys)
        if not e["relevant"]:
            e["phones"] = []
    if DEBUG:
        for e in evidence:
            tag = "" if e.get("relevant", True) else "  (doesn't mention it: ignored)"
            print(f"  [{e['status'] or '-'}] {e['url']}{tag}\n      numbers: {[p['phone'] for p in e['phones']] or 'none'}")
    if not any(e["phones"] for e in evidence):
        blocked = sum(1 for e in evidence if e["status"] not in ("200", ""))
        relevant = sum(1 for e in evidence if e.get("relevant", True))
        notes.append(f"web search: read {len(evidence)} pages, {relevant} about it ({blocked} refused us), "
                     "no phone number on them")
        return []
    if llm is not None and cfg is not None:
        picked = _llm_pick(query, evidence, llm, cfg)
        if picked:
            return [picked]
    # no LLM: the most repeated number across results
    counts: dict[str, int] = {}
    first: dict[str, dict] = {}
    for e in evidence:
        for p in e["phones"]:
            counts[p["phone"]] = counts.get(p["phone"], 0) + p["count"]
            first.setdefault(p["phone"], e)
    best = max(counts, key=counts.get)
    e = first[best]
    return [Business(name=e["title"], phone=best, website=e["url"], source="web",
                     note=f"most frequent number in {len(evidence)} web results: please double-check")]


PICK_PROMPT = """You find the phone number of a business from web search evidence.
Business asked for: {query}

Evidence (JSON): {evidence}

Reply with JSON only: {{"name": str, "phone": str (as written), "address": str, "hours": [str],
"website": str, "confident": bool, "why": str}}. Use only numbers that appear in the evidence and clearly
belong to THIS business (not a directory's own number, a delivery app or a different branch).
If you can't tell, set "confident": false and "phone": ""."""


def _llm_pick(query: str, evidence: list[dict], llm, cfg) -> Business | None:
    resp = llm.chat.completions.create(
        **{**cfg.chat_kwargs(), "max_tokens": 400}, timeout=40,
        messages=[{"role": "user", "content": PICK_PROMPT.format(query=query, evidence=json.dumps(evidence)[:12000])}],
    )
    data = _json_from(resp.choices[0].message.content or "")
    if not data or not data.get("phone"):
        return None
    phone = e164(data["phone"])
    if not phone or not any(phone == p["phone"] for e in evidence for p in e["phones"]):
        return None  # the model made up a number: don't trust it
    return Business(
        name=data.get("name", ""), phone=phone, address=data.get("address", ""), hours=data.get("hours") or [],
        website=data.get("website", ""), source="web",
        note=("" if data.get("confident") else "not sure this is the right number: please double-check. ")
        + (data.get("why") or ""),
    )


def _json_from(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


# ----------------------------------------------------------------------------- both
def find_business(query: str, cfg=None, llm=None, *, language: str = "it", region: str = "IT",
                  near: tuple[float, float] | None = None, client: httpx.Client | None = None) -> tuple[list[Business], list[str]]:
    """Google Places (if you have a key), then OpenStreetMap, then the web. Returns (matches, notes)."""
    notes: list[str] = []
    key = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()
    if key:
        try:
            found = [b for b in places_search(query, key, language=language, region=region, near=near, client=client)
                     if b.status != "CLOSED_PERMANENTLY"]
            if any(b.phone for b in found):
                return found, notes
            notes.append("Google Places found no phone number" if found else "Google Places found nothing")
        except (LookupError, httpx.HTTPError) as e:
            notes.append(str(e))
    if os.getenv("LOOKUP_OSM", "true").strip().lower() not in ("0", "false", "no", "off"):
        try:
            found = [b for b in osm_search(query, region=region, near=near, client=client) if b.phone]
            if found:
                return found, notes
            notes.append("OpenStreetMap has no phone number for it")
        except (httpx.HTTPError, ValueError) as e:
            notes.append(f"OpenStreetMap failed: {e}")
    try:
        return web_lookup(query, llm=llm, cfg=cfg, client=client, default_cc="351" if region == "PT" else "39",
                          notes=notes), notes
    except httpx.HTTPError as e:
        notes.append(f"web search failed: {e}")
        return [], notes


def home_location() -> tuple[float, float] | None:
    raw = os.getenv("HOME_LOCATION", "41.9028,12.4964").strip()  # default: Rome
    try:
        lat, lng = (float(x) for x in raw.split(","))
        return lat, lng
    except ValueError:
        return None


def main() -> None:
    from .config import Config

    global DEBUG
    args = [a for a in sys.argv[1:] if a != "--debug"]
    DEBUG = "--debug" in sys.argv
    if not args:
        sys.exit('Usage: python -m agent.lookup "Trattoria Il Girasole Trastevere" [--debug]')
    from .whatsapp import Bot

    cfg = Bot._parse_cfg(Config.load())  # same brain as the bots: Claude if there's a key
    q = " ".join(args)
    found, notes = find_business(q, cfg, cfg.client(), near=home_location())
    for n in notes:
        print(f"  ({n})")
    for b in found:
        print(json.dumps(b.to_dict(), ensure_ascii=False, indent=2))
    if not found:
        print("Nothing found.")


if __name__ == "__main__":
    main()
