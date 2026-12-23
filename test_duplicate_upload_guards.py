import datetime
import time
from types import SimpleNamespace
from unittest.mock import patch

import main
from browser_patchright_glue import SessionSetupError
from schedule_manager import ScheduleManager
from tiktok_direct_uploader import UploadResult
from watchdog_service import DeliveryOutcome, DeliveryRegistry, DeliveryState


def test_renew_task_lease_prevents_steal_and_guards_stale_worker(tmp_path):
    """Lease heartbeat keeps UPLOADING task owned past initial lease; stale worker cannot update."""
    db_file = tmp_path / "sched.db"
    mgr = ScheduleManager(storage_file=db_file)

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")

    due_dt = (datetime.datetime.now() - datetime.timedelta(seconds=5)).isoformat()
    created = mgr.add_tasks([{
        "profile_name": "p1",
        "video_path": str(video),
        "title": "Clip 1",
        "scheduled_time": due_dt,
        "execution_mode": "LOCAL_QUEUE",
        "status": "PENDING",
    }])
    task_id = created[0]["id"]

    # Worker 1 claims with short 35s lease
    claimed_w1 = mgr.claim_due_tasks(worker_id="worker_1", lease_seconds=35)
    assert [t["id"] for t in claimed_w1] == [task_id]

    # Renew lease for worker_1 with longer lease (600s) -> extends lease_until and increments version
    assert mgr.renew_task_lease(task_id, "worker_1", lease_seconds=600) is True
    assert mgr.renew_task_lease(task_id, "wrong_worker", lease_seconds=600) is False

    # Worker 2 scans immediately -> task cannot be stolen because lease is renewed
    assert mgr.claim_due_tasks(worker_id="worker_2", lease_seconds=600) == []

    # Simulate another worker taking ownership after expiry
    assert mgr.update_task(task_id, {"claim_worker_id": "worker_2"}) is True
    # Stale worker_1 cannot mark SUCCESS or renew
    assert mgr.update_task(task_id, {"status": "SUCCESS"}, expected_claim_worker_id="worker_1") is False
    assert mgr.renew_task_lease(task_id, "worker_1", lease_seconds=600) is False
    # Owner worker_2 can update
    assert mgr.update_task(task_id, {"status": "SUCCESS"}, expected_claim_worker_id="worker_2") is True


def test_execute_schedule_task_does_not_retry_after_post_dispatched(tmp_path, monkeypatch):
    """_execute_schedule_task_upload MUST NOT retry if post_dispatched=True or outcome!='failed'."""
    db_file = tmp_path / "sched_retry.db"
    mgr = ScheduleManager(storage_file=db_file)
    video = tmp_path / "clip_retry.mp4"
    video.write_bytes(b"video")

    due_dt = (datetime.datetime.now() - datetime.timedelta(seconds=5)).isoformat()
    created = mgr.add_tasks([{
        "profile_name": "p1",
        "video_path": str(video),
        "title": "Clip Retry",
        "scheduled_time": due_dt,
        "execution_mode": "LOCAL_QUEUE",
        "status": "PENDING",
    }])
    claimed = mgr.claim_due_tasks(worker_id="worker_retry", lease_seconds=600)
    assert len(claimed) == 1
    task = claimed[0]

    calls = []

    def fake_direct_upload(**kwargs):
        calls.append(kwargs)
        return UploadResult(
            outcome="rejected",
            message="Publish response timeout after POST",
            post_dispatched=True,
        )

    monkeypatch.setattr(main, "global_schedule_manager", mgr)
    monkeypatch.setattr(main, "run_direct_upload", fake_direct_upload)
    monkeypatch.setitem(main.profiles, "p1", {"config": {}})
    monkeypatch.setattr(main, "update_status", lambda *_a, **_kw: None)

    ok, msg = main._execute_schedule_task_upload(task)
    assert ok is False
    assert "[post_uncertain]" in msg
    assert len(calls) == 1  # No 2nd upload call!

    updated = mgr.get_task_by_id(task["id"])
    assert updated["status"] == "FAILED"
    assert int(updated.get("retry_count") or 0) == 0


def test_upload_video_auto_mode_never_falls_back_to_browser_after_post_dispatched(tmp_path, monkeypatch):
    """In upload_mode='auto', if API result has post_dispatched=True, Browser fallback MUST NOT run."""
    reg = DeliveryRegistry(ledger_path=tmp_path / "ledger.json")
    video = tmp_path / "auto_mode.mp4"
    video.write_bytes(b"video")

    reg.claim_delivery(str(video), "p1", generation=1, source="FAST_PATH")
    reg.transition_delivery(str(video), DeliveryState.ENQUEUED)
    reg.transition_delivery(str(video), DeliveryState.PROCESSING)

    api_calls = []
    browser_calls = []

    def fake_direct_upload(**kwargs):
        api_calls.append(kwargs)
        return UploadResult(
            outcome="rejected",
            message="HTTP timeout after publish POST",
            post_dispatched=True,
        )

    def fake_browser_upload(*args, **kwargs):
        browser_calls.append(args)
        return UploadResult(outcome="posted", message="browser posted", post_dispatched=True)

    lc_mock = SimpleNamespace(
        is_cancelled=False,
        cancellation_event=SimpleNamespace(is_set=lambda: False),
        detach_automation=lambda: None,
    )
    monkeypatch.setattr(main, "get_delivery_registry", lambda: reg)
    monkeypatch.setattr(main, "get_lifecycle", lambda _p: lc_mock)
    monkeypatch.setattr(main, "run_direct_upload", fake_direct_upload)
    monkeypatch.setattr(main.browser_glue, "run_upload", fake_browser_upload)
    monkeypatch.setattr(main, "ensure_driver", lambda _p: SimpleNamespace())
    monkeypatch.setattr(main, "update_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(main, "_set_profile_ui", lambda *_a, **_kw: None)
    monkeypatch.setattr(main, "_append_failed_upload_log", lambda *_a, **_kw: None)
    monkeypatch.setitem(main.profiles, "p1", {"running": True, "config": {"upload_mode": "auto"}, "driver": None})

    res = main.upload_video("p1", str(video))
    assert res is False
    assert len(api_calls) == 1
    assert len(browser_calls) == 0


def test_upload_video_auto_mode_never_falls_back_to_browser_before_post(tmp_path, monkeypatch):
    """In upload_mode='auto', even pre-post API errors MUST NOT fall back to Browser."""
    reg = DeliveryRegistry(ledger_path=tmp_path / "ledger_no_fb.json")
    video = tmp_path / "auto_no_fb.mp4"
    video.write_bytes(b"video")

    reg.claim_delivery(str(video), "p1", generation=1, source="FAST_PATH")
    reg.transition_delivery(str(video), DeliveryState.ENQUEUED)
    reg.transition_delivery(str(video), DeliveryState.PROCESSING)

    api_calls = []
    browser_calls = []

    def fake_direct_upload(**kwargs):
        api_calls.append(kwargs)
        return UploadResult(
            outcome="failed",
            message="Proxy upload timeout",
            post_dispatched=False,
        )

    def fake_browser_upload(*args, **kwargs):
        browser_calls.append(args)
        return UploadResult(outcome="posted", message="browser posted", post_dispatched=True)

    lc_mock = SimpleNamespace(
        is_cancelled=False,
        cancellation_event=SimpleNamespace(is_set=lambda: False),
        detach_automation=lambda: None,
    )
    monkeypatch.setattr(main, "get_delivery_registry", lambda: reg)
    monkeypatch.setattr(main, "get_lifecycle", lambda _p: lc_mock)
    monkeypatch.setattr(main, "run_direct_upload", fake_direct_upload)
    monkeypatch.setattr(main.browser_glue, "run_upload", fake_browser_upload)
    monkeypatch.setattr(main, "ensure_driver", lambda _p: SimpleNamespace())
    monkeypatch.setattr(main, "update_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(main, "_set_profile_ui", lambda *_a, **_kw: None)
    monkeypatch.setattr(main, "_append_failed_upload_log", lambda *_a, **_kw: None)
    monkeypatch.setitem(main.profiles, "p1", {"running": True, "config": {"upload_mode": "auto"}, "driver": None})

    res = main.upload_video("p1", str(video))
    assert res is False
    assert len(api_calls) == 1
    assert len(browser_calls) == 0


def test_complete_delivery_marks_browser_timeout_as_post_uncertain_tombstone(tmp_path, monkeypatch):
    """Browser SessionSetupError after upload_invoked produces last_error='post_uncertain: ...' -> TOMBSTONE."""
    reg = DeliveryRegistry(ledger_path=tmp_path / "ledger_timeout.json")
    video = tmp_path / "browser_timeout.mp4"
    video.write_bytes(b"video")

    reg.claim_delivery(str(video), "p1", generation=1, source="FAST_PATH", channel_id="UC1", youtube_video_id="VID1")
    reg.transition_delivery(str(video), DeliveryState.ENQUEUED)
    reg.transition_delivery(str(video), DeliveryState.PROCESSING)

    ui_updates = []
    lc_mock = SimpleNamespace(
        is_cancelled=False,
        cancellation_event=SimpleNamespace(is_set=lambda: False),
        detach_automation=lambda: None,
    )
    monkeypatch.setattr(main, "get_delivery_registry", lambda: reg)
    monkeypatch.setattr(main, "get_lifecycle", lambda _p: lc_mock)
    monkeypatch.setattr(main, "ensure_driver", lambda _p: SimpleNamespace(cancellation_event=SimpleNamespace(is_set=lambda: False)))
    monkeypatch.setattr(main.browser_glue, "run_upload", lambda *_a, **_kw: (_ for _ in ()).throw(SessionSetupError("Upload timeout 900s")))
    monkeypatch.setattr(main, "update_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(main, "_set_profile_ui", lambda _p, **kw: ui_updates.append(kw))
    monkeypatch.setattr(main, "_append_failed_upload_log", lambda *_a, **_kw: None)
    monkeypatch.setitem(main.profiles, "p1", {"running": True, "config": {"upload_mode": "browser"}, "driver": None})

    ok_res = main.upload_video("p1", str(video))
    assert ok_res is False
    assert any(u.get("upload") == "Chưa xác nhận" for u in ui_updates)

    # upload_video's finally block must have persisted POST_UNCERTAIN tombstone directly!
    rec = reg.get_delivery(str(video))
    assert rec is not None
    assert rec.state == DeliveryState.TERMINAL
    assert rec.outcome == DeliveryOutcome.POST_UNCERTAIN
    assert rec.post_dispatched is True

    # Subsequent claim (even on startup reconcile or new file) must be blocked as tombstone!
    can_claim, _rec2, reason = reg.claim_delivery(
        str(video), "p1", generation=2, source="STARTUP_SCAN", channel_id="UC1", youtube_video_id="VID1"
    )
    assert can_claim is False
    assert reason == "tombstone"


def test_watchdog_race_and_backfill_preserves_youtube_tombstone(tmp_path, monkeypatch):
    """Watchdog beating FAST_PATH preserves (channel_id, youtube_video_id) tombstone across mtime changes."""
    reg = DeliveryRegistry(ledger_path=tmp_path / "ledger_wd.json")
    video = tmp_path / "wd_race.mp4"
    video.write_bytes(b"video")

    # Case 1: Watchdog fires WITHOUT metadata first, FAST_PATH arrives slightly later WITH YouTube IDs.
    ok_wd, rec_wd, _ = reg.claim_delivery(str(video), "p1", generation=1, source="WATCHDOG_EVENT")
    assert ok_wd is True
    assert rec_wd.delivery_id.startswith("file:")

    ok_fp, rec_fp, reason_fp = reg.claim_delivery(
        str(video), "p1", generation=1, source="FAST_PATH", channel_id="UC_CH", youtube_video_id="YT_123"
    )
    assert ok_fp is False
    assert reason_fp == "already_claimed"
    assert rec_fp.delivery_id == "yt:p1:UC_CH:YT_123"
    assert rec_fp.channel_id == "UC_CH"
    assert rec_fp.youtube_video_id == "YT_123"

    # Complete upload as POSTED
    reg.transition_delivery(str(video), DeliveryState.ENQUEUED)
    reg.transition_delivery(str(video), DeliveryState.PROCESSING)
    reg.complete_delivery(str(video), DeliveryOutcome.POSTED, post_dispatched=True)

    # Simulate file re-created with different size/mtime_ns for same YouTube video
    video.write_bytes(b"video_re_downloaded_different_bytes")
    ok_again, _rec_again, reason_again = reg.claim_delivery(
        str(video), "p1", generation=2, source="FAST_PATH", channel_id="UC_CH", youtube_video_id="YT_123"
    )
    assert ok_again is False
    assert reason_again == "tombstone"

    # Case 2: _watchdog_enqueue_callback looks up activity metadata so Watchdog itself claims with yt: ID
    captured = {}

    def fake_enqueue(profile_name, file_path, source="FAST_PATH", channel_id=None, youtube_video_id=None, title=None):
        captured.update({
            "profile_name": profile_name,
            "file_path": file_path,
            "source": source,
            "channel_id": channel_id,
            "youtube_video_id": youtube_video_id,
            "title": title,
        })

    monkeypatch.setattr(main, "lookup_download", lambda _p, allow_basename_fallback=False: {
        "channel_id": "UC_LOOKUP",
        "youtube_video_id": "YT_999",
        "title": "Sample Title",
    })
    monkeypatch.setattr(main, "enqueue_video", fake_enqueue)

    main._watchdog_enqueue_callback("p1", str(video), 1)
    assert captured["source"] == "WATCHDOG_EVENT"
    assert captured["channel_id"] == "UC_LOOKUP"
    assert captured["youtube_video_id"] == "YT_999"
    assert captured["title"] == "Sample Title"
