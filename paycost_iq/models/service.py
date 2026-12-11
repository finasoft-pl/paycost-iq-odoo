"""Client of the PayCost IQ service. Used only when an administrator uploads a provider report and
orders the audit. What is sent: the report files the administrator chose, the company's country, the report
language, the optional contract rate and e-mail. The free overview never leaves Odoo."""

import logging

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

import requests

from odoo import api, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

DEFAULT_URL = "https://paycostiq.finasoft.pl"
URL_PARAM = "paycost_iq.service_url"
TIMEOUT = 60
USER_AGENT = "paycost-iq-odoo/1.0"


class PcaService(models.AbstractModel):
    _name = "pca.service"
    _description = "PayCost IQ service client"

    @api.model
    def _base_url(self):
        icp = self.env["ir.config_parameter"].sudo()
        # Odoo 20 has get_str, Odoo 19 get_param
        getter = getattr(icp, "get_str", None) or icp.get_param
        return (getter(URL_PARAM) or DEFAULT_URL).rstrip("/")

    @api.model
    def _call(self, method, path, data=None, files=None):
        try:
            res = requests.request(
                method,
                self._base_url() + path,
                data=data,
                files=files,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
                timeout=TIMEOUT,
            )
        except requests.RequestException as err:
            raise UserError(self.env._("The PayCost IQ service cannot be reached right now. Please try again later.")) from err
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status_code >= 400:
            message = body.get("error") if isinstance(body, dict) else None
            _logger.warning("PayCost IQ %s %s -> %s %s", method, path, res.status_code, message)
            if res.status_code == 404 and message == "not_found":
                raise UserError(self.env._("The service does not know this audit any more. Reports are deleted after the retention period."))
            raise UserError(message or self.env._("The PayCost IQ service returned an error (%s).", res.status_code))
        return body

    @api.model
    def upload(self, files, fields):
        """files: list of (filename, bytes). fields: form fields. Returns the order summary (no audit results)."""
        multipart = [
            ("files", (name, content, XLSX_MIME if name.lower().endswith(".xlsx") else "text/csv")) for name, content in files
        ]
        return self._call("POST", "/api/upload", data=fields, files=multipart)

    @api.model
    def order_status(self, token):
        return self._call("GET", f"/api/order/{token}")
