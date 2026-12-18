"""Opdaterer Varekatalog (REMA-priser) og REMA 1000-tilbud ud fra REMA's eget produkt-API.

Input (stdin, JSON):
  {"katalog": [{"url", "ingrediens", "rema_id", "basisenhed", "normal", "nu", "paa_tilbud",
                "tilbud_fra", "tilbud_til", "normal_usikker"}],
   "rema_tilbud": [{"url", "tilbuds_id"}],      # eksisterende rækker i «Tilbud» med Kæde = REMA 1000
   "soegeord": [{"ingrediens", "soegeord", "udeluk", "aktiv"}]}   # Tilbudssøgeord – finder også andre mærker
Output (stdout, JSON):
  {"version", "status": ok|delvis|fejl, "fejl": [...],
   "opdater": [{"url", "properties"}],           # kun ændrede Varekatalog-rækker
   "tilbud_nye": [[pages...]],                   # batches à 100 til «Tilbud»
   "tilbud_slet": [url, ...],                    # REMA-rækker i «Tilbud», der ikke længere gælder
   "rapport": {...}}
Skriver intet selv – den planlagte opgave flytter data til Notion.
"""
import json, re, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

VERSION = 1
API = "https://api.digital.rema1000.dk/api/v3/products?include=department%2Ccategory&per_page=500&sort=-popularity&page={}"
ENHED = {"kg": "kg", "ltr": "l", "l": "l", "stk": "stk", "bdt": "stk"}
FREM_DAGE = 7          # kommende kampagner, der allerede vises som tilbud
TZ = timezone(timedelta(hours=1))


def hent_side(p):
    req = urllib.request.Request(API.format(p), headers={"User-Agent": "Mozilla/5.0 (LifeOS varekatalog)", "Accept": "application/json"})
    for forsoeg in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            if forsoeg == 2:
                raise
            time.sleep(2 * (forsoeg + 1))


def hent_katalog():
    first = hent_side(1)
    pg = first["meta"]["pagination"]
    data = list(first["data"])
    for p in range(2, pg["last_page"] + 1):
        data.extend(hent_side(p)["data"])
    ids = {d["id"] for d in data}
    # Sorteringen kan flytte enkelte varer mellem siderne under hentning: tillad 1 % afvigelse
    if len(ids) < pg["total"] * 0.99:
        raise RuntimeError(f"kun {len(ids)} af {pg['total']} produkter hentet")
    for d in data[:50]:
        for k in ("id", "name", "underline", "prices"):
            if k not in d:
                raise RuntimeError(f"feltet {k} mangler – API'et er ændret")
        for pr in d["prices"]:
            for k in ("price", "is_campaign", "starting_at", "ending_at", "compare_unit", "compare_unit_price"):
                if k not in pr:
                    raise RuntimeError(f"pris-feltet {k} mangler – API'et er ændret")
    return {d["id"]: d for d in data}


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


def dato(s):
    # REMA angiver datoer som midnat UTC; ending_at er sidste gyldige dag
    return datetime.fromisoformat(s).date()


def rund(x):
    return None if x is None else round(float(x), 2)


def pris_info(prod, idag):
    P = []
    for p in prod.get("prices") or []:
        try:
            P.append({**p, "d0": dato(p["starting_at"]), "d1": dato(p["ending_at"]),
                      "cu": ENHED.get(str(p.get("compare_unit") or "").lower()), "cp": float(p["compare_unit_price"])})
        except Exception:
            continue
    aktive = [p for p in P if p["d0"] <= idag <= p["d1"]]
    normale = [p for p in P if not p["is_campaign"]]
    normal, kilde = None, None
    akt_n = [p for p in normale if p in aktive]
    if akt_n:
        normal, kilde = min(akt_n, key=lambda p: p["cp"]), "aktiv"
    elif normale:
        fremtid = sorted((p for p in normale if p["d0"] > idag), key=lambda p: p["d0"])
        fortid = sorted((p for p in normale if p["d1"] < idag), key=lambda p: p["d1"], reverse=True)
        normal, kilde = (fremtid or fortid)[0], "anden periode"
    normal_cp = normal["cp"] if normal else None
    if normal_cp is None:
        # Kun kampagnepris: brug prisen over max-antal, hvis REMA oplyser den
        for p in aktive:
            if p["is_campaign"] and p.get("price_over_max_quantity") and p.get("price"):
                normal_cp, kilde = p["cp"] * float(p["price_over_max_quantity"]) / float(p["price"]), "over max-antal"
                break
    nu_p = min(aktive, key=lambda p: p["cp"]) if aktive else None
    kamp = [p for p in P if p["is_campaign"] and p["d1"] >= idag and p["d0"] <= idag + timedelta(days=FREM_DAGE)]
    enhed = (nu_p or normal or (P[0] if P else {})).get("cu")
    return {"normal": normal_cp, "kilde": kilde, "nu": nu_p["cp"] if nu_p else normal_cp,
            "nu_kamp": nu_p if nu_p and nu_p["is_campaign"] else None, "kampagner": kamp, "enhed": enhed}


def main():
    inp = json.load(sys.stdin)
    rows = inp.get("katalog") or []
    eksist = {str(t.get("tilbuds_id") or ""): t.get("url") for t in inp.get("rema_tilbud") or []}
    nu = datetime.now(TZ)
    idag = nu.date()
    out = {"version": VERSION, "status": "ok", "fejl": [], "opdater": [], "tilbud_nye": [], "tilbud_slet": [],
           "rapport": {"tjekket": 0, "aendret": 0, "sprunget_over": [], "mangler_i_rema": [], "usikker_normalpris": [],
                       "stoerste_aendringer": []}}
    if len(rows) < 100:
        out["status"] = "fejl"
        out["fejl"].append(f"kun {len(rows)} Varekatalog-rækker i input – forventede over 100")
        return out
    try:
        kat = hent_katalog()
    except Exception as e:
        out["status"] = "fejl"
        out["fejl"].append(f"REMA-API: {e}")
        return out

    R = out["rapport"]
    tilbud = {}
    for r in rows:
        try:
            rid = int(float(r.get("rema_id")))
        except Exception:
            R["sprunget_over"].append(f"{r.get('ingrediens')}: intet REMA-id")
            continue
        prod = kat.get(rid)
        if not prod:
            R["mangler_i_rema"].append(f"{r.get('ingrediens')} ({rid})")
            continue
        info = pris_info(prod, idag)
        if info["enhed"] and info["enhed"] != r.get("basisenhed"):
            R["sprunget_over"].append(f"{r.get('ingrediens')}: REMA-enhed {info['enhed']} ≠ {r.get('basisenhed')}")
            continue
        R["tjekket"] += 1
        gl_n, gl_u = r.get("normal"), r.get("nu")
        usikker = info["normal"] is None
        normal = info["normal"] if not usikker else gl_n
        if usikker and gl_n is not None and info["nu_kamp"] and abs(float(gl_n) - info["nu_kamp"]["cp"]) < 0.01:
            # Gammel normalpris er en tilbudspris (fejl fra før) – vi kender ikke den rigtige
            R["usikker_normalpris"].append(f"{r['ingrediens']}: normalpris ukendt (kun tilbudspris i REMA-API'et)")
        elif usikker:
            R["usikker_normalpris"].append(f"{r['ingrediens']}: normalpris ikke i API'et – beholder {gl_n}")
        nup = info["nu"] if info["nu"] is not None else normal
        if normal is not None and nup is not None and nup > normal:
            normal = nup
        paa = bool(normal is not None and nup is not None and nup < normal - 0.005)
        if usikker and info["nu_kamp"]:
            paa = True   # kampagne uden kendt normalpris
        k = info["nu_kamp"] if paa else None
        props = {"Normalpris pr. basisenhed": rund(normal), "Pris nu pr. basisenhed": rund(nup),
                 "På tilbud": "__YES__" if paa else "__NO__",
                 "Normalpris usikker": "__YES__" if usikker else "__NO__",
                 "date:Tilbud fra:start": k["d0"].isoformat() if k else None,
                 "date:Tilbud til:start": k["d1"].isoformat() if k else None}
        gammel = {"Normalpris pr. basisenhed": rund(gl_n), "Pris nu pr. basisenhed": rund(gl_u),
                  "På tilbud": "__YES__" if r.get("paa_tilbud") in (True, "__YES__") else "__NO__",
                  "Normalpris usikker": "__YES__" if r.get("normal_usikker") in (True, "__YES__") else "__NO__",
                  "date:Tilbud fra:start": (r.get("tilbud_fra") or None) and str(r["tilbud_fra"])[:10],
                  "date:Tilbud til:start": (r.get("tilbud_til") or None) and str(r["tilbud_til"])[:10]}
        if props != gammel:
            p2 = dict(props)
            for d in ("Tilbud fra", "Tilbud til"):
                if p2[f"date:{d}:start"]:
                    p2[f"date:{d}:is_datetime"] = 0
            p2["date:Sidst opdateret:start"] = idag.isoformat()
            p2["date:Sidst opdateret:is_datetime"] = 0
            out["opdater"].append({"url": r["url"], "ingrediens": r["ingrediens"], "properties": p2})
            R["aendret"] += 1
            if gl_n and normal and abs(normal - float(gl_n)) > 0.01:
                R["stoerste_aendringer"].append((abs(normal - float(gl_n)) / float(gl_n), f"{r['ingrediens']}: normal {gl_n} → {rund(normal)}"))

        # Tilbud til «Tilbud»: aktive og kommende kampagner, der er billigere end normalprisen
        for kp in info["kampagner"]:
            if not usikker and normal is not None and kp["cp"] >= normal - 0.005:
                continue
            tid = f"REMA-{rid}-{kp['d0'].isoformat()}"
            t = tilbud.get(tid)
            if not t:
                under = str(prod.get("underline") or "")
                maengde = under.split(" / ")[0].strip().lower()
                navn = str(prod["name"]).strip()
                vis = navn[:1] + navn[1:].lower()
                bet = []
                if kp.get("max_quantity"):
                    bet.append(f"max {int(kp['max_quantity'])} stk.")
                if normal is not None and not usikker:
                    bet.append(f"normalt {rund(normal)} kr./{kp['cu'] or 'stk'}")
                t = tilbud[tid] = {"Vare": f"{vis} – {maengde}"[:120], "Kæde": "REMA 1000", "Pris": rund(kp["price"]),
                                   "Mængde": maengde, "Betingelser": " · ".join(bet),
                                   "date:Gyldig fra:start": kp["d0"].isoformat(), "date:Gyldig fra:is_datetime": 0,
                                   "date:Gyldig til:start": kp["d1"].isoformat(), "date:Gyldig til:is_datetime": 0,
                                   "date:Hentet:start": idag.isoformat(), "date:Hentet:is_datetime": 0,
                                   "Søgeord": "rema-api", "Tilbuds-ID": tid, "_ing": set()}
                if kp["cu"] in ("kg", "l"):
                    t["Kr pr kg"] = rund(kp["cp"])
            t["_ing"].add(r["ingrediens"])

    # Andre REMA-varer på tilbud, der matcher ingrediensens søgeord (fx Lurpak i stedet for REMA-smør).
    # Kun hvis prisen pr. kg/l/stk er lavere end normalprisen på ingrediensens faste REMA-vare.
    ref = {}
    for r in rows:
        if r.get("normal") is not None and r.get("basisenhed"):
            ref[str(r["ingrediens"]).lower()] = (float(r["normal"]), r["basisenhed"], r["ingrediens"], int(float(r["rema_id"])) if r.get("rema_id") else None)
    sg = [x for x in (inp.get("soegeord") or []) if (x.get("soegeord") or "").strip() and x.get("aktiv", True) not in (False, "__NO__")
          and str(x.get("ingrediens") or "").lower() in ref]
    for prod in kat.values():
        info = None
        for x in sg:
            n, enh, ingn, egen = ref[str(x["ingrediens"]).lower()]
            if prod["id"] == egen:
                continue
            # Samme REMA-kategori som ingrediensens faste vare (frasorterer fx chiliost og tunsalat)
            ek = kat.get(egen) if egen else None
            if not ek or (ek.get("category") or {}).get("id") != (prod.get("category") or {}).get("id"):
                continue
            termer = [t.strip().lower() for t in x["soegeord"].split(",") if t.strip()]
            udeluk = {u.strip().lower() for u in (x.get("udeluk") or "").split(",") if u.strip()}
            if not matcher(f"{prod['name']} {prod.get('underline') or ''}", termer, udeluk):
                continue
            info = info or pris_info(prod, idag)
            for kp in info["kampagner"]:
                if kp["cu"] != enh or kp["cp"] >= n - 0.005:
                    continue
                tid = f"REMA-{prod['id']}-{kp['d0'].isoformat()}"
                t = tilbud.get(tid)
                if not t:
                    under = str(prod.get("underline") or "")
                    maengde = under.split(" / ")[0].strip().lower()
                    maerke = under.split(" / ")[1].strip().title() if " / " in under else ""
                    navn = str(prod["name"]).strip()
                    vis = navn[:1] + navn[1:].lower() + (f" ({maerke})" if maerke and maerke.lower() != "rema 1000" else "")
                    bet = [f"max {int(kp['max_quantity'])} stk."] if kp.get("max_quantity") else []
                    bet.append(f"alternativ vare · {ingn} koster normalt {rund(n)} kr./{enh}")
                    t = tilbud[tid] = {"Vare": f"{vis} – {maengde}"[:120], "Kæde": "REMA 1000", "Pris": rund(kp["price"]),
                                       "Mængde": maengde, "Betingelser": " · ".join(bet),
                                       "date:Gyldig fra:start": kp["d0"].isoformat(), "date:Gyldig fra:is_datetime": 0,
                                       "date:Gyldig til:start": kp["d1"].isoformat(), "date:Gyldig til:is_datetime": 0,
                                       "date:Hentet:start": idag.isoformat(), "date:Hentet:is_datetime": 0,
                                       "Søgeord": "rema-api", "Tilbuds-ID": tid, "_ing": set()}
                    if kp["cu"] in ("kg", "l"):
                        t["Kr pr kg"] = rund(kp["cp"])
                t["_ing"].add(ingn)

    nye = []
    for tid, t in tilbud.items():
        if tid in eksist:
            continue
        t["Ingredienser"] = " | ".join(sorted(t.pop("_ing")))
        nye.append({"properties": t})
    out["tilbud_nye"] = [nye[i:i + 100] for i in range(0, len(nye), 100)]
    out["tilbud_slet"] = [u for tid, u in eksist.items() if u and tid not in tilbud]
    R["stoerste_aendringer"] = [s for _, s in sorted(R["stoerste_aendringer"], reverse=True)[:5]]
    R["rema_tilbud"] = len(tilbud)
    R["rema_tilbud_nye"] = len(nye)
    if R["sprunget_over"] or R["mangler_i_rema"]:
        out["status"] = "delvis"
    return out


if __name__ == "__main__":
    json.dump(main(), sys.stdout, ensure_ascii=False)
