import json
from collections import Counter, defaultdict
from datetime import timedelta

from markupsafe import Markup, escape

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import formatLang

ONLINE_OPERATIONS = ("online_redirect", "online_direct", "online_token", "offline")
EEA_EURO = {"AT", "BE", "CY", "DE", "EE", "ES", "FI", "FR", "GR", "HR", "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PT", "SI", "SK"}
SERVICE_PRICES = {
    "PLN": "299 zł", "EUR": "€69", "GBP": "£59", "USD": "$69",
    "BRL": "R$429", "MXN": "MX$1,490", "INR": "₹6,999", "IDR": "Rp 1,399,000",
}
OPERATORS = [
    ("auto", "Detect automatically"),
    ("stripe", "Stripe"),
    ("paypal", "PayPal"),
    ("mollie", "Mollie"),
    ("adyen", "Adyen"),
    ("mercadopago", "Mercado Pago"),
    ("razorpay", "Razorpay"),
    ("xendit", "Xendit"),
    ("iyzico", "iyzico"),
    ("p24", "Przelewy24"),
    ("payu", "PayU"),
    ("tpay", "Tpay"),
]
# progi koszyków w jednostkach waluty (jak w silniku usługi)
BASKET_STEPS = {
    "PLN": (50, 100, 200, 500),
    "CZK": (250, 500, 1000, 2500),
    "HUF": (4000, 8000, 16000, 40000),
    "RON": (50, 100, 250, 500),
    "SEK": (100, 250, 500, 1000),
    "NOK": (100, 250, 500, 1000),
    "DKK": (75, 200, 400, 750),
    "BRL": (50, 100, 250, 500),
    "MXN": (200, 500, 1000, 2500),
    "ARS": (10000, 25000, 50000, 100000),
    "CLP": (10000, 25000, 50000, 100000),
    "COP": (40000, 100000, 200000, 400000),
    "PEN": (40, 100, 200, 400),
    "INR": (500, 1000, 2500, 5000),
    "IDR": (100000, 250000, 500000, 1000000),
    "TRY": (500, 1000, 2000, 5000),
    "PHP": (500, 1000, 2500, 5000),
    "MYR": (50, 100, 250, 500),
    "THB": (300, 750, 1500, 3000),
    "VND": (200000, 500000, 1000000, 2500000),
}
DEFAULT_STEPS = (10, 25, 50, 100)
MAX_FILES = 5
MAX_BYTES = 25 * 1024 * 1024
TERMS_URL = "https://paycostiq.finasoft.pl/en/terms/"
PRIVACY_URL = "https://paycostiq.finasoft.pl/en/privacy/"


class PcaAudit(models.Model):
    """One payment cost check: the free overview from this database's payment transactions, and optionally the
    paid audit ordered from the service with the provider's fee report."""

    _name = "pca.audit"
    _description = "Payment cost audit"
    _order = "create_date desc, id desc"

    name = fields.Char("Name", compute="_compute_name", store=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company, ondelete="cascade")
    state = fields.Selection(
        [("draft", "Overview"), ("ordered", "Waiting for payment"), ("paid", "Report ready")],
        default="draft",
        required=True,
        readonly=True,
    )

    # --- free overview (inside Odoo) ---------------------------------------------------------------------------
    period_days = fields.Selection(
        [("30", "Last 30 days"), ("90", "Last 90 days"), ("180", "Last 180 days"), ("365", "Last 12 months")],
        "Period",
        default="90",
        required=True,
    )
    overview_json = fields.Text(readonly=True)
    overview_at = fields.Datetime("Calculated on", readonly=True)
    overview_html = fields.Html("Overview", compute="_compute_overview_html", sanitize=False)
    tx_count = fields.Integer("Payments", readonly=True)
    currency_id = fields.Many2one("res.currency", readonly=True)
    volume = fields.Monetary("Payment volume", currency_field="currency_id", readonly=True)

    # --- full audit (service) -------------------------------------------------------------------------------
    file_ids = fields.Many2many("ir.attachment", string="Provider reports (CSV)")
    operator = fields.Selection(OPERATORS, "Payment provider", default="auto", required=True)
    contract_pct = fields.Float("Contract rate (%)", digits=(5, 2), help="Optional. Percentage fee from your contract, e.g. 1.5.")
    contract_fixed = fields.Float("Contract fixed fee", digits=(8, 2), help="Optional. Fixed fee per transaction from your contract, e.g. 0.25.")
    email = fields.Char("E-mail for the invoice", default=lambda self: self.env.user.email or self.env.company.email)
    report_lang = fields.Selection([("en", "English"), ("pl", "Polski")], "Report language", default=lambda self: self._default_lang(), required=True)
    consent = fields.Boolean("I accept the terms and the privacy policy of the PayCost IQ service")
    terms_url = fields.Char(default=TERMS_URL, readonly=True)
    privacy_url = fields.Char(default=PRIVACY_URL, readonly=True)
    price_hint = fields.Char("Price", compute="_compute_price_hint")

    token = fields.Char(readonly=True, copy=False, groups="base.group_system")
    remote_ref = fields.Char("Order number", readonly=True, copy=False)
    remote_operators = fields.Char("Provider", readonly=True, copy=False)
    remote_period = fields.Char("Period in the files", readonly=True, copy=False)
    remote_payments = fields.Integer("Payments in the files", readonly=True, copy=False)
    remote_price = fields.Char("Audit price", readonly=True, copy=False)
    remote_warnings = fields.Text("Notes on the files", readonly=True, copy=False)
    pay_url = fields.Char(readonly=True, copy=False)
    report_url = fields.Char("Report", readonly=True, copy=False)
    recheck_of_id = fields.Many2one("pca.audit", "Re-check of", readonly=True, copy=False, ondelete="set null")
    recheck_open = fields.Boolean(readonly=True, copy=False)
    recheck_from = fields.Date("Re-check available from", readonly=True, copy=False)
    recheck_until = fields.Date("Re-check available until", readonly=True, copy=False)

    @api.model
    def _default_lang(self):
        return "pl" if (self.env.user.lang or "").startswith("pl") else "en"

    @api.depends("create_date", "remote_ref", "recheck_of_id")
    def _compute_name(self):
        for audit in self:
            label = self.env._("Re-check") if audit.recheck_of_id else self.env._("Payment costs")
            date = fields.Date.to_string((audit.create_date or fields.Datetime.now()).date())
            audit.name = f"{label} {date}" + (f" ({audit.remote_ref})" if audit.remote_ref else "")

    @api.depends("currency_id", "recheck_of_id")
    def _compute_price_hint(self):
        for audit in self:
            if audit.recheck_of_id:
                audit.price_hint = self.env._("Free (re-check)")
            else:
                audit.price_hint = self.env._(
                    "%(price)s one-time, shown before you pay (€69 / £59 / $69 / 299 zł by the currency of the report)",
                    price=SERVICE_PRICES.get(audit.currency_id.name, "€69"),
                )

    # -----------------------------------------------------------------------------------------------------------
    # free overview

    @api.model_create_multi
    def create(self, vals_list):
        audits = super().create(vals_list)
        for audit in audits:
            if not audit.recheck_of_id:
                audit._calculate_overview()
        return audits

    def action_refresh_overview(self):
        for audit in self:
            audit._calculate_overview()
        return True

    def _transactions(self):
        since = fields.Datetime.now() - timedelta(days=int(self.period_days))
        return (
            self.env["payment.transaction"]
            .sudo()
            .search(
                [
                    ("state", "=", "done"),
                    ("operation", "in", ONLINE_OPERATIONS),
                    ("company_id", "=", self.company_id.id),
                    ("last_state_change", ">=", since),
                ]
            )
        )

    def write(self, vals):
        res = super().write(vals)
        if "period_days" in vals or "company_id" in vals:
            for audit in self.filtered(lambda a: a.state == "draft" and not a.recheck_of_id):
                audit._calculate_overview()
        return res

    @api.onchange("period_days", "company_id")
    def _onchange_period(self):
        # pokaż zestawienie dla nowego okresu od razu (liczone na żywo, zapisywane przy zapisie)
        self.overview_json = False

    def _calculate_overview(self):
        self.ensure_one()
        data = self._overview_data()
        currency = self.env["res.currency"].search([("name", "=", data.get("currency"))], limit=1) if data.get("currency") else False
        self.write(
            {
                "overview_json": json.dumps(data),
                "overview_at": fields.Datetime.now(),
                "tx_count": data.get("count", 0),
                "currency_id": currency.id if currency else False,
                "volume": data.get("volume", 0),
            }
        )

    def _overview_data(self):
        txs = self._transactions()
        if not txs:
            return {"empty": True}
        # analiza w walucie z największą liczbą płatności (jak w usłudze)
        by_currency = Counter(txs.mapped("currency_id"))
        currency = by_currency.most_common(1)[0][0]
        main = txs.filtered(lambda t: t.currency_id == currency)
        steps = BASKET_STEPS.get(currency.name, DEFAULT_STEPS)

        def bucket(amount):
            for i, step in enumerate(steps):
                if amount <= step:
                    return i
            return len(steps)

        methods, providers, baskets, months = defaultdict(lambda: [0, 0.0]), defaultdict(lambda: [0, 0.0]), defaultdict(lambda: [0, 0.0]), defaultdict(lambda: [0, 0.0])
        for tx in main:
            pm = tx.payment_method_id
            method = (pm.primary_payment_method_id or pm).name or self.env._("Unknown")
            for agg, key in (
                (methods, method),
                (providers, tx.provider_id.name or "?"),
                (baskets, bucket(tx.amount)),
                (months, fields.Date.to_string(tx.last_state_change.date())[:7]),
            ):
                agg[key][0] += 1
                agg[key][1] += tx.amount
        volume = sum(main.mapped("amount"))
        dates = main.mapped("last_state_change")
        days = max(1, (max(dates) - min(dates)).days + 1)
        return {
            "currency": currency.name,
            "count": len(main),
            "volume": volume,
            "days": days,
            "avg": volume / len(main),
            "monthly": volume * 30.44 / days,
            "yearly": volume * 365 / days,
            "other_currencies": {c.name: n for c, n in by_currency.items() if c != currency},
            "methods": sorted(([k, *v] for k, v in methods.items()), key=lambda r: -r[2]),
            "providers": sorted(([k, *v] for k, v in providers.items()), key=lambda r: -r[2]),
            "baskets": [[k, *baskets[k]] for k in range(len(steps) + 1) if k in baskets],
            "steps": list(steps),
            "months": sorted([k, *v] for k, v in months.items()),
        }

    @api.depends("overview_json", "period_days", "company_id", "recheck_of_id")
    def _compute_overview_html(self):
        for audit in self:
            if audit.overview_json:
                data = json.loads(audit.overview_json)
            elif audit.recheck_of_id or not audit.company_id:
                data = {}
            else:
                data = audit._overview_data()
            audit.overview_html = audit._overview_markup(data)

    def _overview_markup(self, d):
        _ = self.env._
        if not d:
            return Markup("")
        if d.get("empty"):
            return Markup('<div class="alert alert-info mb-0">%s</div>') % _(
                "No confirmed online payments in this period. The overview uses payment transactions recorded by Odoo's payment "
                "providers. You can still order the full audit with your provider's fee report below."
            )
        currency = self.env["res.currency"].search([("name", "=", d["currency"])], limit=1)

        def money(v):
            amount = formatLang(self.env, round(v), digits=0)
            if not currency:
                return f"{amount} {d['currency']}"
            return f"{amount}\N{NO-BREAK SPACE}{currency.symbol}" if currency.position == "after" else f"{currency.symbol}{amount}"

        def share(v):
            return f"{100 * v / d['volume']:.0f}%" if d["volume"] else "–"

        def table(title, head, rows):
            parts = [Markup('<div class="col-lg-6 mb-3"><h5>%s</h5><table class="table table-sm mb-0"><thead><tr>') % title]
            for h in head:
                parts.append(Markup('<th class="%s">%s</th>') % ("text-end" if h != head[0] else "", h))
            parts.append(Markup("</tr></thead><tbody>"))
            for label, n, vol in rows:
                parts.append(
                    Markup('<tr><td>%s</td><td class="text-end">%s</td><td class="text-end">%s</td><td class="text-end">%s</td></tr>')
                    % (label, f"{n:,}", money(vol), share(vol))
                )
            parts.append(Markup("</tbody></table></div>"))
            return Markup("").join(parts)

        steps = d["steps"]

        def basket_label(i):
            if i == 0:
                return _("up to %s", money(steps[0]))
            if i == len(steps):
                return _("over %s", money(steps[-1]))
            return f"{money(steps[i - 1])} – {money(steps[i])}"

        head = [_("Payments"), _("Volume"), _("Share")]
        kpis = [
            (_("Payment volume per year"), money(d["yearly"]), _("projected from %s days", d["days"])),
            (_("Payments"), f"{d['count']:,}", _("in the period")),
            (_("Average basket"), money(d["avg"]), d["currency"]),
            (_("Per month"), money(d["monthly"]), _("payment volume")),
        ]
        parts = [Markup('<div class="row mb-3">')]
        for label, value, note in kpis:
            parts.append(
                Markup('<div class="col-6 col-lg-3 mb-2"><div class="border rounded p-3 h-100"><div class="text-muted small">%s</div>'
                       '<div class="fs-3 fw-bold">%s</div><div class="text-muted small">%s</div></div></div>')
                % (label, value, note)
            )
        parts.append(Markup('</div><div class="row">'))
        parts.append(table(_("By payment method"), [_("Method"), *head], d["methods"]))
        parts.append(table(_("By provider"), [_("Provider"), *head], d["providers"]))
        parts.append(table(_("By basket size"), [_("Basket"), *head], [[basket_label(k), n, v] for k, n, v in d["baskets"]]))
        parts.append(table(_("By month"), [_("Month"), *head], d["months"]))
        parts.append(Markup("</div>"))
        if d.get("other_currencies"):
            parts.append(
                Markup('<p class="text-muted small">%s</p>')
                % _("Payments in other currencies are left out: %s.", ", ".join(f"{c} ({n})" for c, n in d["other_currencies"].items()))
            )
        parts.append(
            Markup('<div class="alert alert-light border mt-2 mb-0"><b>%s</b><ul class="mb-0 mt-1">%s</ul></div>')
            % (
                _("What the full audit adds (from your provider's fee report)"),
                Markup("").join(
                    Markup("<li>%s</li>") % escape(t)
                    for t in (
                        _("Your real rate: fees divided by volume, by method, basket size and card origin"),
                        _("The same payments repriced at other providers' public price lists"),
                        _("The rate that is realistic at your volume and how much it saves per year"),
                        _("Every transaction checked against your contract rate"),
                        _("Two ready-made messages: to your provider and a request for quotes"),
                        _("A free re-check 30 to 180 days later, to confirm the new rate is applied"),
                    )
                ),
            )
        )
        return Markup("").join(parts)

    # -----------------------------------------------------------------------------------------------------------
    # full audit

    def _country_code(self):
        return (self.company_id.country_id.code or "").upper()

    def _market_fields(self):
        code = self._country_code()
        if code in ("PL", "GB", "US", "BR", "MX", "IN", "ID", "TR") or code in EEA_EURO:
            return {"country": code}
        return {}

    def action_send_files(self):
        self.ensure_one()
        _ = self.env._
        if self.state != "draft":
            raise UserError(_("These files were already sent. Create a new audit to send other files."))
        if not self.consent:
            raise UserError(_("Please accept the terms and the privacy policy of the PayCost IQ service."))
        files = self.file_ids
        if not files:
            raise UserError(_("Add your payment provider's fee report (CSV)."))
        if len(files) > MAX_FILES:
            raise UserError(_("At most %s files at once.", MAX_FILES))
        payload = []
        for att in files:
            content = att.sudo().raw or b""
            content = getattr(content, "content", content)  # Odoo 20 can return a binary wrapper
            if isinstance(content, str):
                content = content.encode()
            if len(content) > MAX_BYTES:
                raise UserError(_("%s is larger than 25 MB.", att.name))
            payload.append((att.name, content))
        form = {
            "lang": self.report_lang,
            "consent": "on",
            "source": "odoo",
            "operator": self.operator,
            **self._market_fields(),
        }
        if self.contract_pct:
            form["contract_pct"] = str(self.contract_pct)
            form["contract_fixed"] = str(self.contract_fixed or 0)
        if self.email:
            form["email"] = self.email
        if self.recheck_of_id:
            form["recheck"] = self.recheck_of_id.sudo().token
        res = self.env["pca.service"].upload(payload, form)
        self.sudo().write(
            {
                "token": res["token"],
                "remote_ref": res["ref"],
                "remote_operators": ", ".join(res.get("operators") or []),
                "remote_period": f"{res.get('from')} – {res.get('to')} ({res.get('days')} {_('days')})",
                "remote_payments": res.get("payments") or 0,
                "remote_price": res.get("price") or _("Free"),
                "remote_warnings": "\n".join(res.get("warnings") or []),
                "pay_url": res.get("payUrl"),
                "report_url": res.get("reportUrl"),
                "state": "paid" if res.get("paid") else "ordered",
            }
        )
        # pliki z transakcjami nie są potrzebne po wysłaniu
        files.sudo().unlink()
        return True

    def action_pay(self):
        self.ensure_one()
        if not self.pay_url:
            raise UserError(self.env._("Send the provider's report first."))
        return {"type": "ir.actions.act_url", "url": self.pay_url, "target": "new"}

    def action_check_status(self):
        for audit in self:
            token = audit.sudo().token
            if not token:
                continue
            res = self.env["pca.service"].order_status(token)
            audit.write(
                {
                    "state": "paid" if res.get("paid") else "ordered",
                    "report_url": res.get("reportUrl") or audit.report_url,
                    "recheck_open": bool(res.get("recheckOpen")),
                    "recheck_from": res.get("recheckFrom") or False,
                    "recheck_until": res.get("recheckUntil") or False,
                }
            )
        return True

    def action_open_report(self):
        self.ensure_one()
        if self.state != "paid":
            self.action_check_status()
        if self.state != "paid":
            raise UserError(self.env._("The payment is not confirmed yet. Pay for the audit, then press Check payment."))
        return {"type": "ir.actions.act_url", "url": self.report_url, "target": "new"}

    def action_recheck(self):
        self.ensure_one()
        self.action_check_status()
        if not self.recheck_open:
            if self.recheck_from and fields.Date.today() < self.recheck_from:
                raise UserError(
                    self.env._(
                        "The free re-check opens on %s, once there are settlements at the new rate.", fields.Date.to_string(self.recheck_from)
                    )
                )
            raise UserError(self.env._("The free re-check is no longer available for this audit."))
        recheck = self.create(
            {
                "recheck_of_id": self.id,
                "company_id": self.company_id.id,
                "operator": self.operator,
                "report_lang": self.report_lang,
                "contract_pct": self.contract_pct,
                "contract_fixed": self.contract_fixed,
                "email": self.email,
            }
        )
        return {"type": "ir.actions.act_window", "res_model": "pca.audit", "res_id": recheck.id, "view_mode": "form", "target": "current"}
