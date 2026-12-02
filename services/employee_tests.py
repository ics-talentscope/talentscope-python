import logging
import random
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from core.db import get_store
from services import accounts, assessment_attempts, storage, test_video
from services.structured_log import write_log

log = logging.getLogger("talentscope")
SWEEP_INTERVAL_S = 120
STALE_CHUNK_HOURS = 24

MAX_VIOLATIONS = 3
VIOLATION_COOLDOWN_MS = 2500
# Keep the server cooldowns in step with the browser proctor hook: a global
# cooldown silently dropped different violation types fired within 2.5s.
FACE_GESTURE_COOLDOWN_MS = 8000
# Face Missing flicker was burning 3 strikes in ~15s and auto-submitting fair attempts.
FACE_MISSING_COOLDOWN_MS = 45_000
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

STATUS_COMPLETED = "completed"

# Every question is worth at least one mark so assessments that have not been
# given explicit per-question marks still score as "share of questions correct".
MIN_QUESTION_MARKS = 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ms(value) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000
    except ValueError:
        return 0


def _cooldown_ms(violation_type: str) -> int:
    t = (violation_type or "").lower()
    if "face missing" in t or "face not" in t:
        return FACE_MISSING_COOLDOWN_MS
    if "face" in t or "looking" in t or "multiple" in t:
        return FACE_GESTURE_COOLDOWN_MS
    return VIOLATION_COOLDOWN_MS


def _last_by_type(existing: dict) -> dict:
    """Migrate legacy global lastViolationAt into a per-type cooldown map."""
    stored = existing.get("lastViolationAtByType")
    if isinstance(stored, dict):
        return {str(k): str(v) for k, v in stored.items() if k and v}

    by_type = {}
    legacy_at = existing.get("lastViolationAt")
    if legacy_at:
        for violation in reversed(existing.get("violations") or []):
            if not isinstance(violation, dict):
                continue
            if violation.get("type") and violation.get("timestamp") == legacy_at:
                by_type[str(violation["type"])] = str(legacy_at)
                break
    return by_type


def classify(violation_type: str) -> dict:
    t = violation_type.lower()
    if "multiple face" in t:
        return {"category": "face", "severity": "high"}
    if "face missing" in t or "face not" in t:
        return {"category": "face", "severity": "high"}
    if "looking down" in t or "phone" in t:
        return {"category": "attention", "severity": "high"}
    if "looking away" in t or "distracted" in t:
        return {"category": "attention", "severity": "medium"}
    if "camera" in t:
        return {"category": "camera", "severity": "high"}
    if "recording" in t:
        return {"category": "camera", "severity": "medium"}
    if any(w in t for w in ("tab", "focus", "fullscreen", "devtools", "copy", "paste", "refresh", "print", "right click", "navigation")):
        return {"category": "browser", "severity": "medium"}
    return {"category": "other", "severity": "low"}


def empty_proctoring() -> dict:
    return {"warningCount": 0, "violations": [], "autoSubmitted": False, "sessionStartedAt": None,
            "videoUploaded": False, "lastViolationAt": None, "lastViolationAtByType": {},
            "lastFaceMissingAt": None, "faceMissingEvents": 0}


def normalize_proctoring(raw) -> dict:
    if not isinstance(raw, dict):
        return empty_proctoring()
    violations = []
    for v in raw.get("violations") or []:
        v = v if isinstance(v, dict) else {}
        vtype = str(v.get("type") or "Unknown")[:120]
        cls = classify(vtype)
        violations.append({
            "type": vtype, "timestamp": str(v.get("timestamp") or _now()),
            "category": v.get("category") or cls["category"], "severity": v.get("severity") or cls["severity"],
            "detail": str(v["detail"])[:240] if v.get("detail") else None,
        })
    try:
        warnings = int(raw.get("warningCount") or 0)
    except (TypeError, ValueError):
        warnings = 0
    try:
        face_missing_events = int(raw.get("faceMissingEvents") or 0)
    except (TypeError, ValueError):
        face_missing_events = 0
    return {"warningCount": warnings, "violations": violations, "autoSubmitted": bool(raw.get("autoSubmitted")),
            "sessionStartedAt": raw.get("sessionStartedAt"), "videoUploaded": bool(raw.get("videoUploaded")),
            "lastViolationAt": raw.get("lastViolationAt"), "lastViolationAtByType": _last_by_type(raw),
            "lastFaceMissingAt": raw.get("lastFaceMissingAt"), "faceMissingEvents": face_missing_events}


def record_violation(existing: dict, violation_type: str, detail=None, category=None, severity=None) -> dict:
    t = (violation_type or "").lower()
    type_key = violation_type[:120]
    is_face_missing = "face missing" in t or "face not" in t
    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    now = _now()
    by_type = _last_by_type(existing)
    # Keep Face Missing cooldown separate so it cannot suppress hard strikes.
    if is_face_missing:
        last_face = _ms(existing.get("lastFaceMissingAt")) if existing.get("lastFaceMissingAt") else 0
        if last_face and now_ms - last_face < FACE_MISSING_COOLDOWN_MS:
            return existing
    else:
        # Cooldown is per violation type, matching the browser proctor hook.
        # A global cooldown silently dropped distinct violations fired in a burst.
        last_for_type = _ms(by_type[type_key]) if by_type.get(type_key) else 0
        if last_for_type and now_ms - last_for_type < _cooldown_ms(type_key):
            return existing
    cls = classify(type_key)
    entry = {
        "type": type_key,
        "timestamp": now,
        "category": category or cls["category"],
        "severity": severity or cls["severity"],
        "detail": detail[:240] if detail else None,
    }
    # Face Missing is log-only: browser face models often false-negative while the
    # recorded video clearly shows the candidate. Do NOT burn strike / auto-submit.
    if is_face_missing:
        return {
            **existing,
            "lastFaceMissingAt": now,
            "faceMissingEvents": int(existing.get("faceMissingEvents") or 0) + 1,
            "lastViolationAtByType": by_type,
            "violations": [*existing["violations"], entry],
        }
    count = min(MAX_VIOLATIONS, (existing.get("warningCount") or 0) + 1)
    by_type[type_key] = now
    return {
        **existing, "warningCount": count,
        "autoSubmitted": bool(existing.get("autoSubmitted")) or count >= MAX_VIOLATIONS,
        "lastViolationAt": now,
        "lastViolationAtByType": by_type,
        "violations": [*existing["violations"], entry],
    }


def mark_session_started(existing: dict) -> dict:
    return existing if existing.get("sessionStartedAt") else {**existing, "sessionStartedAt": _now()}


def mark_video_uploaded(existing: dict) -> dict:
    return {**existing, "videoUploaded": True}


def is_time_expired(test: dict) -> bool:
    if not test.get("started_at"):
        return False
    elapsed = datetime.now(timezone.utc).timestamp() - _ms(test["started_at"]) / 1000
    return elapsed > (test.get("time_limit_seconds") or 1800) + 30


def can_patch_progress(test: dict, status: Optional[str]) -> Optional[str]:
    current = test.get("status") or "pending"
    if current == "completed":
        return "Test already completed."
    if current == "abandoned":
        return "Test is no longer available."
    if status == "pending" and current == "in_progress":
        return "Cannot revert an in-progress test to pending."
    return None


def can_submit(test: dict) -> tuple[bool, str, str]:
    status = test.get("status") or "pending"
    if status == "completed":
        return False, "Test already submitted.", "ALREADY_COMPLETED"
    if status == "pending":
        return False, "Test has not been started.", "NOT_STARTED"
    if is_time_expired(test):
        return False, "Time limit exceeded.", "TIME_EXPIRED"
    return True, "", ""


def get_owned_test(test_id: str, employee: dict) -> Optional[dict]:
    if not UUID_RE.match(test_id or ""):
        return None
    test = get_store().first("tests", {"id": test_id})
    if not test:
        return None
    emp_uuid = accounts.employee_uuid(employee["employee_id"]) or ""
    owner = str(test.get("employee_id") or "").strip().lower()
    code = str(test.get("employee_code") or "").strip().lower()
    mine = employee["employee_id"].strip().lower()
    return test if owner in (mine, emp_uuid.lower()) or code == mine else None


def questions_for(test_id: str) -> list[dict]:
    return get_store().select("test_questions", {"test_id": test_id}, order="question_index asc")


def _has_flags(test: dict) -> bool:
    flags = test.get("proctoring")
    return isinstance(flags, dict) and bool(flags.get("violations") or flags.get("warningCount") or flags.get("autoSubmitted"))


def archive_as_history(test_id: str) -> Optional[str]:
    store = get_store()
    test = store.first("tests", {"id": test_id})
    if not test or accounts.is_product_assessment_history_topic(test.get("topic_id")):
        return None
    attempts = store.select("test_attempts", {"test_id": test_id})
    if not (test.get("status") == "completed" or test.get("score_percent") is not None or test.get("completed_at") or attempts or _has_flags(test)):
        return None
    history_id = str(uuid.uuid4())
    title = re.sub(r"\s*\(previous(?: attempt)?\)\s*$", "", str(test.get("topic_title") or "Product Assessment"), flags=re.I)
    row = {k: v for k, v in test.items() if k not in ("id", "created_at")}
    row.update({
        "id": history_id, "topic_id": f"{accounts.PRODUCT_ASSESSMENT_HISTORY_TOPIC_ID}:{history_id}",
        "topic_title": f"{title} (previous)", "status": "completed", "completed_at": test.get("completed_at") or _now(),
        "session_recording_url": None,
    })
    if isinstance(row.get("proctoring"), dict):
        row["proctoring"] = {**row["proctoring"], "videoUploaded": False}
    store.insert("tests", row)
    id_map = {}
    copies = []
    for q in questions_for(test_id):
        new_id = str(uuid.uuid4())
        id_map[str(q["id"])] = new_id
        copies.append({**{k: v for k, v in q.items() if k != "created_at"}, "id": new_id, "test_id": history_id})
    if copies:
        store.insert("test_questions", copies)
    if attempts:
        store.insert("test_attempts", [
            {**{k: v for k, v in a.items() if k != "created_at"}, "id": str(uuid.uuid4()), "test_id": history_id,
             "question_id": id_map.get(str(a["question_id"]), a["question_id"])} for a in attempts])
    return history_id


def reset_test(test_id: str) -> None:
    archive_as_history(test_id)
    store = get_store()
    store.delete("test_attempts", {"test_id": test_id})
    test_video.delete(test_id)
    store.update("tests", {
        "status": "pending", "in_progress": None, "current_question_index": 0, "started_at": None, "completed_at": None,
        "session_recording_url": None, "proctoring": None, "score_correct": None, "score_total": None,
        "score_percent": None, "ai_analysis": None}, {"id": test_id})
    # Keep the assigned questions as-is; only reshuffle question order and each
    # question's options so a retake cannot reuse memorised positions.
    shuffle_questions(test_id)


def shuffle_questions(test_id: str) -> None:
    store = get_store()
    questions = questions_for(test_id)
    if not questions:
        return

    rng = random.SystemRandom()
    order = list(questions)
    rng.shuffle(order)
    offset = max(int(q["question_index"]) for q in questions) + len(questions) + 1
    for index, question in enumerate(order):
        store.update("test_questions", {"question_index": offset + index}, {"id": question["id"]})

    for index, question in enumerate(order):
        choices = list(enumerate(question.get("options") or []))
        rng.shuffle(choices)
        correct_index = question.get("correct_option_index")
        correct_option_index = next(
            (i for i, (original_index, _) in enumerate(choices) if original_index == correct_index),
            None,
        )
        if correct_option_index is None:
            raise ValueError(f"Question {question['id']} has an invalid correct option index.")
        store.update(
            "test_questions",
            {
                "question_index": index,
                "options": [option for _, option in choices],
                "correct_option_index": correct_option_index,
            },
            {"id": question["id"]},
        )


def _option_label(index: int) -> str:
    return chr(65 + index)


def question_attempts_batch(test_ids: list[str], include_unanswered: bool = False) -> dict[str, list[dict]]:
    ids = list(dict.fromkeys(i for i in test_ids if i))
    if not ids:
        return {}
    store = get_store()
    questions = store.select("test_questions", {"test_id": ids})
    attempts = store.select("test_attempts", {"test_id": ids})
    by_question = {str(a["question_id"]): a for a in attempts}
    out: dict[str, list[dict]] = {i: [] for i in ids}
    for q in sorted(questions, key=lambda r: (r["test_id"], r["question_index"])):
        attempt = by_question.get(str(q["id"]))
        if not attempt and not include_unanswered:
            continue
        selected = attempt.get("selected_option_index") if attempt else None
        options = q.get("options") or []
        text = f"{_option_label(selected)}) {options[selected]}" if selected is not None and 0 <= selected < len(options) else None
        out[q["test_id"]].append({
            "question_index": q["question_index"], "question_text": q["question_text"], "options": options,
            "selected_option_index": selected, "selected_option_text": text,
            "is_correct": attempt.get("is_correct") if attempt else None,
            "submitted_at": attempt.get("created_at") if attempt else None,
        })
    return out


def _question_marks(questions: list[dict]) -> dict[str, int]:
    return {
        str(q["id"]): max(MIN_QUESTION_MARKS, int(q.get("marks") or 0)) for q in questions
    }


def finalize(test: dict, emp_uuid: Optional[str], answers: list[dict], auto: bool) -> dict:
    store = get_store()
    questions = questions_for(test["id"])
    marks_map = _question_marks(questions)
    # A question is answered correctly when the candidate's selected option is
    # one of the question's correct answers. For single-choice questions there
    # is exactly one correct answer; for multiple-choice questions there may be
    # several, and selecting any one of them counts as a correct selection.
    correct_answers_map = {
        str(q["id"]): (
            q.get("correct_answers")
            if isinstance(q.get("correct_answers"), list) and q.get("correct_answers")
            else ([q["correct_option_index"]] if q.get("correct_option_index") is not None else [])
        )
        for q in questions
    }
    attempts = []
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        question_id = str(answer.get("question_id") or "")
        if question_id not in correct_answers_map:
            continue
        selected_indices = answer.get("selected_indices")
        if not isinstance(selected_indices, list):
            selected_index = answer.get("selected_index")
            selected_indices = [selected_index] if isinstance(selected_index, int) else []
        selected_indices = list(dict.fromkeys(
            index for index in selected_indices if isinstance(index, int)
        ))
        selected_index = selected_indices[0] if selected_indices else None
        if selected_index is None:
            continue
        correct_indices = correct_answers_map[question_id]
        is_correct = (
            len(correct_indices) > 1
            and sorted(selected_indices) == sorted(correct_indices)
        ) if len(correct_indices) > 1 else (
            selected_index in correct_indices
        )
        attempts.append({
            "test_id": test["id"], "employee_id": emp_uuid, "question_id": answer["question_id"],
            "selected_option_index": selected_index, "is_correct": is_correct,
            "time_taken_seconds": int(answer.get("time_seconds") or 0), "session_key": test["id"][:8],
        })
    if attempts:
        store.delete("test_attempts", {"test_id": test["id"]})
        store.insert("test_attempts", attempts)
    correct = sum(1 for a in attempts if a["is_correct"])
    total = test.get("total_questions") or len(questions) or len(attempts)

    # Weighted scoring: each question carries configurable marks. The final
    # percentage is the share of obtainable marks earned, not the share of
    # questions answered correctly. Questions the candidate did not attempt
    # still count toward the available marks.
    total_marks = sum(marks_map.values()) or total
    correct_marks = sum(
        marks_map.get(str(a["question_id"]), 0) for a in attempts if a["is_correct"]
    )
    accuracy = round(correct_marks / max(1, total_marks) * 100)

    pass_threshold = int(test.get("pass_threshold") or 80)
    passed = accuracy >= pass_threshold

    proctoring = normalize_proctoring(test.get("proctoring"))
    proctoring["autoSubmitted"] = proctoring["autoSubmitted"] or auto
    store.update("tests", {"status": "completed", "completed_at": _now(), "score_correct": correct, "score_total": total,
                           "score_percent": accuracy, "total_marks": total_marks, "correct_marks": correct_marks,
                           "pass_threshold": pass_threshold, "passed": passed, "ai_analysis": None,
                           "proctoring": proctoring}, {"id": test["id"]})
    # Record the assessment-level attempt outcome (score + completion).
    try:
        assessment_attempts.complete_attempt(test["id"], accuracy, STATUS_COMPLETED)
    except Exception as err:  # attempt tracking must never block scoring
        log.warning("Failed to record assessment attempt completion for test %s: %s", test.get("id"), err)
    return {"total": total, "correct": correct, "accuracy": accuracy, "passed": passed,
            "total_marks": total_marks, "correct_marks": correct_marks}


def saved_answers(test: dict) -> list[dict]:
    saved = test.get("in_progress")
    if not isinstance(saved, dict):
        return []
    by_index = {int(q["question_index"]): q for q in questions_for(test["id"])}
    out = []
    for key, selected in saved.items():
        question = by_index.get(int(key)) if str(key).lstrip("-").isdigit() else None
        if question and isinstance(selected, int):
            out.append({"question_id": question["id"], "selected_index": selected, "time_seconds": 0})
    return out


def finalize_if_expired(test: dict) -> Optional[dict]:
    if (test.get("status") or "pending") != "in_progress" or not is_time_expired(test):
        return None
    owner = str(test.get("employee_id") or "")
    emp_uuid = owner if UUID_RE.match(owner) else accounts.employee_uuid(str(test.get("employee_code") or owner))
    result = finalize(test, emp_uuid, saved_answers(test), True)
    write_log("employee", "EMPLOYEE_TEST_AUTO_SUBMITTED", "success",
              f"Test {test['id']} reached its time limit and was submitted with the saved answers: {result['correct']}/{result['total']}", actor="system")
    return result


def sweep_expired() -> int:
    done = 0
    try:
        for test in get_store().select("tests", {"status": "in_progress"}):
            try:
                if finalize_if_expired(test):
                    done += 1
            except Exception as err:
                log.error("auto-submit of expired test %s failed: %s", test.get("id"), err)
    except Exception as err:
        log.error("expired test sweep failed: %s", err)
    return done


def _sweeper_loop() -> None:
    time.sleep(30)
    while True:
        sweep_expired()
        try:
            storage.drop_stale("video_upload_chunks", STALE_CHUNK_HOURS)
        except Exception as err:
            log.warning("stale video chunk cleanup failed: %s", err)
        time.sleep(SWEEP_INTERVAL_S)


def start_expiry_sweeper() -> None:
    threading.Thread(target=_sweeper_loop, daemon=True, name="test-expiry").start()
