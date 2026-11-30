# -*- coding: utf-8 -*-
"""Importación idempotente de clientes (export de Odoo Online) a res.partner de Odoo 18.

Se ejecuta con el ORM dentro del contenedor, vía `odoo shell` (la variable global
`env` la inyecta el shell). El script NO contiene datos personales y NUNCA los
imprime: solo métricas agregadas y advertencias anónimas por número de fila.

Variables de entorno:
  DRY_RUN=1|0     1 (por defecto): valida y hace rollback. 0: commit si todo pasa.
  CONTACTS_XLSX   ruta del Excel (por defecto /tmp/suplein_step23/contacts.xlsx)

Idempotencia (en este orden): email exacto (case-insensitive) -> últimos 10 dígitos
de teléfono/móvil -> nombre exacto. Si existe, solo rellena campos vacíos.
Requiere openpyxl (incluido en la imagen odoo:18.0).
"""
import os
import re
from collections import Counter

import openpyxl

DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
XLSX = os.environ.get("CONTACTS_XLSX", "/tmp/suplein_step23/contacts.xlsx")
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


def norm_phone(raw, row):
    """Devuelve (texto_normalizado | False, es_colombiano)."""
    d = digits(raw)
    if not d:
        return False, False
    if len(d) == 10:
        return "+57 " + d, True
    if len(d) == 12 and d.startswith("57"):
        return "+57 " + d[2:], True
    warn(row, "teléfono no colombiano/longitud atípica; se conserva con '+'")
    return "+" + d, False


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
    head = [str(h or "").strip().lower() for h in rows[0]]

    def col(*names):
        for n in names:
            if n in head:
                return head.index(n)
        return None

    ix = {"name": col("nombre completo", "nombre", "name"),
          "email": col("correo electrónico", "correo electronico", "email"),
          "phone": col("teléfono", "telefono", "phone", "móvil", "movil", "mobile"),
          "stats": col("estadísticas", "estadisticas")}
    if ix["name"] is None:
        raise ValueError("No se encontró la columna de nombre")
    get = lambda r, k: (r[ix[k]] if ix[k] is not None and ix[k] < len(r) else None)
    return [(n, get(r, "name"), get(r, "email"), get(r, "phone"), get(r, "stats"))
            for n, r in enumerate(rows[1:], start=2)]


def main():
    say("modo: %s" % ("SIMULACIÓN (rollback)" if DRY_RUN else "REAL (commit)"))
    colombia = env.ref("base.co")
    company = env.company
    # Partners propios a excluir: compañía y cualquier partner con usuario.
    own = Partner.search(["|", ("user_ids", "!=", False), ("id", "=", company.partner_id.id)])
    own_names = {(p.name or "").strip().casefold() for p in own} | {company.name.strip().casefold()}
    own_ids = set(own.ids)

    by_email, by_phone, by_name = {}, {}, {}

    def index(p):
        if p.id in own_ids:
            return
        if p.email:
            by_email.setdefault(p.email.strip().lower(), p)
        for f in ("phone", "mobile"):
            d = digits(p[f])
            if len(d) >= 7:
                by_phone.setdefault(d[-10:], p)
        if p.name:
            by_name.setdefault(p.name.strip().casefold(), p)

    for p in Partner.search([]):
        index(p)

    imported = set()
    for row, name, email_raw, phone_raw, st in read_rows():
        name = " ".join(str(name or "").split())
        if not name:
            stats["skipped_empty"] += 1
            continue
        if name.casefold() in own_names:
            stats["skipped_own"] += 1
            continue
        email = norm_email(email_raw, row)
        phone, is_co = norm_phone(phone_raw, row)
        key10 = digits(phone)[-10:] if phone else None
        is_mobile = bool(phone and is_co and phone[4:5] == "3")
        is_supplier = bool(st and "Compras" in str(st))

        partner, how = None, None
        if email and email in by_email:
            partner, how = by_email[email], "email"
        elif key10 and key10 in by_phone:
            partner, how = by_phone[key10], "phone"
        elif name.casefold() in by_name:
            partner, how = by_name[name.casefold()], "name"

        vals = {}
        if email: vals["email"] = email
        if phone: vals["mobile" if is_mobile else "phone"] = phone
        vals["country_id"] = colombia.id

        if partner:
            upd = {k: v for k, v in vals.items() if not partner[k]}
            if partner.customer_rank < 1:
                upd["customer_rank"] = 1
            if is_supplier and partner.supplier_rank < 1:
                upd["supplier_rank"] = 1
            if upd:
                partner.write(upd)
                stats["updated"] += 1
            else:
                stats["unchanged"] += 1
            stats["matched_by_" + how] += 1
        else:
            vals.update({"name": name, "customer_rank": 1, "is_company": False,
                         "supplier_rank": 1 if is_supplier else 0})
            partner = Partner.create(vals)
            stats["created"] += 1
        index(partner)
        imported.add(partner.id)

    env["res.partner"].flush_model()
    P = Partner.browse(list(imported))
    emails = [p.email.lower() for p in P if p.email]
    dup_emails = len(emails) - len(set(emails))
    say("filas procesadas: %d" % sum(stats[k] for k in ("created", "updated", "unchanged")))
    say("creados=%d actualizados=%d sin_cambios=%d omitidos(vacío=%d, propios=%d)" % (
        stats["created"], stats["updated"], stats["unchanged"],
        stats["skipped_empty"], stats["skipped_own"]))
    say("coincidencias por: email=%d teléfono=%d nombre=%d" % (
        stats["matched_by_email"], stats["matched_by_phone"], stats["matched_by_name"]))
    say("clientes únicos resultantes: %d" % len(P))
    say("con email: %d | con teléfono +57 normalizado: %d | con teléfono otro país: %d | sin teléfono: %d" % (
        len(emails),
        len([p for p in P if (p.mobile or p.phone or "").startswith("+57 ")]),
        len([p for p in P if (p.mobile or p.phone or "") and not (p.mobile or p.phone).startswith("+57 ")]),
        len([p for p in P if not (p.mobile or p.phone)])))
    say("marcados además como proveedor (estadísticas con Compras): %d" % len(P.filtered(lambda p: p.supplier_rank)))
    say("emails duplicados entre clientes: %d" % dup_emails)
    say("advertencias (anónimas): %d" % len(warnings))
    for w in warnings:
        say("  " + w)
    assert dup_emails == 0, "emails duplicados"
    assert all(p.country_id == colombia and p.customer_rank >= 1 for p in P), "país/rank incorrectos"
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
