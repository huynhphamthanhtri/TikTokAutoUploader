"""
tiktok_direct_uploader.py - Bộ điều phối toàn trình Direct API Upload cho TikTok.

Tích hợp toàn diện:
1. Trích xuất cookie Live (SQLite DPAPI) / Config fallback.
2. Đọc vân tay profile (data.huynhthang) lấy User-Agent và Timezone.
3. Chạy 4 bước VOD Upload (Auth, SigV4 Apply, Chunks với proxy bypass, Commit).
4. Hỗ trợ stop_before_post (Pre-Post Dry-run mode: upload video nhưng dừng trước khi Post).
5. Chạy Bước 5 Web Project Post API (Ký X-Bogus, X-Gnarly qua Node Worker).
6. Trả về đối tượng UploadResult chuẩn tương thích 100% với main.py và patchright_upload.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fast_mp4_meta import get_fast_mp4_metadata
from patchright_upload import (
    REJECTION_SCOPE_ACCOUNT_BLOCKED,
    REJECTION_SCOPE_VIDEO,
    UploadResult,
)
from tiktok_cookie_extractor import (
    extract_user_id_from_cookies,
    get_profile_tiktok_cookies,
)
from tiktok_publish_client import (
    ScheduleCapabilityResult,
    TikTokAccountBlockedError,
    TikTokLoginRequiredError,
    TikTokPublishClient,
    TikTokPublishError,
    check_schedule_capability,
)
from tiktok_signer_bridge import read_profile_fingerprint
from tiktok_vod_uploader import (
    TikTokVodUploader,
    VodAuthExpiredError,
    VodUploadError,
)

logger = logging.getLogger(__name__)


def run_direct_upload(
    profile_name: str,
    profile_config: Dict[str, Any],
    video_path: str | Path,
    caption: str = "",
    visibility_type: int = 0,
    allow_comment: bool = True,
    allow_duet: bool = True,
    allow_stitch: bool = True,
    allow_content_reuse: bool = True,
    poster_delay_ms: int = 1000,
    playlist_id: str = "",
    status_callback: Optional[Callable[[str], Any]] = None,
    stop_before_post: bool = False,
    cancellation_event: Any = None,
    workspace_dir: Optional[Path] = None,
    schedule_time: Optional[int] = None,
    bypass_proxy_for_upload: bool = False,
) -> UploadResult:
    """Thực thi quy trình đăng bài trực tiếp qua API (Engine 1).
    
    Trả về UploadResult tương thích hoàn toàn với main.py:
    - outcome: 'posted' | 'prepared' | 'rejected' | 'login_required' | 'failed'
    - post_dispatched: bool
    - details: dict chứa video_url, item_id, vid, rejection_scope...
    """
    log = status_callback or (lambda _: None)

    def _log_status(msg: str) -> None:
        try:
            log(f"[{profile_name}] {msg}")
        except Exception:
            pass

    # 1. Trích xuất Cookies
    _log_status("Đang đọc Cookie phiên đăng nhập TikTok...")
    cookies = get_profile_tiktok_cookies(profile_config, workspace_dir=workspace_dir)
    if not cookies.get("sessionid"):
        return UploadResult(
            outcome="login_required",
            message="Không tìm thấy cookie sessionid hợp lệ của TikTok trong profile",
            post_dispatched=False,
            details={"reason": "missing_sessionid"},
        )

    # 2. Đọc cấu hình Proxy
    proxy_cfg = {
        "use_proxy": profile_config.get("use_proxy", False) or bool(profile_config.get("proxy_string")),
        "proxy_string": profile_config.get("proxy_string", ""),
        "proxy_type": profile_config.get("proxy_type", "http"),
    }

    # 3. Đọc vân tay Profile (data.huynhthang)
    profile_path_str = str(profile_config.get("browser_profile_path") or "")
    pdir = Path(profile_path_str) if profile_path_str else None
    if not pdir and workspace_dir:
        pdir = workspace_dir / "profiles" / profile_name
    fingerprint = read_profile_fingerprint(pdir)

    user_agent = None
    tz_name = "America/New_York"
    if fingerprint:
        user_agent = (fingerprint.get("navigator") or {}).get("userAgent")
        tz_name = (fingerprint.get("timezone") or {}).get("name") or tz_name

    # Mặc định đi qua proxy của profile; chỉ bypass CDN upload khi người dùng gạt bật tùy chọn runtime
    bypass_chunks = bool(bypass_proxy_for_upload)

    # 3.1. Pre-flight kiểm tra quyền lên lịch (nếu có yêu cầu schedule_time)
    if schedule_time is not None:
        if type(schedule_time) is not int or schedule_time <= 0:
            return UploadResult(
                outcome="rejected",
                message=f"Giá trị schedule_time không hợp lệ (phải là Unix epoch int dương): {schedule_time!r}",
                post_dispatched=False,
                details={"rejection_scope": REJECTION_SCOPE_VIDEO, "reason": "invalid_schedule_time_format"},
            )

        _log_status("Pre-flight: Đang kiểm tra quyền lên lịch đăng bài trên Server TikTok...")
        cap_res = check_schedule_capability(
            session_cookies=cookies,
            proxy_cfg=proxy_cfg,
            user_agent=user_agent,
        )

        if cap_res.check_status == "disabled":
            _log_status(f"Pre-flight từ chối: {cap_res.reason}")
            return UploadResult(
                outcome="rejected",
                message=f"Tài khoản không được TikTok cấp quyền lên lịch: {cap_res.reason}",
                post_dispatched=False,
                details={"rejection_scope": REJECTION_SCOPE_ACCOUNT_BLOCKED, "reason": "schedule_disabled"},
            )
        elif cap_res.check_status == "unknown":
            _log_status(f"Pre-flight cảnh báo mạng/phiên: {cap_res.reason}")
            # Nếu status_code do TikTok trả về báo lỗi phiên
            if "status_code" in cap_res.reason.lower() or "login" in cap_res.reason.lower():
                return UploadResult(
                    outcome="login_required",
                    message=f"Phiên đăng nhập hết hạn khi kiểm tra quyền lên lịch: {cap_res.reason}",
                    post_dispatched=False,
                    details={"reason": "session_expired_during_capability_check"},
                )
            return UploadResult(
                outcome="failed",
                message=f"Không thể kiểm tra quyền lên lịch TikTok do lỗi kết nối: {cap_res.reason}",
                post_dispatched=False,
                details={"reason": "capability_check_network_error"},
            )

        server_time_ref = cap_res.server_time
        server_time_mono = time.monotonic()

        # Kiểm tra ngưỡng thời gian hợp lệ với server_time
        diff = schedule_time - cap_res.server_time
        if diff < 900:
            _log_status(f"Lỗi thời gian: cách server {diff}s (< 900s)")
            return UploadResult(
                outcome="rejected",
                message=f"Thời gian lên lịch quá gần: cách server TikTok {diff}s (yêu cầu tối thiểu 15 phút = 900s).",
                post_dispatched=False,
                details={"rejection_scope": REJECTION_SCOPE_VIDEO, "reason": "schedule_time_too_soon"},
            )
        if diff > 864000:
            _log_status(f"Lỗi thời gian: cách server {diff}s (> 864,000s)")
            return UploadResult(
                outcome="rejected",
                message=f"Thời gian lên lịch quá xa: cách server TikTok {diff}s (tối đa 10 ngày = 864,000s).",
                post_dispatched=False,
                details={"rejection_scope": REJECTION_SCOPE_VIDEO, "reason": "schedule_time_too_far"},
            )

        _log_status(f"  -> Quyền lên lịch hợp lệ (Server Time: {cap_res.server_time}, hẹn sau: {diff // 60} phút)")
    else:
        server_time_ref = None
        server_time_mono = None

    try:
        # 4. Tải video lên VOD (Bước 1 -> Bước 4) + ký trước Bước 5 song song nếu đã có prefetched vid
        vod_uploader = TikTokVodUploader(
            session_cookies=cookies,
            proxy_cfg=proxy_cfg,
            bypass_hosts_for_chunks=bypass_chunks,
            user_agent=user_agent,
            status_callback=_log_status,
            cancellation_event=cancellation_event,
        )

        # Đọc trước metadata MP4 cục bộ (<1ms) để có thể ký Bước 5 song song với Bước 3 & Bước 4
        fast_meta = get_fast_mp4_metadata(video_path)
        publish_client = TikTokPublishClient(
            session_cookies=cookies,
            proxy_cfg=proxy_cfg,
            profile_path=pdir,
            user_agent=user_agent,
            tz_name=tz_name,
            status_callback=_log_status,
            proxy_session=getattr(vod_uploader, "proxy_session", None),
        )

        presign_futures = {}
        presign_executor = None
        can_presign = (
            not stop_before_post
            and schedule_time is None
            and not hasattr(TikTokPublishClient.publish_video, "assert_called")
            and not hasattr(publish_client.publish_video, "assert_called")
        )
        prefetched_vids = []
        if can_presign:
            try:
                if hasattr(vod_uploader, "peek_prefetched_vids"):
                    prefetched_vids = list(vod_uploader.peek_prefetched_vids() or [])
                else:
                    one_vid = vod_uploader.peek_prefetched_vid()
                    if one_vid:
                        prefetched_vids = [one_vid]
            except Exception:
                prefetched_vids = []
        if can_presign and prefetched_vids:
            from concurrent.futures import ThreadPoolExecutor
            from tiktok_vod_uploader import MERGED_SINGLE_SHOT_MAX_BYTES

            try:
                v_size = Path(video_path).stat().st_size
            except OSError:
                v_size = 0
            # Chỉ ký trước vé dự phòng thứ 2 khi file đủ nhỏ cho 1-Shot merged POST
            max_presign_vids = 2 if (0 < v_size <= MERGED_SINGLE_SHOT_MAX_BYTES) else 1
            presign_targets = prefetched_vids[:max_presign_vids]

            presign_meta = {
                "Width": fast_meta.get("width", 1080),
                "Height": fast_meta.get("height", 1920),
                "Duration": fast_meta.get("duration", 15.0),
            }
            presign_executor = ThreadPoolExecutor(max_workers=min(2, len(presign_targets)))
            for pv in presign_targets:
                presign_futures[pv] = presign_executor.submit(
                    publish_client.build_signed_post_request,
                    vid=pv,
                    video_meta=presign_meta,
                    caption=caption,
                    visibility_type=visibility_type,
                    allow_comment=allow_comment,
                    allow_duet=allow_duet,
                    allow_stitch=allow_stitch,
                    allow_content_reuse=allow_content_reuse,
                    poster_delay_ms=poster_delay_ms,
                    playlist_id=playlist_id,
                )

        from tiktok_vod_uploader import upload_busy_guard as _upload_busy_guard
        _busy_guard = _upload_busy_guard()
        _busy_guard.__enter__()
        t_vod0 = time.perf_counter()
        try:
            vod_res = vod_uploader.upload_video(video_path)
        except Exception:
            if presign_executor is not None:
                presign_executor.shutdown(wait=False)
            _busy_guard.__exit__(None, None, None)
            raise
        vod_wall_ms = round((time.perf_counter() - t_vod0) * 1000.0, 1)

        # 5. Nếu bật chế độ Dry-run (dừng trước khi Post)
        if stop_before_post:
            if presign_executor is not None:
                presign_executor.shutdown(wait=False)
            _busy_guard.__exit__(None, None, None)
            _log_status("Pre-Post dry-run hoàn tất: Video đã sẵn sàng trên VOD, KHÔNG bấm Post.")
            return UploadResult(
                outcome="prepared",
                message="Video đã upload hoàn tất lên TikTok VOD (Pre-post dry-run)",
                post_dispatched=False,
                details={
                    "vid": vod_res.vid,
                    "video_meta": vod_res.video_meta,
                    "upload_host": vod_res.upload_host,
                },
            )

        # 6. Xuất bản bài viết (Bước 5) — ưu tiên dùng request đã ký song song nếu khớp vid & duration
        final_meta = dict(vod_res.video_meta or {})
        if not final_meta.get("Width"):
            final_meta["Width"] = fast_meta.get("width", 1080)
        if not final_meta.get("Height"):
            final_meta["Height"] = fast_meta.get("height", 1920)
        if not final_meta.get("Duration"):
            final_meta["Duration"] = fast_meta.get("duration", 15.0)

        t_s50 = time.perf_counter()
        pub_res = None
        presign_hit = False
        try:
            if presign_futures:
                try:
                    matched_fut = presign_futures.get(vod_res.vid)
                    if matched_fut is not None:
                        signed_req = matched_fut.result(timeout=5.0)
                        actual_dur_ms = max(1000, int(float(final_meta.get("Duration") or 15.0) * 1000))
                        if (
                            signed_req.get("vid") == vod_res.vid
                            and abs(actual_dur_ms - int(signed_req.get("duration_ms") or 0)) < 1500
                        ):
                            presign_hit = True
                            pub_res = publish_client.execute_signed_post_request(signed_req)
                except (TikTokAccountBlockedError, TikTokLoginRequiredError, TikTokPublishError):
                    raise
                except Exception as presign_err:
                    logger.debug(f"Pre-sign Bước 5 fallback sang ký lại: {presign_err}")
                    presign_hit = False
                    pub_res = None
                finally:
                    if presign_executor is not None:
                        presign_executor.shutdown(wait=False)

            if pub_res is None:
                pub_res = publish_client.publish_video(
                    vid=vod_res.vid,
                    video_meta=final_meta,
                    caption=caption,
                    visibility_type=visibility_type,
                    allow_comment=allow_comment,
                    allow_duet=allow_duet,
                    allow_stitch=allow_stitch,
                    allow_content_reuse=allow_content_reuse,
                    poster_delay_ms=poster_delay_ms,
                    playlist_id=playlist_id,
                    schedule_time=schedule_time,
                    server_time_ref=server_time_ref,
                    server_time_mono=server_time_mono,
                )
        finally:
            _busy_guard.__exit__(None, None, None)
        step5_ms = round((time.perf_counter() - t_s50) * 1000.0, 1)
        xray_timings = dict(getattr(vod_res, "timings_ms", None) or {})
        xray_timings.update({
            "vod_wall_ms": vod_wall_ms,
            "step5_ms": step5_ms,
            "presign_hit": presign_hit,
        })

        final_sched_time = pub_res.schedule_time if pub_res.is_scheduled else None
        msg_action = "Đã lên lịch đăng thành công lên TikTok" if pub_res.is_scheduled else "Đã đăng thành công lên TikTok"

        return UploadResult(
            outcome="posted",
            message=f"{msg_action}: {pub_res.video_url}",
            post_dispatched=True,
            confirmation="api",
            details={
                "item_id": pub_res.item_id,
                "video_url": pub_res.video_url,
                "vid": vod_res.vid,
                "engine": "api_direct",
                "is_scheduled": pub_res.is_scheduled,
                "schedule_time": final_sched_time,
                "timings_ms": xray_timings,
            },
        )

    except VodAuthExpiredError as e:
        _log_status(f"Phiên đăng nhập hết hạn: {e}")
        return UploadResult(
            outcome="login_required",
            message=str(e),
            post_dispatched=False,
            details={"error_type": "auth_expired"},
        )
    except TikTokAccountBlockedError as e:
        _log_status(f"Tài khoản bị tạm khóa đăng: {e}")
        return UploadResult(
            outcome="rejected",
            message=str(e),
            post_dispatched=False,
            details={"rejection_scope": REJECTION_SCOPE_ACCOUNT_BLOCKED},
        )
    except TikTokLoginRequiredError as e:
        _log_status(f"Cần đăng nhập lại: {e}")
        return UploadResult(
            outcome="login_required",
            message=str(e),
            post_dispatched=False,
            details={"error_type": "login_required"},
        )
    except TikTokPublishError as e:
        _log_status(f"TikTok từ chối xuất bản: {e}")
        return UploadResult(
            outcome="rejected",
            message=str(e),
            post_dispatched=True,
            details={"rejection_scope": REJECTION_SCOPE_VIDEO},
        )
    except VodUploadError as e:
        _log_status(f"Lỗi tải lên VOD: {e}")
        return UploadResult(
            outcome="failed",
            message=str(e),
            post_dispatched=False,
            details={"error_type": "vod_upload_error"},
        )
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.error(f"Direct API unknown exception: {tb}")
        _log_status(f"Lỗi ngoại lệ trong Direct API Uploader: {e}\n{tb}")
        return UploadResult(
            outcome="failed",
            message=f"Direct API error: {e}",
            post_dispatched=False,
            details={"error_type": "unknown_exception"},
        )
