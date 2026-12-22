"""
Villa il Poderino · sincronizzazione calendari
Gira su GitHub Actions ogni 30 minuti (vedi .github/workflows/sync.yml).

1. Legge i link iCal di Booking e Airbnb salvati nel gestionale (private/settings.icals)
   e blocca sul sito le notti occupate là (documenti locks/{apt}_{data}, source booking|airbnb).
   Se un calendario non si scarica, le sue notti NON vengono liberate: si riprova al giro dopo.
   Le notti già occupate da prenotazioni nostre non vengono mai toccate.
2. Libera le notti delle prenotazioni dal sito rimaste senza acconto (blocco scaduto).
3. Ricalcola il prezzo delle nuove prenotazioni arrivate dal sito e manda un'email di avviso
   (serve un indirizzo Gmail con "password per le app" nei secret MAIL_USER e MAIL_PASS).
4. Pubblica in cal/ un file .ics per appartamento con le prenotazioni dirette e i blocchi,
   da dare a Booking e Airbnb ("importa calendario").
5. Scrive l'esito in private/sync, che il gestionale mostra a tua madre.

Il file non contiene segreti: la chiave Firebase arriva dal secret FIREBASE_SA del repository.
"""
import datetime as dt
import hashlib
import json
import os
import math
import re
import smtplib
import sys
from email.message import EmailMessage

APTS = ["piccolino", "rosa", "bianco"]
NAMES = {"piccolino": "Il Piccolino", "rosa": "Il Rosa", "bianco": "Il Bianco"}
SOURCES = ["booking", "airbnb"]
# i calendari si leggono dal file grezzo del repository: si aggiorna subito, senza aspettare GitHub Pages
SITE_BASE = os.environ.get("SITE_BASE", "https://lore-creator110.github.io/villa-poderino-sito")
CAL_BASE = os.environ.get("CAL_BASE", "https://raw.githubusercontent.com/Lore-creator110/villa-poderino-sito/main")
OUT_DIR = os.environ.get("CAL_DIR", "cal")


# ---------------------------------------------------------------- iCal
def unfold(text):
    """Le righe iCal lunghe continuano sulla riga dopo, che inizia con uno spazio."""
    return re.sub(r"\r?\n[ \t]", "", text).splitlines()


def ical_date(value):
    m = re.match(r"(\d{4})(\d{2})(\d{2})", value.strip())
    return dt.date(int(m[1]), int(m[2]), int(m[3])) if m else None


def parse_ics(text):
    """Restituisce [(uid, inizio, fine, titolo)] con fine esclusa (giorno di partenza)."""
    events, cur = [], None
    for line in unfold(text):
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT" and cur is not None:
            s, e = cur.get("DTSTART"), cur.get("DTEND")
            if s and not e:
                e = s + dt.timedelta(days=1)
            if s and e and e > s:
                events.append((cur.get("UID", f"{s}-{e}"), s, e, cur.get("SUMMARY", "")))
            cur = None
        elif cur is not None and ":" in line:
            key, val = line.split(":", 1)
            name = key.split(";", 1)[0].upper()
            if name in ("DTSTART", "DTEND"):
                cur[name] = ical_date(val)
            elif name in ("UID", "SUMMARY"):
                cur[name] = val.strip()
    return events


def nights(start, end):
    d = start
    while d < end:
        yield d
        d += dt.timedelta(days=1)


def wanted_locks(apt, src, events, today):
    """Le notti da bloccare per una fonte: dict lockId -> dati, solo da oggi in poi."""
    out = {}
    for uid, s, e, _ in events:
        bid = f"ical-{src}-{apt}-" + hashlib.sha1(uid.encode()).hexdigest()[:12]
        for n in nights(max(s, today), e):
            iso = n.isoformat()
            out[f"{apt}_{iso}"] = {"apt": apt, "date": iso, "bookingId": bid, "expiresAt": None, "source": src,
                                   "_range": (s.isoformat(), e.isoformat())}
    return out


def plan_source(apt, src, wanted, existing, now_ms, today_iso):
    """
    Confronta le notti volute con i lock esistenti e decide cosa scrivere e cosa cancellare.
    existing: dict lockId -> dati (expiresAt in millisecondi o None).
    Regola d'oro: un lock che non è di questa fonte e non è scaduto non si tocca mai.
    """
    prefix = f"ical-{src}-{apt}-"
    writes, deletes, kept_ours = {}, [], []
    for lid, data in wanted.items():
        cur = existing.get(lid)
        if cur is None:
            writes[lid] = data
        elif str(cur.get("bookingId", "")).startswith(prefix):
            if cur.get("bookingId") != data["bookingId"]:
                writes[lid] = data
        else:
            exp = cur.get("expiresAt")
            if exp is not None and exp < now_ms:
                writes[lid] = data          # blocco del sito scaduto: la notte è di Booking/Airbnb
            else:
                kept_ours.append(lid)       # notte già nostra (o dell'altro portale): resta com'è
    for lid, cur in existing.items():
        if (str(cur.get("bookingId", "")).startswith(prefix)
                and cur.get("date", "") >= today_iso and lid not in wanted):
            deletes.append(lid)             # cancellata sul portale: la notte torna libera
    return writes, deletes, kept_ours


def export_ics(apt, bookings, stamp):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Villa il Poderino//Calendario//IT",
             "CALSCALE:GREGORIAN", f"X-WR-CALNAME:{NAMES[apt]} - Villa il Poderino"]
    for b in sorted(bookings, key=lambda x: x["checkIn"]):
        lines += ["BEGIN:VEVENT",
                  f"UID:{b['id']}@villa-poderino",
                  f"DTSTAMP:{stamp}",
                  f"DTSTART;VALUE=DATE:{b['checkIn'].replace('-', '')}",
                  f"DTEND;VALUE=DATE:{b['checkOut'].replace('-', '')}",
                  "SUMMARY:Non disponibile",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def active_direct(b, now_ms, today_iso):
    """Prenotazioni da far vedere a Booking e Airbnb: non annullate, non scadute, non finite."""
    if b.get("status") == "cancelled" or b.get("checkOut", "") <= today_iso:
        return False
    if b.get("status") == "hold":
        exp = b.get("expiresAt")
        return exp is not None and exp > now_ms
    return True


# ---------------------------------------------------------------- prezzo e avviso
def in_season(md, f, t):
    return (f <= md <= t) if f <= t else (md >= f or md <= t)


def night_price(listing, iso):
    """Come sul sito: vale l'ultima stagione che contiene la data, se no il prezzo base."""
    price = float(listing.get("basePrice") or 0)
    for s in listing.get("seasons") or []:
        if s.get("from") and s.get("to") and in_season(iso[5:], s["from"], s["to"]):
            price = float(s.get("price") or 0)
    return price


def cents(x):
    return math.floor(x + 0.5) / 100


def expected_total(b, listing, settings, codes):
    """Il totale che il sito avrebbe dovuto calcolare con listino, sconto e codice di adesso."""
    ci, co = dt.date.fromisoformat(b["checkIn"]), dt.date.fromisoformat(b["checkOut"])
    subtotal = sum(night_price(listing, n.isoformat()) for n in nights(ci, co))
    direct = cents(subtotal * float(settings.get("directDiscount") or 0))
    code = str((b.get("price") or {}).get("code") or "")
    c = codes.get(code) or {}
    pct = min(50.0, float(c.get("pct") or 0)) if code and c.get("active") else 0.0
    return round(subtotal - direct - cents((subtotal - direct) * pct), 2)


def eur(x):
    return f"{float(x or 0):.2f}".replace(".", ",").replace(",00", "") + " €"


def it_date(iso):
    d = dt.date.fromisoformat(iso)
    mesi = "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split()
    return f"{d.day} {mesi[d.month - 1]}"


def one_line(v, limit=120):
    return re.sub(r"[\r\n\t]+", " ", str(v or "")).strip()[:limit]


def booking_mail(b, check, site_base):
    g, p = b.get("guest") or {}, b.get("price") or {}
    name = NAMES.get(b.get("apt"), b.get("apt"))
    msg = EmailMessage()
    msg["Subject"] = one_line(f"Nuova prenotazione: {name}, {it_date(b['checkIn'])} - {it_date(b['checkOut'])} ({g.get('name', '')})", 150)
    lines = [f"È arrivata una prenotazione dal sito.", "",
             f"Appartamento: {name}",
             f"Date: dal {it_date(b['checkIn'])} al {it_date(b['checkOut'])} ({b.get('nights')} notti)",
             f"Ospiti: {b.get('guests')}",
             f"Totale: {eur(p.get('total'))}",
             f"Acconto da ricevere: {eur(p.get('deposit'))}"]
    exp = b.get("expiresAt")
    if exp:
        try:
            from zoneinfo import ZoneInfo
            when = dt.datetime.fromtimestamp(exp / 1000, ZoneInfo("Europe/Rome"))
        except Exception:
            when = dt.datetime.fromtimestamp(exp / 1000, dt.timezone.utc) + dt.timedelta(hours=1)
        lines.append(f"Le date restano bloccate fino a: {when.day}/{when.month} alle {when:%H:%M}")
    if p.get("code"):
        lines.append(f"Codice sconto usato: {one_line(p.get('code'), 20)}")
    lines += ["", f"Nome: {one_line(g.get('name'))}", f"Telefono: {one_line(g.get('phone'), 40)}",
              f"Email: {one_line(g.get('email'))}"]
    if g.get("notes"):
        lines.append(f"Note: {one_line(g.get('notes'), 300)}")
    if check and not check.get("ok"):
        lines += ["", f"ATTENZIONE: il totale non coincide con il listino ({eur(check.get('expected'))}). "
                      "Controlla il prezzo prima di chiedere l'acconto."]
    lines += ["", "Apri il gestionale per chiedere l'acconto su WhatsApp:", f"{site_base}/gestionale/"]
    msg.set_content("\n".join(lines))
    return msg


def ms(v):
    if v is None:
        return None
    if hasattr(v, "timestamp"):
        return int(v.timestamp() * 1000)
    return int(v)


# ---------------------------------------------------------------- giro completo
def run():
    import requests
    import firebase_admin
    from firebase_admin import credentials, firestore

    sa = json.loads(os.environ["FIREBASE_SA"])
    firebase_admin.initialize_app(credentials.Certificate(sa))
    db = firestore.client()

    now = dt.datetime.now(dt.timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    today = (now + dt.timedelta(hours=1)).date()            # ora italiana, abbastanza per le date
    today_iso = today.isoformat()
    report = {"lastRun": now, "sources": {}, "exports": {}, "freed": 0}

    priv = (db.document("private/settings").get().to_dict() or {})
    icals = priv.get("icals") or {}

    # lock importati esistenti (solo quelli dei portali: poche letture)
    ical_locks = {}
    for d in db.collection("locks").where("source", "in", SOURCES).stream():
        x = d.to_dict()
        x["expiresAt"] = ms(x.get("expiresAt"))
        ical_locks[d.id] = x

    bookings = []
    for d in db.collection("bookings").where("checkOut", ">", today_iso).stream():
        x = d.to_dict(); x["id"] = d.id; x["expiresAt"] = ms(x.get("expiresAt"))
        bookings.append(x)
    direct_ranges = {(b.get("apt"), b.get("checkIn"), b.get("checkOut"))
                     for b in bookings if active_direct(b, now_ms, today_iso)}
    report["conflicts"] = []

    headers = {"User-Agent": "VillaIlPoderino-Sync/1.0"}
    for apt in APTS:
        for src in SOURCES:
            url = ((icals.get(apt) or {}).get(src) or "").strip()
            key = f"{apt}.{src}"
            if not url:
                continue
            try:
                r = requests.get(url, headers=headers, timeout=30)
                r.raise_for_status()
                if "BEGIN:VCALENDAR" not in r.text:
                    raise ValueError("la risposta non è un calendario")
                events = parse_ics(r.text)
            except Exception as e:                           # niente si libera se il portale non risponde
                report["sources"][key] = {"ok": False, "error": str(e)[:200], "at": now}
                print(f"[{key}] ERRORE: {e}", file=sys.stderr)
                continue
            wanted = wanted_locks(apt, src, events, today)
            # per decidere servono anche i lock "nostri" su quelle notti
            existing = dict(ical_locks)
            refs = [db.collection("locks").document(lid) for lid in wanted if lid not in existing]
            for i in range(0, len(refs), 100):
                for snap in db.get_all(refs[i:i + 100]):
                    if snap.exists:
                        x = snap.to_dict()
                        x["expiresAt"] = ms(x.get("expiresAt"))
                        existing[snap.id] = x
            writes, deletes, kept = plan_source(apt, src, wanted, existing, now_ms, today_iso)
            # una notte del portale sopra una prenotazione nostra: se le date coincidono è il nostro
            # calendario che torna indietro dal portale; se no è un doppione vero da controllare
            for lid in kept:
                r = wanted[lid]["_range"]
                own = existing[lid]
                if (apt, r[0], r[1]) not in direct_ranges and own.get("source") not in SOURCES:
                    report["conflicts"].append({"apt": apt, "source": src, "date": wanted[lid]["date"],
                                                "from": r[0], "to": r[1]})
            batch, n = db.batch(), 0
            for lid, data in writes.items():
                data = {k: v for k, v in data.items() if not k.startswith("_")}
                batch.set(db.collection("locks").document(lid), data)
                ical_locks[lid] = data
                n += 1
                if n % 400 == 0:
                    batch.commit(); batch = db.batch()
            for lid in deletes:
                batch.delete(db.collection("locks").document(lid))
                ical_locks.pop(lid, None)
                n += 1
                if n % 400 == 0:
                    batch.commit(); batch = db.batch()
            batch.commit()
            report["sources"][key] = {"ok": True, "events": len(events), "nights": len(wanted),
                                      "added": len(writes), "removed": len(deletes), "overlap": len(kept), "at": now}
            print(f"[{key}] ok: {len(events)} prenotazioni, +{len(writes)} -{len(deletes)} notti")

    # blocchi del sito scaduti (acconto non arrivato): si cancellano le notti
    expired = db.collection("locks").where("expiresAt", "<", now).stream()
    batch, n = db.batch(), 0
    for d in expired:
        if (d.to_dict() or {}).get("source") == "site":
            batch.delete(d.reference); n += 1
    if n:
        batch.commit()
    report["freed"] = n

    # prenotazioni nuove dal sito: controllo del prezzo e avviso per email
    listings = {d.id: d.to_dict() for d in db.collection("listings").stream()}
    settings = db.document("public/settings").get().to_dict() or {}
    codes = {d.id: d.to_dict() for d in db.collection("codes").stream()}
    user, pwd = os.environ.get("MAIL_USER", "").strip(), os.environ.get("MAIL_PASS", "").replace(" ", "")
    to = (priv.get("notifyEmail") or user).strip()
    mail = {"configured": bool(user and pwd and to), "sent": 0}
    new = [b for b in bookings if b.get("source") == "site" and b.get("status") == "hold" and not b.get("notifiedAt")
           and (b.get("expiresAt") or 0) > now_ms]
    smtp = None
    for b in sorted(new, key=lambda x: x.get("checkIn", "")):
        ref, upd = db.collection("bookings").document(b["id"]), {}
        check = b.get("priceCheck")
        if check is None and b.get("apt") in listings:
            try:
                exp_tot = expected_total(b, listings[b["apt"]], settings, codes)
                got = float((b.get("price") or {}).get("total") or 0)
                check = {"expected": exp_tot, "ok": abs(exp_tot - got) <= 0.05}
                upd["priceCheck"] = check
            except Exception as e:
                print(f"[prezzo {b['id']}] {e}", file=sys.stderr)
        if mail["configured"] and "error" not in mail:
            try:
                if smtp is None:
                    smtp = smtplib.SMTP_SSL(os.environ.get("MAIL_HOST", "smtp.gmail.com"), 465, timeout=30)
                    smtp.login(user, pwd)
                m = booking_mail(b, check, SITE_BASE)
                m["From"], m["To"] = f"Villa il Poderino <{user}>", to
                smtp.send_message(m)
                upd["notifiedAt"] = now
                mail["sent"] += 1
            except Exception as e:
                mail["error"] = str(e)[:200]
                print(f"[email] ERRORE: {e}", file=sys.stderr)
        if upd:
            ref.update(upd)
    if smtp is not None:
        try:
            smtp.quit()
        except Exception:
            pass
    report["mail"] = mail
    print(f"[email] {'attiva' if mail['configured'] else 'non configurata'}, inviate {mail['sent']}")

    # calendari da dare a Booking e Airbnb
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    os.makedirs(OUT_DIR, exist_ok=True)
    secret = hashlib.sha256((sa.get("private_key_id", "") + sa.get("client_email", "")).encode()).hexdigest()
    for apt in APTS:
        mine = [b for b in bookings if b.get("apt") == apt and active_direct(b, now_ms, today_iso)]
        name = f"{apt}-{hashlib.sha256((secret + apt).encode()).hexdigest()[:16]}.ics"
        body = export_ics(apt, mine, "20260101T000000Z")      # data fissa: il file cambia solo se cambiano le date
        path = os.path.join(OUT_DIR, name)
        old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
        if old != body:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(body)
        report["exports"][apt] = f"{CAL_BASE}/cal/{name}"
    # una riga che cambia una volta a settimana, così GitHub non spegne l'automazione per inattività
    with open(os.path.join(OUT_DIR, "attivo.txt"), "w") as f:
        f.write("Sincronizzazione attiva, settimana " + today.strftime("%G-%V") + "\n")

    db.document("private/sync").set(report)
    print("fatto")


if __name__ == "__main__":
    run()
