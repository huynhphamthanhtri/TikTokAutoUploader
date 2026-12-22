"""
test_unified_delivery_pipeline.py - Regression tests for the Unified Delivery Registry
and the at-most-once enqueue semantics shared by Fast Path, Watchdog and startup scan.
"""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from browser_lifecycle import get_lifecycle, remove_lifecycle
from watchdog_service import (
    DeliveryOutcome,
    DeliveryRegistry,
    DeliveryState,
    TOMBSTONE_OUTCOMES,
    canonical_path,
    get_delivery_registry,
)


class TestUnifiedDeliveryRegistry(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "video.mp4"
        self.video.write_bytes(b"x" * 100)

    def tearDown(self):
        self.tmp.cleanup()

    def _registry(self, persist=False):
        ledger = None
        if persist:
            ledger = self.root / "delivery_ledger.json"
        return DeliveryRegistry(ledger_path=ledger)

    def test_claim_exactly_once(self):
        reg = self._registry()
        ok1, rec1, r1 = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        self.assertTrue(ok1)
        self.assertEqual(rec1.state, DeliveryState.CLAIMED)
        ok2, rec2, r2 = reg.claim_delivery(self.video, "P", 1, "WATCHDOG_EVENT")
        self.assertFalse(ok2)
        self.assertEqual(r2, "already_claimed")

    def test_race_fast_path_and_watchdog_enqueue_once(self):
        reg = self._registry()
        enqueued = []

        def fast_path_try():
            ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
            if ok:
                reg.transition_delivery(self.video, DeliveryState.ENQUEUED)
                enqueued.append("FAST_PATH")

        def watchdog_try():
            ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "WATCHDOG_EVENT")
            if ok:
                reg.transition_delivery(self.video, DeliveryState.ENQUEUED)
                enqueued.append("WATCHDOG")

        import threading
        threads = [threading.Thread(target=fast_path_try), threading.Thread(target=watchdog_try)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(enqueued), 1)
        rec = reg.get_delivery(self.video)
        self.assertEqual(rec.state, DeliveryState.ENQUEUED)

    def test_enqueue_rollback_releases_claim(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        self.assertTrue(ok)
        # queue.put() throws -> rollback
        reg.release_delivery(self.video, error_code="ENQUEUE_FAILED", error_detail="queue failed")
        rec = reg.get_delivery(self.video)
        self.assertEqual(rec.state, DeliveryState.DISCOVERED)
        # now a retry can claim again
        ok2, rec2, _ = reg.claim_delivery(self.video, "P", 1, "WATCHDOG_EVENT")
        self.assertTrue(ok2)

    def test_stale_generation_rejection_and_recovery(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 5, "FAST_PATH")
        self.assertTrue(ok)
        reg.transition_delivery(self.video, DeliveryState.ENQUEUED)
        # profile restarted: current generation now 6 -> stale item is reclaimable
        ok, reason = reg.is_eligible_for_startup(self.video, "P", 6)
        self.assertTrue(ok)
        self.assertEqual(reason, "stale_generation")
        # recover stale claims with new generation map
        recovered = reg.recover_stale_claims(ttl_seconds=0, profile_generations={"P": 6})
        self.assertGreaterEqual(recovered, 1)
        rec = reg.get_delivery(self.video)
        self.assertEqual(rec.state, DeliveryState.DISCOVERED)

    def test_tombstone_blocks_reclaim(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        self.assertTrue(ok)
        reg.complete_delivery(self.video, DeliveryOutcome.POST_UNCERTAIN, post_dispatched=True)
        rec = reg.get_delivery(self.video)
        self.assertEqual(rec.state, DeliveryState.TERMINAL)
        self.assertEqual(rec.outcome, DeliveryOutcome.POST_UNCERTAIN)
        self.assertTrue(rec.post_dispatched)
        ok2, rec2, r2 = reg.claim_delivery(self.video, "P", 2, "WATCHDOG_EVENT")
        self.assertFalse(ok2)
        self.assertEqual(r2, "tombstone")
        ok3, reason = reg.is_eligible_for_startup(self.video, "P", 2)
        self.assertFalse(ok3)
        self.assertEqual(reason, "tombstone")

    def test_posted_tombstone_preserved_on_release(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        reg.complete_delivery(self.video, DeliveryOutcome.POSTED, post_dispatched=True)
        reg.release_delivery(self.video)
        rec = reg.get_delivery(self.video)
        self.assertEqual(rec.state, DeliveryState.TERMINAL)
        self.assertEqual(rec.outcome, DeliveryOutcome.POSTED)

    def test_retryable_terminal_reclaim(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        reg.complete_delivery(self.video, DeliveryOutcome.FAILED_SAFE)
        ok2, rec2, r2 = reg.claim_delivery(self.video, "P", 2, "WATCHDOG_EVENT")
        self.assertTrue(ok2)
        self.assertEqual(r2, "reclaimed")
        self.assertEqual(rec2.state, DeliveryState.CLAIMED)

    def test_idempotency_key_channel_video(self):
        reg = self._registry()
        ok1, rec1, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH",
                                          channel_id="UC123", youtube_video_id="abc123")
        self.assertTrue(ok1)
        ok2, rec2, r2 = reg.claim_delivery(self.video, "P", 1, "WATCHDOG_EVENT",
                                           channel_id="UC123", youtube_video_id="abc123")
        self.assertFalse(ok2)
        self.assertEqual(rec1.delivery_id, rec2.delivery_id)
        self.assertIn("UC123", rec1.delivery_id)
        self.assertIn("abc123", rec1.delivery_id)

    def test_mark_waiting_profile_then_reclaim(self):
        reg = self._registry()
        rec = reg.mark_waiting_profile(self.video, "P", channel_id="UC1", youtube_video_id="v1")
        self.assertEqual(rec.state, DeliveryState.WAITING_PROFILE)
        ok, rec2, r2 = reg.claim_delivery(self.video, "P", 3, "WATCHDOG_STARTUP",
                                          channel_id="UC1", youtube_video_id="v1")
        self.assertTrue(ok)
        self.assertEqual(rec2.state, DeliveryState.CLAIMED)

    def test_path_reuse_different_file_after_terminal(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        self.assertTrue(ok)
        reg.complete_delivery(self.video, DeliveryOutcome.POST_UNCERTAIN, post_dispatched=True)
        # same path now holds a different file -> should become a NEW delivery
        os.utime(self.video, (time.time() + 2, time.time() + 2))
        original_id = rec.delivery_id
        ok2, rec2, r2 = reg.claim_delivery(self.video, "P", 2, "WATCHDOG_EVENT")
        self.assertTrue(ok2)
        self.assertNotEqual(original_id, rec2.delivery_id)

    def test_ledger_persists_and_restores(self):
        ledger = self.root / "delivery_ledger.json"
        reg = DeliveryRegistry(ledger_path=ledger)
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH",
                                        channel_id="UC1", youtube_video_id="v99")
        self.assertTrue(ok)
        reg.complete_delivery(self.video, DeliveryOutcome.POSTED, post_dispatched=True)
        self.assertTrue(ledger.exists())

        reg2 = DeliveryRegistry(ledger_path=ledger)
        rec2 = reg2.get_delivery(self.video)
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2.state, DeliveryState.TERMINAL)
        self.assertEqual(rec2.outcome, DeliveryOutcome.POSTED)
        self.assertTrue(rec2.post_dispatched)
        # tombstone survives restart -> no re-enqueue
        ok3, _, r3 = reg2.claim_delivery(self.video, "P", 2, "WATCHDOG_STARTUP")
        self.assertFalse(ok3)
        self.assertEqual(r3, "tombstone")

    def test_ledger_backup_recovery(self):
        ledger = self.root / "delivery_ledger.json"
        reg = DeliveryRegistry(ledger_path=ledger)
        reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        reg.complete_delivery(self.video, DeliveryOutcome.POSTED, post_dispatched=True)
        self.assertTrue(ledger.exists())

        # corrupt the primary ledger; loader must fall back to the last-good .bak
        ledger.write_text("{broken json", encoding="utf-8")
        reg2 = DeliveryRegistry(ledger_path=ledger)
        rec = reg2.get_delivery(self.video)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.profile_name, "P")
        self.assertEqual(rec.canonical_path, canonical_path(self.video))
        self.assertIn(rec.state, (DeliveryState.CLAIMED, DeliveryState.TERMINAL))

    def test_transition_validation(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        # invalid: CLAIMED -> PROCESSING is not allowed (must go ENQUEUED)
        self.assertFalse(reg.transition_delivery(self.video, DeliveryState.PROCESSING))
        self.assertTrue(reg.transition_delivery(self.video, DeliveryState.ENQUEUED))
        self.assertTrue(reg.transition_delivery(self.video, DeliveryState.PROCESSING))
        self.assertTrue(reg.transition_delivery(self.video, DeliveryState.POST_DISPATCHED))
        self.assertTrue(reg.complete_delivery(self.video, DeliveryOutcome.POSTED, post_dispatched=True))

    def test_recover_does_not_touch_post_dispatched(self):
        reg = self._registry()
        ok, rec, _ = reg.claim_delivery(self.video, "P", 1, "FAST_PATH")
        reg.transition_delivery(self.video, DeliveryState.ENQUEUED)
        reg.transition_delivery(self.video, DeliveryState.PROCESSING)
        reg.transition_delivery(self.video, DeliveryState.POST_DISPATCHED)
        # never recovered even with stale generation
        recovered = reg.recover_stale_claims(ttl_seconds=0, profile_generations={"P": 99})
        self.assertEqual(recovered, 0)
        rec = reg.get_delivery(self.video)
        self.assertEqual(rec.state, DeliveryState.POST_DISPATCHED)

    def test_canonical_normalization(self):
        p1 = str(self.video)
        p2 = str(self.video).upper()
        self.assertEqual(canonical_path(p1), canonical_path(p2))


class TestFastPathCoordinatorIntegration(unittest.TestCase):
    """Integration tests exercising the real coordinator (main.enqueue_video) with the
    global delivery registry and the real ProfileLifecycle - i.e. the exact wiring used
    by YouTube Fast Path, the shared watchdog and the startup reconciliation scan."""

    def setUp(self):
        import watchdog_service as ws
        with ws._DELIVERY_REGISTRY_LOCK:
            ws._GLOBAL_DELIVERY_REGISTRY = None
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ws.configure_delivery_registry(self.root / "ledger.json")
        self.profile = "FAST_PATH_TEST_PROFILE"
        import main
        self.main = main
        self.queue = None
        main.profiles[self.profile] = {
            'running': False,
            'queue': self.queue,
            'config': {},
        }
        lc = get_lifecycle(self.profile)
        lc.begin()  # gen=1, uncancelled
        self.generation = lc.generation

    def tearDown(self):
        import main
        main.profiles.pop(self.profile, None)
        try:
            remove_lifecycle(self.profile)
        except Exception:
            pass
        import watchdog_service as ws
        with ws._DELIVERY_REGISTRY_LOCK:
            reg = ws._GLOBAL_DELIVERY_REGISTRY
            ws._GLOBAL_DELIVERY_REGISTRY = None
        if reg is not None and hasattr(reg, "flush"):
            reg.flush()
        self.tmp.cleanup()

    def _start_profile(self, gen=None):
        import queue as q
        self.queue = q.Queue()
        self.main.profiles[self.profile]['queue'] = self.queue
        self.main.profiles[self.profile]['running'] = True
        if gen is not None:
            lc = get_lifecycle(self.profile)
            if lc.generation != gen:
                lc.begin() if lc.generation < gen else None
        return self.queue

    def test_enqueue_places_tagged_item_and_transitions_state(self):
        self._start_profile()
        video = self.root / "tagged.mp4"
        video.write_bytes(b"data")
        ok, reason = self.main.enqueue_video(
            self.profile, str(video), source="FAST_PATH",
            channel_id="UC_X", youtube_video_id="vid_1", title="t",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "enqueued")
        item = self.queue.get_nowait()
        from watchdog_service import QueueItem as QI
        self.assertIsInstance(item, QI)
        self.assertEqual(item.lifecycle_generation, get_lifecycle(self.profile).generation)
        self.assertEqual(item.source, "FAST_PATH")
        rec = get_delivery_registry().get_delivery(video)
        self.assertEqual(rec.state, DeliveryState.ENQUEUED)
        self.assertTrue(rec.post_dispatched is not True)
        # second producer is rejected (at-most-once)
        ok2, reason2 = self.main.enqueue_video(
            self.profile, str(video), source="WATCHDOG_EVENT",
            channel_id="UC_X", youtube_video_id="vid_1",
        )
        self.assertFalse(ok2)
        self.assertIn(reason2, ("already_in_progress", "already_claimed"))
        self.assertTrue(self.queue.empty())

    def test_waiting_profile_deletes_file_and_skips_recovery(self):
        video = self.root / "waiting.mp4"
        video.write_bytes(b"data")
        ok, reason = self.main.enqueue_video(self.profile, str(video), source="FAST_PATH")
        self.assertFalse(ok)
        self.assertEqual(reason, "waiting_profile")
        self.assertFalse(video.exists())
        self.assertIsNone(get_delivery_registry().get_delivery(video))
        # Even if an old WAITING_PROFILE record exists on disk, startup scan skips it by default
        stale = self.root / "stale_wait.mp4"
        stale.write_bytes(b"stale")
        old_ts = time.time() - 3600
        os.utime(stale, (old_ts, old_ts))
        get_delivery_registry().mark_waiting_profile(str(stale), self.profile, source="FAST_PATH")
        self._start_profile()
        self.main.profiles[self.profile]["watch_started_at"] = time.time()
        adopted = self.main._reconcile_startup_folder(
            self.profile, str(self.root), get_lifecycle(self.profile).generation
        )
        self.assertEqual(adopted, 0)
        self.assertTrue(self.queue.empty())

    def test_profile_missing_deletes_file_without_waiting(self):
        video = self.root / "orphan.mp4"
        video.write_bytes(b"data")
        ok, reason = self.main.enqueue_video("GHOST_PROFILE", str(video), source="FAST_PATH")
        self.assertFalse(ok)
        self.assertEqual(reason, "profile_missing")
        self.assertFalse(video.exists())
        self.assertIsNone(get_delivery_registry().get_delivery(video))

    def test_complete_delivery_maps_post_uncertain_tombstone(self):
        self._start_profile()
        video = self.root / "uncertain.mp4"
        video.write_bytes(b"data")
        ok, _ = self.main.enqueue_video(self.profile, str(video), source="FAST_PATH")
        self.assertTrue(ok)
        result = SimpleNamespace(outcome="post_uncertain", post_dispatched=True, message="timeout")
        self.main._complete_delivery_from_upload(str(video), result, None, True)
        rec = get_delivery_registry().get_delivery(video)
        self.assertEqual(rec.state, DeliveryState.TERMINAL)
        self.assertEqual(rec.outcome, DeliveryOutcome.POST_UNCERTAIN)
        self.assertTrue(rec.post_dispatched)
        # not auto-retried even if the file reappears
        ok2, _ = self.main.enqueue_video(self.profile, str(video), source="WATCHDOG_EVENT")
        self.assertFalse(ok2)

    def test_complete_delivery_maps_prepared_retryable(self):
        self._start_profile()
        video = self.root / "prepared.mp4"
        video.write_bytes(b"data")
        ok, _ = self.main.enqueue_video(self.profile, str(video), source="FAST_PATH")
        self.assertTrue(ok)
        result = SimpleNamespace(outcome="prepared", post_dispatched=False, message="dry-run ok")
        self.main._complete_delivery_from_upload(str(video), result, None, True)
        rec = get_delivery_registry().get_delivery(video)
        self.assertEqual(rec.outcome, DeliveryOutcome.PREPARED)
        self.assertFalse(rec.post_dispatched)

    def test_complete_delivery_maps_failed_safe_on_exception(self):
        self._start_profile()
        video = self.root / "failed.mp4"
        video.write_bytes(b"data")
        ok, _ = self.main.enqueue_video(self.profile, str(video), source="FAST_PATH")
        self.assertTrue(ok)
        self.main._complete_delivery_from_upload(str(video), None, "boom", False)
        rec = get_delivery_registry().get_delivery(video)
        self.assertEqual(rec.outcome, DeliveryOutcome.FAILED_SAFE)
        self.assertIn("boom", rec.error_detail)

    def test_reconcile_adopts_only_known_origin(self):
        self._start_profile()
        known = self.root / "known.mp4"
        unknown = self.root / "manual.mp4"
        known.write_bytes(b"k")
        unknown.write_bytes(b"m")
        original_lookup = self.main.lookup_download
        self.main.lookup_download = lambda path, allow_basename_fallback=False: {
            "channel_id": "UC_K",
            "video_id": "vid_k",
            "title": "known",
        } if str(path) == str(known) else None
        try:
            adopted = self.main._reconcile_startup_folder(
                self.profile, str(self.root), get_lifecycle(self.profile).generation
            )
        finally:
            self.main.lookup_download = original_lookup
        self.assertEqual(adopted, 1)
        self.assertEqual(get_delivery_registry().get_delivery(known).state, DeliveryState.ENQUEUED)
        self.assertIsNone(get_delivery_registry().get_delivery(unknown))
        enqueued = [item.path for item in list(self.queue.queue)]
        self.assertIn(str(known), enqueued)
        self.assertNotIn(str(unknown), enqueued)

    def test_consumer_skips_stale_generation_item(self):
        import queue as q
        self.queue = q.Queue()
        self.main.profiles[self.profile]['queue'] = self.queue
        self.main.profiles[self.profile]['running'] = True
        lc = get_lifecycle(self.profile)
        lc.begin()  # gen=2
        current_gen = lc.generation
        video = self.root / "stale.mp4"
        video.write_bytes(b"data")
        ok, _ = self.main.enqueue_video(self.profile, str(video), source="FAST_PATH")
        self.assertTrue(ok)
        stale_item = self.queue.get()
        # profile restarts -> generation bumps, the queued item is now stale
        lc.begin()  # gen=3
        self.queue.put(stale_item)
        thread = threading.Thread(target=self.main.process_video_queue_thread, args=(self.profile,), daemon=True)
        thread.start()
        deadline = time.time() + 5
        released = False
        while time.time() < deadline:
            rec = get_delivery_registry().get_delivery(video)
            if rec is not None and rec.state == DeliveryState.DISCOVERED:
                released = True
                break
            time.sleep(0.05)
        self.main.profiles[self.profile]['running'] = False
        thread.join(timeout=5)
        self.assertTrue(released, "stale item must be released for re-claim")
        self.assertEqual(stale_item.lifecycle_generation, current_gen)
        self.assertGreater(get_lifecycle(self.profile).generation, current_gen)


class TestStartupReconcileCutoff(unittest.TestCase):
    """Startup scan must not adopt files that pre-date watching, and never trusts the
    download-index basename fallback. Only genuinely-new files or a matching
    WAITING_PROFILE record for the same profile may be adopted."""

    def setUp(self):
        import watchdog_service as ws
        with ws._DELIVERY_REGISTRY_LOCK:
            ws._GLOBAL_DELIVERY_REGISTRY = None
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ws.configure_delivery_registry(self.root / "ledger.json")
        self.profile = "STARTUP_TEST_PROFILE"
        import main
        self.main = main
        self.queue = None
        main.profiles[self.profile] = {
            'running': False,
            'queue': self.queue,
            'config': {},
        }
        from browser_lifecycle import get_lifecycle, remove_lifecycle
        lc = get_lifecycle(self.profile)
        lc.begin()
        self.generation = lc.generation

    def tearDown(self):
        import main
        main.profiles.pop(self.profile, None)
        try:
            from browser_lifecycle import remove_lifecycle
            remove_lifecycle(self.profile)
        except Exception:
            pass
        import watchdog_service as ws
        with ws._DELIVERY_REGISTRY_LOCK:
            reg = ws._GLOBAL_DELIVERY_REGISTRY
            ws._GLOBAL_DELIVERY_REGISTRY = None
        if reg is not None and hasattr(reg, "flush"):
            reg.flush()
        self.tmp.cleanup()

    def _start(self, watch_started_at):
        import queue as q
        self.queue = q.Queue()
        self.main.profiles[self.profile]['queue'] = self.queue
        self.main.profiles[self.profile]['running'] = True
        self.main.profiles[self.profile]['watch_started_at'] = watch_started_at
        return self.queue

    def _old_file(self, name):
        p = self.root / name
        p.write_bytes(b"old")
        past = time.time() - 3600
        os.utime(p, (past, past))
        return p

    def test_old_file_without_record_is_skipped_and_no_record_created(self):
        self._start(watch_started_at=time.time())
        old = self._old_file("old.mp4")
        original_lookup = self.main.lookup_download
        self.main.lookup_download = lambda path, allow_basename_fallback=False: None
        try:
            adopted = self.main._reconcile_startup_folder(
                self.profile, str(self.root), get_lifecycle(self.profile).generation
            )
        finally:
            self.main.lookup_download = original_lookup
        self.assertEqual(adopted, 0)
        self.assertTrue(self.queue.empty())
        self.assertIsNone(get_delivery_registry().get_delivery(old))

    def test_old_file_with_metadata_is_still_skipped(self):
        self._start(watch_started_at=time.time())
        old = self._old_file("old_meta.mp4")
        original_lookup = self.main.lookup_download
        self.main.lookup_download = lambda path, allow_basename_fallback=False: {
            "channel_id": "UC_X", "video_id": "vid_old", "title": "old",
        } if str(path) == str(old) else None
        try:
            adopted = self.main._reconcile_startup_folder(
                self.profile, str(self.root), get_lifecycle(self.profile).generation
            )
        finally:
            self.main.lookup_download = original_lookup
        self.assertEqual(adopted, 0)
        self.assertTrue(self.queue.empty())

    def test_new_file_with_metadata_is_enqueued(self):
        watch_started_at = time.time() - 3600  # profile began watching an hour ago
        self._start(watch_started_at=watch_started_at)
        fresh = self.root / "fresh.mp4"
        fresh.write_bytes(b"new")
        original_lookup = self.main.lookup_download
        self.main.lookup_download = lambda path, allow_basename_fallback=False: {
            "channel_id": "UC_N", "video_id": "vid_new", "title": "fresh",
        } if str(path) == str(fresh) else None
        try:
            adopted = self.main._reconcile_startup_folder(
                self.profile, str(self.root), get_lifecycle(self.profile).generation
            )
        finally:
            self.main.lookup_download = original_lookup
        self.assertEqual(adopted, 1)
        rec = get_delivery_registry().get_delivery(fresh)
        self.assertEqual(rec.state, DeliveryState.ENQUEUED)
        self.assertFalse(self.queue.empty())

    def test_waiting_profile_record_is_not_recovered_by_default(self):
        self._start(watch_started_at=time.time())
        waiting = self._old_file("waiting.mp4")
        get_delivery_registry().mark_waiting_profile(str(waiting), self.profile, source="FAST_PATH")
        adopted = self.main._reconcile_startup_folder(
            self.profile, str(self.root), get_lifecycle(self.profile).generation
        )
        self.assertEqual(adopted, 0)
        self.assertTrue(self.queue.empty())

    def test_waiting_profile_for_other_profile_is_not_recovered(self):
        self._start(watch_started_at=time.time())
        waiting = self._old_file("foreign.mp4")
        get_delivery_registry().mark_waiting_profile(str(waiting), "OTHER_PROFILE", source="FAST_PATH")
        adopted = self.main._reconcile_startup_folder(
            self.profile, str(self.root), get_lifecycle(self.profile).generation
        )
        self.assertEqual(adopted, 0)
        self.assertTrue(self.queue.empty())

    def test_tombstones_are_never_readopted(self):
        self._start(watch_started_at=time.time())
        for name, outcome in (("posted.mp4", DeliveryOutcome.POSTED),
                              ("rejected.mp4", DeliveryOutcome.REJECTED),
                              ("uncertain.mp4", DeliveryOutcome.POST_UNCERTAIN)):
            p = self._old_file(name)
            ok, _ = self.main.enqueue_video(self.profile, str(p), source="FAST_PATH")
            self.assertTrue(ok)
            get_delivery_registry().complete_delivery(str(p), outcome, post_dispatched=True)
            self.assertEqual(get_delivery_registry().get_delivery(p).state, DeliveryState.TERMINAL)
        # Drain the enqueue artifacts: the queue items were never consumed by a worker.
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
        adopted = self.main._reconcile_startup_folder(
            self.profile, str(self.root), get_lifecycle(self.profile).generation
        )
        self.assertEqual(adopted, 0)
        self.assertTrue(self.queue.empty())

    def test_basename_collision_is_not_resolved_in_strict_mode(self):
        import youtube_monitor.activity as activity
        old_index = activity.DOWNLOAD_INDEX_JSON
        try:
            activity.DOWNLOAD_INDEX_JSON = self.root / "download_index.json"
            real = self.root / "proj_a" / "clip.mp4"
            real.parent.mkdir(parents=True, exist_ok=True)
            activity.remember_download(str(real), "vid_real", title="real", profile="A")
            decoy = self.root / "proj_b" / "clip.mp4"
            decoy.parent.mkdir(parents=True, exist_ok=True)
            activity.remember_download(str(decoy), "vid_decoy", title="decoy", profile="B")
            imposter = self.root / "proj_c" / "clip.mp4"
            imposter.parent.mkdir(parents=True, exist_ok=True)
            # Legacy loose lookup wrongly resolves another profile's file by basename.
            loose = activity.lookup_download(str(imposter))
            self.assertTrue(loose, "legacy basename fallback resolves an unrelated file")
            # Strict lookup must never resolve a path that was not stored exactly.
            strict = activity.lookup_download(str(imposter), allow_basename_fallback=False)
            self.assertEqual(strict, {})
        finally:
            activity.DOWNLOAD_INDEX_JSON = old_index


class TestAccountBlockStopsQueue(unittest.TestCase):
    """When TikTok explicitly reports an account-level posting block, the current video is
    REJECTED and the queue is halted: no further Post dispatch, remaining files kept and
    released to a recoverable state. Generic per-video rejections must NOT stop the queue."""

    def setUp(self):
        import watchdog_service as ws
        with ws._DELIVERY_REGISTRY_LOCK:
            ws._GLOBAL_DELIVERY_REGISTRY = None
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ws.configure_delivery_registry(self.root / "ledger.json")
        self.profile = "ACCOUNT_BLOCK_TEST_PROFILE"
        import main
        self.main = main
        import queue as q
        self.queue = q.Queue()
        main.profiles[self.profile] = {
            'running': True,
            'queue': self.queue,
            'config': {},
            'uploads_today_count': 0,
        }
        from browser_lifecycle import get_lifecycle, remove_lifecycle
        lc = get_lifecycle(self.profile)
        lc.begin()
        self.generation = lc.generation
        # stop_profile() is license-gated in production; bypass the gate for the queue test.
        self._license_required = main.LICENSE_REQUIRED
        main.LICENSE_REQUIRED = False

    def tearDown(self):
        import main
        main.LICENSE_REQUIRED = self._license_required
        main.profiles.pop(self.profile, None)
        try:
            from browser_lifecycle import remove_lifecycle
            remove_lifecycle(self.profile)
        except Exception:
            pass
        import watchdog_service as ws
        with ws._DELIVERY_REGISTRY_LOCK:
            reg = ws._GLOBAL_DELIVERY_REGISTRY
            ws._GLOBAL_DELIVERY_REGISTRY = None
        if reg is not None and hasattr(reg, "flush"):
            reg.flush()
        self.tmp.cleanup()

    def _enqueue(self, name):
        p = self.root / name
        p.write_bytes(b"data")
        ok, reason = self.main.enqueue_video(self.profile, str(p), source="FAST_PATH")
        self.assertTrue(ok, reason)
        return p

    def _run_worker_until_stopped(self):
        thread = threading.Thread(target=self.main.process_video_queue_thread, args=(self.profile,), daemon=True)
        thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            if not self.main.profiles[self.profile].get('running', False):
                break
            time.sleep(0.05)
        thread.join(timeout=5)
        return thread

    def test_account_blocked_stops_queue_and_keeps_remaining_files(self):
        v1 = self._enqueue("one.mp4")
        v2 = self._enqueue("two.mp4")
        calls = []
        original_upload = self.main.upload_video
        original_complete = self.main._complete_delivery_from_upload

        def fake_upload(profile_name, video_path):
            calls.append(str(video_path))
            result = SimpleNamespace(
                outcome="rejected",
                post_dispatched=False,
                message=("TikTok rejected the post: Due to multiple Community Guideline "
                         "violations, you're temporarily prevented from posting."),
                details={"rejection_scope": "account_posting_blocked", "http_status": 200},
            )
            original_complete(str(video_path), result, result.message, False)
            return "account_blocked"

        self.main.upload_video = fake_upload
        try:
            thread = self._run_worker_until_stopped()
        finally:
            self.main.upload_video = original_upload
        self.assertFalse(self.main.profiles[self.profile].get('running', False))
        # Exactly one upload attempt: the account block halts the queue immediately.
        self.assertEqual(calls, [str(v1)])
        # Current video is a REJECTED tombstone.
        rec1 = get_delivery_registry().get_delivery(v1)
        self.assertEqual(rec1.state, DeliveryState.TERMINAL)
        self.assertEqual(rec1.outcome, DeliveryOutcome.REJECTED)
        # Remaining video was released to a recoverable state and its file kept.
        rec2 = get_delivery_registry().get_delivery(v2)
        self.assertEqual(rec2.state, DeliveryState.DISCOVERED)
        self.assertTrue(v1.exists())
        self.assertTrue(v2.exists())
        self.assertEqual(self.main.profiles[self.profile]['uploads_today_count'], 0)

    def test_generic_rejection_does_not_stop_the_queue(self):
        v1 = self._enqueue("gen_one.mp4")
        v2 = self._enqueue("gen_two.mp4")
        calls = []
        original_upload = self.main.upload_video
        original_complete = self.main._complete_delivery_from_upload
        original_set_profile_ui = self.main._set_profile_ui

        def fake_upload(profile_name, video_path):
            calls.append(str(video_path))
            result = SimpleNamespace(
                outcome="rejected",
                post_dispatched=False,
                message="TikTok rejected the post: Something went wrong",
                details={"rejection_scope": "video_rejected"},
            )
            original_complete(str(video_path), result, result.message, False)
            return False

        self.main.upload_video = fake_upload
        # This queue regression runs without Tk's event loop; UI refresh is not part
        # of the delivery contract and can otherwise block the worker thread.
        self.main._set_profile_ui = lambda *_args, **_kwargs: None
        try:
            thread = threading.Thread(target=self.main.process_video_queue_thread, args=(self.profile,), daemon=True)
            thread.start()
            deadline = time.time() + 5
            while time.time() < deadline:
                if set(calls) == {str(v1), str(v2)}:
                    break
                time.sleep(0.05)
            self.main.profiles[self.profile]['running'] = False
            thread.join(timeout=5)
        finally:
            self.main.upload_video = original_upload
            self.main._set_profile_ui = original_set_profile_ui
        # Both videos were attempted: a generic rejection does not halt the queue.
        self.assertEqual(set(calls), {str(v1), str(v2)})
        self.assertTrue(v1.exists())
        self.assertTrue(v2.exists())


class TestAsyncZeroFileIdentityTombstone(unittest.TestCase):
    """Regression test for real (0, 0) == (0, 0) false tombstone under FASTDL_ASYNC_SAVE=1."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        from watchdog_service import DeliveryRegistry
        self.reg = DeliveryRegistry(self.root / "ledger.json")

    def tearDown(self):
        if hasattr(self.reg, "flush"):
            self.reg.flush()
        self.tmp.cleanup()

    def test_new_youtube_video_with_same_title_not_blocked_by_zero_size_tombstone(self):
        p = self.root / "same_title.mp4"  # intentionally absent -> _file_identity returns (0, 0)

        # 1. Old video qNoR4CoBDBg claimed & posted while async save had not flushed yet (0, 0).
        ok1, rec1, r1 = self.reg.claim_delivery(
            p, "RT 1", 1, "FAST_PATH",
            channel_id="UC_CH", youtube_video_id="qNoR4CoBDBg",
        )
        self.assertTrue(ok1, r1)
        self.assertEqual((rec1.file_size, rec1.file_mtime_ns), (0, 0))
        self.reg.complete_delivery(p, DeliveryOutcome.POSTED, post_dispatched=True)

        # 2. Exact same video qNoR4CoBDBg MUST still be blocked as tombstone.
        ok_dup, _, r_dup = self.reg.claim_delivery(
            p, "RT 1", 1, "FAST_PATH",
            channel_id="UC_CH", youtube_video_id="qNoR4CoBDBg",
        )
        self.assertFalse(ok_dup)
        self.assertEqual(r_dup, "tombstone")

        # 3. Brand-new video AvB8odtBJMU reusing the same filename while not yet on disk (0, 0)
        # MUST NOT be blocked by qNoR4CoBDBg's (0, 0) tombstone.
        ok_disc, _, r_disc = self.reg.discover_delivery(
            p, "RT 1", 1, "FAST_PATH",
            channel_id="UC_CH", youtube_video_id="AvB8odtBJMU",
        )
        self.assertTrue(ok_disc, r_disc)
        ok_new, rec_new, r_new = self.reg.claim_delivery(
            p, "RT 1", 1, "FAST_PATH",
            channel_id="UC_CH", youtube_video_id="AvB8odtBJMU",
        )
        self.assertTrue(ok_new, r_new)
        self.assertEqual(rec_new.youtube_video_id, "AvB8odtBJMU")

    def test_real_file_identity_still_blocks_tombstone_duplicate(self):
        p = self.root / "real_file.mp4"
        p.write_bytes(b"1234567890")

        ok1, _, _ = self.reg.claim_delivery(p, "RT 1", 1, "WATCHDOG_EVENT")
        self.assertTrue(ok1)
        self.reg.complete_delivery(p, DeliveryOutcome.POSTED, post_dispatched=True)

        # Same real file (size > 0, mtime_ns > 0) with different/backfilled video ID stays blocked.
        ok2, rec2, r2 = self.reg.claim_delivery(
            p, "RT 1", 1, "FAST_PATH",
            channel_id="UC_CH", youtube_video_id="VID_BACKFILL",
        )
        self.assertFalse(ok2)
        self.assertEqual(r2, "tombstone")
        self.assertEqual(rec2.youtube_video_id, "VID_BACKFILL")

        # Same path overwritten with genuinely different YouTube video ID must NOT be blocked.
        ok3, rec3, r3 = self.reg.claim_delivery(
            p, "RT 1", 1, "FAST_PATH",
            channel_id="UC_CH", youtube_video_id="VID_OTHER",
        )
        self.assertTrue(ok3, r3)
        self.assertEqual(rec3.youtube_video_id, "VID_OTHER")


if __name__ == "__main__":
    unittest.main()
