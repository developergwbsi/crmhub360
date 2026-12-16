"""Buscador de prospectos («buscador_<empresa>»): investiga en internet, a partir de lo que la empresa vende (cliente ideal + catálogo), empresas que podrían necesitarlo
y deja en Prospectos (origen «finder») solo lo que tiene una fuente pública verificable. Reglas: nunca se adivinan correos; solo datos de contacto de negocio publicados
por la propia empresa o un directorio; los correos personales (gmail, hotmail…) se descartan; cada prospecto guarda la dirección donde se halló.
Los hallados NUNCA salen por WhatsApp/SMS ni por el proveedor de correo transaccional (Resend): solo por un remitente aparte y con aprobación de una persona (agent._deliver).
Configuración: settings.finder = {enabled, daily_limit, focus, last_run}. Licencia: settings.limits.finder."""
import asyncio
import difflib
import json
import logging
import re
from datetime import datetime, timezone

from . import compliance, db, llm, prospects, searchengines, sitescan

log = logging.getLogger("hub.finder")
FREE_MAIL = {"gmail.com", "googlemail.com", "hotmail.com", "outlook.com", "live.com", "yahoo.com", "yahoo.es", "icloud.com", "msn.com", "proton.me", "protonmail.com"}
SCHEMA = {"type": "object", "properties": {"candidates": {"type": "array", "items": {"type": "object", "properties": {
    "company": {"type": "string"}, "website": {"type": "string"}, "sector": {"type": "string", "description": "sector en 1 a 3 palabras"}, "city": {"type": "string"},
    "contact_name": {"type": "string", "description": "solo si la fuente lo publica; si no, vacío"}, "contact_title": {"type": "string"},
    "email": {"type": "string", "description": "correo de negocio publicado en la fuente, tal cual; vacío si no aparece. NUNCA lo deduzcas"},
    "phone": {"type": "string", "description": "teléfono publicado en la fuente; vacío si no aparece"},
    "source_url": {"type": "string", "description": "dirección exacta donde aparece el dato de contacto"},
    "why": {"type": "string", "description": "una frase: por qué necesitaría lo que vendemos"}},
    "required": ["company", "source_url", "why"]}}}, "required": ["candidates"]}


def _domain(u: str) -> str:
    m = re.search(r"(?:https?://)?(?:www\.)?([a-z0-9.-]+\.[a-z]{2,})", (u or "").lower())
    return m.group(1) if m else ""


def typo_suspect(email: str, website: str, source: str) -> bool:
    """¿El dominio del correo es casi igual (pero no igual) al del sitio? Suele ser una errata de la página o del modelo; un rebote daña la reputación del remitente."""
    ed = email.partition("@")[2]
    for site in (_domain(website), _domain(source)):
        if site and ed != site and not ed.endswith("." + site) and not site.endswith("." + ed) and difflib.SequenceMatcher(None, ed, site).ratio() >= 0.85:
            return True
    return False


def config(tenant: dict) -> dict:
    f = ((tenant.get("settings") or {}).get("finder") or {})
    return {"enabled": bool(f.get("enabled")), "daily_limit": max(1, min(100, int(f.get("daily_limit") or 20))), "focus": str(f.get("focus") or "")[:600], "last_run": f.get("last_run"), "mode": str(f.get("mode") or "maps"),
            "auto": bool(f.get("auto")), "hour": int(f.get("hour") if f.get("hour") is not None else 9), "hour2": (int(f["hour2"]) if f.get("hour2") not in (None, "") else None), "autonomy": "auto" if f.get("autonomy") == "auto" else "approval", "pipeline_last": f.get("pipeline_last"),
            "report": {"enabled": bool((f.get("report") or {}).get("enabled")), "hour": int((f.get("report") or {}).get("hour") if (f.get("report") or {}).get("hour") is not None else 11), "to": list((f.get("report") or {}).get("to") or []), "last": (f.get("report") or {}).get("last")}}


def licensed(tenant: dict) -> bool:
    return bool((((tenant.get("settings") or {}).get("limits") or {}).get("finder")))


def _save(slug: str, patch: dict) -> None:
    with db.pool.connection() as c:
        c.execute("UPDATE tenants SET settings = jsonb_set(COALESCE(settings,'{}'::jsonb), '{finder}', COALESCE(settings->'finder','{}'::jsonb) || %s::jsonb, true) WHERE slug=%s", (json.dumps(patch), slug))


def _next_niches(tenant: dict, slug: str, k: int = 1) -> list[str]:
    """Los k nichos que toca trabajar: entre los activos (no en pausa), los que menos prospectos trajeron en los últimos 14 días. Así todos los nichos se trabajan por turnos."""
    icp = prospects.icp(tenant)
    paused = set(icp.get("paused_niches") or [])
    niches = [x for x in icp["industries"] if x not in paused]
    if len(niches) < 2:
        return niches[:1]
    with db.pool.connection() as c:
        rows = c.execute("SELECT lower(industry) i FROM prospects WHERE tenant=%s AND origin='finder' AND created_at > now() - interval '14 days'", (slug,)).fetchall()
    inds = [r["i"] for r in rows]
    prio = [x.lower() for x in (((tenant.get("settings") or {}).get("finder") or {}).get("priority_niches") or [])]
    cov = lambda n: sum(1 for i in inds if n in i or i in n)
    # primero los nichos prioritarios (los menos cubiertos entre ellos), después el resto por cobertura
    return sorted(niches, key=lambda n: (n.lower() not in prio, cov(n)))[:max(1, k)]


def _brief(tenant: dict, cfg: dict, n: int, already: list[str], niche: str = "") -> str:
    icp = prospects.icp(tenant)
    ag = ((tenant.get("settings") or {}).get("agents") or [{}])[0].get("config") or (tenant.get("settings") or {}).get("agent") or {}
    co = ag.get("company") or {}
    return (f"EMPRESA QUE VENDE: {tenant.get('name')}\n{co.get('about', '')}\n\nLO QUE OFRECE:\n{co.get('services', '')}\n\nCLIENTE IDEAL: {icp['describe']}\n"
            f"Sectores: {', '.join(icp['industries'])}\nPaíses: {', '.join(icp['countries']) or 'cualquiera'}\nCargos que deciden: {', '.join(icp['titles'])}\n"
            f"{('NICHO DE ESTA BÚSQUEDA (busca solo en este sector): ' + niche) if niche else ''}\n"
            f"{('ENFOQUE DE ESTA BÚSQUEDA: ' + cfg['focus']) if cfg['focus'] else ''}\n\n"
            "TAMAÑO: busca pymes, micropymes y negocios locales (de 1 a ~200 empleados, con dueño o gerente accesible). NO incluyas grandes empresas, multinacionales, bancos, fintech grandes, cadenas o marcas nacionales conocidas (p. ej. Éxito, Arturo Calle, Bold): ya tienen sus propios sistemas y no son el cliente.\n"
            f"TAREA: busca en internet hasta {n} empresas reales que encajen y que NO estén en esta lista de ya conocidas: {', '.join(already[:80]) or '(ninguna)'}.\n"
            "Para cada una entrega el correo o teléfono de NEGOCIO que ella misma publica (su sitio web, página de contacto o un directorio público) y la dirección exacta de esa fuente. "
            "Reglas estrictas: no adivines ni construyas correos (nada de nombre@dominio supuesto); no uses correos personales; si una empresa no publica contacto, omítela; "
            "no incluyas datos de personas naturales que no sean la cara pública del negocio.")


ZONAS_PRIO = ["Siete de Agosto", "Doce de Octubre", "Primero de Mayo Carrera 30", "Restrepo", "Ricaurte", "Paloquemao", "Quinta Paredes", "San Andresito Carrera 38", "Zona Industrial Montevideo", "Carrera 68", "Alquería"]   # barrios comerciales e industriales donde hay más pymes
ZONAS = ["Chapinero", "Teusaquillo", "Barrios Unidos", "Puente Aranda", "Kennedy", "Fontibón", "Engativá", "Suba", "Usaquén", "Los Mártires", "Antonio Nariño", "Bosa", "Tunjuelito", "Ciudad Bolívar", "San Cristóbal", "Rafael Uribe Uribe", "Santa Fe", "Candelaria", "Usme"]
CHAINS = 1500   # negocios con más reseñas que esto suelen ser cadenas grandes: no son el cliente


CITIES = [{"city": "Bogotá", "country": "CO"}, {"city": "Medellín", "country": "CO"}, {"city": "Cali", "country": "CO"}, {"city": "Barranquilla", "country": "CO"}, {"city": "Lima", "country": "PE"}]
EXTRA_CITIES = [{"city": "Buenos Aires", "country": "AR"}, {"city": "Córdoba", "country": "AR"}, {"city": "Rosario", "country": "AR"}]   # solo para rubros con ciudades propias (settings.finder.niche_cities)


def _maps_queries(tenant: dict, niches: list[str], k: int) -> list[tuple]:
    """Consultas «rubro + zona + ciudad» que aún no se hicieron en los últimos 45 días (settings.finder.maps_done). Ciudades: settings.finder.cities
    ([{city, country}], por defecto Bogotá, Medellín, Cali, Barranquilla y Lima); se turnan para que todas tengan cupo. Bogotá se recorre por barrios.
    Devuelve (rubro, consulta, país, gl)."""
    st = ((tenant.get("settings") or {}).get("finder") or {})
    cities = [c for c in (st.get("cities") or ([{"city": st["city"], "country": "CO"}] if st.get("city") else CITIES)) if isinstance(c, dict) and c.get("city")]
    lim = datetime.now(timezone.utc).timestamp() - 45 * 86400
    done = {q for q, t in (st.get("maps_done") or {}).items() if t > lim}
    nc = {str(k).lower(): [str(x).lower() for x in v] for k, v in (st.get("niche_cities") or {}).items() if isinstance(v, list)}   # settings.finder.niche_cities = {rubro: [ciudades]}
    per = []
    base = {str(c["city"]).lower() for c in cities}
    cities = cities + [c for c in (st.get("extra_cities") or EXTRA_CITIES) if isinstance(c, dict) and c.get("city") and str(c["city"]).lower() not in base]
    for c in cities:
        city, cc = str(c["city"]), str(c.get("country") or "CO").upper()[:2]
        zonas = list(st.get("zones") or (ZONAS_PRIO + ZONAS)) if city.lower().startswith("bogot") else [""]
        lst = []
        for n in niches:
            where = nc.get(n.lower())   # rubro con ciudades propias (p. ej. los de RtapHub360): solo se busca ahí y sin recorrer barrios
            if (where is not None and city.lower() not in where) or (where is None and city.lower() not in base):
                continue
            for z in ([""] if where is not None else zonas):
                q = f"{n} {z} {city}".replace("  ", " ").strip()
                if q not in done:
                    lst.append((n, q, cc, cc.lower()))
        per.append(lst)
    out = []
    while any(per) and len(out) < k:   # una consulta de cada ciudad por turno
        for lst in per:
            if lst and len(out) < k:
                out.append(lst.pop(0))
    return out


async def _find_sites(eng: dict, rows: list[dict], tenant: dict, limit: int = 12) -> int:
    """A los negocios sin sitio propio les busca su página en internet (nombre + ciudad) para poder leer de ahí el correo que publican.
    Solo se acepta un resultado que sea sitio propio (no red social ni directorio) y cuyo dominio o título se parezca al nombre del negocio."""
    from . import sitescan, wallet
    todo = [r for r in rows if not r.get("sitio") and not r.get("correo")][:limit]
    if not todo:
        return 0
    if eng.get("source") != "own":
        try:
            wallet.charge(tenant, "search", len(todo), note="Búsqueda de la web de negocios")
        except Exception:
            return 0

    def key(t: str) -> set:
        return {w for w in re.findall(r"[a-záéíóúñ0-9]{4,}", (t or "").lower()) if w not in ("pasteleria", "reposteria", "panaderia", "pastelería", "repostería", "panadería", "cafe", "café", "bogota", "bogotá", "tortas", "postres", "artesanal")}

    async def one(r):
        try:
            res = await searchengines.search(eng, f"{r['empresa']} {str(r.get('ciudad') or '')[-30:]}", 6)
        except Exception:
            return 0
        k = key(r["empresa"].split("|")[0])
        for x in res:
            u = x.get("url") or ""
            if sitescan.own_site(u) and k and (k & key(sitescan.host_of(u).replace(".", " ").replace("-", " ")) or len(k & key(x.get("title"))) >= 2):
                r["sitio"] = u[:200]
                return 1
        return 0
    return sum(await asyncio.gather(*(one(r) for r in todo)))


async def run_maps(tenant: dict, cfg: dict, eng: dict, niches: list[str], n: int) -> dict:
    """Búsqueda por mapas: negocios reales por rubro y zona, con teléfono y sitio web; el correo se recoge abriendo su sitio."""
    from . import wallet
    slug = tenant["slug"]
    if eng.get("source") != "own":
        wallet.require(tenant, "search")
    qs = _maps_queries(tenant, niches, max(2, min(8, n // 4 or 2)))
    if not qs:
        return {"found": 0, "ready": 0, "rejected": 0, "reason": "Ya se recorrieron todas las zonas de estos rubros; se repetirán en unas semanas."}
    if eng.get("source") != "own":
        wallet.charge(tenant, "search", len(qs), note="Búsqueda de negocios en mapas")
    res = await asyncio.gather(*(searchengines.places(eng, q, gl=gl) for _, q, _, gl in qs), return_exceptions=True)
    if all(isinstance(r, Exception) for r in res):
        raise res[0]
    with db.pool.connection() as c:
        seen = {(r["company"] or "").lower() for r in c.execute("SELECT company FROM prospects WHERE tenant=%s", (slug,)).fetchall()}
    rows, doms = [], set()
    for (nich, q, cc, _gl), r in zip(qs, res):
        if isinstance(r, Exception):
            continue
        for p in r:
            name, site = str(p.get("title") or "").strip(), str(p.get("website") or "").strip()
            if not name or name.lower() in seen or int(p.get("ratingCount") or 0) > CHAINS or not (site or p.get("phoneNumber")):
                continue
            dom = _domain(site) if site else ""
            if dom and dom in doms:
                continue   # sucursales de la misma empresa: una sola
            doms.add(dom) if dom else None
            seen.add(name.lower())
            rows.append({"nombre": name, "empresa": name, "correo": "", "telefono": str(p.get("phoneNumber") or ""), "pais": cc, "sector": nich,
                         "fuente_url": ("https://www.google.com/maps/search/?api=1&query=" + (name + " " + str(p.get("address") or "")).replace(" ", "+"))[:300],
                         "sitio": site[:200], "por_que": f"Negocio de «{nich}» (Google Maps, {p.get('rating', '?')}★) en {q}", "ciudad": str(p.get("address") or "")[:80]})
    rows.sort(key=lambda x: not x["sitio"])   # primero los que tienen sitio web: de ahí sale el correo
    rows = rows[: max(n * 3, 30)]
    found_sites = await _find_sites(eng, rows, tenant)
    improved = await sitescan.complete(rows)
    con_correo = [x for x in rows if x.get("correo")]
    rows = con_correo[:n] + [x for x in rows if not x.get("correo") and x.get("telefono")][: max(0, n // 3)]
    batch = datetime.now(timezone.utc).strftime("buscador-%Y%m%d-%H%M")
    out = await prospects.import_rows(tenant, rows, batch=batch) if rows else {"batch": batch, "received": 0, "ready": 0, "rejected": 0, "reasons": {}}
    with db.pool.connection() as c:
        c.execute("UPDATE prospects SET origin='finder', found_by='serper-maps' WHERE tenant=%s AND batch=%s", (slug, batch))
    now = datetime.now(timezone.utc).timestamp()
    md = {q: t for q, t in (((tenant.get("settings") or {}).get("finder") or {}).get("maps_done") or {}).items() if t > now - 45 * 86400}
    md.update({q: now for _, q, _, _ in qs})
    _save(slug, {"maps_done": md, "last_run": {"at": datetime.now(timezone.utc).isoformat(), "found": len(rows), "ready": out["ready"], "batch": batch}})
    await sitescan.backfill(slug)
    await prospects.enrich_pending(tenant, limit=n)
    return {"site_improved": improved, "sites_found": found_sites, "found": len(rows), "con_correo": len(con_correo), "queries": [x[1] for x in qs], **out}


async def run(tenant: dict, limit: int | None = None) -> dict:
    """Una pasada de búsqueda: investiga, valida y guarda los prospectos «ready». No promueve ni envía nada."""
    slug, cfg = tenant["slug"], config(tenant)
    if not licensed(tenant):
        raise PermissionError("El buscador no está activo en la licencia de esta empresa.")
    n = max(1, min(limit or cfg["daily_limit"], cfg["daily_limit"]))
    with db.pool.connection() as c:
        today = c.execute("SELECT count(*) n FROM prospects WHERE tenant=%s AND origin='finder' AND (created_at AT TIME ZONE 'America/Bogota')::date = (now() AT TIME ZONE 'America/Bogota')::date", (slug,)).fetchone()["n"]
        known = [r["company"] for r in c.execute("SELECT DISTINCT company FROM prospects WHERE tenant=%s AND company <> '' ORDER BY company LIMIT 200", (slug,)).fetchall()]
    room = max(0, cfg["daily_limit"] - today)
    if room == 0:
        return {"found": 0, "ready": 0, "rejected": 0, "reason": "Se alcanzó el tope diario del buscador."}
    n = min(n, room)
    niches = _next_niches(tenant, slug, k=min(4, max(1, n // 2))) or [""]   # una búsqueda por rubro: cada pasada trabaja varios nichos a la vez
    per = max(1, -(-n // len(niches)))
    log.info("finder %s: rubros de esta pasada: %s", slug, niches)
    eng = searchengines.resolve(tenant)
    if eng["engine"] == "serper" and eng.get("api_key") and cfg["mode"] == "maps":
        return await run_maps(tenant, cfg, eng, niches, n)

    async def one(niche: str) -> str:
        brief = _brief(tenant, cfg, per, known, niche)
        if eng["engine"] == "claude":
            return await llm.web_search(tenant, "Eres un investigador comercial riguroso. Solo reportas lo que verificaste en una página pública y siempre citas su dirección. Respondes en español.",
                                        brief, max_uses=min(10, 2 + per // 2))
        return await searchengines.report(tenant, brief, per, eng)   # buscador con clave (propia o prestada): consultas → resultados → lectura de páginas

    parts = await asyncio.gather(*(one(x) for x in niches), return_exceptions=True)
    ok = [r for r in parts if not isinstance(r, Exception)]
    if not ok:
        raise parts[0]
    report = "\n\n=====\n\n".join(ok)
    d = {}
    for _ in range(2):   # a veces la primera estructuración sale vacía aunque el informe traiga empresas: se reintenta una vez
        d = await llm.chat_json(tenant, "Extraes datos de un informe de investigación a JSON. Copia solo lo que el informe afirma, con su dirección de fuente; no inventes ni completes datos.",
                                f"INFORME:\n{report[:40000]}", SCHEMA, 3000)
        if d.get("candidates"):
            break
    rows, dropped = [], 0
    for c in [x for x in (d.get("candidates") or []) if isinstance(x, dict)][:n]:   # el modelo a veces devuelve texto suelto en lugar de un objeto
        src, email, phone = str(c.get("source_url") or "").strip(), str(c.get("email") or "").strip().lower(), str(c.get("phone") or "").strip()
        if not re.match(r"^https?://", src):
            dropped += 1; continue
        if email and email.partition("@")[2] in FREE_MAIL:
            email = ""   # correo personal: no se usa en frío
        if email and typo_suspect(email, str(c.get("website") or ""), src):
            email = ""   # dominio casi igual al del sitio: posible errata, no se usa
        if not email and not phone and not sitescan.own_site(str(c.get("website") or "")):
            dropped += 1; continue
        rows.append({"nombre": str(c.get("contact_name") or "")[:120] or c.get("company"), "empresa": c.get("company"), "cargo": c.get("contact_title") or "", "correo": email, "telefono": phone, "pais": "",
                     "sector": c.get("sector") or "", "fuente_url": src[:300], "sitio": str(c.get("website") or "")[:200], "por_que": str(c.get("why") or "")[:300], "ciudad": str(c.get("city") or "")[:80]})
    improved = await sitescan.complete(rows)   # abre el sitio de cada empresa y recoge lo que publica (correos, WhatsApp, redes)
    before = len(rows)
    rows = [r for r in rows if r.get("correo") or r.get("telefono")]
    dropped += before - len(rows)
    batch = datetime.now(timezone.utc).strftime("buscador-%Y%m%d-%H%M")
    res = await prospects.import_rows(tenant, rows, batch=batch) if rows else {"batch": batch, "received": 0, "ready": 0, "rejected": 0, "reasons": {}}
    with db.pool.connection() as c:
        c.execute("UPDATE prospects SET origin='finder', found_by=%s WHERE tenant=%s AND batch=%s", (eng["engine"], slug, batch))
    _save(slug, {"last_run": {"at": datetime.now(timezone.utc).isoformat(), "found": len(d.get("candidates") or []), "ready": res["ready"], "batch": batch}})
    await sitescan.backfill(slug)
    await prospects.enrich_pending(tenant, limit=n)
    return {"site_improved": improved, "found": len(d.get("candidates") or []), "dropped_no_source_or_contact": dropped, **res}
