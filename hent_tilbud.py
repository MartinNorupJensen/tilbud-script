import json, re, sys, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

KAEDER = {"11deC": "REMA 1000", "bdf5A": "føtex", "DWZE1w": "365discount"}
API = "https://squid-api.tjek.com/v2/offers/search"
MAX_DAGE = 21
TOP_N = 3

def hent(q):
    url = API + "?" + urllib.parse.urlencode({"query": q, "dealer_ids": ",".join(KAEDER), "limit": 100})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (LifeOS tilbud)", "Accept": "application/json"})
    fejl, data = None, []
    for forsoeg in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            if data:
                return data
            fejl = None
            if forsoeg < 2:
                time.sleep(0.8 * (forsoeg + 1))
            continue
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise
            fejl = e
        except Exception as e:
            fejl = e
        time.sleep(1 + forsoeg)
    if fejl:
        raise fejl
    return data

def dt(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")

def kr_pr_kg(o):
    q, pris = o.get("quantity") or {}, o["pricing"]["price"]
    unit, size = (q.get("unit") or {}), (q.get("size") or {})
    si = unit.get("si") or {}
    if si.get("symbol") in ("kg", "l") and size.get("from"):
        stk = (q.get("pieces") or {}).get("from") or 1
        maengde = size["from"] * si["factor"] * stk
        return round(pris / maengde, 2) if maengde else None
    return None

def maengde_tekst(o):
    q = o.get("quantity") or {}
    unit, size = (q.get("unit") or {}).get("symbol", ""), q.get("size") or {}
    if not size.get("from"):
        return ""
    a, b = size["from"], size.get("to") or size["from"]
    fmt = lambda x: str(int(x)) if float(x).is_integer() else str(x)
    return f"{fmt(a)}–{fmt(b)} {unit}" if a != b else f"{fmt(a)} {unit}"

def matcher(heading, termer, udeluk, beskrivelse=""):
    h = re.sub(r"\s+", " ", heading.lower())
    b = (beskrivelse or "").lower()
    for u in udeluk:
        if not u:
            continue
        if u not in h:
            if u in b and not any(t in u for t in termer):
                return False
            continue
        if any(t in u for t in termer):
            h = re.sub(r"[^\s,]*" + re.escape(u) + r"[^\s,]*", " ", h)
        else:
            return False
    return any(re.search(r"(?<![a-zæøå])" + re.escape(t), h) for t in termer)

def main():
    inp = json.load(sys.stdin)
    rows = inp["soegeord"] if isinstance(inp, dict) else inp
    findes = {str(i).replace("\\", "").strip() for i in inp.get("eksisterende_ids", [])} if isinstance(inp, dict) else set()
    rows = [r for r in rows if (r.get("soegeord") or "").strip() and r.get("aktiv", True) not in (False, "__NO__")]
    nu = datetime.now(timezone.utc)
    hentet = nu.astimezone(timezone(timedelta(hours=1))).date().isoformat()
    fejl, ud, set_ids = [], [], set()
    grupper = {}
    for r in rows:
        key = r["soegeord"].strip().lower()
        g = grupper.setdefault(key, {"ingredienser": [], "udeluk": set()})
        g["ingredienser"].append(r["ingrediens"])
        g["udeluk"].update(u.strip().lower() for u in (r.get("udeluk") or "").split(",") if u.strip())
    alle_termer = sorted({t.strip() for s in grupper for t in s.split(",") if t.strip()})
    def hent_sikkert(t):
        try:
            return t, hent(t), None
        except Exception as e:
            return t, [], f"{t}: {e}"
    resultater = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for t, data, f in ex.map(hent_sikkert, alle_termer):
            resultater[t] = data
            if f:
                fejl.append(f)
    for soegeord, g in grupper.items():
        termer = [t.strip() for t in soegeord.split(",") if t.strip()]
        fundne = {}
        for t in termer:
            for o in resultater.get(t, []):
                fundne[o["id"]] = o
        kandidater = []
        for o in fundne.values():
            kaede = KAEDER.get(o.get("dealer_id"))
            if not kaede or not o.get("run_from") or not o.get("run_till"):
                continue
            fra, til = dt(o["run_from"]), dt(o["run_till"])
            if til < nu or (til - fra).days > MAX_DAGE:
                continue
            if not matcher(o["heading"], termer, g["udeluk"], o.get("description")):
                continue
            kandidater.append((kaede, o))
        pr_kaede = {}
        for kaede, o in kandidater:
            pr_kaede.setdefault(kaede, []).append(o)
        for kaede, lst in pr_kaede.items():
            lst.sort(key=lambda o: (kr_pr_kg(o) is None, kr_pr_kg(o) or o["pricing"]["price"]))
            for o in lst[:TOP_N]:
                if o["id"] in set_ids:
                    continue
                set_ids.add(o["id"])
                fra = dt(o["run_from"]).astimezone(timezone(timedelta(hours=1)))
                til = dt(o["run_till"]).astimezone(timezone(timedelta(hours=1)))
                ud.append({
                    "tilbuds_id": o["id"], "vare": re.sub(r"\s+", " ", o["heading"]).strip()[:120], "kaede": kaede,
                    "pris": o["pricing"]["price"], "maengde": maengde_tekst(o), "kr_pr_kg": kr_pr_kg(o),
                    "gyldig_fra": fra.date().isoformat(), "gyldig_til": til.date().isoformat(),
                    "soegeord": soegeord, "hentet": hentet,
                    "ingredienser": sorted(set(g["ingredienser"])),
                })
    antal = {k: sum(1 for t in ud if t["kaede"] == k) for k in KAEDER.values()}
    if len(fejl) >= max(1, len(alle_termer) // 2) or sum(antal.values()) == 0:
        status = "fejl"
    elif fejl or any(v == 0 for v in antal.values()):
        status = "delvis"
    else:
        status = "ok"
    def side(t):
        p = {"Vare": t["vare"], "Kæde": t["kaede"], "Pris": t["pris"], "Mængde": t["maengde"],
             "date:Gyldig fra:start": t["gyldig_fra"], "date:Gyldig fra:is_datetime": 0,
             "date:Gyldig til:start": t["gyldig_til"], "date:Gyldig til:is_datetime": 0,
             "date:Hentet:start": t["hentet"], "date:Hentet:is_datetime": 0,
             "Søgeord": t["soegeord"],
             "Tilbuds-ID": t["tilbuds_id"], "Ingredienser": ", ".join(t["ingredienser"])}
        if t["kr_pr_kg"] is not None:
            p["Kr pr kg"] = t["kr_pr_kg"]
        return {"properties": p}
    nye = [t for t in ud if t["tilbuds_id"] not in findes]
    sider = [side(t) for t in nye]
    json.dump({"status": status, "antal_soegeord": len(grupper), "pr_kaede": antal,
               "fejl": fejl, "antal_nye": len(nye),
               "batches": [sider[i:i + 100] for i in range(0, len(sider), 100)]},
              sys.stdout, ensure_ascii=False)

if __name__ == "__main__":
    main()
