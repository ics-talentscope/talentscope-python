import csv
import io
import random
import re
import uuid
from datetime import datetime, timezone
from typing import Optional
from zipfile import BadZipFile

from core import tenancy
from core.db import get_store
from services import accounts, employee_tests, question_bank, settings, storage, test_video

PRODUCTS_KEY = "employee_portal_products"
MAX_QUESTION_BANK_SIZE = 5000


def product_key(product: str) -> str:
    return " ".join(str(product or "").split()).casefold()


def _products() -> dict:
    value = settings.get_setting(PRODUCTS_KEY)
    return value if isinstance(value, dict) else {}


def product_configs() -> list[dict]:
    configs = _products()
    out = []
    for key, config in sorted(configs.items(), key=lambda item: item[1].get("product", "").casefold()):
        version = config.get("bankVersion")
        question_count = get_store().count(
            "employee_portal_question_bank", {"product_key": key, "bank_version": version}
        ) if version else 0
        out.append({
            "product": config.get("product") or key,
            "questionCount": int(config.get("questionCount") or 0),
            "bankQuestionCount": question_count,
            "bankVersion": version,
        })
    return out


def delete_question_bank(product: str) -> dict:
    """Delete one tenant-scoped product question bank and its settings entry."""
    key = product_key(product)
    if not key:
        raise ValueError("Question bank name is required.")
    configs = _products()
    if key not in configs:
        raise LookupError(f"No question bank is configured for {product!r}.")
    config = configs[key]
    store = get_store()
    deleted = store.delete("employee_portal_question_bank", {"product_key": key})
    remaining = {bank_key: value for bank_key, value in configs.items() if bank_key != key}
    settings.set_setting(PRODUCTS_KEY, remaining)
    return {
        "product": config.get("product") or product,
        "deletedQuestionCount": deleted,
    }


def _bank_questions(key: str, version: str) -> list[dict]:
    questions = get_store().select(
        "employee_portal_question_bank",
        {"product_key": key, "bank_version": version},
        ["question_text", "options", "correct_option_index", "correct_answers", "explanation", "difficulty", "topic"],
    )
    if not questions:
        raise ValueError("The configured question bank is empty or unavailable.")
    return questions


def _cell(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


def _header_key(value) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _cell(value).casefold()).strip()


def _parse_wide_rows(rows: list[tuple], header: list[str]) -> list[dict]:
    def find(*names):
        return next((i for i, value in enumerate(header) if any(name in value for name in names)), None)

    q_idx = next((i for i, value in enumerate(header) if value == "question"), None)
    if q_idx is None:
        q_idx = find("question")
    option_indices = [
        next((i for i, value in enumerate(header)
              if value in (f"option {letter}", f"option{letter}", letter)), None)
        for letter in "abcdef"
    ]
    option_indices = [index for index in option_indices if index is not None]
    answer_idx = find("correct answer", "answer", "correct option", "correct")
    if q_idx is None or len(option_indices) < 2 or answer_idx is None:
        # Sample TPM books place the question in column B and options in C:F.
        q_idx, option_indices, answer_idx = 1, [2, 3, 4, 5], 6
    explanation_idx = find("explanation")
    topic_idx = find("topic", "category", "subject")
    difficulty_idx = find("difficulty", "level")
    letter_index = {letter.upper(): index for index, letter in enumerate("abcdef")}
    output = []
    for row in rows:
        question = _cell(row[q_idx]) if q_idx < len(row) else ""
        raw_options = [_cell(row[i]) if i < len(row) else "" for i in option_indices]
        option_entries = [(old_index, option) for old_index, option in enumerate(raw_options) if option]
        options = [option for _, option in option_entries]
        answer = _cell(row[answer_idx]).casefold() if answer_idx < len(row) else ""
        if not question:
            continue
        answer_letters = [part.strip().upper() for part in re.split(r"[,;/&]+|\band\b", answer) if part.strip()]
        raw_correct_answers = [letter_index[letter] for letter in answer_letters if letter in letter_index]
        if not raw_correct_answers:
            raw_correct_answers = [
                i for i, option in enumerate(raw_options)
                if option and any(option.casefold() == part.strip().casefold() for part in re.split(r"[,;/&]+|\band\b", answer))
            ]
        remapped_indices = {old_index: new_index for new_index, (old_index, _) in enumerate(option_entries)}
        correct_answers = [remapped_indices[index] for index in raw_correct_answers if index in remapped_indices]
        if not correct_answers or any(not option for option in options if option):
            continue
        correct = correct_answers[0]
        explanation = _cell(row[explanation_idx]) if explanation_idx is not None and explanation_idx < len(row) else ""
        topic = _cell(row[topic_idx]) if topic_idx is not None and topic_idx < len(row) else ""
        difficulty = _cell(row[difficulty_idx]) if difficulty_idx is not None and difficulty_idx < len(row) else ""
        output.append({
            "question_text": question, "options": options, "correct_option_index": correct,
            "correct_answers": correct_answers,
            "explanation": explanation, "difficulty": difficulty or "medium", "topic": topic,
        })
    return output


def _parse_stacked_rows(rows: list[tuple], header: list[str]) -> list[dict]:
    q_idx = next((i for i, value in enumerate(header) if "question" in value), 3)
    answer_idx = next((i for i, value in enumerate(header) if "answer" in value or "correct" in value or "✓" in value), None)
    if answer_idx is None:
        markers = {"correct", "wrong", "incorrect", "yes", "no", "true", "false", "✓", "✔"}
        marker_counts = [
            sum(1 for row in rows if i < len(row) and _cell(row[i]).casefold() in markers)
            for i in range(len(header))
        ]
        answer_idx = max(range(len(marker_counts)), key=marker_counts.__getitem__, default=None)
        if answer_idx is not None and marker_counts[answer_idx] < 2:
            answer_idx = None
    option_idx = next((i for i, value in enumerate(header) if value.startswith("option")), None)
    if option_idx is None:
        option_idx = next((i for i, value in enumerate(header) if value == "a" and i not in (q_idx, answer_idx)), 4)
    topic_idx = next((i for i, value in enumerate(header)
                      if "topic" in value or value in ("category", "subject")), None)
    difficulty_idx = next((i for i, value in enumerate(header)
                           if "difficulty" in value or value == "level"), None)
    groups: dict[str, dict] = {}
    current_question = ""
    current_topic = ""
    current_difficulty = "medium"
    for row in rows:
        question = _cell(row[q_idx]) if q_idx < len(row) else ""
        option = _cell(row[option_idx]) if option_idx < len(row) else ""
        answer = _cell(row[answer_idx]).casefold() if answer_idx is not None and answer_idx < len(row) else ""
        if question:
            current_question = question
            current_topic = _cell(row[topic_idx]) if topic_idx is not None and topic_idx < len(row) else ""
            current_difficulty = (_cell(row[difficulty_idx])
                                  if difficulty_idx is not None and difficulty_idx < len(row) else "") or "medium"
        if not current_question or not option:
            continue
        group = groups.setdefault(current_question, {
            "options": [], "correct": None, "topic": current_topic, "difficulty": current_difficulty,
        })
        if option not in group["options"]:
            group["options"].append(option)
        if answer.startswith("correct") or answer in ("✓", "✔", "yes", "true"):
            group["correct"] = group["options"].index(option)
    questions = []
    for question, group in groups.items():
        if group["correct"] is None or group["correct"] >= 4 or not 2 <= len(group["options"]) <= 4:
            continue
        options = group["options"][:4]
        options.extend(["N/A"] * (4 - len(options)))
        questions.append({
            "question_text": question,
            "options": options,
            "correct_option_index": group["correct"],
            "explanation": "Imported from the product question bank.",
            "difficulty": group["difficulty"] or "medium",
            "topic": group["topic"],
        })
    return questions


def parse_question_bank(content: bytes, filename: str, sheet_name: str = "") -> list[dict]:
    suffix = filename.rsplit(".", 1)[-1].casefold()
    if suffix == "csv":
        try:
            rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
        except UnicodeDecodeError as err:
            raise ValueError("The question-bank CSV must use UTF-8 encoding.") from err
        sheets = {"CSV": rows}
        selected = "CSV"
    elif suffix in ("xlsx", "xlsm"):
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException

        try:
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except (OSError, ValueError, KeyError, BadZipFile, InvalidFileException) as err:
            raise ValueError("The question-bank workbook could not be opened.") from err
        if not workbook.sheetnames:
            raise ValueError("The question-bank workbook has no sheets.")
        if sheet_name and sheet_name not in workbook.sheetnames:
            raise ValueError(f"Sheet {sheet_name!r} was not found. Available sheets: {', '.join(workbook.sheetnames)}")
        selected = sheet_name or workbook.sheetnames[0]
        sheets = {selected: list(workbook[selected].iter_rows(values_only=True))}
        workbook.close()
    else:
        raise ValueError("Upload an .xlsx, .xlsm, or .csv question bank.")

    rows = sheets[selected]
    if len(rows) < 2:
        raise ValueError("The selected question-bank sheet has no question rows.")
    header = [_header_key(value) for value in rows[0]]
    if any("option a" in value or "optiona" in value for value in header):
        questions = _parse_wide_rows(rows[1:], header)
    else:
        questions = _parse_stacked_rows(rows[1:], header)
        if not questions:
            questions = _parse_wide_rows(rows[1:], header)
    if not questions:
        raise ValueError("No complete multiple-choice questions with a marked correct answer were found.")
    if len(questions) > MAX_QUESTION_BANK_SIZE:
        raise ValueError(f"Question banks are limited to {MAX_QUESTION_BANK_SIZE} questions.")
    return questions


def save_question_bank(product: str, question_count: int, questions: list[dict]) -> dict:
    product = " ".join(product.split())
    key = product_key(product)
    if not product or len(product) > 200:
        raise ValueError("Product name is required and must be 200 characters or fewer.")
    if question_count < 1 or question_count > len(questions):
        raise ValueError(f"Question count must be between 1 and the bank size ({len(questions)}).")
    version = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    store = get_store()
    store.insert("employee_portal_question_bank", [
        {
            "id": str(uuid.uuid4()), "bank_version": version, "product_key": key,
            "question_text": question["question_text"], "options": question["options"],
            "correct_option_index": question["correct_option_index"],
            "correct_answers": question.get("correct_answers") or [question["correct_option_index"]],
            "explanation": question.get("explanation") or "", "difficulty": question.get("difficulty") or "medium",
            "topic": question.get("topic") or "", "created_at": now,
        }
        for question in questions
    ])
    configs = _products()
    configs[key] = {"product": product, "questionCount": question_count, "bankVersion": version}
    settings.set_setting(PRODUCTS_KEY, configs)
    return {"product": product, "questionCount": question_count, "bankQuestionCount": len(questions), "bankVersion": version}


def _assessment_source(assessment: dict) -> str:
    raw = assessment.get("question_source") if "question_source" in assessment else assessment.get("questionSource")
    value = str(raw or "bank").strip().casefold().replace("_", "-")
    if value in ("ai", "ai-questionnaire", "ai-questionaire", "ai questionnaire", "questionnaire", "generated"):
        return "ai"
    return "bank"


def _assessment_int(assessment: dict, names: tuple, default: int) -> int:
    for name in names:
        if assessment.get(name) is not None:
            try:
                return int(assessment[name])
            except (TypeError, ValueError):
                return default
    return default


def _assessment_config(assessment: Optional[dict]) -> dict:
    if not assessment:
        return {}
    config = assessment.get("config")
    return config if isinstance(config, dict) else {}


def _assessment_topics(assessment: Optional[dict]) -> list[str]:
    config = _assessment_config(assessment)
    raw = config.get("topics") or config.get("topicList") or config.get("topic_list") or []
    if isinstance(raw, str):
        raw = re.split(r"[,\n;]+", raw)
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [str(item).strip() for item in raw if str(item or "").strip()]


def _assessment_difficulty_mix(assessment: Optional[dict]) -> dict[str, int]:
    config = _assessment_config(assessment)
    raw = config.get("difficultyMix") or config.get("difficulty_mix") or {}
    if not isinstance(raw, dict):
        return {}
    mix = {}
    for key in ("easy", "medium", "hard"):
        try:
            value = max(0, int(raw.get(key) or 0))
        except (TypeError, ValueError):
            value = 0
        if value:
            mix[key] = value
    return mix


def _sample_bank_questions(questions: list[dict], count: int, assessment: Optional[dict],
                           rng, product: str) -> list[dict]:
    pool = questions
    topics = _assessment_topics(assessment)
    if topics:
        wanted = {topic.casefold() for topic in topics}
        matched = [question for question in questions
                   if str(question.get("topic") or "").strip().casefold() in wanted]
        if matched:
            pool = matched
    if count > len(pool):
        raise ValueError(f"The question bank for {product} has fewer than {count} matching questions.")
    mix = _assessment_difficulty_mix(assessment)
    if not mix:
        return rng.sample(pool, count)
    chosen: list[dict] = []
    for difficulty, wanted_count in mix.items():
        candidates = [question for question in pool
                      if str(question.get("difficulty") or "medium").strip().casefold() == difficulty]
        chosen.extend(rng.sample(candidates, min(wanted_count, len(candidates))))
    if len(chosen) < count:
        chosen_ids = {id(question) for question in chosen}
        remaining = [question for question in pool if id(question) not in chosen_ids]
        chosen.extend(rng.sample(remaining, count - len(chosen)))
    return chosen[:count]


def assign_product_test(employee: dict, config: dict, rng=None, assessment: Optional[dict] = None) -> dict:
    """Create the employee's delivery test in ``tests`` / ``test_questions``.

    Without ``assessment`` the product-question-bank behavior is byte-for-byte
    the legacy behavior. Slalom bootcamp callers pass their assessment row to
    override topic, title, question count, time limit and question source.
    """
    key = product_key(employee.get("product"))
    if assessment:
        source = _assessment_source(assessment)
        count = _assessment_int(assessment, ("question_count", "questionCount"), int(config["questionCount"]))
        topic_id = str(assessment.get("topic_id") or assessment.get("topicId") or accounts.PRODUCT_ASSESSMENT_TOPIC_ID)
        topic_title = str(assessment.get("topic_title") or assessment.get("topicTitle")
                           or assessment.get("title") or config["product"])
        subject_id = str(assessment.get("subject_id") or assessment.get("subjectId") or "resource-subject")
        subject_title = str(assessment.get("subject_title") or assessment.get("subjectTitle") or "Bootcamp Assessment")
        difficulty = str(assessment.get("difficulty") or "medium")
        time_limit = _assessment_int(assessment, ("time_limit_seconds", "timeLimitSeconds"), max(1800, count * 72))
    else:
        source = "bank"
        count = int(config["questionCount"])
        topic_id = accounts.PRODUCT_ASSESSMENT_TOPIC_ID
        topic_title = config["product"]
        subject_id = "resource-subject"
        subject_title = "Product Assessment"
        difficulty = "medium"
        time_limit = max(1800, count * 72)

    if count < 1:
        raise ValueError("An assessment must have at least one question.")
    if source == "bank":
        questions = _bank_questions(key, config["bankVersion"])
        chosen = _sample_bank_questions(
            questions, count, assessment, rng or random.SystemRandom(), config["product"]
        )
    else:
        generated = question_bank.generate_ai_questions(subject_title, topic_title, difficulty, count)
        if len(generated) < count:
            raise RuntimeError("The assessment could not generate enough questions.")
        chosen = [{
            "question_text": item["question"], "options": item["options"],
            "correct_option_index": item["correctIndex"], "explanation": item.get("explanation") or "",
            "difficulty": item.get("difficulty") or difficulty,
        } for item in generated[:count]]

    store = get_store()
    employee_uuid = accounts.employee_uuid(employee["employee_id"])
    if not employee_uuid:
        raise RuntimeError(f"Could not resolve employee account {employee['employee_id']}.")
    test = store.first("tests", {"employee_id": employee_uuid, "topic_id": topic_id})
    now = datetime.now(timezone.utc).isoformat()
    if test:
        employee_tests.archive_as_history(test["id"])
        store.delete("test_attempts", {"test_id": test["id"]})
        store.delete("test_questions", {"test_id": test["id"]})
        store.update("tests", {
            "employee_code": employee["employee_id"], "topic_title": topic_title,
            "subject_id": subject_id, "subject_title": subject_title,
            "difficulty": difficulty, "total_questions": count, "time_limit_seconds": time_limit,
            "status": "pending", "current_question_index": 0, "started_at": None, "completed_at": None,
            "in_progress": None, "session_recording_url": None, "proctoring": None,
            "score_correct": None, "score_total": None, "score_percent": None, "ai_analysis": None,
        }, {"id": test["id"]})
        test_id = test["id"]
    else:
        test_id = str(uuid.uuid4())
        store.insert("tests", {
            "id": test_id, "employee_id": employee_uuid, "employee_code": employee["employee_id"],
            "topic_id": topic_id, "subject_id": subject_id,
            "topic_title": topic_title, "subject_title": subject_title, "difficulty": difficulty,
            "total_questions": count, "time_limit_seconds": time_limit, "status": "pending",
            "current_question_index": 0, "created_at": now,
        })
    store.insert("test_questions", [
        {
            "id": str(uuid.uuid4()), "test_id": test_id, "question_index": index,
            "question_text": question["question_text"], "options": question["options"],
            "correct_option_index": question["correct_option_index"], "explanation": question.get("explanation") or "",
            "correct_answers": question.get("correct_answers") or [question["correct_option_index"]],
            "difficulty": question.get("difficulty") or difficulty,
            "topic_id": topic_id, "topic_title": topic_title, "created_at": now,
        }
        for index, question in enumerate(chosen)
    ])
    result = {"testId": test_id, "questionCount": count}
    if assessment:
        result["topicId"] = topic_id
    return result


def delete_portal_employees(employee_ids: list[str]) -> int:
    ids = list(dict.fromkeys(str(employee_id or "").strip() for employee_id in employee_ids))
    if not ids or any(not employee_id for employee_id in ids):
        raise ValueError("Select at least one valid employee.")
    if len(ids) > 500:
        raise ValueError("Delete no more than 500 employees at a time.")

    store = get_store()
    employees = store.select(
        "employees",
        {"employee_id": ids},
        ["id", "employee_id", "role", "product_qb_eligible"],
    )
    eligible = [
        row for row in employees
        if row.get("role") == "employee" and row.get("product_qb_eligible")
    ]
    if len(eligible) != len(ids):
        found = {str(row["employee_id"]).casefold() for row in eligible}
        missing = [employee_id for employee_id in ids if employee_id.casefold() not in found]
        raise LookupError(f"Employee portal account(s) were not found: {', '.join(missing)}")

    employee_uuids = [row["id"] for row in eligible]
    tests = store.select("tests", {"employee_id": employee_uuids}, ["id"])
    test_ids = [row["id"] for row in tests]
    for test_id in test_ids:
        test_video.delete(str(test_id))
        storage.remove_prefix("backups", f"{test_id}-")

    store.delete("test_attempts", {"employee_id": employee_uuids})
    if test_ids:
        store.delete("assessment_attempts", {"test_id": test_ids})
        store.delete("test_attempts", {"test_id": test_ids})
        store.delete("test_questions", {"test_id": test_ids})
        store.delete("tests", {"id": test_ids})
    deleted = store.delete("employees", {"id": employee_uuids})
    if deleted != len(eligible):
        raise RuntimeError(f"Deleted {deleted} of {len(eligible)} selected employee portal accounts.")
    return deleted


def _assignment_uses_bank(test_id: str, bank_questions: list[dict]) -> bool:
    assigned = get_store().select(
        "test_questions",
        {"test_id": test_id},
        ["question_text", "options", "correct_option_index", "correct_answers"],
    )
    bank_items = {
        (
            question["question_text"],
            tuple(question["options"]),
            int(question["correct_option_index"]),
            tuple(question.get("correct_answers") or [question["correct_option_index"]]),
        )
        for question in bank_questions
    }
    return bool(assigned) and all(
        (
            question["question_text"],
            tuple(question["options"]),
            int(question["correct_option_index"]),
            tuple(question.get("correct_answers") or [question["correct_option_index"]]),
        ) in bank_items
        for question in assigned
    )


def _question_source(details: dict) -> str:
    raw = details.get("questionType")
    if raw is None:
        raw = details.get("questionSource")
    if raw is None:
        raw = details.get("question_type")
    if raw is None:
        raw = details.get("question_source")
    if raw is None:
        raw = details.get("assessmentMode")
    if raw is None:
        raw = details.get("mode")
    if raw is None:
        raw = details.get("aiQuestionnaire")
    if raw is None:
        raw = details.get("ai_questionnaire")
    if isinstance(raw, str):
        value = raw.strip().casefold()
    elif isinstance(raw, bool):
        value = "ai" if raw else "bank"
    else:
        value = ""
    if value in ("bank", "product-bank", "product_question_bank", "product question bank"):
        return "bank"
    if value in ("ai", "ai-questionnaire", "ai-questionaire", "ai questionnaire", "ai questionaire",
                 "questionnaire", "questionaire", "generated"):
        return "ai"
    if not value:
        return "ai"
    raise ValueError("Question source must be AI Questionnaire or Product Question Bank.")


def provision_employee(details: dict, assessment: Optional[dict] = None) -> dict:
    """Provision an employee and, when supplied, honor a Slalom assessment.

    The optional assessment is resolved lazily so the legacy Infinite path has
    no dependency on the Slalom service and keeps its existing behavior.
    """
    if assessment is None:
        raw_assessment_id = next((
            details.get(field) for field in ("assessmentId", "assessment_id", "bootcampAssessmentId")
            if details.get(field)
        ), None)
        if raw_assessment_id and tenancy.current_client() == "slalom":
            from services import slalom_bootcamp

            assessment = slalom_bootcamp.get_assessment(str(raw_assessment_id), active_only=True)
    if assessment is not None and tenancy.current_client() != "slalom":
        assessment = None

    employee_id = str(details.get("employee_id") or "").strip()
    full_name = str(details.get("full_name") or "").strip()
    email = str(details.get("email") or "").strip().lower()
    product = " ".join(str(details.get("product") or "").split())
    designation = str(details.get("designation") or "").strip()
    department = str(details.get("department") or "").strip()
    question_source = _question_source(details)
    assessment_source = None
    if assessment is not None:
        assessment_source = _assessment_source(assessment)
        question_source = assessment_source
    if not employee_id or len(employee_id) > 40 or not re.fullmatch(r"[A-Za-z0-9._-]+", employee_id):
        raise ValueError("Employee ID is required and may contain only letters, numbers, periods, underscores, and hyphens.")
    if not full_name or len(full_name) > 120:
        raise ValueError("Name is required and must be 120 characters or fewer.")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
        raise ValueError("A valid employee email address is required.")
    config = None
    if assessment is not None:
        count = _assessment_int(assessment, ("question_count", "questionCount"), 10)
        if count < 1:
            raise ValueError("An assessment must have at least one question.")
        if assessment_source == "bank":
            product = " ".join(str(assessment.get("question_bank_product") or assessment.get("title") or "").split())
            if not product:
                raise ValueError("Product is required when using the product question bank.")
            configs = _products()
            config = configs.get(product_key(product))
            if not config:
                raise ValueError(f"No question bank is configured for product {product!r}.")
            product = config["product"]
            config = {**config, "questionCount": count}
        else:
            product = accounts.AI_QUESTIONNAIRE_PRODUCT
            config = {"product": product, "questionCount": count, "bankVersion": None}
    elif question_source == "bank":
        configs = _products()
        config = configs.get(product_key(product)) if product else None
        if not product:
            raise ValueError("Product is required when using the product question bank.")
        if not config:
            raise ValueError(f"No question bank is configured for product {product!r}.")
        product = config["product"]
    else:
        product = accounts.AI_QUESTIONNAIRE_PRODUCT
        config = None
    topic_id = str(assessment.get("topic_id") or assessment.get("topicId") or accounts.PRODUCT_ASSESSMENT_TOPIC_ID) if assessment else accounts.PRODUCT_ASSESSMENT_TOPIC_ID
    existing = accounts.get_account(employee_id)
    if existing and existing.get("role") != "employee":
        raise ValueError("This Employee ID is already assigned to a non-employee account.")
    existing_test = None
    bank_questions = None
    if existing and config is not None:
        employee_uuid = accounts.employee_uuid(employee_id)
        if employee_uuid:
            existing_test = get_store().first(
                "tests", {"employee_id": employee_uuid, "topic_id": topic_id},
                ["id", "status", "topic_title", "total_questions"],
            )
            if existing_test and assessment_source != "ai":
                bank_questions = _bank_questions(product_key(config["product"]), config["bankVersion"])
    product_changed = bool(existing and config is not None and product and existing.get("product") and product_key(existing.get("product")) != product_key(product))
    if assessment is not None and assessment_source == "ai":
        assignment_matches = bool(
            existing_test and not product_changed
            and int(existing_test.get("total_questions") or 0) == int(config["questionCount"])
            and get_store().count("test_questions", {"test_id": existing_test["id"]}) == int(config["questionCount"])
        )
    else:
        assignment_matches = bool(
            config is not None and existing_test and not product_changed
            and product_key(existing_test.get("topic_title")) == product_key(config["product"])
            and int(existing_test.get("total_questions") or 0) == int(config["questionCount"])
            and get_store().count("test_questions", {"test_id": existing_test["id"]}) == int(config["questionCount"])
            and bank_questions is not None
            and _assignment_uses_bank(existing_test["id"], bank_questions)
        )
    if existing_test and config is not None and not assignment_matches and existing_test.get("status") == "in_progress":
        raise ValueError("This employee has an in-progress assessment. Finish it before changing the product assignment.")
    if existing:
        needs_initial_password = not accounts.has_password(existing)
        default_hash, default_salt = accounts.hash_password(employee_id) if needs_initial_password else (None, None)
        default_password_active = needs_initial_password or accounts.verify_password(
            employee_id, existing.get("password_salt") or "", existing.get("password_hash") or ""
        )
        account = {
            **existing, "full_name": full_name, "email": email, "designation": designation,
            "department": department or existing.get("department") or "general",
            "product": product, "role": "employee",
            "product_qb_eligible": True, "assessment_only": config is not None,
        }
        if existing.get("email", "").strip().casefold() != email.casefold():
            account["email_verified"] = False
        if needs_initial_password:
            account.update({
                "password_hash": default_hash, "password_salt": default_salt, "is_first_login": False,
            })
        account["is_first_login"] = False
    else:
        needs_initial_password = True
        default_password_active = True
        password_hash, password_salt = accounts.hash_password(employee_id)
        account = {
            "employee_id": employee_id, "full_name": full_name, "email": email, "designation": designation,
            "department": department or "general", "role": "employee", "product": product,
            "product_qb_eligible": True, "assessment_only": config is not None, "is_first_login": False, "email_verified": False,
            "password_hash": password_hash, "password_salt": password_salt,
            "xp_points": 0, "streak_days": 0, "skill_level": "beginner", "ai_readiness_score": 0,
        }
    if not accounts.upsert_account(account):
        raise RuntimeError(f"Could not save employee account {employee_id}.")
    saved = accounts.get_account(employee_id)
    if not saved:
        raise RuntimeError(f"Employee account {employee_id} was not available after saving.")
    if config is not None:
        if assignment_matches and existing_test:
            assignment = {"testId": existing_test["id"], "questionCount": int(existing_test["total_questions"]) }
        else:
            try:
                assignment = assign_product_test(saved, config, assessment=assessment)
            except Exception:
                if not existing:
                    get_store().delete("employees", {"employee_id": employee_id})
                raise
    else:
        assignment = {"testId": None, "questionCount": 0}
    result = {
        "employeeId": saved["employee_id"], "name": saved["full_name"], "email": saved["email"],
        "designation": saved["designation"], "product": saved["product"],
        "firstLoginPassword": employee_id if default_password_active else None,
        "testId": assignment["testId"], "questionCount": assignment["questionCount"],
        "created": existing is None, "questionSource": question_source,
    }
    if assessment is not None:
        result["assessmentId"] = assessment.get("id")
        result["topicId"] = topic_id
    return result


def parse_employee_upload(content: bytes, filename: str, question_source: str | None = None) -> list[dict]:
    suffix = filename.rsplit(".", 1)[-1].casefold()
    if suffix == "csv":
        try:
            rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
        except UnicodeDecodeError as err:
            raise ValueError("The roster CSV must use UTF-8 encoding.") from err
    elif suffix in ("xlsx", "xlsm"):
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException

        try:
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except (OSError, ValueError, KeyError, BadZipFile, InvalidFileException) as err:
            raise ValueError("The employee roster workbook could not be opened.") from err
        rows = list(workbook.active.iter_rows(values_only=True))
        workbook.close()
    else:
        raise ValueError("Upload an .xlsx, .xlsm, or .csv employee roster.")
    if not rows:
        raise ValueError("The employee roster is empty.")
    headers = [_header_key(cell) for cell in rows[0]]

    def column(*names):
        return next((index for index, header in enumerate(headers) if header in names), None)

    indices = {
        "employee_id": column("emp id", "employee id", "tpm id employee id", "id"),
        "full_name": column("name", "emp name", "full name"),
        "email": column("nokia email id", "email", "email id", "employee email"),
        "designation": column("role", "designation", "job role"),
        "product": column("product", "product name"),
    }
    if any(indices[name] is None for name in ("employee_id", "full_name", "email")):
        raise ValueError("Roster columns must include Emp ID, Name, and Email. Role/Designation and Product are optional.")
    source = (question_source or "").strip().casefold()
    if source in ("bank", "product-bank", "product_question_bank", "product question bank"):
        source = "bank"
    elif source in ("ai", "ai-questionnaire", "ai-questionaire", "ai questionnaire", "ai questionaire",
                    "questionnaire", "questionaire", "generated"):
        source = "ai"
    elif source:
        raise ValueError("Question source must be AI Questionnaire or Product Question Bank.")
    if source == "bank" and indices["product"] is None:
        raise ValueError("Roster columns must include Product when using the product question bank.")
    records = []
    for line, row in enumerate(rows[1:], start=2):
        if not any(_cell(value) for value in row):
            continue
        product = _cell(row[indices["product"]]) if indices["product"] is not None and indices["product"] < len(row) else ""
        records.append({
            **{name: _cell(row[index]) if index is not None and index < len(row) else "" for name, index in indices.items()},
            "questionType": source or "ai",
            "_row": line,
        })
    if not records:
        raise ValueError("The employee roster has no employee rows.")
    if len(records) > 500:
        raise ValueError("Upload no more than 500 employees at a time.")
    return records
