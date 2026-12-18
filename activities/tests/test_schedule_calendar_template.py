from datetime import date
from re import findall

from django.template.loader import render_to_string
from django.test import SimpleTestCase
from django.utils.translation import override


class ScheduleCalendarTemplateTests(SimpleTestCase):
    @override("en")
    def test_calendar_exposes_date_availability_and_month_navigation(self):
        rendered = render_to_string(
            "activities/includes/schedule_calendar.html",
            {
                "calendar_month": date(2026, 12, 1),
                "calendar_weeks": [
                    [
                        None,
                        {
                            "date": date(2026, 12, 1),
                            "in_month": True,
                            "available": True,
                            "selected": True,
                            "url": "?month=2026-12&date=2026-12-01",
                        },
                        {
                            "date": date(2026, 12, 2),
                            "in_month": True,
                            "available": False,
                            "today": True,
                            "state": "no_session",
                            "message": "There are no sessions scheduled for this day.",
                        },
                        None,
                        None,
                        None,
                        None,
                    ]
                ],
                "next_month_url": "?month=2027-01",
            },
        )

        self.assertIn('aria-labelledby="schedule-calendar-month"', rendered)
        self.assertIn('aria-label="Next month"', rendered)
        self.assertIn('disabled aria-label="Previous month"', rendered)
        self.assertIn('href="?month=2027-01#activity-calendar"', rendered)
        self.assertIn('href="?month=2026-12&amp;date=2026-12-01#schedule-times"', rendered)
        self.assertIn('data-available aria-current="date"', rendered)
        self.assertIn("activity-calendar-unavailable activity-calendar-today", rendered)
        self.assertIn('title="There are no sessions scheduled for this day."', rendered)
        self.assertNotIn("date=2026-12-02", rendered)
        self.assertEqual(
            findall(r'<th scope="col" abbr="([^"]+)"', rendered),
            ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        )
