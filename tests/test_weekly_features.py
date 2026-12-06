import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import db


class WeeklyFeatureTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = patch.object(db, "DB_PATH", Path(directory.name) / "fridge.db")
        database.start()
        self.addCleanup(database.stop)
        db.init_db()
        self.start = datetime(2026, 9, 1, 18, 30)

    def test_only_two_parallel_free_requests_and_reset_seven_days_after_first(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: db.reserve_manual_recipe(1, self.start), range(4)))
        self.assertEqual(sum(allowed for allowed, _ in results), 2)

        db.init_db()
        just_before_reset = self.start + db.WEEK - timedelta(seconds=1)
        self.assertEqual(db.reserve_manual_recipe(1, just_before_reset), (False, None))
        self.assertTrue(db.reserve_manual_recipe(1, self.start + db.WEEK)[0])
        self.assertTrue(db.reserve_manual_recipe(2, self.start)[0])
        self.assertEqual(db.get_fridge(1), [])

    def test_failed_reservation_is_reusable_and_subscription_bypasses_quota(self):
        allowed, reservation = db.reserve_manual_recipe(1, self.start)
        self.assertTrue(allowed)
        db.release_manual_recipe(reservation)
        for _ in range(2):
            self.assertTrue(db.reserve_manual_recipe(1, self.start)[0])
        self.assertEqual(db.reserve_manual_recipe(1, self.start), (False, None))

        db.activate_subscription(1, payment_id="test-payment")
        for _ in range(3):
            self.assertEqual(db.reserve_manual_recipe(1, self.start), (True, None))

    def test_reminder_uses_recent_activity_and_requires_empty_fridge_at_claim(self):
        db.record_bot_activity(1, self.start)
        last_activity = self.start + timedelta(days=1, hours=2)
        db.record_bot_activity(1, last_activity)
        self.assertEqual(db.get_due_weekly_reminders(self.start + db.WEEK), [])

        due = last_activity + db.WEEK
        self.assertEqual(db.get_due_weekly_reminders(due), [(1,)])
        db.add_product(1, "Лук", 1, "шт", 0, "овощи")
        self.assertIsNone(db.claim_weekly_reminder(1, due))
        self.assertEqual(db.get_due_weekly_reminders(due), [])

    def test_legacy_registration_schedules_weekly_slots_and_concurrent_claim_is_unique(self):
        with closing(sqlite3.connect(db.DB_PATH)) as connection, connection:
            connection.execute("DROP TABLE weekly_reminders")
            connection.execute(
                "INSERT INTO start_events VALUES (?, ?, ?)",
                (1, self.start.isoformat(sep=" "), True),
            )
        db.init_db()
        due = self.start + 2 * db.WEEK
        self.assertEqual(db.get_due_weekly_reminders(due - timedelta(hours=3)), [])

        self.assertEqual(db.get_due_weekly_reminders(due), [(1,)])
        with ThreadPoolExecutor(max_workers=3) as executor:
            claims = list(executor.map(lambda _: db.claim_weekly_reminder(1, due), range(3)))
        self.assertEqual([claim for claim in claims if claim is not None], [(0,)])

        db.mark_weekly_reminder_sent(1)
        db.init_db()
        self.assertIsNone(db.claim_weekly_reminder(1, due + db.WEEK - timedelta(seconds=1)))
        self.assertEqual(db.claim_weekly_reminder(1, due + db.WEEK), (1,))

    def test_existing_stars_payment_can_identify_user_without_registration(self):
        with closing(sqlite3.connect(db.DB_PATH)) as connection, connection:
            connection.execute("DROP TABLE weekly_reminders")
            connection.executemany(
                """
                INSERT INTO payments (user_id, amount, paid_at, paid_until, payment_id, created_at)
                VALUES (?, 50, '2026-09-01', '2026-10-01', ?, datetime(?, 'utc'))
                """,
                [(1, "telegram-charge", self.start.isoformat(sep=" ")),
                 (2, None, self.start.isoformat(sep=" "))],
            )
        db.init_db()
        due = self.start + db.WEEK
        self.assertEqual(db.get_due_weekly_reminders(due - timedelta(seconds=1)), [])
        self.assertEqual(db.get_due_weekly_reminders(due), [(1,)])
