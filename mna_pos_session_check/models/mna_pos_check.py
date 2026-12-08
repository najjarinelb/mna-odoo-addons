import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import float_compare, float_is_zero


def _mna_is_cash_method(method):
    """Is this a cash payment method, on Odoo 18, 19 and 20?

    pos.payment.method.is_cash_count was removed in Odoo 20, where the
    method carries a type of cash, bank or pay_later instead.
    """
    if "is_cash_count" in method._fields:
        return bool(method.is_cash_count)
    return method.type == "cash"


def _mna_expected_cash(session):
    """The cash the till should hold at closing, by Odoo's own reckoning.

    Up to Odoo 19 this is pos.session.cash_register_balance_end. Odoo 20
    removed that field: the figure is balance_end on the session's own
    account.bank.statement, which is the opening float plus every
    statement line.
    """
    if "cash_register_balance_end" in session._fields:
        return session.cash_register_balance_end or 0.0
    # On Odoo 20 the closing correction is posted to the till, so
    # balance_end after closing already equals what was counted. Taking
    # the correction back out leaves what the drawer should have held.
    statement = session.sudo().bank_statement_id
    return (statement.balance_end or 0.0) - _mna_closing_difference(session)


def _mna_counted_cash(session):
    """The cash a person actually counted into the drawer at closing.

    cash_register_balance_end_real up to Odoo 19, closing_balance from
    Odoo 20, which is the same figure under a new name.
    """
    field = ("closing_balance" if "closing_balance" in session._fields
             else "cash_register_balance_end_real")
    return session[field] or 0.0


def _mna_opening_cash(session):
    """The opening float. cash_register_balance_start became
    opening_balance in Odoo 20."""
    field = ("opening_balance" if "opening_balance" in session._fields
             else "cash_register_balance_start")
    return session[field] or 0.0


def _mna_session_moves(session):
    """The journal entries a closed session posted, on any series.

    Up to Odoo 19 a session carries a single move_id. Odoo 20 split that
    into sale_move_ids and refund_move_ids, with move_ids computed over
    the lot, so a session can now have more than one entry and the check
    has to look at all of them.
    """
    if "move_id" in session._fields:
        return session.move_id
    return session.move_ids


def _mna_closing_difference(session):
    """The cash counted short or over at closing.

    Odoo 19 published this directly as cash_register_difference. Odoo 20
    has a field called closing_difference, but it is NOT the same figure:
    it holds the counted cash less the opening float, which on a trading
    day is mostly the day's takings. Reading it as the over or short
    would report a till that balanced perfectly as hundreds over.

    Nor is the figure a leftover gap on Odoo 20. Closing posts the
    discrepancy to the till as a cash correction line, so afterwards the
    computed balance equals the counted balance and the plain subtraction
    comes out at zero however short the drawer was. The correction line
    is the discrepancy, and it is picked out by where its counterpart
    lands: a correction goes to the journal's profit or loss account,
    while the takings line goes to the POS receivable. That test holds
    whatever language the line is labelled in.
    """
    if "cash_register_difference" in session._fields:
        return session.cash_register_difference or 0.0
    statement = session.sudo().bank_statement_id
    journal = statement.journal_id
    difference_accounts = journal.profit_account_id | journal.loss_account_id
    if not statement or not difference_accounts:
        return 0.0
    return sum(
        line.amount
        for line in statement.line_ids
        if line.move_id.line_ids.account_id & difference_accounts
    )


_logger = logging.getLogger(__name__)

OK, WARN, PROBLEM = "ok", "warning", "problem"

# A session left open is not automatically wrong: a shop that trades past
# midnight has one open every morning. What matters is how long, so the
# checks are written around thresholds a shop owner can change rather
# than around absolutes that would cry wolf every day.
DEFAULT_OPEN_DAYS = 2
DEFAULT_DIFFERENCE = 5.0


class MnaPosCheck(models.Model):
    _name = "mna.pos.check"
    _description = "POS Session Check"
    _order = "date desc, id desc"

    date = fields.Datetime(readonly=True, default=fields.Datetime.now)
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, readonly=True
    )
    config_ids = fields.Many2many(
        "pos.config", string="Points of Sale",
        help="Leave empty to check every point of sale.",
    )
    days = fields.Integer(
        string="Look Back (days)", default=30,
        help="Sessions closed within this many days are examined.",
    )
    max_open_days = fields.Integer(
        string="Open Session Limit (days)", default=DEFAULT_OPEN_DAYS,
        help="A session still open for longer than this is reported.",
    )
    difference_threshold = fields.Float(
        string="Cash Difference Threshold", default=DEFAULT_DIFFERENCE,
        help="Closing differences smaller than this are treated as noise.",
    )

    line_ids = fields.One2many("mna.pos.check.line", "check_id", readonly=True)
    problem_count = fields.Integer(compute="_compute_counts")
    warning_count = fields.Integer(compute="_compute_counts")
    session_count = fields.Integer(readonly=True)
    currency_id = fields.Many2one(related="company_id.currency_id")
    total_difference = fields.Monetary(
        readonly=True, currency_field="currency_id",
        help="Net of all closing differences in the period. A number close to "
             "zero made of large offsetting differences is still worth a look.",
    )
    absolute_difference = fields.Monetary(
        readonly=True, currency_field="currency_id",
        help="The same differences added without their signs, which is the "
             "figure that says how much cash went astray in total.",
    )

    def _compute_counts(self):
        for check in self:
            statuses = check.line_ids.mapped("status")
            check.problem_count = statuses.count(PROBLEM)
            check.warning_count = statuses.count(WARN)

    @api.depends("date")
    def _compute_display_name(self):
        for check in self:
            check.display_name = _("POS Check")

    # ------------------------------------------------------------------
    @api.model
    def action_run(self):
        check = self.create({})
        check._run()
        return {
            "type": "ir.actions.act_window",
            "name": _("POS Session Check"),
            "res_model": "mna.pos.check",
            "res_id": check.id,
            "view_mode": "form",
        }

    def action_refresh(self):
        self.ensure_one()
        self.line_ids.unlink()
        self.date = fields.Datetime.now()
        self._run()
        return True

    def _run(self):
        self.ensure_one()
        if not self.env.user.has_group("point_of_sale.group_pos_manager"):
            raise AccessError(_("Only a Point of Sale manager can run this check."))
        values = []
        for method in (
            self._check_open_too_long,
            self._check_cash_differences,
            self._check_repeat_offenders,
            self._check_unpaid_orders,
            self._check_uninvoiced_to_invoice,
            self._check_unposted_sessions,
            self._check_rounding_mismatch,
            self._check_negative_lines,
        ):
            try:
                result = method()
            except Exception as exc:  # noqa: BLE001 - one broken check must not hide the rest
                _logger.exception("POS check %s failed", method.__name__)
                result = {
                    "name": method.__name__.replace("_check_", "").replace("_", " ").title(),
                    "status": WARN,
                    "detail": _("This check could not run: %s", exc),
                }
            if result:
                result["check_id"] = self.id
                values.append(result)
        self.env["mna.pos.check.line"].create(values)
        self._compute_totals()

    # ------------------------------------------------------------------
    def _session_domain(self, closed_only=True):
        domain = [("company_id", "=", self.company_id.id)]
        if self.config_ids:
            domain.append(("config_id", "in", self.config_ids.ids))
        if closed_only:
            since = fields.Datetime.subtract(fields.Datetime.now(), days=self.days or 30)
            domain += [("state", "=", "closed"), ("stop_at", ">=", since)]
        return domain

    def _sessions(self):
        return self.env["pos.session"].search(self._session_domain())

    def _compute_totals(self):
        sessions = self._sessions()
        # Taken one session at a time rather than with mapped(): the
        # figure is a plain field up to Odoo 19 but has to be worked out
        # from the cash statement on Odoo 20, where the field of that
        # name means something else entirely.
        differences = [_mna_closing_difference(s) for s in sessions]
        self.session_count = len(sessions)
        self.total_difference = sum(differences)
        self.absolute_difference = sum(abs(d) for d in differences)

    def _line(self, name, status, count=0, detail="", records=None, sequence=10):
        values = {
            "name": name, "status": status, "count": count,
            "detail": detail, "sequence": sequence,
        }
        if records:
            values["res_model"] = records._name
            values["res_ids"] = repr(records.ids)
        return values

    # ------------------------------------------------------------------
    # The checks
    # ------------------------------------------------------------------
    def _check_open_too_long(self):
        limit = fields.Datetime.subtract(
            fields.Datetime.now(), days=self.max_open_days or DEFAULT_OPEN_DAYS
        )
        sessions = self.env["pos.session"].search(
            self._session_domain(closed_only=False)
            + [("state", "!=", "closed"), ("start_at", "<", limit)]
        )
        if not sessions:
            return self._line(
                _("Sessions left open"), OK,
                detail=_("No session has been open longer than %s days.",
                         self.max_open_days or DEFAULT_OPEN_DAYS),
                sequence=10,
            )
        oldest = min(sessions.mapped("start_at"))
        days = (fields.Datetime.now() - oldest).days
        return self._line(
            _("Sessions left open"), PROBLEM, len(sessions),
            _("%(count)s session(s) still open, the oldest for %(days)s days. "
              "An open session holds its orders out of your accounts, so the "
              "takings are not in the ledger yet.",
              count=len(sessions), days=days),
            sessions, sequence=10,
        )

    def _check_cash_differences(self):
        sessions = self._sessions()
        threshold = self.difference_threshold or DEFAULT_DIFFERENCE
        rounding = self.currency_id.rounding
        flagged = sessions.filtered(
            lambda s: float_compare(
                abs(_mna_closing_difference(s)), threshold, precision_rounding=rounding
            ) > 0
        )
        if not flagged:
            return self._line(
                _("Cash closing differences"), OK,
                detail=_("No session closed more than %s out.",
                         self.currency_id.format(threshold)),
                sequence=20,
            )
        worst = max(flagged, key=lambda s: abs(_mna_closing_difference(s)))
        status = PROBLEM if len(flagged) > len(sessions) * 0.2 else WARN
        return self._line(
            _("Cash closing differences"), status, len(flagged),
            _("%(count)s of %(total)s sessions closed more than %(threshold)s out. "
              "The largest was %(worst)s on %(name)s.",
              count=len(flagged), total=len(sessions),
              threshold=self.currency_id.format(threshold),
              worst=self.currency_id.format(_mna_closing_difference(worst)),
              name=worst.name),
            flagged, sequence=20,
        )

    def _check_repeat_offenders(self):
        """One bad night is an accident. The same person every week is not.

        This is the check a shop owner actually wants and no report gives
        them: not which session was short, but whether the shortfalls
        follow a person.
        """
        sessions = self._sessions()
        threshold = self.difference_threshold or DEFAULT_DIFFERENCE
        by_user = {}
        for session in sessions:
            if abs(_mna_closing_difference(session)) <= threshold:
                continue
            entry = by_user.setdefault(session.user_id, {"count": 0, "total": 0.0})
            entry["count"] += 1
            entry["total"] += _mna_closing_difference(session)
        repeat = {u: v for u, v in by_user.items() if v["count"] >= 3}
        if not repeat:
            return self._line(
                _("Differences following one person"), OK,
                detail=_("No one has closed short or over three or more times."),
                sequence=30,
            )
        worst = sorted(repeat.items(), key=lambda kv: abs(kv[1]["total"]), reverse=True)
        detail = "\n".join(
            _("%(user)s: %(count)s sessions, %(total)s net",
              user=user.display_name, count=data["count"],
              total=self.currency_id.format(data["total"]))
            for user, data in worst
        )
        return self._line(
            _("Differences following one person"), WARN, len(repeat),
            detail + "\n\n" + _(
                "Counting three or more sessions outside the threshold. This is "
                "worth a conversation before it is worth an accusation: a till "
                "shared between people, or a float never reset, looks the same."
            ),
            sequence=30,
        )

    def _check_unpaid_orders(self):
        orders = self.env["pos.order"].search([
            ("company_id", "=", self.company_id.id),
            ("session_id", "in", self._sessions().ids),
            ("state", "in", ("draft", "cancel")),
        ])
        if not orders:
            return self._line(
                _("Orders left unpaid"), OK,
                detail=_("Every order in these sessions was paid or refunded."),
                sequence=40,
            )
        return self._line(
            _("Orders left unpaid"), WARN, len(orders),
            _("%s order(s) in closed sessions are still draft or cancelled.",
              len(orders)),
            orders, sequence=40,
        )

    def _check_uninvoiced_to_invoice(self):
        """Orders a customer asked to be invoiced, that never were."""
        # Having an account_move is not the same as having an invoice.
        # From Odoo 20 closing a session links its own sales entry back to
        # every order it covers, and that entry is itself typed
        # out_invoice, so neither an emptiness test nor a move_type test
        # tells the two apart: both report every order as invoiced and
        # the check quietly stops finding anything. An order that really
        # was invoiced carries a move of its own, so the test is whether
        # the order's move is anything other than its session's.
        candidates = self.env["pos.order"].search([
            ("company_id", "=", self.company_id.id),
            ("session_id", "in", self._sessions().ids),
            ("to_invoice", "=", True),
            ("state", "!=", "cancel"),
        ])
        orders = candidates.filtered(
            lambda o: not o.account_move
            or o.account_move in _mna_session_moves(o.session_id)
        )
        if not orders:
            return self._line(
                _("Invoices never issued"), OK,
                detail=_("Every order marked for invoicing has an invoice."),
                sequence=50,
            )
        return self._line(
            _("Invoices never issued"), PROBLEM, len(orders),
            _("%s order(s) were marked to invoice but have no invoice. The "
              "customer is still waiting for a document you have already "
              "taken the money for.", len(orders)),
            orders, sequence=50,
        )

    def _check_unposted_sessions(self):
        sessions = self._sessions().filtered(
            lambda s: any(
                move.state == "draft" for move in _mna_session_moves(s)
            )
        )
        if not sessions:
            return self._line(
                _("Session entries not posted"), OK,
                detail=_("Every closed session posted its journal entry."),
                sequence=60,
            )
        return self._line(
            _("Session entries not posted"), PROBLEM, len(sessions),
            _("%s closed session(s) left their journal entry in draft, so the "
              "sales are not in your accounts.", len(sessions)),
            sessions, sequence=60,
        )

    def _check_rounding_mismatch(self):
        """Orders where what was paid does not match what was charged."""
        rounding = self.currency_id.rounding
        orders = self.env["pos.order"].search([
            ("company_id", "=", self.company_id.id),
            ("session_id", "in", self._sessions().ids),
            ("state", "in", ("paid", "done", "invoiced")),
        ])
        mismatched = orders.filtered(
            lambda o: not float_is_zero(
                o.amount_total - o.amount_paid, precision_rounding=rounding
            )
        )
        if not mismatched:
            return self._line(
                _("Paid matches charged"), OK,
                detail=_("Every settled order was paid in full."),
                sequence=70,
            )
        total = sum(o.amount_total - o.amount_paid for o in mismatched)
        return self._line(
            _("Paid does not match charged"), WARN, len(mismatched),
            _("%(count)s order(s) where paid and total differ, %(total)s in all. "
              "Cash rounding explains small amounts; anything larger does not.",
              count=len(mismatched), total=self.currency_id.format(total)),
            mismatched, sequence=70,
        )

    def _check_negative_lines(self):
        """Negative lines outside a proper refund, which is how shrinkage hides."""
        lines = self.env["pos.order.line"].search([
            ("company_id", "=", self.company_id.id),
            ("order_id.session_id", "in", self._sessions().ids),
            ("qty", "<", 0),
            ("refunded_orderline_id", "=", False),
        ])
        if not lines:
            return self._line(
                _("Negative lines outside refunds"), OK,
                detail=_("Every negative line belongs to a refund of a real order."),
                sequence=80,
            )
        orders = lines.mapped("order_id")
        return self._line(
            _("Negative lines outside refunds"), WARN, len(lines),
            _("%(lines)s negative line(s) across %(orders)s order(s) are not linked "
              "to the order they refund. These are hand typed negatives, which is "
              "how a discount nobody approved gets recorded.",
              lines=len(lines), orders=len(orders)),
            orders, sequence=80,
        )


class MnaPosCheckLine(models.Model):
    _name = "mna.pos.check.line"
    _description = "POS Session Check Result"
    _order = "sequence, id"

    check_id = fields.Many2one("mna.pos.check", required=True, ondelete="cascade", index=True)
    sequence = fields.Integer(default=10)
    name = fields.Char(required=True)
    status = fields.Selection(
        [(OK, "OK"), (WARN, "Warning"), (PROBLEM, "Problem")], required=True
    )
    count = fields.Integer()
    detail = fields.Text()
    res_model = fields.Char()
    res_ids = fields.Char()

    def action_open_records(self):
        self.ensure_one()
        if not self.res_model or not self.res_ids:
            return False
        try:
            ids = [int(i) for i in self.res_ids.strip("[]").split(",") if i.strip()]
        except ValueError:
            return False
        if not ids:
            return False
        return {
            "type": "ir.actions.act_window",
            "name": self.name,
            "res_model": self.res_model,
            "view_mode": "list,form",
            "domain": [("id", "in", ids)],
        }
