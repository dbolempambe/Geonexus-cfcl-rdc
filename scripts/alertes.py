"""Met à jour alertes.json avec les alertes intégrées GFW (GLAD-L, GLAD-S2, RADD)
pour chaque CFCL de index.html.
La clé API est lue dans la variable d'environnement GFW_API_KEY (secret GitHub Actions).
"""
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor

# ============================================================
# CONFIGURATION
# ============================================================
JOURS = int(os.environ.get("JOURS", "14"))       # fenêtre interrogée à chaque passage
GARDER = 200                                      # jours conservés dans alertes.json
URL = "https://data-api.globalforestwatch.org/dataset/gfw_integrated_alerts/latest/query/json"
HA_PIXEL = 0.01                                   # ~10 m x 10 m
# GFW compare l'en-tête Origin aux domaines de la clé : on essaie plusieurs formes jusqu'à ce que l'une soit acceptée
ORIGINES = [o for o in [os.environ.get("GFW_ORIGIN", "").strip(), "http://localhost", "https://dbolempambe.github.io", "localhost", "https://localhost"] if o]
ORIGIN = ORIGINES[0]

# ============================================================
# 1. CLÉ API
# ============================================================
CLE = os.environ.get("GFW_API_KEY", "").strip()
if not CLE:
    sys.exit("❌ GFW_API_KEY manquant (clé secrète GitHub).")

print("=" * 60, flush=True)
print(f"🔑 Clé API : {CLE[:8]}...{CLE[-4:]} (longueur={len(CLE)})", flush=True)
print(f"📅 Date : {date.today().isoformat()}", flush=True)
print(f"🔎 Fenêtre : {JOURS} jours", flush=True)
print(f"🌐 Origines à tester : {ORIGINES}", flush=True)
print("=" * 60, flush=True)

# ============================================================
# 2. LECTURE DES CFCL DEPUIS index.html
# ============================================================
def lire_cfcl():
    html = open("index.html", encoding="utf-8").read()
    m = re.search(r'<script type="application/json" id="obs-projet">(.*?)</script>', html, re.S)
    if not m:
        sys.exit("❌ Données CFCL introuvables dans index.html (balise id='obs-projet').")
    P = json.loads(m.group(1))

    def trouver(o):
        if isinstance(o, list) and o and isinstance(o[0], dict) and "polys" in o[0]:
            return o
        if isinstance(o, dict):
            for v in o.values():
                r = trouver(v)
                if r:
                    return r
        return None

    return trouver(P) or []

cfcl = lire_cfcl()
print(f"📦 {len(cfcl)} CFCL trouvés", flush=True)

# ============================================================
# 3. REQUÊTE À L'API GFW
# ============================================================
depuis = (date.today() - timedelta(days=JOURS)).isoformat()
sql = (
    "SELECT latitude, longitude, gfw_integrated_alerts__date, gfw_integrated_alerts__confidence "
    f"FROM results WHERE gfw_integrated_alerts__date >= '{depuis}'"
)

def requete(geom):
    corps = json.dumps({"sql": sql, "geometry": geom}).encode()
    req = urllib.request.Request(URL, corps, {
        "Content-Type": "application/json",
        "x-api-key": CLE,
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read()).get("data", [])
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        raise RuntimeError(f"HTTP {e.code} {e.reason} {detail}") from None

# Test préalable sur une seule CFCL : on s'arrête tout de suite si la clé est refusée
def test_cle():
    global ORIGIN
    if not cfcl:
        return
    c = cfcl[0]
    polys = [[[[round(x, 5), round(y, 5)] for x, y in a] for a in p] for p in c["polys"]]
    dernier = ""
    for o in ORIGINES:
        ORIGIN = o
        try:
            requete({"type": "MultiPolygon", "coordinates": polys})
            print(f"✅ Clé acceptée par GFW avec Origin = {o}", flush=True)
            return
        except RuntimeError as e:
            dernier = str(e)
            print(f"⚠️ Origin {o} refusé : {dernier[:140]}", flush=True)
            if "HTTP 401" not in dernier and "HTTP 403" not in dernier:
                print("   (erreur autre que clé : on continue)", flush=True)
                return
    sys.exit("❌ Clé refusée par GFW avec toutes les formes d'Origin testées.\n"
             f"   Dernière réponse : {dernier}\n"
             "   Créez une nouvelle clé avec domains = [\"localhost\", \"dbolempambe.github.io\"] "
             "(sans http://, sans port) et mettez-la dans le secret GFW_API_KEY.")

test_cle()

def traiter(c):
    polys = [[[[round(x, 5), round(y, 5)] for x, y in anneau] for anneau in poly] for poly in c["polys"]]
    geom = {"type": "MultiPolygon", "coordinates": polys}
    for essai in range(2):
        try:
            return c, requete(geom)
        except Exception as e:
            print(f"⚠️ essai {essai+1} {c['id']} : {str(e)[:120]}", flush=True)
            time.sleep(3)
    return c, None

# ============================================================
# 4. TRAITEMENT PARALLÈLE
# ============================================================
nouveau = {}
erreurs = 0

with ThreadPoolExecutor(max_workers=6) as ex:
    for c, data in ex.map(traiter, cfcl):
        if data is None:
            erreurs += 1
            continue
        for d in data:
            j = str(d["gfw_integrated_alerts__date"])[:10]
            lon, lat = round(d["longitude"], 3), round(d["latitude"], 3)
            niv = "haute" if str(d.get("gfw_integrated_alerts__confidence", "")).lower() in ("high", "highest") else "normale"
            k = (j, lon, lat, c["id"])
            o = nouveau.setdefault(k, {
                "date": j, "lon": lon, "lat": lat, "surface_ha": 0.0,
                "source": "GFW (GLAD/RADD)", "niveau": niv, "cfcl_id": c["id"]
            })
            o["surface_ha"] = round(o["surface_ha"] + HA_PIXEL, 3)
            if niv == "haute":
                o["niveau"] = "haute"
        print(f"  ✅ {c['id']} : {len(data)} pixels", flush=True)

# ============================================================
# 5. FUSION AVEC LES ANCIENNES ALERTES
# ============================================================
ancien = []
if os.path.exists("alertes.json"):
    try:
        ancien = json.load(open("alertes.json", encoding="utf-8")).get("alertes", [])
    except Exception:
        pass

limite = (date.today() - timedelta(days=GARDER)).isoformat()
fusion = {
    (a["date"], round(a["lon"], 3), round(a["lat"], 3), a.get("cfcl_id", "")): a
    for a in ancien if a["date"] >= limite
}
for k, a in nouveau.items():
    fusion[k] = a

out = {
    "maj": date.today().isoformat(),
    "alertes": sorted(fusion.values(), key=lambda a: a["date"])
}
json.dump(out, open("alertes.json", "w", encoding="utf-8"), ensure_ascii=False)

print("=" * 60, flush=True)
print(f"📊 {len(out['alertes'])} alertes écrites", flush=True)
print(f"❌ {erreurs} CFCL en erreur / {len(cfcl)}", flush=True)
print("=" * 60, flush=True)

if erreurs == len(cfcl) and cfcl:
    sys.exit("❌ Aucune requête n'a abouti : vérifiez la clé GFW.")
