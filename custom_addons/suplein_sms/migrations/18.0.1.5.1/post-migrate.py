# -*- coding: utf-8 -*-
"""18.0.1.5.1: actualiza las 3 plantillas HTML oficiales de estado de pedido en bases ya
instaladas (suplein_erp) conservando noupdate=1 para futuras ediciones manuales y sin tocar
suplein.sms.auto.rule ni sobrescribir suplein_sms.email_logo_url si ya existe."""
from lxml import etree

from odoo import SUPERUSER_ID, api
from odoo.tools.misc import file_path

_TEMPLATE_XMLIDS = (
    "mail_template_order_received",
    "mail_template_order_shipped",
    "mail_template_order_delivered",
)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    xml_path = file_path("suplein_sms/data/mail_template_data.xml")
    tree = etree.parse(xml_path)
    for rec_id in _TEMPLATE_XMLIDS:
        tpl = env.ref("suplein_sms.%s" % rec_id, raise_if_not_found=False)
        node = tree.find(".//record[@id='%s']" % rec_id)
        if not tpl or node is None:
            continue
        vals = {}
        subj = node.find("field[@name='subject']")
        if subj is not None and subj.text:
            vals["subject"] = subj.text.strip()
        body = node.find("field[@name='body_html']")
        if body is not None and len(body):
            vals["body_html"] = "".join(
                etree.tostring(child, encoding="unicode", method="xml") for child in body
            )
        if vals:
            tpl.write(vals)

    icp = env["ir.config_parameter"]
    if not icp.search([("key", "=", "suplein_sms.email_logo_url")], limit=1):
        icp.create({"key": "suplein_sms.email_logo_url", "value": ""})
