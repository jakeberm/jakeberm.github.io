from pathlib import Path
import review
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from review import (KEEP, RULE, UNSUB, Ledger, Message, Report, ReviewError, Sender, audit_filter_senders, classify, delete_reason,
                    move_in_batches, move_to_trash, one_click_target, parse_message, receipt_evidence, scan,
                    scan_receipt_audit, scan_receipt_folder, sender_status)


def header_client():
    client = Mock()
    client.list.return_value = ("OK", [None])
    client.select.return_value = ("OK", [b"1"])
    client.response.return_value = ("UIDVALIDITY", [b"10"])
    client.uid.side_effect = [
        ("OK", [b"3"]),
        ("OK", [(b"1 (UID 3 FLAGS () BODY[HEADER] {60}",
                 b"From: Person <p@example.test>\r\nSubject: See you soon\r\n\r\n"), b")"]),
    ]
    return client


class ReviewTests(TestCase):
    def test_mixed_or_important_mail_is_not_preselected(self):
        list_mail = Message(b"INBOX", b"1", "list@example.test", "Today's deals", True, True, False, False)
        receipt = Message(b"INBOX", b"2", "list@example.test", "Order receipt", False, True, False, False)
        junk = Message(b"Spam", b"3", "list@example.test", "Today's deals", False, False, True, False)
        person = Message(b"Spam", b"4", "aunt@gmail.com", "Lunch?", False, False, True, False)
        self.assertEqual(classify([list_mail])[0], UNSUB)
        self.assertEqual(classify([list_mail, receipt])[0], KEEP)
        self.assertEqual(classify([list_mail, list_mail, junk])[0], UNSUB)
        self.assertEqual(classify([junk])[0], RULE)
        self.assertEqual(classify([person])[0], KEEP)
        group = Message(b"INBOX", b"5", "ann=gmail.com@groups.io", "Meeting notes", True, True, False, False)
        self.assertEqual(classify([group, group])[0], KEEP)

    def test_scan_uses_readonly_select_and_peeks_only_at_headers(self):
        client = header_client()
        report = scan(client, "account@example.test")
        client.select.assert_called_once_with(b"INBOX", readonly=True)
        # Criteria searches are capped at 1,000 by AOL, so the scan must list ALL.
        self.assertEqual(client.uid.call_args_list[0].args, ("SEARCH", None, "ALL"))
        self.assertEqual(client.uid.call_args.args[-1], "(UID FLAGS BODY.PEEK[HEADER])")
        row = report.senders["p@example.test"]
        self.assertEqual(len(row.messages), 1)
        self.assertFalse(row.selected)

    def test_receipt_evidence_distinguishes_personalized_notices_from_promos(self):
        self.assertEqual(receipt_evidence("Power outage update", "Service address: 123 Example Ave."),
                         ("service or billing address",))
        self.assertEqual(receipt_evidence("Account notice", "Your card ending in 1234 was charged."),
                         ("account or card reference",))
        self.assertEqual(receipt_evidence("Payment receipt — order #A4123"),
                         ("transaction or invoice reference",))
        self.assertFalse(receipt_evidence("Your monthly bank update", "Our address: 123 Example Ave."))
        self.assertFalse(receipt_evidence("Your payment options: special offer", "Account number: 123456"))
        self.assertFalse(receipt_evidence("Payment reminder", "View our payment options and save."))
        self.assertEqual(receipt_evidence("Your policy renewal", "Policy number: PL-12345"),
                         ("policy, claim, or document reference",))

    def test_filter_audit_distinguishes_rule_matches_from_similar_senders(self):
        direct, possible = audit_filter_senders(
            ["Alerts@Example.test", "ads@example.test", "ads@gmail.com", "notices@localutility.test",
             "offers@unrelated.test"],
            ["PrefixAlerts@example.test", "friend@gmail.com"],
        )
        self.assertEqual(direct, {"friend@gmail.com": [], "prefixalerts@example.test": ["alerts@example.test"]})
        self.assertEqual(possible, ["ads@example.test", "notices@localutility.test"])

    def test_trash_receipt_review_peeks_at_bounded_previews_only_for_candidates(self):
        client = header_client()
        client.list.return_value = ("OK", [b'(\\Trash) "/" "Trash"'])
        client.uid.side_effect = [
            ("OK", [b"3 4 5"]),
            ("OK", [
                (b"1 (UID 3 FLAGS ()", b"From: store@example.test\r\nSubject: Your receipt\r\n\r\n"),
                (b"2 (UID 4 FLAGS ()", b"From: store@example.test\r\nSubject: Save this week\r\n\r\n"),
                (b"3 (UID 5 FLAGS ()", b"From: store@example.test\r\nSubject: Payment reminder\r\n\r\n"),
            ]),
            ("OK", [(b"1 (UID 3 BODY[]<0>", (
                b"Content-Type: text/html; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n"
                b"<p>Amount paid: =2421.50</p><script>Account number: 999999</script>"
            ))]),
        ]
        _, result = scan_receipt_folder(client, b'"Trash"', "Trash", "account@example.test", lambda _: None, None)
        client.select.assert_called_once_with(b'"Trash"', readonly=True)
        self.assertEqual([call.args[0] for call in client.uid.call_args_list], ["SEARCH", "FETCH", "FETCH"])
        self.assertEqual(client.uid.call_args.args, ("FETCH", b"3,5", "(UID BODY.PEEK[]<0.32768>)"))
        self.assertEqual([(msg.uid, evidence) for msg, evidence in result.matches],
                         [(b"3", ("billed or paid amount",))])
        self.assertEqual((result.headers, result.preview_missing), (3, 1))

    def test_receipt_audit_cross_checks_records_in_the_blocked_folder(self):
        client = header_client()
        client.list.return_value = ("OK", [b'(\\Trash) "/" "Trash"', b'() "/" "Cleanup - Blocked"'])
        client.uid.side_effect = [
            ("OK", [None]),
            ("OK", [b"7"]),
            ("OK", [(b"1 (UID 7 FLAGS ()",
                      b"From: records@example.test\r\nSubject: Policy renewal - policy #PL12345\r\n\r\n")]),
        ]
        with TemporaryDirectory() as folder:
            ledger = Ledger("account@example.test", folder)
            ledger.mark("records@example.test", "filter")
            with patch("review.Ledger", return_value=ledger):
                results, direct, _, count = scan_receipt_audit(client, "account@example.test")
        self.assertEqual(list(results), ["Trash", "Cleanup - Blocked"])
        self.assertEqual([call.args[0] for call in client.select.call_args_list],
                         [b'"Trash"', b'"Cleanup - Blocked"'])
        self.assertTrue(all(call.kwargs["readonly"] for call in client.select.call_args_list))
        self.assertEqual(direct, {"records@example.test": ["records@example.test"]})
        self.assertEqual(count, 1)

    def test_one_click_needs_post_header_https_and_non_spam_mail(self):
        raw = (b"From: News <news@example.test>\r\nList-Unsubscribe: <mailto:u@example.test>, "
               b"<https://example.test/u?id=1>\r\nList-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n\r\n")
        msg = parse_message(b"INBOX", False, (b"1 (UID 7 FLAGS ())", raw))
        self.assertEqual(msg.unsub_url, "https://example.test/u?id=1")
        no_post = parse_message(b"INBOX", False, (b"1 (UID 8 FLAGS ())", raw.replace(b"List-Unsubscribe-Post", b"X-Other")))
        self.assertEqual(no_post.unsub_url, "")
        spam_copy = Message(b"Spam", b"9", msg.sender, "", True, True, True, False, True, "https://example.test/u?id=2")
        self.assertEqual(one_click_target(Sender([msg, spam_copy], UNSUB, "", True, "Mailing list")),
                         "https://example.test/u?id=1")
        self.assertEqual(one_click_target(Sender([msg], UNSUB, "", True, "Spam / junk")), "")

    def test_delete_covers_blocked_unsubscribed_and_spam_but_never_keep(self):
        msg = Message(b"INBOX", b"1", "x@example.test", "", True, True, False, False)
        with TemporaryDirectory() as folder:
            ledger = Ledger("o@example.test", folder)
            ledger.mark("news@example.test", "unsubscribed")
            self.assertEqual(delete_reason("b@example.test", Sender([msg], RULE, "", True, ""), ledger), "blocked")
            self.assertEqual(delete_reason("b@example.test", Sender([msg], RULE, "", False, ""), ledger), "")
            self.assertEqual(delete_reason("news@example.test", Sender([msg], UNSUB, "", True, ""), ledger), "unsubscribed")
            self.assertEqual(delete_reason("s@example.test", Sender([msg], UNSUB, "", False, "Spam / junk"), ledger), "spam")
            self.assertEqual(delete_reason("news@example.test", Sender([msg], KEEP, "", False, "Spam / junk"), ledger), "")

    def test_batches_respect_limits_and_keep_partial_progress(self):
        import review
        msgs = [Message(b"INBOX", str(i).encode(), f"s{i % 60}@example.test", "", True, True, False, False)
                for i in range(1, 1201)]
        calls = []

        def fake_move(client, report, batch):
            if len(calls) == 2:
                raise ReviewError("dropped")
            calls.append(batch)
            return {(m.folder, m.uid) for m in batch}, set()
        original, review.move_to_trash = review.move_to_trash, fake_move
        try:
            moved, gone, error = move_in_batches(None, None, msgs)
        finally:
            review.move_to_trash = original
        self.assertTrue(all(len(b) <= 500 and len({m.sender for m in b}) <= 50 for b in calls))
        self.assertEqual((len(moved), error), (sum(map(len, calls)), "dropped"))

    def test_batches_retry_partial_moves_and_dropped_connections(self):
        import review
        msgs = [Message(b"INBOX", str(i).encode(), "s@example.test", "", True, True, False, False) for i in range(1, 6)]
        attempts = []

        def flaky_move(client, report, batch):
            attempts.append([m.uid for m in batch])
            if len(attempts) == 1:
                error = ReviewError("AOL left 3 of 5 messages in place.")
                error.moved, error.gone, error.retryable = {(b"INBOX", b"1"), (b"INBOX", b"2")}, set(), True
                raise error
            if len(attempts) == 2:
                error = ReviewError("connection failed")
                error.moved, error.gone, error.retryable = set(), set(), True
                raise error
            return {(m.folder, m.uid) for m in batch}, set()
        originals = review.move_to_trash, review.RECONNECT_WAITS
        review.move_to_trash, review.RECONNECT_WAITS = flaky_move, (0, 0)
        try:
            moved, gone, error = move_in_batches(None, None, msgs, reconnect=lambda: None)
        finally:
            review.move_to_trash, review.RECONNECT_WAITS = originals
        self.assertEqual((sorted(m.uid for m in moved), error), ([b"1", b"2", b"3", b"4", b"5"], ""))
        self.assertEqual(attempts[1], [b"3", b"4", b"5"])

    def test_save_keeps_steps_written_by_other_tools(self):
        with TemporaryDirectory() as folder:
            window_copy = Ledger("o@example.test", folder)
            other = Ledger("o@example.test", folder)
            other.mark("a@example.test", "filter")
            other.save()
            window_copy.mark("b@example.test", "unsubscribed")
            window_copy.save()
            fresh = Ledger("o@example.test", folder)
            self.assertTrue(fresh.is_done("a@example.test", "filter"))
            self.assertTrue(fresh.is_done("b@example.test", "unsubscribed"))

    def test_history_reapplies_earlier_decisions(self):
        with TemporaryDirectory() as folder:
            ledger = Ledger("Account@example.test", folder)
            ledger.decide("P@example.test", RULE, True)
            ledger.mark("p@example.test", "trashed", 3)
            ledger.save()
            report = scan(header_client(), "account@example.test", Ledger("account@example.test", folder))
            row = report.senders["p@example.test"]
            self.assertEqual((row.action, row.selected), (RULE, True))
            self.assertEqual(report.ledger.done_text("p@example.test"), "Trashed 3")
            self.assertEqual(Ledger("account@example.test", folder).events[-1]["event"], "scan")

    def test_cleanup_report_groups_unsubscribe_outcomes_and_fallback_filters(self):
        with TemporaryDirectory() as folder:
            ledger = Ledger("o@example.test", folder)
            ledger.mark("ok@example.test", "unsubscribed")
            ledger.attempt("ok@example.test", "ok")
            ledger.attempt("failed@example.test", "failed", "HTTP 403")
            ledger.mark("failed@example.test", "filter")
            ledger.mark("failed@example.test", "trashed", 5)
            ledger.note("manual@example.test", "Needs manual unsubscribe")
            ledger.mark("spam@example.test", "filter")
            ledger.save()
            groups = review.cleanup_report(Ledger("o@example.test", folder))
        self.assertEqual({group: [row["sender"] for row in rows] for group, rows in groups.items()}, {
            "Unsubscribed": ["ok@example.test"],
            "Couldn't unsubscribe - filtered instead": ["failed@example.test"],
            "Couldn't unsubscribe - no filter yet": ["manual@example.test"],
            "Filtered without an unsubscribe attempt": ["spam@example.test"],
        })
        self.assertEqual(groups["Couldn't unsubscribe - filtered instead"][0]["detail"], "Unsubscribe failed: HTTP 403")
        self.assertEqual(groups["Couldn't unsubscribe - filtered instead"][0]["trashed"], 5)

    def test_create_filters_reports_only_confirmed_rules(self):
        from unittest.mock import patch
        output = '### Result\n{"made":["a@example.test"],"failed":"b@example.test"}\n### Ran Playwright code\n'
        with TemporaryDirectory() as folder, patch.object(review, "HISTORY_DIR", Path(folder)), \
                patch.object(review, "FILTER_TOOL", "playwright-cli"), \
                patch.object(review.subprocess, "run", return_value=Mock(stdout=output)) as run:
            made, error = review.create_aol_filters(["a@example.test", "b@example.test"])
            self.assertEqual(run.call_args.args[0][1:3], ["-s=aol-cleanup", "run-code"])
            self.assertEqual(list(Path(folder, "browser").iterdir()), [])
        self.assertEqual(made, ["a@example.test"])
        self.assertIn("b@example.test", error)

    def test_plan_keeps_senders_whose_mail_is_gone(self):
        with TemporaryDirectory() as folder:
            ledger = Ledger("o@example.test", folder)
            ledger.plan = {"block": ["gone@example.test", "p@example.test"]}
            msg = Message(b"INBOX", b"1", "p@example.test", "", False, True, False, False)
            ledger.set_plan({"p@example.test": Sender([msg], KEEP, "", False, "")})
            self.assertEqual(ledger.plan["block"], ["gone@example.test"])

    def test_status_shows_what_is_left_and_flags_new_senders(self):
        msg = Message(b"INBOX", b"1", "x@example.test", "", True, True, False, False)
        with TemporaryDirectory() as folder:
            ledger = Ledger("o@example.test", folder)
            ledger.mark("acted@example.test", "unsubscribed")
            ledger.note("manual@example.test", "Needs manual unsubscribe (no one-click link)")
            ledger.note("failed@example.test", "Unsubscribe failed: HTTP 422")
            status = lambda address, action=UNSUB, selected=True: sender_status(
                address, Sender([msg], action, "", selected, ""), ledger, {"new@example.test"})
            self.assertEqual(status("acted@example.test"), "Acted on, mail left")
            self.assertEqual(status("manual@example.test"), "Needs manual unsubscribe")
            self.assertEqual(status("failed@example.test"), "Unsubscribe failed")
            self.assertEqual(status("acted@example.test", KEEP, False), "Kept")
            self.assertEqual(status("new@example.test", UNSUB, False), "New since last scan")
            self.assertEqual(status("other@example.test"), "Planned, not done")
            self.assertEqual(status("other@example.test", UNSUB, False), "No action taken")

            first = scan(header_client(), "o@example.test", Ledger("o@example.test", folder))
            self.assertEqual(first.new, set())
            Path(folder, "o@example.test.json").write_text(
                Path(folder, "o@example.test.json").read_text("utf-8").replace("p@example.test", "q@example.test"),
                "utf-8")
            second = scan(header_client(), "o@example.test", Ledger("o@example.test", folder))
            self.assertEqual(second.new, {"p@example.test"})

    def test_trash_uses_only_exact_uids_after_preflight(self):
        client = Mock()
        client.capability.return_value = ("OK", [b"IMAP4rev1 MOVE"])
        client.list.return_value = ("OK", [rb'(\Trash) "/" "Deleted Items"'])
        client.select.return_value = ("OK", [b"1"])
        client.response.return_value = ("UIDVALIDITY", [b"10"])
        client.uid.side_effect = [("OK", [b"3"]), ("OK", [None]), ("OK", [b""])]
        report = Report("account@example.test", {b"INBOX": b"10"})
        msg = Message(b"INBOX", b"3", "bulk@example.test", "Deals", False, True, False, False)
        move_to_trash(client, report, [msg])
        self.assertEqual(client.uid.call_args_list[1].args, ("MOVE", b"3", b'"Deleted Items"'))
        client.uid.reset_mock(side_effect=True)
        client.response.return_value = ("UIDVALIDITY", [b"11"])
        with self.assertRaises(ReviewError):
            move_to_trash(client, report, [msg])
        client.uid.assert_not_called()

    def test_trash_skips_messages_already_removed_elsewhere(self):
        client = Mock()
        client.capability.return_value = ("OK", [b"IMAP4rev1 MOVE"])
        client.list.return_value = ("OK", [rb'(\Trash) "/" "Trash"'])
        client.select.return_value = ("OK", [b"1"])
        client.response.return_value = ("UIDVALIDITY", [b"10"])
        client.uid.side_effect = [("OK", [b"3"]), ("OK", [None]), ("OK", [b""])]
        report = Report("account@example.test", {b"Bulk": b"10"})
        msgs = [Message(b"Bulk", uid, "spam@example.test", "", False, True, True, False) for uid in (b"3", b"4")]
        moved, gone = move_to_trash(client, report, msgs)
        self.assertEqual(client.uid.call_args_list[1].args, ("MOVE", b"3", b'"Trash"'))
        self.assertEqual((moved, gone), ({(b"Bulk", b"3")}, {(b"Bulk", b"4")}))

    def test_trash_moves_at_most_100_per_command(self):
        # AOL replies OK to bigger UID MOVEs but only moves the first 100.
        uids = [str(i).encode() for i in range(1, 251)]
        client = Mock()
        client.capability.return_value = ("OK", [b"IMAP4rev1 MOVE"])
        client.list.return_value = ("OK", [rb'(\Trash) "/" "Trash"'])
        client.select.return_value = ("OK", [b"1"])
        client.response.return_value = ("UIDVALIDITY", [b"10"])
        client.uid.side_effect = lambda cmd, *a: ("OK", [b" ".join(uids)]) if cmd == "SEARCH" and len(a) == 4 \
            else ("OK", [b""]) if cmd == "SEARCH" else ("OK", [None])
        msgs = [Message(b"INBOX", uid, "s@example.test", "", False, True, False, False) for uid in uids]
        moved, _ = move_to_trash(client, Report("o@example.test", {b"INBOX": b"10"}), msgs)
        moves = [c.args[1].count(b",") + 1 for c in client.uid.call_args_list if c.args[0] == "MOVE"]
        self.assertEqual((moves, len(moved)), ([100, 100, 50], 250))

    def test_trash_does_not_fall_back_to_copy_or_expunge(self):
        client = Mock()
        client.capability.return_value = ("OK", [b"IMAP4rev1"])
        client.list.return_value = ("OK", [rb'(\Trash) "/" Trash'])
        report = Report("account@example.test", {b"INBOX": b"10"})
        msg = Message(b"INBOX", b"3", "bulk@example.test", "Deals", False, True, False, False)
        with self.assertRaisesRegex(ReviewError, "Nothing was moved"):
            move_to_trash(client, report, [msg])
        client.uid.assert_not_called()
