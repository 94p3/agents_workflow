"""Cohesive review state subsystem: report claims, inflight locks, worktree snapshots, and receipt publication."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import time

from _review_process import (
    inherit_child_fd,
    resolve_state_dir,
)

MAX_INFLIGHT_META_BYTES = 16_384
VALID_STAGES = ("plan", "code", "results")


def _common():
    mod = sys.modules.get("_review_common")
    if mod is None:
        import _review_common as mod  # noqa: PLC0415
    return mod


def _write_all(fd, data):
    """Write every byte of data to fd, raising OSError on short/zero writes."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write to review state file")
        written += n


def _write_inflight_status_byte(snapshot, status_byte):
    """Write 1-byte status ('B' or '1') into pre-allocated inflight-*.lock; truncate to CORRUPT if both writes fail."""
    lock_fd = snapshot.get("_lock_fd")
    status_offset = snapshot.get("_status_offset")
    if lock_fd is None or status_offset is None or status_offset <= 0:
        return
    try:
        if os.pwrite(lock_fd, status_byte, status_offset) == len(status_byte):
            return
    except OSError:
        pass
    try:
        os.lseek(lock_fd, status_offset, os.SEEK_SET)
        if os.write(lock_fd, status_byte) == len(status_byte):
            return
    except OSError:
        pass
    try:
        # Shrinking to 0 bytes needs no new blocks and forces verification.py to treat the marker as CORRUPT (fail-closed).
        os.ftruncate(lock_fd, 0)
    except OSError:
        pass


def _report_claim_path(report_path, harness=None):
    claims_dir = resolve_state_dir(harness) / "report-claims"
    claims_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(claims_dir, 0o700)
    digest = hashlib.sha256(str(report_path).encode("utf-8", "surrogatepass")).hexdigest()
    return claims_dir / f"{digest}.claim"


def _claim_payload(report_path, session, run_id, repo_root, inflight_path=""):
    return {
        "report_path": report_path,
        "session": session,
        "run_id": run_id,
        "repo_root": repo_root,
        "inflight_path": inflight_path,
    }


def _write_claim_payload(claim_fd, payload):
    data = json.dumps(payload).encode("utf-8")
    os.ftruncate(claim_fd, 0)
    os.lseek(claim_fd, 0, os.SEEK_SET)
    _write_all(claim_fd, data)


def _open_claim_locked(claim_path, cur_rp):
    """Open and flock claim_path verifying inode stability across concurrent unlinks."""
    for _ in range(16):
        try:
            fd = os.open(claim_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise SystemExit(
                f"Cannot open report claim {claim_path} for {cur_rp} (errno={error.errno}): {error}"
            ) from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise SystemExit(
                f"Report path {cur_rp} is already in use by another active review; choose a new --report path."
            ) from None
        except OSError as error:
            os.close(fd)
            raise SystemExit(
                f"Cannot lock report claim {claim_path} for {cur_rp} (errno={error.errno}): {error}"
            ) from None
        try:
            st_fd = os.fstat(fd)
            st_path = os.lstat(claim_path)
            if st_fd.st_dev == st_path.st_dev and st_fd.st_ino == st_path.st_ino:
                return fd
        except FileNotFoundError:
            pass
        except OSError as error:
            os.close(fd)
            raise SystemExit(
                f"Cannot verify report claim {claim_path} for {cur_rp} (errno={error.errno}): {error}"
            ) from None
        os.close(fd)
    raise SystemExit(f"Could not acquire stable report claim for {cur_rp}; retry with a new --report path.")


def _path_present_strict(path):
    """Return True if path exists via lstat, False only on FileNotFoundError, fail closed on IO/EACCES errors."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as error:
        raise SystemExit(
            f"Cannot stat in-flight review marker {path} (errno={error.errno}): {error}"
        ) from None


def _inspect_and_prune_inflight_lock(lock_path, cur_rp, cur_sess, *, require_match=False):
    """Prune same-session dead unlocked '0' orphan for cur_rp, or fail closed on ownership/IO/UTF-8/corrupt errors."""
    try:
        ofd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    except OSError as error:
        raise SystemExit(
            f"Cannot inspect in-flight review marker {lock_path} (errno={error.errno}): {error}"
        ) from None
    locked_old = False
    try:
        try:
            fcntl.flock(ofd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked_old = True
        except BlockingIOError:
            locked_old = False
        except OSError as error:
            raise SystemExit(
                f"Cannot lock in-flight review marker {lock_path} (errno={error.errno}): {error}"
            ) from None
        try:
            raw_old = os.pread(ofd, MAX_INFLIGHT_META_BYTES + 1, 0)
        except OSError as error:
            raise SystemExit(
                f"Cannot read in-flight review marker {lock_path} (errno={error.errno}): {error}"
            ) from None
        if not raw_old or len(raw_old) > MAX_INFLIGHT_META_BYTES:
            raise SystemExit(
                f"In-flight review marker {lock_path} is empty or oversized; refusing to reuse --report {cur_rp}."
            )
        try:
            text_old = raw_old.decode("utf-8")
        except UnicodeDecodeError as error:
            raise SystemExit(
                f"In-flight review marker {lock_path} contains invalid UTF-8 ({error}); refusing to reuse --report {cur_rp}."
            ) from None
        try:
            old_meta = json.loads(text_old)
        except ValueError as error:
            raise SystemExit(
                f"In-flight review marker {lock_path} contains corrupt JSON ({error}); refusing to reuse --report {cur_rp}."
            ) from None
        if not isinstance(old_meta, dict):
            raise SystemExit(
                f"In-flight review marker {lock_path} has invalid metadata; refusing to reuse --report {cur_rp}."
            )
        marker_rp = old_meta.get("report_path")
        if marker_rp == cur_rp:
            same_or_unscoped = (not old_meta.get("session")) or (old_meta.get("session") == cur_sess)
            if locked_old and old_meta.get("status") == "0" and same_or_unscoped:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError as error:
                    raise SystemExit(
                        f"Cannot prune stale in-flight marker {lock_path} (errno={error.errno}): {error}"
                    ) from None
            else:
                raise SystemExit(
                    f"Report path {cur_rp} is already claimed by in-flight review marker "
                    f"{lock_path.name}; choose a new --report path."
                )
        elif require_match:
            raise SystemExit(
                f"Linked in-flight review marker {lock_path} does not match --report {cur_rp} "
                "(missing or mismatched report_path); choose a new --report path."
            )
    finally:
        os.close(ofd)


def _acquire_report_claim(cur_rp, cur_sess, snapshot, git_root, harness):
    """Acquire locked report-claim file, verify/prune any prior linked inflight marker, and write initial claim."""
    claim_path = _report_claim_path(cur_rp, harness)
    claim_fd = _open_claim_locked(claim_path, cur_rp)
    try:
        try:
            raw_claim = os.pread(claim_fd, MAX_INFLIGHT_META_BYTES + 1, 0)
        except OSError as error:
            raise SystemExit(
                f"Cannot read report claim {claim_path} (errno={error.errno}): {error}"
            ) from None
        old_claim = None
        if raw_claim:
            if len(raw_claim) > MAX_INFLIGHT_META_BYTES:
                raise SystemExit(
                    f"Report claim {claim_path} exceeds {MAX_INFLIGHT_META_BYTES} bytes; choose a new --report path."
                )
            try:
                old_claim = json.loads(raw_claim.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as error:
                raise SystemExit(
                    f"Report claim {claim_path} is corrupt ({error}); choose a new --report path."
                ) from None
            if not isinstance(old_claim, dict):
                raise SystemExit(
                    f"Report claim {claim_path} has invalid metadata; choose a new --report path."
                )
        if isinstance(old_claim, dict) and old_claim.get("inflight_path"):
            old_ip = Path(old_claim["inflight_path"])
            if _path_present_strict(old_ip):
                old_repo = old_claim.get("repo_root")
                if harness is not None and old_repo:
                    with harness.exclusive(harness.reviews_lock_path(Path(old_repo)), blocking=True, timeout=30.0):
                        _inspect_and_prune_inflight_lock(old_ip, cur_rp, cur_sess, require_match=True)
                else:
                    _inspect_and_prune_inflight_lock(old_ip, cur_rp, cur_sess, require_match=True)
        _write_claim_payload(
            claim_fd,
            _claim_payload(
                cur_rp, cur_sess,
                (snapshot.get("run_id") or "") if snapshot else "",
                str(git_root) if git_root is not None else "",
            ),
        )
        return claim_path, claim_fd
    except BaseException:
        os.close(claim_fd)
        raise


@contextmanager
def register_inflight_review(snapshot, *, report_path=None, session=None):
    """Reserve --report across all modes/snapshots and maintain a locked inflight-*.lock while review runs."""
    cur_rp = (
        str(Path(report_path).expanduser().resolve())
        if report_path is not None
        else ((snapshot.get("report_path") or "") if snapshot else "")
    )
    if snapshot:
        cur_sess = snapshot.get("parent_session") or ""
    else:
        cur_sess = _common().resolve_review_session(session, _common()._load_harness_module(), required=False) or ""

    harness = _common()._load_harness_module()
    claim_path = None
    claim_fd = None
    claim_owned = False
    inflight_path = None
    lock_fd = None
    git_root = Path(snapshot["repo_root"]) if (snapshot and harness is not None) else None
    try:
        if cur_rp:
            claim_path, claim_fd = _acquire_report_claim(cur_rp, cur_sess, snapshot, git_root, harness)
            claim_owned = True

        if not snapshot or harness is None or git_root is None:
            yield
            return

        wt = snapshot["worktree_before"]
        with harness.exclusive(harness.reviews_lock_path(git_root), blocking=True, timeout=30.0):
            rdir = harness.reviews_directory(git_root, wt)
            rdir.mkdir(parents=True, exist_ok=True, mode=0o700)
            nonce = f"{os.getpid()}-{secrets.token_hex(4)}"
            tmp_path = rdir / f".inflight-tmp-{nonce}"
            inflight_path = rdir / f"inflight-{nonce}.lock"
            fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                meta = json.dumps({
                    "session": snapshot.get("parent_session") or "",
                    "report_path": snapshot.get("report_path") or "",
                    "run_id": snapshot.get("run_id") or "",
                    "packet_sha256": snapshot.get("packet_sha256") or "",
                    "stage": snapshot.get("stage") or "code",
                    "provider_family": snapshot.get("provider_family") or "",
                    "base_model": snapshot.get("base_model") or "",
                    "tier": snapshot.get("tier") or "",
                    "acceptance_sha256": snapshot.get("acceptance_sha256") or "",
                    "status": "0",
                }).encode("utf-8")
                if len(meta) > MAX_INFLIGHT_META_BYTES:
                    raise SystemExit(
                        f"In-flight review metadata exceeds {MAX_INFLIGHT_META_BYTES} bytes; shorten --report path."
                    )
                _write_all(fd, meta)
                # Pre-allocated 1-byte status offset allows zero-allocation in-place update ('B'/'1') under ENOSPC.
                status_offset = meta.rfind(b'"0"') + 1
                # Link inflight_path into .claim BEFORE publishing inflight-*.lock (zero crash window).
                if claim_fd is not None:
                    _write_claim_payload(
                        claim_fd,
                        _claim_payload(
                            cur_rp, cur_sess,
                            snapshot.get("run_id") or "",
                            str(git_root),
                            str(inflight_path),
                        ),
                    )
                os.replace(tmp_path, inflight_path)
                lock_fd = fd
            except BaseException:
                os.close(fd)
                tmp_path.unlink(missing_ok=True)
                raise
        snapshot["_lock_fd"] = lock_fd
        snapshot["_status_offset"] = status_offset
        with inherit_child_fd(lock_fd):
            yield
    finally:
        keep_unreceipted = bool(
            snapshot
            and snapshot.get("stage") != "plan"
            and snapshot.get("_review_returned")
            and not snapshot.get("_receipt_recorded")
        )
        inflight_unlinked = (inflight_path is None)
        if lock_fd is not None:
            if keep_unreceipted:
                status_byte = b"B" if snapshot.get("_returned_verdict") == "BLOCK" else b"1"
                _write_inflight_status_byte(snapshot, status_byte)
            snapshot.pop("_lock_fd", None)
            snapshot.pop("_status_offset", None)
            try:
                if not keep_unreceipted and inflight_path is not None and git_root is not None and harness is not None:
                    try:
                        with harness.exclusive(harness.reviews_lock_path(git_root), blocking=True, timeout=10.0):
                            inflight_path.unlink(missing_ok=True)
                        inflight_unlinked = True
                    except Exception:
                        inflight_unlinked = False
            finally:
                # Close WITHOUT flock(LOCK_UN) so inherited guardian FD preserves lock if wrapper exits early.
                os.close(lock_fd)
        if claim_fd is not None:
            try:
                if claim_owned and not keep_unreceipted and inflight_unlinked and claim_path is not None:
                    try:
                        os.ftruncate(claim_fd, 0)
                        claim_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            finally:
                os.close(claim_fd)


def _manifest_tracked_in_git(git_root, harness):
    """Return True if MANIFEST is tracked in the Git index or HEAD (fail-closed on git errors)."""
    try:
        if harness.git(git_root, "ls-files", "--", harness.MANIFEST, allowed=(0,)).strip():
            return True
        head_oid = harness.git(git_root, "rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).strip()
        if not head_oid:
            return False
        head_ref = os.fsdecode(head_oid)
        return bool(
            harness.git(git_root, "ls-tree", "--name-only", head_ref, "--", harness.MANIFEST, allowed=(0,)).strip()
        )
    except Exception:
        return True


def prepare_repo_snapshot(
    repo_root, report_path, log_path, packet_text, *,
    stage="code", acceptance_sha256=None, session=None, model=None, tier=None, arbitration=False,
):
    """Capture pre-review Git worktree fingerprint when --repo points at a Git repository root."""
    if repo_root is None:
        if arbitration:
            raise SystemExit("--arbitration requires --repo <git_root>.")
        return None
    if stage not in VALID_STAGES:
        raise SystemExit(f"Invalid review stage '{stage}'; expected one of {VALID_STAGES}.")
    if arbitration and stage != "plan":
        raise SystemExit("--arbitration requires stage='plan'.")
    common = _common()
    harness = common._load_harness_module()
    # Validate explicit/env session ID BEFORE repository/fingerprint checks so bad IDs fail early before wasting quota.
    parent_session = common.resolve_review_session(session, harness, required=arbitration)
    if harness is None:
        if arbitration:
            raise SystemExit("--arbitration requires the quality harness to publish a verified receipt.")
        return None
    resolved_repo = Path(repo_root).expanduser().resolve()
    try:
        git_root = harness.repository(resolved_repo)
    except Exception as error:
        if arbitration:
            raise SystemExit(f"--arbitration requires --repo to be a Git repository root: {error}") from None
        if any((parent / ".git").exists() for parent in (resolved_repo, *resolved_repo.parents)):
            raise SystemExit(
                f"Could not resolve Git root for {resolved_repo} ({error}); "
                "aborting --repo review so verdicts and receipts are never silently dropped."
            ) from None
        return None
    try:
        resolved_state = harness.state_directory().resolve()
    except Exception as error:
        raise SystemExit(f"Could not resolve harness state directory ({error}).") from None
    if resolved_state == git_root or resolved_state.is_relative_to(git_root):
        raise SystemExit(
            f"Harness state directory ({resolved_state}) must be outside the target Git repository ({git_root}) "
            "so writing review locks and receipts does not mutate the reviewed snapshot."
        )
    resolved_report_out = Path(report_path).expanduser().resolve()
    for label, candidate in (("report", report_path), ("log", log_path)):
        resolved_out = Path(candidate).expanduser().resolve()
        if resolved_out.is_relative_to(git_root):
            raise SystemExit(
                f"Review {label} path ({resolved_out}) must be outside the target Git repository ({git_root}) "
                "so writing it does not alter the reviewed snapshot."
            )
    if git_root != resolved_repo:
        if arbitration:
            raise SystemExit(
                f"--arbitration requires the full Git repository root ({git_root}), not a subdirectory ({resolved_repo})."
            )
        print(
            f"Note: --repo ({resolved_repo}) is a subdirectory of Git root ({git_root}); "
            "skipping whole-repo harness review receipt.",
            flush=True,
        )
        return None
    manifest_path = git_root / harness.MANIFEST
    has_manifest = False
    try:
        m_stat = os.lstat(manifest_path)
    except FileNotFoundError:
        if arbitration and _manifest_tracked_in_git(git_root, harness):
            raise SystemExit(
                f"Tracked manifest {manifest_path} is missing from working tree; "
                "refusing --arbitration fail-closed."
            ) from None
        has_manifest = False
    except OSError as error:
        raise SystemExit(
            f"Cannot stat {manifest_path} ({error}); refusing to run review fail-closed."
        ) from None
    else:
        if not stat.S_ISREG(m_stat.st_mode):
            raise SystemExit(
                f"Invalid manifest {manifest_path} (must be a regular file, not symlink/special); "
                "refusing to run review fail-closed."
            )
        has_manifest = True
    if arbitration and has_manifest:
        try:
            binding = harness.read_binding(parent_session)
        except Exception as error:
            raise SystemExit(f"Cannot read active task binding for --arbitration session '{parent_session}': {error}") from None
        if not binding or str(git_root) not in binding.get("repos", {}):
            raise SystemExit(
                f"--arbitration session '{parent_session}' is not bound to {git_root}; arm or pass the active session."
            )
    try:
        worktree_before = harness.fingerprint(git_root)
    except Exception as error:
        raise SystemExit(
            f"Could not fingerprint {git_root} before --repo review ({error}); "
            "aborting so review verdicts and receipts are never silently dropped."
        ) from None
    if parent_session is None and has_manifest:
        print(
            f"Warning: --session not provided and no AGENT_SESSION_ID/CODEX_THREAD_ID set for {git_root}; "
            "receipt will be unscoped and rejected by session-scoped harness finish (pass --session <id> in Antigravity).",
            flush=True,
        )
    return {
        "repo_root": str(git_root),
        "worktree_before": worktree_before,
        "packet_sha256": hashlib.sha256(packet_text.encode("utf-8")).hexdigest(),
        "stage": stage,
        "provider_family": common.model_family(model) if model else "",
        "base_model": common.normalize_base_model(model) if model else "",
        "tier": tier or "",
        "started_at": time.time(),
        "parent_session": parent_session,
        "acceptance_sha256": acceptance_sha256,
        "report_path": str(resolved_report_out),
        "run_id": secrets.token_hex(6),
        "_review_returned": False,
        "_returned_verdict": "",
        "_receipt_recorded": False,
    }


def _write_receipt_file_atomic(receipt_dir, record):
    receipt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt_file = receipt_dir / f"{int(record['timestamp'])}-{secrets.token_hex(6)}.json"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".receipt.",
            dir=receipt_dir,
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            os.chmod(tmp_path, 0o600)
            json.dump(record, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, receipt_file)
        tmp_path = None
        return receipt_file
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _validate_arbitration_snapshot(snapshot, stage=None):
    """Fail closed if arbitration receipt publication is invoked without a session-scoped stage=plan snapshot."""
    if not snapshot or snapshot.get("stage") != "plan" or (stage is not None and stage != "plan"):
        raise SystemExit("--arbitration requires stage='plan' with a full-repo snapshot.")
    if not snapshot.get("parent_session"):
        raise SystemExit("--arbitration requires a session-scoped snapshot (--session, AGENT_SESSION_ID, or CODEX_THREAD_ID).")


def record_review_receipt(snapshot, *, wrapper, model, tier, report_path, log_path, report_text, arbitration=False):
    """Record an integrity-checked guardrail review receipt synchronized with harness repo lock."""
    if arbitration:
        _validate_arbitration_snapshot(snapshot)
    if not snapshot:
        return None
    common = _common()
    harness = common._load_harness_module()
    if harness is None:
        return None
    git_root = Path(snapshot["repo_root"])
    resolved_report = Path(report_path).expanduser().resolve()
    resolved_log = Path(log_path).expanduser().resolve()
    actual_bytes = resolved_report.read_bytes()
    if actual_bytes.rstrip(b"\n") != report_text.encode("utf-8").rstrip(b"\n"):
        raise SystemExit(
            f"Report file {resolved_report} changed on disk before receipt recording; refusing to bind mismatched verdict."
        )
    report_sha = hashlib.sha256(actual_bytes).hexdigest()
    verdict = common.parse_verdict(actual_bytes.decode("utf-8", errors="replace"))
    if arbitration and verdict == "UNKNOWN":
        return None
    family = common.model_family(model)
    base = common.normalize_base_model(model)

    def _build_record(worktree_val, verdict_val):
        now = time.time()
        rec = {
            "repo_root": str(git_root),
            "worktree": worktree_val,
            "wrapper": wrapper,
            "mode": "repo-readonly",
            "stage": snapshot.get("stage", "code"),
            "provider_family": family,
            "model": model,
            "base_model": base,
            "tier": tier,
            "verdict": verdict_val,
            "packet_sha256": snapshot["packet_sha256"],
            "report_path": str(resolved_report),
            "report_sha256": report_sha,
            "log_path": str(resolved_log),
            "started_at": float(snapshot.get("started_at", now)),
            "timestamp": now,
        }
        if arbitration:
            rec["arbitration"] = True
        if snapshot.get("parent_session"):
            rec["session"] = snapshot["parent_session"]
        if snapshot.get("acceptance_sha256"):
            rec["acceptance_sha256"] = snapshot["acceptance_sha256"]
        if snapshot.get("run_id"):
            rec["run_id"] = snapshot["run_id"]
        return rec

    fingerprint_error = None
    receipt_file = None
    try:
        with harness.exclusive(harness.reviews_lock_path(git_root), blocking=True, timeout=30.0):
            try:
                worktree_after = harness.fingerprint(git_root)
            except Exception as error:
                if arbitration:
                    raise
                if verdict not in ("BLOCK", "UNKNOWN"):
                    print(f"Warning: could not fingerprint {git_root} after review ({error}); no harness receipt saved.", flush=True)
                    snapshot["_receipt_recorded"] = True
                    return None
                fingerprint_error = error
                worktree_after = snapshot["worktree_before"]
            if fingerprint_error is None and worktree_after != snapshot["worktree_before"]:
                print(
                    f"Warning: repository {git_root} changed during review "
                    f"({snapshot['worktree_before'][:12]} -> {worktree_after[:12]}); no harness receipt saved.",
                    flush=True,
                )
                snapshot["_receipt_recorded"] = True
                return None

            receipt_dir = harness.reviews_directory(git_root, worktree_after)
            receipt_file = _write_receipt_file_atomic(receipt_dir, _build_record(worktree_after, verdict))
            snapshot["_receipt_recorded"] = True
    except Exception as error:
        if not arbitration and receipt_file is None and verdict in ("BLOCK", "UNKNOWN"):
            try:
                fb_dir = harness.reviews_directory(git_root, snapshot["worktree_before"])
                receipt_file = _write_receipt_file_atomic(fb_dir, _build_record(snapshot["worktree_before"], verdict))
                snapshot["_receipt_recorded"] = True
            except Exception:
                pass
        raise SystemExit(
            f"Failed to publish review receipt for {resolved_report} ({error})"
            + (f"; recorded fail-closed blocking receipt {receipt_file.name}." if receipt_file else ".")
        ) from None
    if fingerprint_error is not None:
        raise SystemExit(
            f"Could not re-fingerprint {git_root} after review ({fingerprint_error}); "
            f"recorded blocking receipt {receipt_file.name} on initial snapshot."
        )
    if verdict == "UNKNOWN":
        print(
            f"Warning: could not parse verdict (VERDICT: BLOCK/CONCERNS/CLEAN) from {resolved_report}; "
            "recorded receipt with verdict=UNKNOWN (blocks T2/T1 close).",
            flush=True,
        )
    return receipt_file


def publish_review_result(
    snapshot, *, wrapper, model, tier, report_path, log_path, report_text,
    started_at=None, stage=None, mode=None, arbitration=False, session=None,
    repo_path=None,
):
    """Persist verdict status in inflight-*.lock before writing report, then publish receipt and append telemetry."""
    if arbitration:
        _validate_arbitration_snapshot(snapshot, stage=stage)
    common = _common()
    verdict = common.parse_verdict(report_text)
    if snapshot is not None:
        snapshot["_review_returned"] = True
        snapshot["_returned_verdict"] = verdict
        if snapshot.get("stage") != "plan":
            _write_inflight_status_byte(snapshot, b"B" if verdict == "BLOCK" else b"1")
    common.write_report_atomic(report_path, report_text)
    publication_error = None
    try:
        receipt = record_review_receipt(
            snapshot,
            wrapper=wrapper,
            model=model,
            tier=tier,
            report_path=report_path,
            log_path=log_path,
            report_text=report_text,
            arbitration=arbitration,
        )
    except (OSError, SystemExit) as error:
        if not arbitration:
            raise
        publication_error = error
        receipt = None
    finished_at = time.time()
    eff_started = (
        float(snapshot.get("started_at", finished_at))
        if snapshot is not None
        else (float(started_at) if started_at is not None else finished_at)
    )
    resolved_sess = (
        snapshot.get("parent_session")
        if snapshot is not None
        else common.resolve_review_session(session, common._load_harness_module(), required=False)
    )
    common.append_review_telemetry(
        snapshot,
        wrapper=wrapper,
        model=model,
        base_model=common.normalize_base_model(model),
        provider_family=common.model_family(model),
        tier=tier,
        verdict=verdict,
        started_at=eff_started,
        finished_at=finished_at,
        stage=stage,
        mode=mode,
        harness=common._load_harness_module(),
        session=resolved_sess,
        repo_path=repo_path,
    )
    if publication_error is not None:
        raise publication_error
    if arbitration and receipt is None:
        reason = "Unrecognized arbitration verdict. " if verdict == "UNKNOWN" else ""
        raise SystemExit(f"{reason}No arbitration receipt for {report_path}. The report is available for diagnostics only.")
    return receipt
