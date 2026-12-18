import difflib, json, re, sys, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

VERSION = 3
# REMA 1000 hentes fra REMA's eget API (rema_katalog.py), ikke fra Tjek
KAEDER = {"bdf5A": "føtex", "DWZE1w": "365discount"}
MAX_GANGE_NORMAL = 2.0   # kr./kg over 2 × REMA-normalprisen for ingrediensen = forkert vare (fx pålæg)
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

SUFFIKS = r"(?:e|er|erne|en|ene|et|s|r|n|ne|ns)?"


def matcher(heading, termer, udeluk, beskrivelse=""):
    """Hele ord (med bøjningsendelse). Et søgeord med * til sidst må også være starten af et sammensat ord
    (laks* → laksestykke). «dild- eller skaldyrsdressing» tæller som sammensat ord."""
    h = re.sub(r"\s+", " ", heading.lower())
    b = (beskrivelse or "").lower()
    rene = [t.rstrip("*") for t in termer]
    for u in udeluk:
        if not u:
            continue
        if u not in h:
            if u in b and not any(t in u for t in rene):
                return False
            continue
        if any(t in u for t in rene):
            h = re.sub(r"[^\s,]*" + re.escape(u) + r"[^\s,]*", " ", h)
        else:
            return False
    for t in termer:
        if t.endswith("*"):
            mønster = r"(?<![a-zæøå])" + re.escape(t.rstrip("*"))
        else:
            mønster = r"(?<![a-zæøå])" + re.escape(t) + SUFFIKS + r"(?![a-zæøå\-])"
        if re.search(mønster, h):
            return True
    return False


def noegle(kaede, vare, pris, til):
    v = re.sub(r"[^a-zæøå0-9]+", " ", str(vare).replace("*", "").lower()).strip()
    return (kaede, v, round(float(pris or 0), 2), str(til)[:10])


def ligner(a, b):
    """Samme tilbud: samme kæde, pris og slutdato og (næsten) samme varenavn (stavefejl i Tjek-data)."""
    return a[0] == b[0] and a[2] == b[2] and a[3] == b[3] and (
        a[1] == b[1] or difflib.SequenceMatcher(None, a[1], b[1]).ratio() >= 0.92)


def findes_ligner(k, samling):
    return k in samling or any(ligner(k, x) for x in samling)


def main():
    inp = json.load(sys.stdin)
    rows = inp["soegeord"] if isinstance(inp, dict) else inp
    findes = {str(i).replace("\\", "").strip() for i in inp.get("eksisterende_ids", [])} if isinstance(inp, dict) else set()
    normal = {str(k).strip().lower(): v for k, v in (inp.get("normalpriser") or {}).items()} if isinstance(inp, dict) else {}
    # «eksisterende»: rækker i Tilbud [{tilbuds_id, kaede, vare, pris, til}] – bruges til dubletter
    noegle_findes, dubletter = set(), []
    for e in (inp.get("eksisterende") or []) if isinstance(inp, dict) else []:
        k = noegle(e.get("kaede"), (e.get("vare") or "").replace("*", ""), e.get("pris"), e.get("til"))
        if findes_ligner(k, noegle_findes) and e.get("tilbuds_id"):
            dubletter.append(str(e["tilbuds_id"]).replace("\\", ""))
        noegle_findes.add(k)
        if e.get("tilbuds_id"):
            findes.add(str(e["tilbuds_id"]).replace("\\", "").strip())
    rows = [r for r in rows if (r.get("soegeord") or "").strip() and r.get("aktiv", True) not in (False, "__NO__")]
    nu = datetime.now(timezone.utc)
    hentet = nu.astimezone(timezone(timedelta(hours=1))).date().isoformat()
    fejl, ud, set_ids, set_noegler, frasorteret = [], [], set(), set(), []
    grupper = {}
    for r in rows:
        key = r["soegeord"].strip().lower()
        g = grupper.setdefault(key, {"ingredienser": [], "udeluk": set()})
        g["ingredienser"].append(r["ingrediens"])
        g["udeluk"].update(u.strip().lower() for u in (r.get("udeluk") or "").split(",") if u.strip())
    alle_termer = sorted({t.strip().rstrip("*") for s in grupper for t in s.split(",") if t.strip().rstrip("*")})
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
            for o in resultater.get(t.rstrip("*"), []):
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
            kpk = kr_pr_kg(o)
            ref = [normal[i.lower()] for i in g["ingredienser"] if normal.get(i.lower())]
            if kpk is not None and ref and kpk > MAX_GANGE_NORMAL * min(ref):
                frasorteret.append(f"{kaede}: {o['heading'][:60]} ({kpk} kr./kg mod normalt {min(ref)})")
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
                # Tjek giver samme tilbud nyt id ved hver hentning: dublet = samme kæde, vare, pris og slutdato
                nk = noegle(kaede, o["heading"], o["pricing"]["price"], til.date().isoformat())
                if findes_ligner(nk, set_noegler):
                    continue
                set_noegler.add(nk)
                ud.append({
                    "tilbuds_id": o["id"], "vare": re.sub(r"\s+", " ", o["heading"]).strip()[:120], "kaede": kaede,
                    "pris": o["pricing"]["price"], "maengde": maengde_tekst(o), "kr_pr_kg": kr_pr_kg(o),
                    "gyldig_fra": fra.date().isoformat(), "gyldig_til": til.date().isoformat(),
                    "soegeord": soegeord, "hentet": hentet,
                    "ingredienser": sorted(set(g["ingredienser"])), "noegle": nk,
                    "betingelser": "Flere varianter i samme tilbud" if re.search(r"\beller\b|/", o["heading"].lower()) else "",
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
             "Tilbuds-ID": t["tilbuds_id"], "Ingredienser": " | ".join(t["ingredienser"])}
        if t["betingelser"]:
            p["Betingelser"] = t["betingelser"]
        if t["kr_pr_kg"] is not None:
            p["Kr pr kg"] = t["kr_pr_kg"]
        return {"properties": p}
    nye = [t for t in ud if t["tilbuds_id"] not in findes and not findes_ligner(t["noegle"], noegle_findes)]
    sider = [side(t) for t in nye]
    json.dump({"version": VERSION, "status": status, "frasorteret": frasorteret, "dubletter": dubletter, "antal_soegeord": len(grupper), "pr_kaede": antal,
               "fejl": fejl, "antal_nye": len(nye),
               "batches": [sider[i:i + 100] for i in range(0, len(sider), 100)]},
              sys.stdout, ensure_ascii=False)

if __name__ == "__main__":
    main()
