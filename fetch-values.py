"""
Script de mise à jour des valeurs Blox Fruits pour TradeScope.
Récupère directement les valeurs, demandes, tendances, fourchettes réelles,
liquidité et mouvements récents depuis bloxfruitsvalues.com et génère un
fichier JSON 100% conforme au format attendu par TradeScope (format 1).

Conçu pour résister aux changements mineurs du site :
- Multi-extracteurs de secours par champ
- Champs enrichis (fourchette réelle, offre/demande, /changes) 100% optionnels :
  s'ils changent sur le site, ils sont simplement ignorés sans rien casser
- Synchro automatique des alias depuis src/bfv.rs
- Contrôles de cohérence avant écriture atomique
- Compatible Windows et Linux (GitHub Actions)

Usage :
    python fetch-values.py
    python fetch-values.py values/values.json
"""

import sys
import os
import re
import json
import time
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

SITEMAP_URL = "https://bloxfruitsvalues.com/sitemaps/bloxfruits.xml"
BASE_ITEM_URL = "https://bloxfruitsvalues.com/items/"
CHANGES_URL = "https://bloxfruitsvalues.com/changes"

CURL_BIN = shutil.which("curl.exe") or shutil.which("curl") or "curl"

# Repli si src/bfv.rs n'est pas présent à côté du script (ex. dans TradeScope-releases).
DEFAULT_GAME_NAMES = {
    "East Dragon": "Dragon (East)",
    "West Dragon": "Dragon (West)",
    "Eagle Glacier": "Glacier Eagle",
    "Eagle Matrix": "Matrix Eagle",
    "Eagle Requiem": "Requiem Eagle",
    "Vibe (Frame Break)": "Vibes (Frame Break)",
    "Crimson Kitsune": "Crimson Empyrean Kitsune",
}


def load_game_names():
    """Lit GAME_NAMES depuis src/bfv.rs s'il existe, sinon utilise la table intégrée."""
    names = dict(DEFAULT_GAME_NAMES)
    bfv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src", "bfv.rs")
    if os.path.isfile(bfv_path):
        try:
            with open(bfv_path, "r", encoding="utf-8") as f:
                content = f.read()
            m_block = re.search(r'const\s+GAME_NAMES\s*:[^=]+=\s*\[(.*?)\];', content, re.DOTALL)
            if m_block:
                for site_name, game_name in re.findall(r'\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\)', m_block.group(1)):
                    names[site_name] = game_name
        except OSError:
            pass
    return names


GAME_NAMES = load_game_names()


def clean_name(name):
    return GAME_NAMES.get(name.strip(), name.strip()) if name else name


def strip_tags(fragment):
    text = re.sub(r'<svg.*?</svg>|<[^>]+>', ' ', fragment, flags=re.DOTALL)
    return re.sub(r'\s+', ' ', text).strip()


def parse_num(s):
    if not s:
        return None
    s = str(s).strip().replace(',', '')
    if not s or s in ('—', '-', 'N/A', 'None'):
        return None
    mult = 1
    if s.endswith(('K', 'k')):
        mult = 1_000
        s = s[:-1]
    elif s.endswith(('M', 'm')):
        mult = 1_000_000
        s = s[:-1]
    elif s.endswith(('B', 'b')):
        mult = 1_000_000_000
        s = s[:-1]
    elif s.endswith(('T', 't')):
        mult = 1_000_000_000_000
        s = s[:-1]
    try:
        val = int(round(float(s) * mult))
        return val if (1 <= val <= 1_000_000_000_000_000) else None
    except ValueError:
        return None


def parse_trend(text):
    if not text:
        return None
    t = text.strip().lower()
    if any(k in t for k in ("overpaid", "rising", "doing well")):
        return "overpaid"
    if any(k in t for k in ("underpaid", "declining", "lowering")):
        return "underpaid"
    if any(k in t for k in ("unstable", "fluctuating", "recovering")):
        return "fluctuating"
    if "stable" in t:
        return "stable"
    return None


def fetch_text(url, attempts=3, required=True):
    """Récupère le contenu d'une page. Si required=True, un échec arrête tout :
    mieux vaut ne rien écrire que publier une liste incomplète."""
    cmd = [CURL_BIN, "-sL", "-m", "20", "-w", "\n%{http_code}"]
    if os.name == "nt":
        cmd.insert(2, "--ssl-revoke-best-effort")
    cmd.append(url)

    code = ""
    for attempt in range(attempts):
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        body, _, code = res.stdout.decode('utf-8', errors='ignore').rpartition('\n')
        if res.returncode == 0 and code == "200" and body:
            return body
        # Un refus du site n'est ni retenté ni contourné.
        if code in ("401", "403", "429"):
            break
        time.sleep(2 * (attempt + 1))
    if not required:
        return None
    raise SystemExit(f"Échec ({code}) sur {url} : fichier de valeurs non modifié.")


def get_slugs():
    xml = fetch_text(SITEMAP_URL)
    slugs = re.findall(r'<loc>https://bloxfruitsvalues\.com/items/([^<]+)</loc>', xml)
    seen = set()
    result = []
    for s in slugs:
        s = s.strip().strip('/')
        if s and s not in seen:
            seen.add(s)
            result.append(s)
    return result


def parse_json_ld_blocks(html):
    """Extrait tous les objets JSON-LD valides de la page (gère les listes et @graph)."""
    blocks = []
    for raw in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.DOTALL):
        try:
            data = json.loads(raw.strip())
        except Exception:
            continue
        if isinstance(data, list):
            blocks.extend(d for d in data if isinstance(d, dict))
        elif isinstance(data, dict):
            if isinstance(data.get("@graph"), list):
                blocks.extend(d for d in data["@graph"] if isinstance(d, dict))
            blocks.append(data)
    return blocks


def extract_item_ld(blocks, slug):
    """Trouve le bloc JSON-LD décrivant l'objet (Thing/Product), en ignorant Organization."""
    item_url_suffix = f"/items/{slug}"
    candidates = []
    for b in blocks:
        btype = b.get("@type")
        if btype in ("Organization", "WebSite", "BreadcrumbList", "FAQPage"):
            continue
        score = 0
        if btype in ("Thing", "Product"):
            score += 2
        if "additionalProperty" in b:
            score += 3
        if str(b.get("url", "")).rstrip("/").endswith(item_url_suffix):
            score += 3
        if score > 0:
            candidates.append((score, b))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def extract_prop_value(ld):
    if not ld:
        return None
    prop = ld.get("additionalProperty")
    if isinstance(prop, dict):
        return prop.get("value")
    if isinstance(prop, list):
        for p in prop:
            if isinstance(p, dict) and p.get("value") is not None:
                return p.get("value")
    return None


def extract_breadcrumb_category(blocks):
    for b in blocks:
        if b.get("@type") != "BreadcrumbList":
            continue
        elems = b.get("itemListElement")
        if not isinstance(elems, list):
            continue
        for el in elems:
            if not isinstance(el, dict):
                continue
            item_url = str(el.get("item", "")).lower()
            name = str(el.get("name", "")).lower()
            if "/value-list/" in item_url:
                return item_url.rsplit("/value-list/", 1)[-1].strip("/")
            if el.get("position") == 3 and name:
                return name
    return ""


def extract_category(blocks, html):
    raw_cat = extract_breadcrumb_category(blocks)
    if not raw_cat:
        m_cat = re.search(r'category\\":\[\\"([^\\"]+)\\"\]', html)
        if m_cat:
            raw_cat = m_cat.group(1).lower()

    if "gamepass" in raw_cat:
        return "gamepass"
    # Sur bloxfruitsvalues.com, skins et limités partagent une seule catégorie ("Skins" / "Limited").
    # Dans TradeScope (src/values.rs), le type "limited" matche à la fois Category::Skin et
    # Category::Limited sans créer de doublons pour les objets hors catalogue Roblox (ex. Dragon Token).
    if "limited" in raw_cat or "skin" in raw_cat:
        return "limited"
    return "fruit"


def extract_name(item_ld, blocks, html, slug):
    if item_ld and item_ld.get("name"):
        return clean_name(str(item_ld["name"]))

    for b in blocks:
        if b.get("@type") == "BreadcrumbList":
            elems = b.get("itemListElement") or []
            if elems and isinstance(elems[-1], dict) and elems[-1].get("name"):
                return clean_name(str(elems[-1]["name"]))

    m_title = re.search(r'<title[^>]*>([^<]+)</title>', html)
    if m_title:
        title = m_title.group(1).strip()
        for sep in (" Value in Blox Fruits", " - Blox Fruits Values", " | Blox Fruits"):
            if sep in title:
                return clean_name(title.split(sep, 1)[0])

    m_h1 = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.DOTALL)
    if m_h1:
        h1 = strip_tags(m_h1.group(1))
        if h1:
            return clean_name(h1)

    return clean_name(slug.replace('-', ' ').title())


def extract_reg_value(item_ld, html):
    val = parse_num(extract_prop_value(item_ld))
    if val is not None:
        return val

    if item_ld and item_ld.get("description"):
        m_desc = re.search(r'worth\s+([0-9][0-9.,]*[KkMmBbTt]?)\s+in\b', str(item_ld["description"]))
        if m_desc:
            val = parse_num(m_desc.group(1))
            if val is not None:
                return val

    m_title_val = re.search(r'<title[^>]*>[^<]*:\s*([0-9][0-9.,]*[KkMmBbTt]?)\s*(?:\(|<)', html)
    if m_title_val:
        val = parse_num(m_title_val.group(1))
        if val is not None:
            return val

    return None


def extract_demand(html):
    m_dem = re.search(r'aria-label="Demand"[^>]*aria-valuenow="(\d+)"', html)
    if m_dem:
        d = int(m_dem.group(1))
        if 1 <= d <= 10:
            return d

    m_dem2 = re.search(r'>Demand<.*?<dd[^>]*>(.*?)</dd>', html, re.DOTALL)
    if m_dem2:
        m_num = re.search(r'\b(10|[1-9])\s*/\s*10\b', strip_tags(m_dem2.group(1)))
        if m_num:
            return int(m_num.group(1))
    return None


def extract_trend(html):
    m_tr = re.search(r'data-testid="hero-trend"[^>]*>.*?<span class="truncate">([^<]+)</span>', html, re.DOTALL)
    if m_tr:
        tr = parse_trend(m_tr.group(1))
        if tr:
            return tr

    m_tr2 = re.search(r'>(?:Reg\s+)?Trend</dt><dd[^>]*>(.*?)</dd>', html, re.DOTALL)
    if m_tr2:
        return parse_trend(strip_tags(m_tr2.group(1)))
    return None


def extract_market_extras(html, item_ld=None):
    """Champs optionnels (fourchette réelle, offre/demande, date de modif).
    Un échec ici ne bloque jamais la génération."""
    extras = {}

    # 1. Fourchette de trade réelle ("Usually trades for => 451M–506M Last 30 days")
    m_range = re.search(r'>Usually trades for</dt>\s*<dd[^>]*>(.*?)</dd>', html, re.DOTALL)
    if m_range:
        txt = strip_tags(m_range.group(1))
        m_nums = re.search(r'([0-9][0-9.,]*[KkMmBbTt]?)\s*[–—-]\s*([0-9][0-9.,]*[KkMmBbTt]?)', txt)
        if m_nums:
            low = parse_num(m_nums.group(1))
            high = parse_num(m_nums.group(2))
            if low and high and low <= high:
                extras["trade_low"] = low
                extras["trade_high"] = high

    # 2. Offres & demandes cette semaine
    m_want = re.search(r'>Wanted in listings</dt>\s*<dd[^>]*>(.*?)</dd>', html, re.DOTALL)
    if m_want:
        m_n = re.search(r'([0-9][0-9,]*)', strip_tags(m_want.group(1)))
        if m_n:
            extras["wanted"] = int(m_n.group(1).replace(',', ''))

    m_off = re.search(r'>Offered in listings</dt>\s*<dd[^>]*>(.*?)</dd>', html, re.DOTALL)
    if m_off:
        m_n = re.search(r'([0-9][0-9,]*)', strip_tags(m_off.group(1)))
        if m_n:
            extras["offered"] = int(m_n.group(1).replace(',', ''))

    # 3. Date de modification de l'objet (ISO UTC court "YYYY-MM-DD")
    if item_ld and item_ld.get("dateModified"):
        m_dt = re.match(r'(\d{4}-\d{2}-\d{2})', str(item_ld["dateModified"]))
        if m_dt:
            extras["changed_on"] = m_dt.group(1)

    return extras


def extract_perm(html):
    perm_val = None
    for pat in (
        r'Permanent</span></dt><dd[^>]*>(.*?)</dd>',
        r'>Permanent(?:\s+Value)?</dt><dd[^>]*>(.*?)</dd>',
    ):
        m = re.search(pat, html, re.DOTALL)
        if m:
            perm_val = parse_num(strip_tags(m.group(1)))
            if perm_val is not None:
                break

    perm_trend = None
    m = re.search(r'>Perm(?:anent)?\s+Trend</dt><dd[^>]*>(.*?)</dd>', html, re.DOTALL)
    if m:
        perm_trend = parse_trend(strip_tags(m.group(1)))

    return perm_val, perm_trend


def extract_perm_url(html, slug):
    m = re.search(r'<a[^>]*href="([^"]*)"[^>]*>[^<]*<span[^>]*>Permanent</span></a>', html)
    if m:
        href = m.group(1).strip()
        if href.startswith("http://") or href.startswith("https://"):
            return href
        if href.startswith("/"):
            return f"https://bloxfruitsvalues.com{href}"
    return f"{BASE_ITEM_URL}{slug}?form=Permanent."


def scrape_slug(slug):
    url = f"{BASE_ITEM_URL}{slug}"
    html = fetch_text(url)
    if not html:
        return []

    blocks = parse_json_ld_blocks(html)
    item_ld = extract_item_ld(blocks, slug)

    name = extract_name(item_ld, blocks, html, slug)
    cat = extract_category(blocks, html)
    reg_val = extract_reg_value(item_ld, html)
    reg_demand = extract_demand(html)
    reg_trend = extract_trend(html)
    reg_extras = extract_market_extras(html, item_ld)

    entries = []

    if cat == "fruit":
        if reg_val or reg_demand:
            entry = {
                "name": name,
                "type": "fruit",
                "value": reg_val,
                "demand": reg_demand,
                "trend": reg_trend,
            }
            entry.update(reg_extras)
            entries.append(entry)

        perm_val, perm_trend = extract_perm(html)
        if perm_val:
            perm_demand = None
            perm_extras = {}
            perm_html = fetch_text(extract_perm_url(html, slug), required=False)
            if perm_html:
                perm_demand = extract_demand(perm_html)
                tab_trend = extract_trend(perm_html)
                if tab_trend:
                    perm_trend = tab_trend
                perm_extras = extract_market_extras(perm_html, item_ld)
            entry = {
                "name": name,
                "type": "permanent",
                "value": perm_val,
                "demand": perm_demand,
                "trend": perm_trend,
            }
            entry.update(perm_extras)
            entries.append(entry)
    else:
        if reg_val or reg_demand:
            entry = {
                "name": name,
                "type": cat,
                "value": reg_val,
                "demand": reg_demand,
                "trend": reg_trend,
            }
            entry.update(reg_extras)
            entries.append(entry)

    return entries


def scrape_changes(unique_items):
    """Récupère les mouvements récents sur /changes. Totalement optionnel : renvoie [] en cas d'erreur."""
    html = fetch_text(CHANGES_URL, attempts=2, required=False)
    if not html:
        return []

    # Table de résolution (nom_lower, is_perm) -> type TradeScope
    type_by_key = {}
    for it in unique_items:
        is_perm = it["type"] == "permanent"
        type_by_key[(it["name"].lower().strip(), is_perm)] = it["type"]

    changes = []
    seen = set()
    # Format observé sur /changes :
    # "1 Starlight Gravity (Regular) 660M → 510M · Yesterday −23%"
    pattern = re.compile(
        r'^\d+\s+(.+?)\s+\((Regular|Permanent)\)\s+'
        r'([0-9][0-9.,]*[KkMmBbTt]?)\s*[→>-]+\s*([0-9][0-9.,]*[KkMmBbTt]?)\s*·\s*'
        r'(.+?)\s+([+−-]\d+)%'
    )
    for m in re.finditer(r'<li[^>]*>(.*?)</li>', html, re.DOTALL):
        txt = strip_tags(m.group(1))
        mc = pattern.match(txt)
        if not mc:
            continue
        raw_name, form, old_s, new_s, when_s, pct_s = mc.groups()
        name = clean_name(raw_name)
        is_perm = form == "Permanent"
        item_type = type_by_key.get((name.lower().strip(), is_perm), "permanent" if is_perm else "fruit")
        old_val = parse_num(old_s)
        new_val = parse_num(new_s)
        if not old_val or not new_val:
            continue
        pct = int(pct_s.replace('−', '-'))
        key = (name.lower().strip(), item_type)
        if key in seen:
            continue
        seen.add(key)
        changes.append({
            "name": name,
            "type": item_type,
            "old_value": old_val,
            "new_value": new_val,
            "percent": pct,
            "when": when_s.strip(),
        })
        if len(changes) >= 16:
            break
    return changes


def validate_feed(slugs, raw_items, unique_items):
    """Garde-fou avant écriture : empêche d'écraser values.json si le site change de structure."""
    errors = []
    if len(slugs) < 50:
        errors.append(f"Trop peu d'objets dans le sitemap ({len(slugs)} < 50).")

    if len(unique_items) < 80:
        errors.append(f"Trop peu d'entrées extraites ({len(unique_items)} < 80).")

    dropped = len(raw_items) - len(unique_items)
    if raw_items and dropped > max(5, len(raw_items) * 0.10):
        errors.append(
            f"Trop de doublons éliminés ({dropped}/{len(raw_items)}) : "
            "l'extraction du nom a probablement cassé."
        )

    counts = Counter(it["type"] for it in unique_items)
    for required_type in ("fruit", "permanent", "gamepass", "limited"):
        if counts[required_type] == 0:
            errors.append(
                f"Aucune entrée de type « {required_type} » : "
                "l'extraction de catégorie ou de valeur permanente a probablement cassé."
            )

    with_val = sum(1 for it in unique_items if it["value"] is not None)
    if unique_items and (with_val / len(unique_items)) < 0.70:
        errors.append(
            f"Trop peu de valeurs numériques extraites ({with_val}/{len(unique_items)}) : "
            "l'extraction de la valeur a probablement cassé."
        )

    perms = [it for it in unique_items if it["type"] == "permanent"]
    if perms:
        perm_dem = sum(1 for it in perms if it["demand"] is not None)
        perm_tr = sum(1 for it in perms if it["trend"] is not None)
        if (perm_dem / len(perms)) < 0.70:
            errors.append(
                f"Trop peu de demandes permanentes extraites ({perm_dem}/{len(perms)}) : "
                "l'onglet Permanent (?form=Permanent.) a probablement changé."
            )
        if (perm_tr / len(perms)) < 0.70:
            errors.append(
                f"Trop peu de tendances permanentes extraites ({perm_tr}/{len(perms)}) : "
                "l'onglet Permanent (?form=Permanent.) a probablement changé."
            )

    if errors:
        detail = "\n  - ".join(errors)
        raise SystemExit(
            f"Contrôle de cohérence échoué, fichier de valeurs non modifié :\n  - {detail}"
        )


def generate_feed(max_workers=10):
    t0 = time.time()
    print("1/4 Récupération de la liste des objets depuis le sitemap...")
    slugs = get_slugs()
    print(f"Trouvé {len(slugs)} objets.")

    print(f"2/4 Téléchargement et extraction des données ({max_workers} threads)...")
    items = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for res in executor.map(scrape_slug, slugs):
            items.extend(res)

    # Dédoublonnage strict par (nom, type)
    seen = set()
    unique_items = []
    for it in items:
        key = (it["name"].lower().strip(), it["type"])
        if key not in seen:
            seen.add(key)
            unique_items.append(it)

    validate_feed(slugs, items, unique_items)

    print("3/4 Récupération des mouvements récents (/changes)...")
    changes = scrape_changes(unique_items)

    counts = Counter(it["type"] for it in unique_items)
    with_val = sum(1 for it in unique_items if it["value"] is not None)
    with_range = sum(1 for it in unique_items if "trade_low" in it)
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    feed = {
        "format": 1,
        "updated_at": now_utc,
        "source": "bloxfruitsvalues.com",
        "items": unique_items,
    }
    if changes:
        feed["changes"] = changes

    dur = time.time() - t0
    print(
        f"4/4 Terminé en {dur:.2f}s ! {len(unique_items)} entrées validées "
        f"({with_val} avec valeur, {with_range} avec fourchette réelle, {len(changes)} mouvements récents ; "
        f"fruit={counts['fruit']}, permanent={counts['permanent']}, "
        f"limited={counts['limited']}, gamepass={counts['gamepass']})."
    )
    return feed


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "values", "values.json")
    feed = generate_feed()
    abs_target = os.path.abspath(target)
    os.makedirs(os.path.dirname(abs_target), exist_ok=True)
    tmp_target = abs_target + ".tmp"
    with open(tmp_target, "w", encoding="utf-8") as f:
        json.dump(feed, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_target, abs_target)
    print(f"Fichier de valeurs écrit avec succès : {abs_target}")
