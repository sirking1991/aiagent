"""Unit and integration tests for memory_store, pending_tasks, and reminders.

Run on Termux with:
    cd ~/agent && python -m unittest test_memory_and_reminders.py -v
"""

from datetime import datetime, timedelta, timezone
import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import db
import memory_store
import pending_tasks
import reminders
import telegram_client


USER_ID = "user-123"


def _make_memory_conn():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    db.init_db(conn)
    return conn


def _open_file_conn(path):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    db.init_db(conn)
    return conn


def _parse_utc(value):
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_aliases(person):
    raw = person.get("aliases")
    if raw is None:
        raw = person.get("aliases_json")
    if raw is None:
        return []
    if isinstance(raw, str):
        return json.loads(raw)
    return list(raw)


def _extract_due_reminder(item):
    """Support either (kind, reminder_dict) tuples or reminder dicts with a kind/alert_kind key."""
    if isinstance(item, tuple) and len(item) == 2:
        first, second = item
        if isinstance(first, str) and isinstance(second, dict):
            return first, second
        if isinstance(second, str) and isinstance(first, dict):
            return second, first
    if isinstance(item, dict):
        kind = item.get("kind") or item.get("alert_kind") or item.get("due_kind") or "due"
        reminder = item.get("reminder") if isinstance(item.get("reminder"), dict) else item
        return kind, reminder
    raise AssertionError(f"Unexpected due reminder entry format: {item!r}")


class TestMemoryStore(unittest.TestCase):
    def setUp(self):
        self.conn = _make_memory_conn()

    def tearDown(self):
        self.conn.close()

    def test_user_settings_defaults_and_partial_updates(self):
        defaults = memory_store.get_user_settings(self.conn, USER_ID)
        self.assertEqual(defaults["timezone"], "Asia/Manila")
        self.assertEqual(defaults["default_hour"], 9)
        self.assertEqual(defaults["default_minute"], 0)

        memory_store.set_user_settings(self.conn, USER_ID, default_hour=8)
        updated = memory_store.get_user_settings(self.conn, USER_ID)
        self.assertEqual(updated["timezone"], "Asia/Manila")
        self.assertEqual(updated["default_hour"], 8)
        self.assertEqual(updated["default_minute"], 0)

        memory_store.set_user_settings(
            self.conn,
            USER_ID,
            timezone="UTC",
            default_minute=30,
        )
        updated2 = memory_store.get_user_settings(self.conn, USER_ID)
        self.assertEqual(updated2["timezone"], "UTC")
        self.assertEqual(updated2["default_hour"], 8)
        self.assertEqual(updated2["default_minute"], 30)

    def test_normalize_birthday_valid_and_invalid(self):
        self.assertEqual(memory_store.normalize_birthday("05-14"), "05-14")
        self.assertEqual(memory_store.normalize_birthday("1995-05-14"), "1995-05-14")
        self.assertEqual(memory_store.normalize_birthday("02-29"), "02-29")

        for bad in ("13-01", "02-30", "bad"):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    memory_store.normalize_birthday(bad)

    def test_upsert_person_partial_updates_and_alias_merge(self):
        memory_store.upsert_person(
            self.conn,
            USER_ID,
            name="Cila",
            relationship="sister",
            birthday="05-14",
            email="cila@example.com",
            notes="Likes sunflowers",
            aliases=["Ate Cila", "Cil"],
        )

        # Partial update should preserve existing non-updated fields
        memory_store.upsert_person(
            self.conn,
            USER_ID,
            name="Cila",
            notes="Likes tulips",
            aliases=["cil", "ATE CILA", "Cila M."],
        )

        matches = memory_store.lookup_person(self.conn, USER_ID, "Cila")
        self.assertEqual(len(matches), 1)
        person = matches[0]
        self.assertEqual(person["name"], "Cila")
        self.assertEqual(person["relationship"], "sister")
        self.assertEqual(person["birthday"], "05-14")
        self.assertEqual(person["email"], "cila@example.com")
        self.assertEqual(person["notes"], "Likes tulips")

        aliases = _extract_aliases(person)
        lowered = [a.lower() for a in aliases]
        self.assertEqual(len(lowered), len(set(lowered)), f"Duplicate aliases found: {aliases}")
        self.assertEqual(set(lowered), {"ate cila", "cil", "cila m."})

    def test_lookup_person_exact_before_substring_and_ambiguity(self):
        memory_store.upsert_person(self.conn, USER_ID, name="Ann", relationship="friend")
        memory_store.upsert_person(self.conn, USER_ID, name="Anna", relationship="coworker")
        memory_store.upsert_person(self.conn, USER_ID, name="Annette", relationship="cousin")

        exact_first = memory_store.lookup_person(self.conn, USER_ID, "ann")
        self.assertGreaterEqual(len(exact_first), 1)
        self.assertEqual(exact_first[0]["name"], "Ann")

        ambiguous = memory_store.lookup_person(self.conn, USER_ID, "an")
        names = {p["name"] for p in ambiguous}
        self.assertEqual(names, {"Ann", "Anna", "Annette"})

        # Exact match on alias should also work case-insensitively
        memory_store.upsert_person(self.conn, USER_ID, name="Robert", aliases=["Bob"])
        bob_matches = memory_store.lookup_person(self.conn, USER_ID, "bob")
        self.assertEqual(len(bob_matches), 1)
        self.assertEqual(bob_matches[0]["name"], "Robert")

    def test_facts_crud_and_delete_person(self):
        saved = memory_store.save_fact(
            self.conn,
            USER_ID,
            category="preference",
            subject="Cila flowers",
            content="Prefers white lilies over roses",
            source_msg="Cila prefers white lilies",
        )
        fact_id = saved["id"] if isinstance(saved, dict) else saved

        results = memory_store.search_facts(self.conn, USER_ID, "lilies")
        self.assertEqual(len(results), 1)
        self.assertIn("lilies", results[0]["content"].lower())

        memory_store.delete_fact(self.conn, USER_ID, fact_id)
        self.assertEqual(memory_store.search_facts(self.conn, USER_ID, "lilies"), [])

        person = memory_store.upsert_person(self.conn, USER_ID, name="Temp Person")
        person_id = person["id"] if isinstance(person, dict) else person
        self.assertEqual(len(memory_store.lookup_person(self.conn, USER_ID, "Temp Person")), 1)

        memory_store.delete_person(self.conn, USER_ID, person_id)
        self.assertEqual(memory_store.lookup_person(self.conn, USER_ID, "Temp Person"), [])


class TestPendingTasks(unittest.TestCase):
    def test_persistence_across_restart_for_clarification_and_confirmation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "agent.db")

            conn1 = _open_file_conn(db_path)
            t1 = pending_tasks.create_pending_task(
                conn1,
                USER_ID,
                kind="clarification",
                original_request="Remind me to send flowers to Cila on her birthday",
                intent="create_reminder",
                collected={"person_name": "Cila", "action": "send flowers"},
                missing=["relationship", "birthday"],
                question_asked="Who is Cila to you, and when is her birthday?",
            )
            t2 = pending_tasks.create_pending_task(
                conn1,
                USER_ID,
                kind="confirmation",
                original_request="Delete fact 1",
                intent="delete_fact",
                collected={"fact_id": 1},
                missing=[],
                question_asked="Confirm deleting fact 1?",
            )
            t1_id = t1["id"] if isinstance(t1, dict) else t1
            t2_id = t2["id"] if isinstance(t2, dict) else t2
            conn1.close()

            # Simulate daemon restart by reopening the SQLite file
            conn2 = _open_file_conn(db_path)
            try:
                open_tasks = pending_tasks.get_open_tasks(conn2, USER_ID)
                ids = {t["id"] for t in open_tasks}
                self.assertEqual(ids, {t1_id, t2_id})
                kinds = {t["kind"] for t in open_tasks}
                self.assertEqual(kinds, {"clarification", "confirmation"})
            finally:
                conn2.close()

    def test_update_resolve_cancel_and_auto_expire(self):
        conn = _make_memory_conn()
        try:
            task = pending_tasks.create_pending_task(
                conn,
                USER_ID,
                kind="clarification",
                original_request="Remind me about Cila's birthday",
                intent="create_reminder",
                collected={"person_name": "Cila"},
                missing=["relationship", "birthday"],
                question_asked="Who is Cila and when is her birthday?",
            )
            task_id = task["id"] if isinstance(task, dict) else task

            pending_tasks.update_pending_task(
                conn,
                USER_ID,
                task_id,
                collected_patch={"relationship": "sister"},
                remaining_missing=["birthday"],
            )
            open_tasks = pending_tasks.get_open_tasks(conn, USER_ID)
            self.assertEqual(len(open_tasks), 1)
            collected = (
                json.loads(open_tasks[0]["collected_json"])
                if "collected_json" in open_tasks[0]
                else open_tasks[0]["collected"]
            )
            self.assertEqual(collected["person_name"], "Cila")
            self.assertEqual(collected["relationship"], "sister")

            prompt_text = pending_tasks.format_open_tasks_for_prompt(open_tasks)
            self.assertIsInstance(prompt_text, str)
            self.assertIn("create_reminder", prompt_text)
            self.assertIn("birthday", prompt_text)

            pending_tasks.resolve_pending_task(conn, USER_ID, task_id)
            self.assertEqual(pending_tasks.get_open_tasks(conn, USER_ID), [])

            task2 = pending_tasks.create_pending_task(
                conn,
                USER_ID,
                kind="confirmation",
                original_request="Delete person 9",
                intent="delete_person",
                collected={"person_id": 9},
                missing=[],
                question_asked="Confirm delete?",
            )
            task2_id = task2["id"] if isinstance(task2, dict) else task2
            pending_tasks.cancel_pending_task(conn, USER_ID, task2_id)
            self.assertEqual(pending_tasks.get_open_tasks(conn, USER_ID), [])

            # Auto-expiration when expires_at <= now_utc
            expiring = pending_tasks.create_pending_task(
                conn,
                USER_ID,
                kind="confirmation",
                original_request="Expired confirm",
                intent="delete_fact",
                collected={"fact_id": 42},
                missing=[],
                question_asked="Confirm?",
                ttl_hours=0,
            )
            expiring_id = expiring["id"] if isinstance(expiring, dict) else expiring
            past_iso = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
            conn.execute(
                "UPDATE pending_tasks SET expires_at = ? WHERE id = ?",
                (past_iso, expiring_id),
            )
            conn.commit()

            self.assertEqual(pending_tasks.get_open_tasks(conn, USER_ID), [])
            row = conn.execute(
                "SELECT status FROM pending_tasks WHERE id = ?",
                (expiring_id,),
            ).fetchone()
            self.assertEqual(row["status"], "expired")
        finally:
            conn.close()


class TestReminders(unittest.TestCase):
    def setUp(self):
        self.conn = _make_memory_conn()

    def tearDown(self):
        self.conn.close()

    def test_manila_0900_converts_to_utc_0100(self):
        now_utc = datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc)
        due = reminders.compute_next_due_utc(
            tz_name="Asia/Manila",
            now_utc=now_utc,
            month=5,
            day=14,
            hour=9,
            minute=0,
        )
        due_dt = _parse_utc(due)
        self.assertEqual((due_dt.year, due_dt.month, due_dt.day), (2026, 5, 14))
        self.assertEqual((due_dt.hour, due_dt.minute), (1, 0))

    def test_upcoming_vs_passed_birthday_rollover(self):
        now_before = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
        upcoming = _parse_utc(
            reminders.compute_next_due_utc(
                tz_name="Asia/Manila",
                now_utc=now_before,
                month=5,
                day=14,
                hour=9,
                minute=0,
            )
        )
        self.assertEqual(upcoming.year, 2026)

        now_after = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
        rolled = _parse_utc(
            reminders.compute_next_due_utc(
                tz_name="Asia/Manila",
                now_utc=now_after,
                month=5,
                day=14,
                hour=9,
                minute=0,
            )
        )
        self.assertEqual(rolled.year, 2027)
        self.assertEqual((rolled.month, rolled.day), (5, 14))

    def test_feb_29_in_non_leap_year_schedules_feb_28(self):
        now_utc = datetime(2027, 1, 10, 0, 0, tzinfo=timezone.utc)
        due_dt = _parse_utc(
            reminders.compute_next_due_utc(
                tz_name="Asia/Manila",
                now_utc=now_utc,
                month=2,
                day=29,
                hour=9,
                minute=0,
            )
        )
        self.assertEqual((due_dt.year, due_dt.month, due_dt.day), (2027, 2, 28))
        self.assertEqual((due_dt.hour, due_dt.minute), (1, 0))

    def test_compute_lead_utc_future_and_past(self):
        now_utc = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
        due_utc = datetime(2026, 5, 14, 1, 0, tzinfo=timezone.utc)

        lead = reminders.compute_lead_utc(due_utc, lead_days=2, now_utc=now_utc)
        self.assertIsNotNone(lead)
        self.assertEqual(due_utc - _parse_utc(lead), timedelta(hours=48))

        late_now = datetime(2026, 5, 13, 0, 0, tzinfo=timezone.utc)
        self.assertIsNone(reminders.compute_lead_utc(due_utc, lead_days=2, now_utc=late_now))

    def test_due_fetch_and_idempotency_yearly_and_one_time(self):
        now_utc = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
        yearly = reminders.create_reminder(
            self.conn,
            USER_ID,
            title="Send flowers to Cila",
            month=5,
            day=14,
            recurrence="yearly",
            lead_days=2,
            tz_name="Asia/Manila",
            now_utc=now_utc,
        )
        yearly_id = yearly["id"] if isinstance(yearly, dict) else yearly

        # At lead time (2026-05-12 01:00 UTC)
        lead_tick = datetime(2026, 5, 12, 1, 5, tzinfo=timezone.utc)
        due_lead = reminders.fetch_due_reminders(self.conn, lead_tick)
        self.assertEqual(len(due_lead), 1)
        kind, rem = _extract_due_reminder(due_lead[0])
        self.assertIn("lead", kind.lower())
        self.assertEqual(rem["id"], yearly_id)

        reminders.mark_lead_sent(self.conn, yearly_id, lead_tick)
        # Polling again immediately should not re-fire
        self.assertEqual(reminders.fetch_due_reminders(self.conn, lead_tick), [])

        # At main due time (2026-05-14 01:00 UTC)
        due_tick = datetime(2026, 5, 14, 1, 5, tzinfo=timezone.utc)
        due_main = reminders.fetch_due_reminders(self.conn, due_tick)
        self.assertEqual(len(due_main), 1)
        kind, rem = _extract_due_reminder(due_main[0])
        self.assertEqual(rem["id"], yearly_id)

        reminders.advance_after_due_sent(self.conn, rem, due_tick)
        # Polling twice after due time only fires once
        self.assertEqual(reminders.fetch_due_reminders(self.conn, due_tick), [])

        listed = [r for r in reminders.list_reminders(self.conn, USER_ID) if r["id"] == yearly_id]
        self.assertEqual(len(listed), 1)
        next_due = _parse_utc(listed[0]["next_due_at"])
        self.assertEqual((next_due.year, next_due.month, next_due.day), (2027, 5, 14))
        self.assertEqual(listed[0]["lead_sent"], 0)
        self.assertEqual(listed[0]["status"], "active")

        # One-time reminder marks completed after due send
        once = reminders.create_reminder(
            self.conn,
            USER_ID,
            title="Call courier",
            month=5,
            day=15,
            recurrence="none",
            lead_days=0,
            tz_name="Asia/Manila",
            now_utc=now_utc,
        )
        once_id = once["id"] if isinstance(once, dict) else once
        once_tick = datetime(2026, 5, 15, 2, 0, tzinfo=timezone.utc)
        once_due = reminders.fetch_due_reminders(self.conn, once_tick)
        self.assertEqual(len(once_due), 1)
        _, once_rem = _extract_due_reminder(once_due[0])
        self.assertEqual(once_rem["id"], once_id)

        reminders.advance_after_due_sent(self.conn, once_rem, once_tick)
        self.assertEqual(reminders.fetch_due_reminders(self.conn, once_tick), [])
        row = self.conn.execute("SELECT status FROM reminders WHERE id = ?", (once_id,)).fetchone()
        self.assertEqual(row["status"], "completed")

    def test_format_due_notification_is_plain_text(self):
        sample = {
            "id": 1,
            "title": "Send flowers to Cila",
            "details": "White lilies",
            "next_due_at": "2026-05-14T01:00:00+00:00",
            "lead_days": 2,
            "timezone": "Asia/Manila",
        }
        for kind in ("lead", "due"):
            text = reminders.format_due_notification(kind, sample)
            self.assertIsInstance(text, str)
            self.assertTrue(text.strip())
            for token in ("**", "###", "`"):
                self.assertNotIn(token, text)


class TestCilaTwoTurnWorkflow(unittest.TestCase):
    def test_two_turn_cila_birthday_workflow(self):
        conn = _make_memory_conn()
        try:
            # Turn 1: User asks to be reminded about Cila's birthday
            self.assertEqual(memory_store.lookup_person(conn, USER_ID, "Cila"), [])
            task = pending_tasks.create_pending_task(
                conn,
                USER_ID,
                kind="clarification",
                original_request="Remind me to send flowers to Cila on her birthday",
                intent="create_reminder",
                collected={"person_name": "Cila", "title": "Send flowers to Cila"},
                missing=["relationship", "birthday"],
                question_asked="I don't have Cila saved yet. Who is she to you, and when is her birthday?",
            )
            task_id = task["id"] if isinstance(task, dict) else task
            self.assertEqual(len(pending_tasks.get_open_tasks(conn, USER_ID)), 1)

            # Turn 2: User answers "She's my sister, May 14"
            person = memory_store.upsert_person(
                conn,
                USER_ID,
                name="Cila",
                relationship="sister",
                birthday="05-14",
            )
            person_id = person["id"] if isinstance(person, dict) else person

            now_utc = datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc)
            reminders.create_reminder(
                conn,
                USER_ID,
                title="Send flowers to Cila",
                person_id=person_id,
                month=5,
                day=14,
                recurrence="yearly",
                lead_days=2,
                tz_name="Asia/Manila",
                now_utc=now_utc,
            )
            pending_tasks.resolve_pending_task(conn, USER_ID, task_id)

            self.assertEqual(pending_tasks.get_open_tasks(conn, USER_ID), [])
            cila_matches = memory_store.lookup_person(conn, USER_ID, "Cila")
            self.assertEqual(len(cila_matches), 1)
            self.assertEqual(cila_matches[0]["relationship"], "sister")
            self.assertEqual(cila_matches[0]["birthday"], "05-14")

            active_reminders = reminders.list_reminders(conn, USER_ID)
            self.assertEqual(len(active_reminders), 1)
            rem = active_reminders[0]
            self.assertIn("flowers", rem["title"].lower())
            self.assertIn("cila", rem["title"].lower())
            self.assertEqual(rem["recurrence"], "yearly")
            self.assertEqual(rem["lead_days"], 2)
            self.assertIsNotNone(rem["next_lead_at"])
        finally:
            conn.close()


class TestTelegramPreferencesAndLogging(unittest.TestCase):
    def setUp(self):
        self.conn = _make_memory_conn()
        telegram_client._CHAT_SESSIONS.clear()

    def tearDown(self):
        telegram_client._CHAT_SESSIONS.clear()
        self.conn.close()

    def test_init_db_migrates_legacy_user_settings_table(self):
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.executescript(
            """
            CREATE TABLE user_settings (
                user_id TEXT PRIMARY KEY,
                timezone TEXT NOT NULL DEFAULT 'Asia/Manila',
                default_hour INTEGER NOT NULL DEFAULT 9,
                default_minute INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            INSERT INTO user_settings (user_id, timezone, default_hour, default_minute, updated_at)
            VALUES ('111111', 'UTC', 7, 30, '2026-12-30T00:00:00Z');
            """
        )
        db.init_db(conn)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(user_settings)").fetchall()}
        self.assertIn("allowed_tg_accounts_json", cols)
        settings = memory_store.get_user_settings(conn, "111111")
        self.assertEqual(settings["timezone"], "UTC")
        self.assertEqual(settings["default_hour"], 7)
        self.assertEqual(settings["default_minute"], 30)
        self.assertEqual(settings["allowed_tg_accounts"], [])
        conn.close()

    def test_allowed_tg_accounts_preferences_lifecycle(self):
        memory_store.set_user_settings(self.conn, "1001", timezone="Asia/Tokyo", default_hour=8)
        accounts = memory_store.ensure_primary_tg_account(self.conn, "1001")
        self.assertEqual(accounts, ["1001"])

        norm_id, updated, added = memory_store.add_allowed_tg_account(self.conn, "1001", " 2002 ")
        self.assertTrue(added)
        self.assertEqual(norm_id, "2002")
        self.assertEqual(updated, ["1001", "2002"])

        norm_user, updated2, added2 = memory_store.add_allowed_tg_account(self.conn, "1001", "https://t.me/Alt_User")
        self.assertTrue(added2)
        self.assertEqual(norm_user, "@alt_user")
        self.assertEqual(updated2, ["1001", "2002", "@alt_user"])

        # Duplicate add preserves existing settings & returns added=False
        _, updated_dup, added_dup = memory_store.add_allowed_tg_account(self.conn, "1001", "alt_user")
        self.assertFalse(added_dup)
        self.assertEqual(updated_dup, ["1001", "2002", "@alt_user"])

        prefs = memory_store.get_user_settings(self.conn, "1001")
        self.assertEqual(prefs["timezone"], "Asia/Tokyo")
        self.assertEqual(prefs["default_hour"], 8)
        self.assertEqual(prefs["allowed_tg_accounts"], ["1001", "2002", "@alt_user"])

        self.assertTrue(memory_store.is_tg_sender_allowed(self.conn, "1001", "1001"))
        self.assertTrue(memory_store.is_tg_sender_allowed(self.conn, "1001", "2002", chat_type="private"))
        self.assertTrue(memory_store.is_tg_sender_allowed(self.conn, "1001", "9999", chat_type="private", username="ALT_USER"))
        # Username match should not authorize a non-private group chat
        self.assertFalse(memory_store.is_tg_sender_allowed(self.conn, "1001", "-100999", chat_type="group", username="alt_user"))
        self.assertFalse(memory_store.is_tg_sender_allowed(self.conn, "1001", "3003", chat_type="private", username="stranger"))

        # Primary account cannot be removed
        with self.assertRaises(ValueError):
            memory_store.remove_allowed_tg_account(self.conn, "1001", "1001")

        _, after_remove, removed = memory_store.remove_allowed_tg_account(self.conn, "1001", "2002")
        self.assertTrue(removed)
        self.assertEqual(after_remove, ["1001", "@alt_user"])

        for bad in ("", "0", "not valid!", "*"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    memory_store.normalize_tg_account(bad)

    def _poll_updates(self, env, updates, sent_messages, llm_plans=None):
        class FakeResp:
            def __init__(self, payload):
                self._data = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=15):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/getUpdates" in url:
                return FakeResp({"ok": True, "result": updates})
            if "/sendMessage" in url:
                body = json.loads(req.data.decode("utf-8"))
                sent_messages.append((str(body["chat_id"]), body["text"]))
                return FakeResp({"ok": True, "result": {"message_id": len(sent_messages)}})
            if "/sendChatAction" in url:
                return FakeResp({"ok": True, "result": True})
            raise AssertionError(f"Unexpected URL: {url}")

        plan_iter = iter(llm_plans or [])

        def fake_plan(*args, **kwargs):
            return next(plan_iter, {"tool": "answer", "text": "Hello from agent."})

        with (
            patch.object(telegram_client.urllib.request, "urlopen", side_effect=fake_urlopen),
            patch.object(telegram_client, "get_gmail_accounts", return_value=[]),
            patch.object(telegram_client, "get_cached_labels", return_value=[]),
            patch.object(telegram_client, "plan_tool_call", side_effect=fake_plan),
        ):
            telegram_client.poll_telegram_commands_sync(env, self.conn)

    def test_poll_allow_command_reply_routing_and_session_logging(self):
        env = {"TELEGRAM_BOT_TOKEN": "123:test", "TELEGRAM_CHAT_ID": "1001"}
        sent: list[tuple[str, str]] = []
        log_buf = io.StringIO()
        import logging

        handler = logging.StreamHandler(log_buf)
        telegram_client.log.addHandler(handler)
        try:
            # 1. Unauthorized second account is ignored and recorded
            self._poll_updates(
                env,
                [
                    {
                        "update_id": 1,
                        "message": {
                            "chat": {"id": 2002, "type": "private", "username": "alt_acct"},
                            "from": {"id": 2002, "first_name": "Alt", "username": "alt_acct"},
                            "text": "hi bot",
                        },
                    }
                ],
                sent,
            )
            self.assertEqual(sent, [])
            self.assertIn("tg ignored chat=2002 user=@alt_acct", log_buf.getvalue())

            # 2. Primary owner checks /tgaccounts and allows 2002 via /allowtg
            self._poll_updates(
                env,
                [
                    {
                        "update_id": 2,
                        "message": {
                            "chat": {"id": 1001, "type": "private", "username": "owner"},
                            "from": {"id": 1001, "first_name": "Owner", "username": "owner"},
                            "text": "/tgaccounts",
                        },
                    },
                    {
                        "update_id": 3,
                        "message": {
                            "chat": {"id": 1001, "type": "private", "username": "owner"},
                            "from": {"id": 1001, "first_name": "Owner", "username": "owner"},
                            "text": "/allowtg 2002",
                        },
                    },
                ],
                sent,
            )
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0][0], "1001")
            self.assertIn("/allowtg 2002", sent[0][1])
            self.assertEqual(sent[1][0], "1001")
            self.assertIn("2002", sent[1][1])
            self.assertEqual(memory_store.get_allowed_tg_accounts(self.conn, "1001"), ["1001", "2002"])

            # 3. Secondary allowed account chats and gets reply to its own chat_id (2002)
            sent.clear()
            self._poll_updates(
                env,
                [
                    {
                        "update_id": 4,
                        "message": {
                            "chat": {"id": 2002, "type": "private", "username": "alt_acct"},
                            "from": {"id": 2002, "first_name": "Alt", "username": "alt_acct"},
                            "text": "hello from second account",
                        },
                    },
                    {
                        "update_id": 5,
                        "message": {
                            "chat": {"id": 2002, "type": "private", "username": "alt_acct"},
                            "from": {"id": 2002, "first_name": "Alt", "username": "alt_acct"},
                            "text": "/allowtg 9999",
                        },
                    },
                ],
                sent,
                llm_plans=[{"tool": "answer", "text": "Hi Alt!"}],
            )
            self.assertEqual(sent[0], ("2002", "Hi Alt!"))
            self.assertEqual(sent[1][0], "2002")
            self.assertIn("Only the primary Telegram owner", sent[1][1])
            self.assertEqual(memory_store.get_allowed_tg_accounts(self.conn, "1001"), ["1001", "2002"])
            self.assertIn("hello from second account", db.get_state(self.conn, "last_context:2002"))
            self.assertEqual(db.get_state(self.conn, "last_context"), "")

            # 4. Natural-language allow via LLM tool works for owner, and /removetg revokes 2002
            sent.clear()
            self._poll_updates(
                env,
                [
                    {
                        "update_id": 6,
                        "message": {
                            "chat": {"id": 1001, "type": "private", "username": "owner"},
                            "from": {"id": 1001, "first_name": "Owner", "username": "owner"},
                            "text": "Allow tg account @third_user",
                        },
                    },
                    {
                        "update_id": 7,
                        "message": {
                            "chat": {"id": 1001, "type": "private", "username": "owner"},
                            "from": {"id": 1001, "first_name": "Owner", "username": "owner"},
                            "text": "/removetg 2002",
                        },
                    },
                ],
                sent,
                llm_plans=[
                    {"tool": "allow_tg_account", "account": "@third_user"},
                    {"tool": "answer", "text": "Added @third_user to preferences."},
                ],
            )
            self.assertEqual(sent[0], ("1001", "Added @third_user to preferences."))
            self.assertEqual(
                memory_store.get_allowed_tg_accounts(self.conn, "1001"),
                ["1001", "@third_user"],
            )

            # 5. Revoked 2002 is blocked again
            sent.clear()
            self._poll_updates(
                env,
                [
                    {
                        "update_id": 8,
                        "message": {
                            "chat": {"id": 2002, "type": "private", "username": "alt_acct"},
                            "from": {"id": 2002, "first_name": "Alt", "username": "alt_acct"},
                            "text": "am I still allowed?",
                        },
                    }
                ],
                sent,
            )
            self.assertEqual(sent, [])

            logs = log_buf.getvalue()
            self.assertIn("tg session start session=", logs)
            self.assertIn("tg in session=", logs)
            self.assertIn("tg out session=", logs)
            self.assertIn("hello from second account", logs)
            self.assertIn("Hi Alt!", logs)
        finally:
            telegram_client.log.removeHandler(handler)


if __name__ == "__main__":
    unittest.main()
