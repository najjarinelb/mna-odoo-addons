# Part of the Najjarine Tech Odoo modules. See LICENSE file for full copyright.
"""The arithmetic is written out in the assertions on purpose.

Every figure below can be checked by hand from the fixture: a Beirut
employee (UTC+2 in January, so no daylight saving to argue about) on a
Monday to Friday schedule of 08:00 to 12:00 and 13:00 to 17:00, which is
eight expected hours a day and a planned span of 08:00 to 17:00.
"""
from datetime import datetime

from odoo import release
from odoo.tests import TransactionCase, tagged

# Odoo 20 removed resource.calendar.tz, which now lives on
# resource.resource only, and dropped the name field from
# resource.calendar.attendance. Neither key is sent on a series without
# the field. The schedule itself is unchanged, so every figure asserted
# below still holds: the employee carries the Beirut timezone.
_MNA_CALENDAR_TZ = release.version_info[0] < 20
_MNA_ATTENDANCE_NAME = _MNA_CALENDAR_TZ

# Odoo 20 also dropped the lunch value from day_period and made the field
# computed, so a break can no longer be a line of its own: it is simply
# the gap between the morning and the afternoon. Either shape describes
# the same working day, 08:00 to 12:00 and 13:00 to 17:00.
_MNA_LUNCH_CALENDAR = (
    (("morning", 8.0, 12.0), ("lunch", 12.0, 13.0), ("afternoon", 13.0, 17.0))
    if _MNA_CALENDAR_TZ
    else (("morning", 8.0, 12.0), ("afternoon", 13.0, 17.0))
)


@tagged("post_install", "-at_install")
class TestAttendanceSheet(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.calendar = cls.env["resource.calendar"].create({
            "name": "MNA Test 08-17 Beirut",
            **({"tz": "Asia/Beirut"} if _MNA_CALENDAR_TZ else {}),
            "hours_per_day": 8.0,
            "attendance_ids": [(5, 0, 0)] + [
                (0, 0, {
                    **({"name": "%s %s" % (day, part)}
                       if _MNA_ATTENDANCE_NAME else {}),
                    "dayofweek": str(day),
                    "hour_from": hour_from,
                    "hour_to": hour_to,
                    "day_period": part,
                })
                for day in range(0, 5)
                for part, hour_from, hour_to in (
                    ("morning", 8.0, 12.0),
                    ("afternoon", 13.0, 17.0),
                )
            ],
        })
        cls.employee = cls.env["hr.employee"].create({
            "name": "Sami Haddad",
            # hr.employee keeps its own tz on every series, and from Odoo
            # 20 it is the only place the timezone lives, so the figures
            # below are read in Beirut time either way.
            "tz": "Asia/Beirut",
            "resource_calendar_id": cls.calendar.id,
        })
        # Beirut is UTC+2 in January, so local = UTC + 2.
        for check_in, check_out in (
            ("2025-01-06 06:00:00", "2025-01-06 15:00:00"),   # Mon 08:00-17:00 on time
            ("2025-01-07 06:25:00", "2025-01-07 14:30:00"),   # Tue 08:25-16:30 late and early
            # Wed: nothing at all, an absence
            ("2025-01-09 06:00:00", None),                     # Thu 08:00 and never out
            ("2025-01-10 06:08:00", "2025-01-10 15:00:00"),   # Fri 08:08-17:00, inside the grace
        ):
            cls.env["hr.attendance"].create({
                "employee_id": cls.employee.id,
                "check_in": datetime.strptime(check_in, "%Y-%m-%d %H:%M:%S"),
                "check_out": datetime.strptime(check_out, "%Y-%m-%d %H:%M:%S") if check_out else False,
            })

    def _sheet(self, **values):
        sheet = self.env["mna.attendance.sheet"].create(dict({
            "date_from": "2025-01-06",
            "date_to": "2025-01-12",
            "employee_ids": [(6, 0, self.employee.ids)],
            "grace_minutes": 10,
        }, **values))
        sheet.action_compute()
        return sheet

    def _by_date(self, sheet):
        return {str(line.date): line for line in sheet.line_ids}

    # -- the days ---------------------------------------------------------

    def test_weekend_is_not_a_working_day(self):
        """Seven days in the range, five of them scheduled."""
        sheet = self._sheet()
        self.assertEqual(len(sheet.line_ids), 5)
        self.assertNotIn("2025-01-11", self._by_date(sheet))  # Saturday
        self.assertNotIn("2025-01-12", self._by_date(sheet))  # Sunday

    def test_clean_day_is_not_flagged(self):
        """08:00 to 17:00 against a planned 08:00 to 17:00 is nothing to report."""
        line = self._by_date(self._sheet())["2025-01-06"]
        self.assertEqual(line.status, "ok")
        self.assertEqual(line.late_minutes, 0.0)
        self.assertEqual(line.early_minutes, 0.0)
        self.assertEqual(line.planned_from, 8.0)
        self.assertEqual(line.planned_to, 17.0)
        self.assertEqual(line.check_in, 8.0)
        self.assertEqual(line.check_out, 17.0)
        # 08:00 to 17:00 is nine hours against eight expected, so plus one.
        self.assertAlmostEqual(line.expected_hours, 8.0, places=2)
        self.assertAlmostEqual(line.worked_hours, 9.0, places=2)
        self.assertAlmostEqual(line.difference_hours, 1.0, places=2)

    def test_late_and_early_on_the_same_day(self):
        """08:25 is 25 minutes late; 16:30 is 30 minutes early."""
        line = self._by_date(self._sheet())["2025-01-07"]
        self.assertEqual(line.status, "late_early")
        self.assertAlmostEqual(line.late_minutes, 25.0, places=1)
        self.assertAlmostEqual(line.early_minutes, 30.0, places=1)
        # 08:25 to 16:30 is 8h05m, five minutes over the eight expected.
        self.assertAlmostEqual(line.worked_hours, 8.0 + 5.0 / 60.0, places=3)
        self.assertAlmostEqual(line.difference_hours, 0.08, places=2)

    def test_absence(self):
        """A scheduled day with no attendance owes the whole day."""
        line = self._by_date(self._sheet())["2025-01-08"]
        self.assertEqual(line.status, "absent")
        self.assertEqual(line.check_in, 0.0)
        self.assertAlmostEqual(line.expected_hours, 8.0, places=2)
        self.assertAlmostEqual(line.worked_hours, 0.0, places=2)
        self.assertAlmostEqual(line.difference_hours, -8.0, places=2)

    def test_never_checked_out(self):
        """An attendance still open is its own status, not an absence."""
        line = self._by_date(self._sheet())["2025-01-09"]
        self.assertEqual(line.status, "open")
        self.assertEqual(line.check_in, 8.0)
        self.assertEqual(line.check_out, 0.0)
        # Nobody left early: we do not know when they left.
        self.assertEqual(line.early_minutes, 0.0)

    # -- the grace period, which is the part that cries wolf --------------

    def test_inside_the_grace_is_not_late(self):
        """08:08 with ten minutes of grace is on time."""
        line = self._by_date(self._sheet())["2025-01-10"]
        self.assertEqual(line.status, "ok")
        self.assertEqual(line.late_minutes, 0.0)

    def test_without_grace_the_same_day_is_late(self):
        """The same 08:08, with the grace set to zero, is eight minutes late."""
        line = self._by_date(self._sheet(grace_minutes=0))["2025-01-10"]
        self.assertEqual(line.status, "late")
        self.assertAlmostEqual(line.late_minutes, 8.0, places=1)

    # -- the totals -------------------------------------------------------

    def test_summary_counts(self):
        sheet = self._sheet()
        self.assertEqual(len(sheet.summary_ids), 1)
        summary = sheet.summary_ids
        self.assertEqual(summary.working_days, 5)
        self.assertEqual(summary.days_absent, 1)
        self.assertEqual(summary.days_present, 4)
        self.assertEqual(summary.days_late, 1)
        self.assertEqual(summary.days_early, 1)
        self.assertEqual(summary.days_open, 1)

    def test_summary_hours(self):
        """5 x 8 = 40 expected. Worked 9 + 8h05m + 0 + 0 + 8h52m = 25.95."""
        summary = self._sheet().summary_ids
        self.assertAlmostEqual(summary.expected_hours, 40.0, places=2)
        self.assertAlmostEqual(summary.worked_hours, 25.95, places=2)
        self.assertAlmostEqual(summary.difference_hours, -14.05, places=2)
        self.assertAlmostEqual(summary.late_minutes, 25.0, places=1)
        self.assertAlmostEqual(summary.early_minutes, 30.0, places=1)

    # -- the options ------------------------------------------------------

    def test_showing_non_working_days(self):
        """Unticking the skip adds the weekend back, with nothing expected."""
        sheet = self._sheet(skip_days_off=False)
        self.assertEqual(len(sheet.line_ids), 7)
        saturday = self._by_date(sheet)["2025-01-11"]
        self.assertEqual(saturday.expected_hours, 0.0)
        self.assertEqual(saturday.status, "absent")

    def test_dates_the_wrong_way_round_are_refused(self):
        from odoo.exceptions import UserError
        with self.assertRaises(UserError):
            self._sheet(date_from="2025-01-12", date_to="2025-01-06")


@tagged("post_install", "-at_install")
class TestAttendanceSheetLunch(TransactionCase):
    """A calendar with an explicit lunch line, which is what Odoo ships.

    Odoo takes the lunch out of the worked hours of an attendance. If the
    expected hours kept it in, every employee would appear to owe an hour
    a day forever.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.calendar = cls.env["resource.calendar"].create({
            "name": "MNA Test with lunch",
            **({"tz": "UTC"} if _MNA_CALENDAR_TZ else {}),
            "hours_per_day": 8.0,
            "attendance_ids": [(5, 0, 0)] + [
                (0, 0, {**({"name": "%s %s" % (day, part)}
                           if _MNA_ATTENDANCE_NAME else {}),
                        "dayofweek": str(day),
                        "hour_from": hour_from, "hour_to": hour_to, "day_period": part})
                for day in range(0, 5)
                for part, hour_from, hour_to in _MNA_LUNCH_CALENDAR
            ],
        })
        cls.employee = cls.env["hr.employee"].create({
            "name": "Maya Haddad", "tz": "UTC", "resource_calendar_id": cls.calendar.id,
        })
        cls.env["hr.attendance"].create({
            "employee_id": cls.employee.id,
            "check_in": datetime(2025, 1, 6, 8, 0, 0),
            "check_out": datetime(2025, 1, 6, 17, 0, 0),
        })

    def test_the_lunch_hour_is_not_expected_work(self):
        """The unpaid hour must not be counted as hours the employee owes.

        Expected hours are eight on every series: 08:00 to 12:00 and
        13:00 to 17:00. What differs is the worked side. Up to Odoo 19 an
        attendance of 08:00 to 17:00 is put through the schedule and
        reads as eight, so the day is square. Odoo 20 stopped consulting
        the schedule and reads the full nine hour span, so the same day
        reads as an hour over rather than an hour short. Either way the
        lunch hour is not added to what is expected, which is the thing
        this test exists to hold.
        """
        sheet = self.env["mna.attendance.sheet"].create({
            "date_from": "2025-01-06",
            "date_to": "2025-01-06",
            "employee_ids": [(6, 0, self.employee.ids)],
        })
        sheet.action_compute()
        line = sheet.line_ids
        self.assertEqual(line.planned_from, 8.0)
        self.assertEqual(line.planned_to, 17.0)
        self.assertAlmostEqual(line.expected_hours, 8.0, places=2)
        # 17:00 - 08:00 = 9.0 of span, less the 1.0 lunch before Odoo 20.
        deducts_lunch = "break_duration" not in self.env["hr.attendance"]._fields
        expected_worked = 8.0 if deducts_lunch else 9.0
        self.assertAlmostEqual(line.worked_hours, expected_worked, places=2)
        self.assertAlmostEqual(
            line.difference_hours, expected_worked - 8.0, places=2)
        # The status is about punctuality, not hours: the employee checked
        # in and out on the dot on either series.
        self.assertEqual(line.status, "ok")
