# -*- coding: utf-8 -*-
"""Sincronización idempotente de contactos con dirección (export Odoo Online) -> res.partner (Odoo 18).

Se ejecuta con el ORM dentro del contenedor vía `odoo shell` (`env` lo inyecta el shell).
No contiene datos personales y NUNCA los imprime: solo métricas agregadas y
advertencias anónimas por número de fila.

Variables de entorno:
  DRY_RUN=1|0     1 (por defecto): valida y hace rollback. 0: commit si todo pasa.
  CONTACTS_XLSX   ruta del Excel (por defecto /tmp/suplein_mig/contactos.xlsx)

Columnas usadas: Nombre completo, Correo electrónico, Teléfono, Calle, Ciudad,
Estado (p. ej. "Atlántico (CO)"), País.

Emparejamiento: email exacto -> últimos 10 dígitos de mobile/phone -> nombre
normalizado (case-insensitive, sin espacios dobles).
Existente: actualiza street/city/state_id/country_id; completa email/mobile/phone
solo si están vacíos; asegura customer_rank >= 1. Nuevo: crea con customer_rank = 1.
"""
import os
import re
import unicodedata
from collections import Counter

import openpyxl

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
XLSX = os.environ.get("CONTACTS_XLSX", "/tmp/suplein_mig/contactos.xlsx")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

Partner = env["res.partner"].with_context(  # noqa: F821 (env lo provee odoo shell)
    active_test=False, tracking_disable=True, mail_create_nosubscribe=True)
stats = Counter()
warnings = []


def say(msg):
    print("REPORT:", msg)


def warn(row, msg):
    warnings.append("fila %d: %s" % (row, msg))


def digits(s):
    return re.sub(r"\D", "", str(s or ""))


def fold(s):
    """minúsculas, sin tildes, sin espacios dobles."""
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.lower().split())


def norm_name(s):
    return " ".join(str(s or "").split()).casefold()


def clean(s):
    s = " ".join(str(s or "").split())
    return s or False


def norm_phone(raw, row):
    """-> (campo, valor) o (None, False)."""
    d = digits(raw)
    if not d:
        return None, False
    if len(d) == 12 and d.startswith("57"):
        d = d[2:]
    if len(d) == 10:
        return ("mobile" if d.startswith("3") else "phone"), "+57 " + d
    warn(row, "teléfono internacional/longitud atípica; se conserva con '+'")
    return "phone", "+" + d


def norm_email(raw, row):
    e = str(raw or "").strip().lower()
    if not e:
        return False
    if not EMAIL_RE.match(e):
        warn(row, "correo inválido; se deja vacío")
        return False
    return e


def read_rows():
    ws = openpyxl.load_workbook(XLSX, read_only=True, data_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    head = [fold(h) for h in rows[0]]

    def col(*names):
        for n in names:
            if fold(n) in head:
                return head.index(fold(n))
        return None

    ix = {"name": col("Nombre completo", "Nombre"), "email": col("Correo electrónico", "Email"),
          "phone": col("Teléfono", "Móvil"), "street": col("Calle"), "city": col("Ciudad"),
          "state": col("Estado", "Departamento"), "country": col("País")}
    if ix["name"] is None:
        raise ValueError("No se encontró la columna 'Nombre completo'")
    get = lambda r, k: (r[ix[k]] if ix[k] is not None and ix[k] < len(r) else None)
    for n, r in enumerate(rows[1:], start=2):
        yield n, {k: get(r, k) for k in ix}


def main():
    say("modo: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)"))
    co = env.ref("base.co")
    countries = {fold(c.name): c for c in env["res.country"].search([])}
    states = env["res.country.state"].search([("country_id", "=", co.id)])
    state_idx = {fold(s.name): s for s in states}

    def find_state(raw, row):
        if not raw:
            return False
        key = fold(re.sub(r"\(\s*[A-Za-z]{2}\s*\)\s*$", "", str(raw)))
        st = state_idx.get(key) or next((s for k, s in state_idx.items()
                                         if k.startswith(key) or key.startswith(k)), None)
        if not st:
            warn(row, "departamento no reconocido; se deja vacío")
        return st or False

    company = env.company
    own = Partner.search(["|", ("user_ids", "!=", False), ("id", "=", company.partner_id.id)])
    own_ids = set(own.ids)
    own_names = {norm_name(p.name) for p in own} | {norm_name(company.name)}

    by_email, by_phone, by_name = {}, {}, {}

    def index(p):
        if p.id in own_ids:
            return
        if p.email:
            by_email.setdefault(p.email.strip().lower(), p)
        for f in ("mobile", "phone"):
            d = digits(p[f])
            if len(d) >= 7:
                by_phone.setdefault(d[-10:], p)
        if p.name:
            by_name.setdefault(norm_name(p.name), p)

    for p in Partner.search([]):
        index(p)

    touched = set()
    for row, r in read_rows():
        name = clean(r["name"])
        if not name:
            stats["skipped_empty"] += 1
            continue
        if norm_name(name) in own_names:
            stats["skipped_own"] += 1
            continue
        email = norm_email(r["email"], row)
        pfield, phone = norm_phone(r["phone"], row)
        key10 = digits(phone)[-10:] if phone else None
        country = countries.get(fold(r["country"])) if r["country"] else co
        if r["country"] and not country:
            warn(row, "país no reconocido; se usa Colombia")
            country = co
        state = find_state(r["state"], row)
        addr = {"street": clean(r["street"]), "city": clean(r["city"]),
                "state_id": state.id if state else False, "country_id": country.id}

        partner, how = None, None
        if email and email in by_email:
            partner, how = by_email[email], "email"
        elif key10 and key10 in by_phone:
            partner, how = by_phone[key10], "phone"
        elif norm_name(name) in by_name:
            partner, how = by_name[norm_name(name)], "name"

        if partner:
            upd = {}
            # Si el contacto ya fue tocado por una fila anterior de este mismo archivo
            # (filas duplicadas), gana la primera: aquí solo se completan vacíos.
            repeated = partner.id in touched
            if repeated:
                stats["repeated_rows"] += 1
                warn(row, "fila repetida del mismo contacto; solo completa campos vacíos")
            for k, v in addr.items():
                cur = partner[k].id if k.endswith("_id") else partner[k]
                if v and cur != v and not (repeated and cur):
                    upd[k] = v
            if email and not partner.email:
                upd["email"] = email
            if phone and not (partner.mobile or partner.phone):
                upd[pfield] = phone
            if partner.customer_rank < 1:
                upd["customer_rank"] = 1
            if upd:
                partner.write(upd)
                stats["updated"] += 1
                if any(k in upd for k in ("street", "city", "state_id")):
                    stats["updated_address"] += 1
            else:
                stats["unchanged"] += 1
            stats["matched_by_" + how] += 1
        else:
            vals = {k: v for k, v in addr.items() if v}
            vals.update({"name": name, "customer_rank": 1, "is_company": False})
            if email:
                vals["email"] = email
            if phone:
                vals[pfield] = phone
            partner = Partner.create(vals)
            stats["created"] += 1
        index(partner)
        touched.add(partner.id)

    env["res.partner"].flush_model()
    P = Partner.browse(list(touched))
    emails = [p.email.lower() for p in P if p.email]
    say("creados=%d actualizados=%d (con dirección/ciudad/departamento=%d) sin_cambios=%d omitidos(vacío=%d, propios=%d)" % (
        stats["created"], stats["updated"], stats["updated_address"], stats["unchanged"],
        stats["skipped_empty"], stats["skipped_own"]))
    say("coincidencias por: email=%d teléfono=%d nombre=%d" % (
        stats["matched_by_email"], stats["matched_by_phone"], stats["matched_by_name"]))
    say("contactos únicos del archivo: %d | con calle=%d ciudad=%d departamento=%d | email=%d | +57=%d" % (
        len(P), len(P.filtered("street")), len(P.filtered("city")), len(P.filtered("state_id")),
        len(emails), len([p for p in P if (p.mobile or p.phone or "").startswith("+57 ")])))
    say("clientes totales en Odoo (customer_rank>0): %d" % Partner.search_count([("customer_rank", ">", 0)]))
    say("advertencias (anónimas): %d" % len(warnings))
    for w in sorted(set(warnings)):
        say("  " + w)
    assert len(emails) == len(set(emails)), "emails duplicados"
    if DRY_RUN:
        env.cr.rollback()
        say("DRY_RUN: rollback ejecutado, nada persistió")
    else:
        env.cr.commit()
        say("COMMIT ejecutado")


try:
    main()
except Exception as exc:  # noqa: BLE001
    env.cr.rollback()
    print("REPORT: ERROR -> %s: %s" % (type(exc).__name__, exc))
    raise
