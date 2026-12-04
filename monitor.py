"""Vigilancia de fuentes públicas, sin LLM. No presenta solicitudes ni envía sin --deliver."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import time
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from email.message import EmailMessage
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit, quote, unquote
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

from pypdf import PdfReader

AGENT = "VigilanteProgramasEmpleo/0.1 (public job notices; hourly checks)"
MAX_BYTES = 24 * 1024 * 1024
PDF_RENDER_LOCK = threading.Lock()
HOST_LOCK = threading.Lock()
HOST_FAILURES = {}
HOST_NEXT = {}
EXTRACTION_VERSION = 5
ALLOWED_HOSTS = {"labora.gva.es", "www.idea-alzira.com", "idea-alzira.com", "silla.e-oer.com", "silla.sede.dival.es", "sedeelectronica.alzira.es", "aytosagunto.es", "www.aytosagunto.es", "sagunto.portalemp.com", "picanya.portalemp.com", "picanya.org", "www.picanya.org"}
# Observed document storage redirect used by IDEA's own PDF links.
ALLOWED_HOSTS.add("0b6e09b9-fe3a-4f21-b15a-c9ff5db0fc9a.filesusr.com")
ALLOWED_HOSTS.update({"simatdelavalldigna.sede.dival.es","mancomunitatriberabaixa.sedelectronica.es","sede.algemesi.es","ontinyent.sedipualba.es","lafontdelafiguera.sedelectronica.es","betera.sedelectronica.es","benaguasil.sede.dival.es","alfafar.sedelectronica.es","sedavi.sede.dival.es","alcasser.sedelectronica.es","manises.sedipualba.es","www.mislata.es","rafelbunyol.sedelectronica.es","massamagrell.sedelectronica.es","ayora.sedelectronica.es"})
ALLOWED_HOSTS.update({"sede.valencia.es","oficinavirtual.ribarroja.es","sede.lliria.es"})
ALLOWED_HOSTS.update({"tavernesdevalldigna.sede.dival.es","sede.xirivella.es"})
MONTHS = {"enero":1,"gener":1,"febrero":2,"febrer":2,"marzo":3,"marc":3,"abril":4,"mayo":5,"maig":5,"junio":6,"juny":6,"julio":7,"juliol":7,"agosto":8,"agost":8,"septiembre":9,"setembre":9,"octubre":10,"noviembre":11,"novembre":11,"diciembre":12,"desembre":12}

# LABORA still links these 2025 lists, but both official document URLs return 404.
# They are historical concessions, not current personnel selections.
RETIRED_BROKEN_DOCUMENTS = {
    "https://labora.gva.es/documents/166000883/177253211/Actualizaci%C3%B3n+listados+concesi%C3%B3n+FESTA+Alicante.pdf/0106b121-b061-4f23-a7ac-d3fd66f2ad30",
    "https://labora.gva.es/documents/166000883/177243583/Listado+proyectos+APROBADOS+FET2+2025+CASTELL%C3%93N%2C%20FTLPROYA2.pdf/509af113-7540-4369-9f87-8b4902892e3e",
}

def utcnow():
    return datetime.now(timezone.utc).isoformat()

def fold(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))

def relevant_sagunt_document(url, label=""):
    hay = fold(url + " " + label)
    return any(word in hay for word in ("taller", "escola", "escuela", "formem", "fotae", "festa", "fotav", "docent", "labora"))

def listing_publication_date(label):
    for value in re.findall(r"\b\d{1,2}/\d{1,2}/20\d{2}\b", label):
        try:
            return datetime.strptime(value, "%d/%m/%Y").date()
        except ValueError:
            pass
    return None

def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)

def canonical(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), quote(unquote(p.path), safe="/;:@+"), p.query, ""))

class Page(HTMLParser):
    """Only visible HTML. Anchor context recovers uninformative 'descarga' labels."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.links = [], []
        self.skip = 0
        self.anchor = None
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        if self.skip:
            return
        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "tr"):
            self.parts.append("\n")
        if tag == "a":
            self.anchor = {"href":dict(attrs).get("href", ""), "label":"", "context":" ".join(self.parts)[-550:]}
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1
            return
        if self.skip:
            return
        if tag == "a" and self.anchor:
            self.links.append(self.anchor)
            self.anchor = None
        if tag in ("p", "div", "li", "h1", "h2", "h3", "tr"):
            self.parts.append("\n")
    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)
            if self.anchor is not None:
                self.anchor["label"] += data
    def text(self):
        return "\n".join(" ".join(x.split()) for x in "".join(self.parts).splitlines() if x.strip())

def normalize(text):
    """Remove narrowly identified signature metadata, NEVER arbitrary dates/years."""
    clean = []
    signature = 0
    for raw in unicodedata.normalize("NFKC", html.unescape(text)).splitlines():
        line = " ".join(raw.split())
        f = fold(line)
        if re.match(r"^(csv\s*:|c[oó]digo seguro de verificaci[oó]n\s*:|codi segur de verificaci[oó]\s*:|url de validaci[oó]|url de verificaci[oó])", line, re.I):
            continue
        if re.match(r"^(firmado por|firmat per)$", f):
            signature = 5
            continue
        if re.match(r"^(segell|sello|publicat|publicado|data de public|fecha de public)", f):
            signature = 0
        if signature:
            signature -= 1
            if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?", line):
                signature = 0
                continue
        line = re.sub(r"(?i)(firmado electr[oó]nicamente|signat electr[oò]nicament)(\s+(?:el\s+)?\d{1,2}/\d{1,2}/\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)", r"\1 [fecha firma]", line)
        if re.fullmatch(r"(?i)p[aáà]g(?:ina)?\.?\s*\d+\s*(?:de|/)\s*\d+", line):
            continue
        if line:
            clean.append(line)
    return " ".join(clean)

def extract_pdf(data):
    reader = PdfReader(io.BytesIO(data))
    texts = [(p.extract_text() or "") if '/Contents' in p else '' for p in reader.pages]
    # A partly scanned PDF must not be reported as fully read.
    unread = [i+1 for i,t in enumerate(texts) if len(re.sub(r"\s", "", normalize(t))) < 60]
    if unread:
        engine = shutil.which("tesseract")
        node = os.environ.get('OCR_NODE')
        if not engine and not node:
            raise ValueError("PDF sin texto suficiente en páginas " + str(unread) + "; OCR no disponible")
        import pypdfium2
        with tempfile.TemporaryDirectory() as tmp:
            for number in unread:
                path = Path(tmp)/f"page{number}.png"
                # PDFium is not thread safe; OCR processes may run concurrently.
                with PDF_RENDER_LOCK:
                    doc = pypdfium2.PdfDocument(data)
                    page = doc[number-1]
                    bitmap = page.render(scale=2)
                    rendered = bitmap.to_pil()
                    # Extremely sparse scan dust is not an unreadable document page.
                    blank = sum(rendered.convert('L').histogram()[:220]) <= 50
                    if not blank:rendered.save(path)
                    bitmap.close()
                    page.close()
                    doc.close()
                if blank:
                    texts[number-1]=''
                    continue
                command = [engine,str(path),"stdout","-l","spa+cat","--psm","3"] if engine else [node,str(Path(__file__).with_name('ocr.cjs')),str(path)]
                process = subprocess.run(command,capture_output=True,timeout=120)
                recognized = process.stdout.decode("utf-8",errors="replace")
                if engine and (process.returncode or len(recognized.strip()) < 25):
                    for mode in ('6','11'):
                        process=subprocess.run([engine,str(path),'stdout','-l','spa+cat','--psm',mode],capture_output=True,timeout=120)
                        recognized=process.stdout.decode('utf-8',errors='replace')
                        if not process.returncode and len(recognized.strip())>=25:break
                if process.returncode or len(recognized.strip()) < 25:
                    raise ValueError(f"OCR no fiable en página {number}; revisar documento")
                texts[number-1] = recognized
    if not any(len(normalize(t))>=25 for t in texts):
        raise ValueError('OCR: PDF vacío o sin contenido legible')
    return "\n\f\n".join(texts)

def details(text):
    f = fold(" ".join(text.split()))
    result = {"codes":sorted(set(re.findall(r"\b[A-Z]{4}\d{4}\b", text.upper()))), "deadlines":[], "relative_deadlines":[], "publication_dates":[], "review_required":False}
    for m in re.finditer(r"(?:publicat a tauler[^\d]{0,70}|publicado en[^\d]{0,70})(\d{1,2}/\d{1,2}/\d{4})",f):
        try:
            result["publication_dates"].append(datetime.strptime(m.group(1),"%d/%m/%Y").date().isoformat())
        except ValueError:
            result["review_required"] = True
    # Numeric ranges, as in LABORA calendars. Does not infer a year from the clock.
    for m in re.finditer(r"\b(?:del?\s+)?(\d{1,2}/\d{1,2}/\d{4})\s*(?:al?|hasta|[-–])\s*(\d{1,2}/\d{1,2}/\d{4})", f):
        try:
            a,b = [datetime.strptime(x, "%d/%m/%Y").date().isoformat() for x in m.groups()]
            result["deadlines"].append({"start":a,"end":b,"evidence":m.group(0)})
        except ValueError:
            result["review_required"] = True
    months = "|".join(MONTHS)
    pattern = rf"\bdel?\s+(\d{{1,2}})\s+al?\s+(\d{{1,2}})\s+(?:de\s+)?(?:d[’']\s*)?({months})\s+(?:de\s+)?(\d{{4}})"
    for m in re.finditer(pattern, f):
        try:
            d1,d2,month,year = m.groups()
            a = datetime(int(year), MONTHS[month], int(d1)).date().isoformat()
            b = datetime(int(year), MONTHS[month], int(d2)).date().isoformat()
            result["deadlines"].append({"start":a,"end":b,"evidence":m.group(0)})
        except ValueError:
            result["review_required"] = True
    for m in re.finditer(r"\b(\d+|un|uno|dos|tres)\s+di(?:a|es|as)\s+habil(?:es|s)?\b", f):
        result["relative_deadlines"].append(f[max(0,m.start()-90):m.end()+210])
    # Preserve contradictions instead of inventing a computed closing date.
    if result["relative_deadlines"] or len(result["deadlines"]) > 1:
        result["review_required"] = True
    result["deadline_status"] = "fechas_explicitas" if result["deadlines"] else "revisar_documento"
    return result

def retired_labora_calendar(record, live_urls, roots_ok, today):
    """Archive only previously read, expired calendars detached from healthy roots.

    A missing current document, unknown date, or failed root must remain a failure.
    Keep the record and hashes: rediscovery automatically activates reading again.
    """
    url = canonical(record.get("url", ""))
    if not roots_ok or url in live_urls:
        return False
    if (record.get("entity") != "LABORA" or record.get("kind") != "pdf"
            or not urlsplit(url).path.startswith("/documents/d/labora/fechas-presen-documen-")
            or not record.get("hash") or not record.get("last_success")
            or "HTTP Error 404:" not in record.get("error", "")):
        return False
    details = record.get("details", {})
    deadlines = details.get("deadlines", [])
    if not deadlines or details.get("relative_deadlines"):
        return False
    try:
        return all(date.fromisoformat(d["end"]) < today for d in deadlines)
    except (KeyError, TypeError, ValueError):
        return False


def candidates(page, base, entity, depth):
    found = {}
    for link in page.links:
        url = canonical(urljoin(base, link["href"]))
        if url in RETIRED_BROKEN_DOCUMENTS:
            continue
        p = urlsplit(url)
        if p.scheme != "https" or p.hostname not in ALLOWED_HOSTS:
            continue
        label = " ".join(link["label"].split())
        context = " ".join(link["context"].split())
        hay = fold(label + " " + url)
        doc = ".pdf" in p.path.lower() or "/documents/" in p.path
        selected = False
        if entity == "LABORA":
            selected = doc and any(w in hay for w in ("calendari", "fechas-presen", "fecha", "calendario", "listado", "llistat", "proyectos aprobados", "projectes aprovats", "concesion", "concessio", "concedid"))
            if not doc:
                selected = "/programes-mixtos-d-ocupacio/" in p.path or "tallers-d-ocupacio-per-a-dones" in p.path
        elif entity == "Alzira":
            selected = doc or any(w in hay for w in ("escolataller", "taller", "inserta", "avalem", "formem", "respirall", "teestime"))
        elif entity == "Silla":
            selected = doc or "/programas-mixtos-de-formacion-empleo/" in p.path
            if "/va/" in p.path:
                selected = False
        elif entity == "Sagunt":
            selected = (doc and relevant_sagunt_document(url,label)) or (p.hostname in ("aytosagunto.es","www.aytosagunto.es") and any(x in p.path for x in ("/administracion/empleo/","/formacion-y-empleo/")))
            selected = selected or (p.hostname == "sagunto.portalemp.com" and "/ofertas.html" in p.path)
        elif entity == "Picanya":
            selected = doc or (p.hostname == "picanya.portalemp.com" and "/ofertas.html" in p.path)
        if selected and url != canonical(base):
            found[url] = {"entity":entity,"url":url,"kind":"pdf" if doc else "page","depth":depth+1,"label":label,"context":context}
    return list(found.values())

class NoRelayRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('Redirección del lector no permitida')


def fetch(url, validators=None):
    host = urlsplit(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError("Host fuera de la lista permitida")
    with HOST_LOCK:
        if HOST_FAILURES.get(host,0) >= 3:
            raise RuntimeError("Web temporalmente inaccesible tras varios fallos; lectura pendiente hasta siguiente ejecución")
    last = None
    headers={'User-Agent':AGENT}
    relay = os.environ.get('LABORA_RELAY_URL') if host == 'labora.gva.es' else None
    request_url = url
    opener = urlopen
    if relay:
        endpoint = urlsplit(relay)
        if endpoint.scheme != 'https' or endpoint.hostname != 'vigilante-labora-lector.vigilante-dandresmz-esp.workers.dev' or endpoint.username or endpoint.password or endpoint.port not in (None,443) or endpoint.query or endpoint.fragment:
            raise ValueError('Dirección del lector no permitida')
        token = os.environ.get('LABORA_RELAY_TOKEN')
        if not token:
            raise ValueError('Falta credencial del lector')
        headers.update({'Authorization':'Bearer '+token,'User-Agent':'Mozilla/5.0 (compatible; VigilanteLabora/1.0)'})
        request_url = relay.rstrip('/')+'/?'+urlencode({'url':url})
        opener = build_opener(NoRelayRedirect()).open
    if validators:
        if validators.get('etag'):headers['If-None-Match']=validators['etag']
        if validators.get('last_modified'):headers['If-Modified-Since']=validators['last_modified']
    for attempt in range(2):
        try:
            with HOST_LOCK:
                now=time.monotonic();delay=max(0,HOST_NEXT.get(host,0)-now);HOST_NEXT[host]=now+delay+0.5
            if delay:time.sleep(delay)
            with opener(Request(request_url, headers=headers), timeout=30 if relay else 22) as response:
                if relay and urlsplit(response.headers.get('X-Source-URL','')).hostname != 'labora.gva.es':
                    raise ValueError('Origen del lector no verificado')
                if not relay and urlsplit(response.url).hostname not in ALLOWED_HOSTS:
                    raise ValueError("Redirección fuera de fuentes permitidas")
                size_limit = 40 * 1024 * 1024 if host in ("picanya.org", "www.picanya.org") and urlsplit(url).path.startswith("/api/contents/") else MAX_BYTES
                data = response.read(size_limit + 1)
                if len(data) > size_limit:
                    raise ValueError("Documento demasiado grande: requiere revisión")
                with HOST_LOCK:
                    HOST_FAILURES[host] = 0
                return data, response.headers.get("Content-Type", ""), {'etag':response.headers.get('ETag'),'last_modified':response.headers.get('Last-Modified')}
        except Exception as exc:
            if isinstance(exc,HTTPError) and exc.code==304 and validators:
                return None,'application/pdf',validators
            last = exc
            if attempt == 0:
                time.sleep(1)
    if isinstance(last,(TimeoutError,ConnectionError,URLError)) and (not isinstance(last,HTTPError) or last.code >= 500 or last.code in (403,429)):
        with HOST_LOCK:
            HOST_FAILURES[host] = HOST_FAILURES.get(host,0)+1
    raise RuntimeError(str(last))

def inspect_resource(resource):
    try:
        if resource['kind']=='listing_notice':
            text=" ".join((resource.get('label',''),resource.get('context',''))).strip()
            normalized=normalize(text)
            return dict(ok=True,resource=resource,text=text,normalized=normalized,hash=digest(normalized),details=details(text),children=[],kind='listing_notice')
        if resource['kind']=='board':
            from boards import collect
            text,children,evidence=collect(resource)
            normalized=normalize(text)
            return dict(ok=True,resource=resource,text=text,normalized=normalized,hash=digest(normalized),details={'board_evidence':evidence,'deadline_status':'fechas_de_exposicion_no_plazos_de_solicitud'},children=children,kind='board')
        cached = resource.get('_cache',{})
        valid_cache=resource['kind']=='pdf' and cached.get('extraction_version')==EXTRACTION_VERSION and cached.get('byte_hash')
        data, content_type, http_cache = fetch(resource["url"], cached.get('http_cache') if valid_cache else None)
        if data is None:
            return dict(ok=True,resource=resource,text='',hash=cached['hash'],details=cached['details'],children=[],kind='pdf',byte_hash=cached['byte_hash'],extraction_version=EXTRACTION_VERSION,http_cache=http_cache)
        is_pdf = data.startswith(b"%PDF")
        byte_hash = hashlib.sha256(data).hexdigest()
        if is_pdf and cached.get('byte_hash') == byte_hash and cached.get('extraction_version') == EXTRACTION_VERSION:
            return dict(ok=True,resource=resource,text='',hash=cached['hash'],details=cached['details'],children=[],kind='pdf',byte_hash=byte_hash,extraction_version=EXTRACTION_VERSION,http_cache=http_cache)
        if resource["kind"] == "pdf" and not is_pdf:
            raise ValueError("Se esperaba PDF; respuesta HTML o protección de acceso")
        children = []
        if is_pdf:
            text = extract_pdf(data)
        elif resource["kind"] == "api":
            payload=json.loads(data.decode("utf-8"))
            items=payload.get("items",[]) if isinstance(payload,dict) else []
            words=("ocupacio","ocupación","empleo","taller","formacio","formación","docent","fotae","escola")
            # News bodies contain large embedded images/styles. Keep visible text
            # and link targets, so these cannot dominate matching or hashing.
            cleaned=[]
            for item in items:
                page=Page()
                page.feed(str(item.get("body", "")))
                cleaned.append({"title":item.get("title", ""), "subtitle":item.get("subtitle", ""), "date":item.get("date", ""), "body":page.text(), "links":[link["href"] for link in page.links]})
            selected=[x for x in cleaned if any(w in fold(json.dumps(x,ensure_ascii=False)) for w in words)]
            text=json.dumps(selected,ensure_ascii=False,sort_keys=True)
            children=[]
            for match in re.findall(r'https://[^\s"<>\\]+',text):
                docurl=canonical(match.rstrip(').,;'))
                if urlsplit(docurl).hostname in ALLOWED_HOSTS and ('.pdf' in urlsplit(docurl).path.lower() or '/documents/' in urlsplit(docurl).path):
                    children.append(dict(entity=resource['entity'],url=docurl,kind='pdf',depth=resource.get('depth',0)+1,label='Documento enlazado'))
        else:
            page = Page()
            page.feed(data.decode("utf-8", errors="replace"))
            text = page.text()
            if resource["kind"] == "snapshot":
                if len(text) < 100 or not any(k in fold(text) for k in ("tablon","anuncio","edicto","ocupacio","empleo")):
                    raise ValueError("Tablón vacío o estructura no reconocida")
                normalized=normalize(text)
                return {"ok":True,"resource":resource,"text":text,"normalized":normalized,"hash":digest(normalized),"details":details(text),"children":[],"kind":"snapshot","byte_hash":byte_hash,"extraction_version":EXTRACTION_VERSION,"http_cache":http_cache}
            if len(text) < 200 or not any(k in fold(text) for k in ("taller", "ocupacio", "empleo", "formacio", "labora", "anuncio", "edicto")):
                raise ValueError("Contenido no reconocido, vacío o página de error")
            children = candidates(page, resource["url"], resource["entity"], resource.get("depth",0))
            if resource['kind']=='notice':
                for link in page.links:
                    docurl=canonical(urljoin(resource['url'],link['href']))
                    if urlsplit(docurl).hostname in ALLOWED_HOSTS and any(w in docurl.lower() for w in ('.pdf','documentoinformativo.aspx','documento.aspx','download')):
                        children.append(dict(entity=resource['entity'],url=docurl,kind='pdf',depth=resource.get('depth',0)+1,label=link['label']))
            if not children and resource['kind']!='notice':
                raise ValueError("No se localizaron enlaces de programas/documentos; revisar estructura")
            # Include link identities: new calendars are detected even if text is unchanged.
            text += "\n" + "\n".join(sorted(x["url"] for x in children))
        normalized = normalize(text)
        return {"ok":True,"resource":resource,"text":text,"normalized":normalized,"hash":digest(normalized),"details":details(text),"children":children,"kind":"pdf" if is_pdf else resource['kind'],"byte_hash":byte_hash,"extraction_version":EXTRACTION_VERSION,"http_cache":http_cache}
    except Exception as exc:
        return {"ok":False,"resource":resource,"error":str(exc)[:350]}

def transition(old, result, now):
    r = result["resource"]
    record = dict(old or {})
    record.update({k:v for k,v in r.items() if k != "context" and not k.startswith('_')})
    record["last_attempt"] = now
    if not result["ok"]:
        record.update(status="fallando",error=result["error"])
        event = None
        if not old or old.get("status") != "fallando":
            event = {"type":"fallo_fuente","category":"fallo","entity":r["entity"],"url":r["url"],"message":result["error"]}
        return record,event
    record.update(status="verificada",last_success=now,hash=result["hash"],details=result["details"],kind=result["kind"])
    record["children"] = [canonical(x["url"]) for x in result.get("children", [])]
    for key in ('byte_hash','extraction_version','http_cache'):
        if key in result:record[key]=result[key]
    record.pop("error",None)
    changed = old and old.get("hash") != result["hash"]
    recovered = old and old.get("status") == "fallando"
    typ = "contenido_modificado" if changed else "fuente_recuperada" if recovered else "fuente_nueva" if not old else None
    event = None
    if typ:
        event = {"type":typ,"entity":r["entity"],"url":r["url"],"kind":result.get("kind",r.get("kind","")),"label":r.get("label","").strip(),"excerpt":normalize(result.get("text", ""))[:1200],"details":result["details"],"previous_details":(old or {}).get("details")}
        event.update(classify_event(event))
    if urlsplit(r["url"]).hostname == "sede.lliria.es":
        current=result["details"].get("board_evidence",{}).get("relevant",[])
        previous={(item["id"],item["label"]) for item in (old or {}).get("details",{}).get("board_evidence",{}).get("relevant",[])}
        added=[item for item in current if (item["id"],item["label"]) not in previous]
        event={"type":"contenido_modificado" if old else "fuente_nueva","category":"revisar","entity":r["entity"],"url":r["url"],"kind":"listing_notice","label":"; ".join(item["label"] for item in added)[:350],"message":"Nueva publicación sobre selección de personal de talleres en el tablón oficial de Llíria. Comprueba el anuncio y su plazo."} if added else None
    return record,event

def event_id(event):
    return digest(json.dumps(event, sort_keys=True, ensure_ascii=False))

PROGRAM_TERMS = (
    "taller de empleo", "talleres de empleo", "taller d'ocupacio", "tallers d'ocupacio",
    "escuela taller", "escuelas taller", "escola taller", "escoles taller",
    "programa mixto", "ocupacio-formacio", "empleo-formacion", "et formem",
    "t'avalem", "talento joven", "accio inserta", "accion inserta",
    "fotae", "fotaem", "festa", "fetf",
)
STAFF_TERMS = (
    "docent", "profesor", "formador", "monitor", "director", "personal directiv",
    "auxiliar administrativ", "orientador", "coordinador", "seleccion de personal",
    "seleccio de personal",
)
OPPORTUNITY_TERMS = (
    "convocatoria", "convocatoria publica", "bases de seleccion", "bases seleccio",
    "presentacion de documentacion", "presentacio de documentacio", "presentacion de solicitudes",
    "presentacio de sollicituds", "plazo de solicitud", "termini de sollicitud",
    "oferta de empleo", "oferta d'ocupacio", "bolsa", "borsa", "vacante", "vacant",
    "seleccion", "seleccio", "sustitucion", "substitucio", "renuncia", "puesto de", "lloc de", "plaza de",
)
CLOSED_TERMS = (
    "acta provisional", "acta definitiva", "acta final", "puntuacion final",
    "baremacion", "baremacio", "resolucion de alegaciones", "resolucio d'allegacions",
    "lista provisional", "lista definitiva", "admitidos", "admesos", "cerrada", "tancada",
)
IRRELEVANT_TERMS = (
    "talleres de personas mayores", "taller de personas mayores", "tallers de persones majors",
    "taller cultural", "talleres culturales",
)

def classify_event(event, today=None):
    """Decide locally whether a detected change deserves an email."""
    if event.get("type") in ("fallo_fuente", "cobertura_incompleta", "limite_alcanzado"):
        return {"category":"fallo","message":"El vigilante no ha podido completar esta comprobación."}
    if event.get("type") == "fuente_recuperada":
        return {"category":"suprimido","reason":"fuente_recuperada"}
    # Listings and index pages are discovery mechanisms. Their children are read
    # separately; emailing the aggregate hash caused the repeated municipal noise.
    if event.get("kind") in ("board", "page", "snapshot"):
        return {"category":"suprimido","reason":"indice_actualizado"}
    hay = fold(" ".join((event.get("label",""),event.get("excerpt",""),event.get("url",""))))
    published = listing_publication_date(event.get("label",""))
    today = today or datetime.now(ZoneInfo("Europe/Madrid")).date()
    if published and (today-published).days > 30:
        return {"category":"suprimido","reason":"anuncio_antiguo"}
    if any(term in hay for term in IRRELEVANT_TERMS):
        return {"category":"suprimido","reason":"actividad_no_laboral"}
    info=event.get("details",{})
    codes=info.get("codes",[])
    # Daniel explicitly confirmed on 5 Nov that he has no hospitality accreditation.
    # Do not suppress mixed notices or support/management roles because they mention HOTR.
    hospitality = codes and all(str(code).upper().startswith("HOTR") for code in codes)
    support_role = any(term in hay for term in ("apoyo", "suport", "reforc", "refuerzo", "director", "administrativ"))
    is_calendar = event.get("entity") == "LABORA" and "fechas-presen" in event.get("url", "")
    if hospitality and "docent" in hay and not support_role and not is_calendar:
        return {"category":"suprimido", "reason":"especialidad_hosteleria_no_acreditada"}
    if event.get("entity") == "LABORA" and "fechas-presen" in event.get("url", ""):
        calendar_dates = info.get("deadlines", [])
        if calendar_dates and all(date.fromisoformat(d["end"]) < today for d in calendar_dates) and not info.get("relative_deadlines"):
            return {"category":"suprimido", "reason":"plazo_caducado"}
        return {"category":"revision_interna", "message":"Calendario para revision de Alex: comprobar cada fila y su encaje antes de avisar a Daniel.", "active_deadlines":[], "profile_matches":[], "calendar_review":True}
    approved=("listado proyectos" in hay or "llistat de projectes" in hay) and ("aprobados" in hay or "aprovats" in hay)
    profile_codes=[code for code in codes if code.startswith(("AGAO","COML","ADG")) or code=="IMAI0110"]
    document_years={int(year) for year in re.findall(r"\b20\d{2}\b",hay)}
    if event.get("entity") == "Casinos" and document_years and max(document_years) < today.year:
        return {"category":"suprimido","reason":"documento_historico"}
    if approved and document_years.intersection((today.year,today.year+1)) and profile_codes:
        return {"category":"seguimiento","message":"Proyecto aprobado con especialidades afines. Vigila la convocatoria de selección de personal de la entidad promotora; esta concesión aún no abre una plaza.","profile_matches":profile_codes[:8]}
    program = any(term in hay for term in PROGRAM_TERMS)
    staff = any(term in hay for term in STAFF_TERMS)
    opportunity = any(term in hay for term in OPPORTUNITY_TERMS)
    closed = any(term in hay for term in CLOSED_TERMS)
    # AGAO is retained as a profile marker from Claude's handover. It improves
    # the explanation, but never turns an alumnado notice into a vacancy.
    profile = [term.upper() for term in ("agao", "coml", "adg", "imai0110") if term in hay]
    alumnado_only = any(term in hay for term in ("seleccion de alumnado", "seleccio d'alumnat", "alumnado-trabajador", "alumnat-treballador")) and not staff
    if alumnado_only:
        return {"category":"suprimido","reason":"seleccion_de_alumnado"}
    listing_match=event.get("kind")=="listing_notice" and program and staff and opportunity
    if not ((program and staff and opportunity) or listing_match) or (closed and not any(term in hay for term in ("convocatoria", "vacante", "vacant", "plazo", "termini", "presentacion", "presentacio"))):
        return {"category":"suprimido","reason":"sin_convocatoria_de_personal"}
    deadlines = info.get("deadlines", [])
    live = [d for d in deadlines if date.fromisoformat(d["end"]) >= today]
    if deadlines and not live and not info.get("relative_deadlines"):
        return {"category":"suprimido","reason":"plazo_caducado"}
    # A future date merits review, but "acción hoy" means the window is open.
    urgent = any(date.fromisoformat(d["start"]) <= today <= date.fromisoformat(d["end"]) for d in live)
    return {
        "category":"accion" if urgent else "revisar",
        "message":"Comprueba en el enlace oficial el plazo y los requisitos antes de preparar la solicitud.",
        "profile_matches":profile,
        "active_deadlines":live,
    }


def refresh_review_queue(state, checked_at):
    """Keep non-notified calendars visible, including unchanged documents after deployment."""
    queue = state.setdefault("review_queue", {})
    for url, resource in state.get("resources", {}).items():
        if resource.get("status") != "verificada":
            continue  # An access failure must not silently erase a pending review.
        event = {"entity": resource.get("entity", ""), "kind": resource.get("kind", ""),
                 "url": url, "label": resource.get("label", ""),
                 "excerpt": "", "details": {key:resource.get("details", {}).get(key, []) for key in ("codes", "deadlines", "relative_deadlines")}}
        classified = classify_event(event)
        if classified.get("category") == "revision_interna":
            old = queue.get(url, {})
            queue[url] = dict(event, first_seen=old.get("first_seen", checked_at),
                             last_checked=checked_at, version=resource.get("hash", ""),
                             state="pendiente_revision_por_fila", **classified)
        else:
            queue.pop(url, None)
    return queue


def deliverable(event):
    return event.get("category") in ("accion", "revisar", "fallo")

def mail_subject(events):
    relevant=[e for e in events if e.get("category") in ("accion","revisar")]
    leads=[e for e in events if e.get("category")=="seguimiento"]
    failures=[e for e in events if e.get("category")=="fallo"]
    if relevant:
        lead=relevant[0]
        prefix="ACCIÓN HOY" if any(e.get("category")=="accion" for e in relevant) else "REVISAR HOY"
        if len(relevant)==1:
            return "CALENDARIO ACTUALIZADO: comprobar nuevas convocatorias" if lead.get("calendar_review") else f"{prefix}: nuevo documento de selección en {lead.get('entity','municipio')}"
        return f"{prefix}: {len(relevant)} documentos para revisar"
    if leads:
        return f"PROYECTOS APROBADOS: {len(leads)} listados para seguimiento"
    if failures:
        if len(failures)==1:return f"FALLO DEL VIGILANTE: no se pudo comprobar {failures[0].get('entity','una fuente')}"
        return f"FALLO DEL VIGILANTE: {len(failures)} fuentes sin comprobar"
    return "Vigilante de talleres"

def mail_body(events, report):
    from catalog import REGISTER_URL
    lines = ["VIGILANTE DE TALLERES — AVISO QUE REQUIERE ATENCIÓN", "Comprobación: " + report["finished"], "Plazas y plazos: " + REGISTER_URL, ""]
    for event in events:
        heading={"accion":"ACCIÓN HOY","revisar":"REVISAR HOY","seguimiento":"PROYECTO APROBADO — SEGUIR SELECCIÓN","fallo":"FALLO DE VIGILANCIA"}.get(event.get("category"),"REVISAR")
        lines += [heading + " — " + event.get("entity", ""),event.get("label", "") or "Documento o anuncio oficial",event.get("message", ""),"Enlace oficial: " + event.get("url", "")]
        info = event.get("details", {})
        for deadline in event.get("active_deadlines",info.get("deadlines", []))[:3]:
            lines.append("Plazo detectado: " + deadline["start"] + " a " + deadline["end"])
        if info.get("relative_deadlines") and not event.get("calendar_review"):
            lines.append("Plazo breve o relativo: compruébalo en el documento oficial.")
        if event.get("category") in ("accion","revisar") and not info.get("deadlines") and not info.get("relative_deadlines") and not event.get("calendar_review"):
            lines.append("Plazo: no identificado con seguridad; revisa el enlace hoy.")
        if event.get("profile_matches"):
            lines.append("Coincidencias con tu perfil: " + ", ".join(event["profile_matches"]))
        lines.append("")
    failures=sum(v["failures"] for v in report["coverage"].values())
    lines.append(f"Estado del vigilante: {len(report['coverage'])} entidades controladas; {failures} fuentes fallando.")
    lines.append("Este aviso detecta una posible oportunidad; la convocatoria oficial decide el plazo y los requisitos.")
    return "\n".join(lines)

def send_mail(subject, body):
    names = ["SMTP_HOST","SMTP_USER","SMTP_PASSWORD","ALERT_FROM","ALERT_TO"]
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise RuntimeError("Falta configurar " + ", ".join(missing))
    msg = EmailMessage()
    msg["Subject"],msg["From"],msg["To"] = subject,os.environ["ALERT_FROM"],os.environ["ALERT_TO"]
    msg.set_content(body)
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], port, context=ssl.create_default_context(), timeout=30) as smtp:
        smtp.login(os.environ["SMTP_USER"],os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)

def scheduled_now(now):
    local = now.astimezone(ZoneInfo("Europe/Madrid"))
    return local.weekday() < 5 and 6 <= local.hour <= 22

def run(config, state_path, runtime, deliver=False, initialize=False):
    with HOST_LOCK:
        HOST_FAILURES.clear()
        HOST_NEXT.clear()
    state_path,runtime = Path(state_path),Path(runtime)
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"version":1,"resources":{},"pending":{},"gaps_reported":[]}
    from promoters import approved_promoters, fold as promoter_fold, verified_board
    from catalog import approved_projects, opportunity, render_register, render_catalogue, render_csv
    # Remove these obsolete failures from old inventories and the outbox.
    for url in RETIRED_BROKEN_DOCUMENTS:
        state["resources"].pop(url, None)
    state["pending"] = {key:event for key,event in state.get("pending",{}).items() if event.get("url") not in RETIRED_BROKEN_DOCUMENTS}
    obsolete_sagunt = {url for url,resource in state["resources"].items() if resource.get("entity") == "Sagunt" and resource.get("kind") == "pdf" and not relevant_sagunt_document(url,resource.get("label",""))}
    for url in obsolete_sagunt:
        state["resources"].pop(url,None)
    state["pending"] = {key:event for key,event in state["pending"].items() if event.get("url") not in obsolete_sagunt}
    # Version 1 queued every changed index. Discard those legacy digests so the
    # new release cannot resend old municipal noise after deployment.
    refreshed = {}
    for queued in state.get("pending", {}).values():
        if not deliverable(queued):
            continue
        if queued.get("category") != "fallo":
            queued = dict(queued, **classify_event(queued))
        if deliverable(queued):
            refreshed[event_id(queued)] = queued
    state["pending"] = refreshed
    if initialize:
        # An explicit baseline starts clean and never carries historical alerts.
        state = {"version":1,"resources":{},"pending":{},"gaps_reported":[]}
    discoveries = state.setdefault("promoter_discovery", {})
    project_catalog = state.setdefault("project_catalog", {})
    opportunities = state.setdefault("opportunities", {})
    configured_entities = {promoter_fold(source["entity"]) for source in config["sources"]}
    for key,entry in list(discoveries.items()):
        if promoter_fold(entry.get("name","")) in configured_entities:
            discoveries.pop(key)
    for entry in discoveries.values():
        if entry.get("url"):
            ALLOWED_HOSTS.add(urlsplit(entry["url"]).hostname)
    original_resources=dict(state['resources'])
    bootstrap = not original_resources
    runtime.mkdir(parents=True, exist_ok=True)
    state['in_progress']={'started':utcnow(),'checked':0}
    write_json(state_path,state)
    queue = {canonical(r["url"]):dict(r,depth=0) for r in config["sources"]}
    today = datetime.now(ZoneInfo("Europe/Madrid")).date()
    for entry in discoveries.values():
        if not entry.get("url") and (not entry.get("attempted") or (today-date.fromisoformat(entry["attempted"])).days >= 7):
            entry["url"] = verified_board(entry["name"])
            entry["attempted"] = today.isoformat()
        if entry.get("url"):
            ALLOWED_HOSTS.add(urlsplit(entry["url"]).hostname)
            queue[canonical(entry["url"])] = {"entity":entry["name"].title(),"url":entry["url"],"kind":"board","depth":0,"label":"Tablón oficial de " + entry["name"].title()}
    # Discover new material before spending the budget on detached historical links.
    historical = {u:{k:r[k] for k in ("url","entity","kind","depth","label") if k in r} for u,r in state['resources'].items()}
    seen,results = set(),[]
    suppressed=[]
    limit = config.get("max_resources",220)
    overflow = False
    with ThreadPoolExecutor(max_workers=4) as pool:
        while queue:
            batch = [v for u,v in queue.items() if u not in seen]
            queue = {}
            if not batch:
                break
            print(f"Comprobando lote de {len(batch)} recursos; {len(seen)} revisados",flush=True)
            for r in batch:
                old=state['resources'].get(canonical(r['url']),{})
                if old.get('status')=='verificada':
                    r['_cache']={k:old[k] for k in ('byte_hash','extraction_version','hash','details','http_cache') if k in old}
            remaining = limit-len(seen)
            if len(batch) > remaining:
                overflow = True
                batch = batch[:max(0,remaining)]
            if not batch:
                break
            for result in pool.map(inspect_resource,batch):
                u = canonical(result["resource"]["url"])
                if result["ok"] and result["resource"]["entity"] == "LABORA" and result["kind"] == "pdf" and result.get("text"):
                    current_year = datetime.now(ZoneInfo("Europe/Madrid")).year
                    for item in approved_projects(result["text"],u,{current_year,current_year+1}):
                        old_item = project_catalog.get(item["id"])
                        if not old_item or len(item["specialties"]) >= len(old_item.get("specialties",[])):
                            project_catalog[item["id"]] = item
                if result["ok"] and result["resource"]["entity"] == "LABORA" and result["kind"] == "pdf" and result.get("text"):
                    probe = {"type":"fuente_nueva","kind":"pdf","entity":"LABORA","url":u,"label":result["resource"].get("label",""),"excerpt":normalize(result["text"])[:1200],"details":result["details"]}
                    if classify_event(probe).get("category") == "seguimiento":
                        today = datetime.now(ZoneInfo("Europe/Madrid")).date()
                        known = {promoter_fold(source["entity"]) for source in config["sources"]}
                        for item in approved_promoters(result["text"], {today.year,today.year+1}, tuple(config.get("promoter_provinces",["46"]))):
                            name = item["name"]
                            if name and promoter_fold(name) in known:
                                continue
                            key = promoter_fold(name) if name else item["project"]
                            entry = discoveries.get(key,{})
                            if not entry.get("url") and (not entry.get("attempted") or (today-date.fromisoformat(entry["attempted"])).days >= 7):
                                board = verified_board(name) if name else None
                                entry = {"name":name or item["project"],"project":item["project"],"attempted":today.isoformat(),"url":board}
                                discoveries[key] = entry
                            if entry.get("url"):
                                ALLOWED_HOSTS.add(urlsplit(entry["url"]).hostname)
                                result["children"].append({"entity":name.title(),"url":entry["url"],"kind":"board","depth":0,"label":"Tablón oficial de " + name.title()})
                seen.add(u)
                results.append(result)
                record,event=transition(original_resources.get(u),result,utcnow())
                state['resources'][u]=record
                if event and not deliverable(event):
                    suppressed.append(event)
                if event and deliverable(event) and not (initialize and bootstrap and event['type']=='fuente_nueva'):
                    event['version']=record.get('hash',result.get('error',''))
                    for key,older in list(state['pending'].items()):
                        if older.get('url')==event.get('url'):state['pending'].pop(key)
                    state['pending'][event_id(event)]=event
                state['in_progress']['checked']=len(results)
                if len(results)==1 or len(results)%10==0:write_json(state_path,state)
                if result["ok"]:
                    previous_children=set((original_resources.get(u) or {}).get('children',[]))
                    for child in result["children"]:
                        # On the first pass, page hashes inventory every historical link.
                        # Later passes fully read only newly discovered PDFs, while pages
                        # remain traversed so a new link is noticed immediately.
                        read_child = child["kind"] != "pdf" and child["depth"] <= config.get("max_depth",2)
                        if child["kind"] == "pdf" and not bootstrap and canonical(child["url"]) not in previous_children:
                            read_child = True
                        if read_child:
                            if child["url"] not in seen:
                                queue[child["url"]] = child
            if not queue and historical:
                labora_roots = {canonical(r["url"]) for r in config["sources"] if r["entity"] == "LABORA"}
                healthy_roots = {canonical(r["resource"]["url"]) for r in results if r["ok"]}
                roots_ok = bool(labora_roots) and labora_roots <= healthy_roots
                live_urls = {canonical(c["url"]) for r in results if r["ok"] for c in r.get("children", [])}
                for u in historical:
                    record = state["resources"][u]
                    if u not in seen and retired_labora_calendar(record, live_urls, roots_ok, today):
                        record["status"] = "historico_retirado"
                        record["retirement_reason"] = "404; calendario vencido ya no enlazado desde paginas actuales verificadas"
                        record["retirement_checked_at"] = utcnow()
                        seen.add(u)
                        state["pending"] = {k:e for k,e in state["pending"].items()
                            if not (e.get("url") == u and e.get("category") == "fallo")}
                queue={u:r for u,r in historical.items() if u not in seen}
                historical={}
    now,events = utcnow(),[]
    for result in results:
        u = canonical(result["resource"]["url"])
        record,event = transition(original_resources.get(u),result,now)
        state["resources"][u] = record
        if event and deliverable(event) and not (initialize and bootstrap and event['type']=='fuente_nueva'):
            # Couple event identity to version; delivery failures remain pending.
            event["version"] = record.get("hash",result.get("error",""))
            events.append(event)
        if result["ok"] and result['text']:
            (runtime / (digest(u)+".txt")).write_text(result["text"],encoding="utf-8")
    dynamic_gaps = [{"entity":entry["name"],"url":"https://labora.gva.es/","reason":"Proyecto " + entry["project"] + ": no se ha localizado un tablón oficial verificable para seguir la selección de personal."} for entry in discoveries.values() if not entry.get("url")]
    all_gaps = config.get("coverage_gaps",[]) + dynamic_gaps
    active_gap_entities = {gap["entity"] for gap in all_gaps}
    state["pending"] = {key:event for key,event in state["pending"].items() if event.get("type") != "cobertura_incompleta" or event.get("entity") in active_gap_entities}
    for gap in all_gaps:
        key = event_id(gap)
        if key not in state["gaps_reported"]:
            events.append({"type":"cobertura_incompleta","category":"fallo","entity":gap["entity"],"url":gap["url"],"message":gap["reason"]})
            state["gaps_reported"].append(key)
    if overflow:
        events.append({"type":"limite_alcanzado","category":"fallo","message":"Se alcanzó el límite de recursos; cobertura incompleta. No es una ejecución íntegra."})
    for event in events:
        event['detected_at']=now
        entry = opportunity(event)
        if entry and entry["url"]:
            opportunities[entry["url"]] = entry
        if event.get('url') and event.get('type') != 'cobertura_incompleta':
            for key,older in list(state['pending'].items()):
                if older.get('url')==event['url']:state['pending'].pop(key)
        state["pending"][event_id(event)] = event
    coverage = {}
    for entity in sorted({s["entity"] for s in config["sources"]} | {r["entity"] for r in state["resources"].values()} | {g["entity"] for g in dynamic_gaps}):
        rr = [r for r in state["resources"].values() if r["entity"] == entity]
        failures = sum(r["status"] == "fallando" for r in rr)
        gaps = sum(g["entity"] == entity for g in all_gaps)
        coverage[entity] = {"status":"parcial" if failures or gaps or overflow else "lectura_verificada", "resources":len(rr),"failures":failures,"unvalidated_sources":gaps,"retired_historical":sum(r["status"] == "historico_retirado" for r in rr)}
    report = {"finished":now,"checked":len(results),"actionable_events":len(events),"suppressed_events":len(suppressed),"pending_events":len(state["pending"]),"overflow":overflow,"coverage":coverage,"delivery":"no_solicitada","external_watchdog":"no_configurado"}
    review_queue = refresh_review_queue(state, now)
    # Calendars remain in the internal queue, never in the application-action index.
    for url in list(opportunities):
        resource = state["resources"].get(url, {})
        probe = {"entity":resource.get("entity", ""), "url":url, "kind":resource.get("kind", ""),
                 "label":resource.get("label", ""), "details":resource.get("details", {})}
        if url in review_queue or classify_event(probe).get("reason") == "especialidad_hosteleria_no_acreditada":
            opportunities.pop(url, None)
    report["internal_reviews"] = len(review_queue)
    write_json(runtime/"revision_alex.json", {"checked_at":now,"items":list(review_queue.values())})
    preview = mail_body(list(state["pending"].values()),report)
    (runtime/"aviso_preparado.txt").write_text(preview,encoding="utf-8")
    (runtime/"registro.md").write_text(render_register(project_catalog,opportunities,now,coverage),encoding="utf-8")
    (runtime/"catalogo.md").write_text(render_catalogue(project_catalog,opportunities,now),encoding="utf-8")
    (runtime/"plazas.csv").write_text(render_csv(project_catalog,opportunities,now,"plazas"),encoding="utf-8")
    (runtime/"catalogo.csv").write_text(render_csv(project_catalog,opportunities,now,"catalogo"),encoding="utf-8")
    write_json(state_path,state) # persist outbox before trying SMTP
    failure = any(not r["ok"] for r in results) or overflow or bool(dynamic_gaps)
    if deliver:
        try:
            if state["pending"]:
                # One digest per pass, including the initial historical baseline.
                entries = list(state["pending"].items())
                outgoing=[v for k,v in entries]
                send_mail(mail_subject(outgoing),mail_body(outgoing,report))
                state['pending'].clear()
                write_json(state_path,state)
                report["delivery"] = "aceptada_por_SMTP_pendiente_confirmar_recepcion"
            else:
                report["delivery"] = "sin_novedades"
            # Heartbeat certifies execution, not full source coverage; independent service must alert on silence.
            ping = os.environ.get("HEARTBEAT_URL")
            if os.environ.get('HEARTBEAT_DEFERRED')=='1':
                report['external_watchdog']='pendiente_de_persistir_estado'
            elif ping:
                if urlsplit(ping).scheme != "https":
                    raise RuntimeError("HEARTBEAT_URL debe usar HTTPS")
                with urlopen(Request(ping,method="POST",data=b"completed"),timeout=15) as response:
                    response.read(100)
                report["external_watchdog"] = "senal_enviada"
            else:
                failure = True
        except Exception as exc:
            report["delivery"] = "fallo: " + type(exc).__name__ # do not expose secrets in logs
            failure = True
    state["last_execution"] = now
    state.pop('in_progress',None)
    report['pending_events']=len(state['pending'])
    write_json(state_path,state)
    write_json(runtime/"informe.json",report)
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 2 if failure else 0

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config",default="sources.json")
    parser.add_argument("--state",default="runtime/state.json")
    parser.add_argument("--runtime",default="runtime")
    parser.add_argument("--deliver",action="store_true",help="Enviar únicamente después de configurar y autorizar el canal")
    parser.add_argument("--scheduled",action="store_true")
    parser.add_argument("--initialize",action="store_true",help="Crear la base inicial sin avisar por documentos históricos")
    args = parser.parse_args()
    if args.scheduled and not scheduled_now(datetime.now(timezone.utc)):
        print("Fuera de franja; no se comprueban fuentes. El flujo de GitHub comprueba por separado la señal de vida.")
        return 0
    return run(json.loads(Path(args.config).read_text(encoding="utf-8")),args.state,args.runtime,args.deliver,args.initialize)

if __name__ == "__main__":
    sys.exit(main())
