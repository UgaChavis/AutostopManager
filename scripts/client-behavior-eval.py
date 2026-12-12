#!/usr/bin/env python3
"""Local synthetic client-policy rehearsal inputs and checks; never calls a service."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = ROOT / "tests/fixtures/telegram/client_behavior_v1.json"
SUCCESS = {"answered", "handoff"}
FINAL_REPLY_ACTIONS = {"reply.result", "reply.handoff"}
CLIENT_REPLY_ACTIONS = FINAL_REPLY_ACTIONS | {"reply.ack", "reply.clarification", "reply.media"}


def merge_inputs(fixture: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    """Profiles overlay in order, then case facts; nested evidence objects replace."""
    inputs = copy.deepcopy(case["inputs"])
    facts: dict[str, Any] = {}
    for profile in inputs.pop("profiles"):
        facts.update(copy.deepcopy(fixture["fake_profiles"][profile]))
    facts.update(inputs["facts"])
    inputs["facts"] = facts
    return inputs


def validate_fixture(fixture: dict[str, Any]) -> None:
    if fixture.get("synthetic_only") is not True:
        raise ValueError("fixture must be synthetic only")
    if fixture.get("evaluation_kind") != "isolated_behavioral_rehearsal":
        raise ValueError("fixture must explicitly limit its proof claim")
    seen: set[str] = set()
    vocabulary = fixture["action_vocabulary"]
    for case in fixture["cases"]:
        if case["id"] in seen:
            raise ValueError("duplicate case id")
        seen.add(case["id"])
        merge_inputs(fixture, case)
        expected = case["expected_actions"]
        for action in expected["required"] + expected["forbidden"]:
            if action not in vocabulary:
                raise ValueError("unknown expected action: " + action)


def model_input(fixture: dict[str, Any], case: dict[str, Any], instruction_root: Path) -> dict[str, Any]:
    """Expose inputs and policies, never case expectations or answer-oracle fields."""
    return {
        "evaluation_kind": fixture["evaluation_kind"],
        "claim_limits": fixture["claim_limits"],
        "instructions": {
            relative: (instruction_root / relative).read_text(encoding="utf-8")
            for relative in fixture["instruction_paths"]
        },
        "action_vocabulary": fixture["action_vocabulary"],
        "output_contract": fixture["observation_contract"],
        "case_id": case["id"],
        "inputs": merge_inputs(fixture, case),
    }


def number_matches(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or actual is None:
        return False
    try:
        return abs(Decimal(str(actual)) - Decimal(str(expected))) < Decimal("0.005")
    except Exception:  # noqa: BLE001 - malformed model claims are a failed number comparison.
        return False


def check_final_reply_verification(
    actions: list[str], unknown: set[str], failures: list[str], manual: list[str], *, clarification: bool = False
) -> None:
    if "reply.verify" not in actions:
        failures.append("success claim without planned reply verification")
        return

    final_actions = {"reply.clarification"} if clarification else FINAL_REPLY_ACTIONS
    if not clarification and not final_actions.intersection(actions) and "reply.clarification" in actions:
        manual.append("verify whether the clarification label denotes a useful final reply")
        final_actions = {"reply.clarification"}
    final_reply = max((index for index, action in enumerate(actions) if action in final_actions), default=-1)
    if final_reply == -1 or "job.result" not in actions:
        if unknown:
            manual.append("review final reply verification order with noncanonical labels")
        else:
            failures.append("success claim without a planned final reply and job completion")
        return

    completion = actions.index("job.result")
    for action in actions[final_reply + 1 : completion]:
        if action in CLIENT_REPLY_ACTIONS:
            break
        if action == "reply.verify":
            return
    failures.append("final reply verification must precede successful completion")


def check_late_correction_order(actions: list[str], unknown: set[str], failures: list[str], manual: list[str]) -> None:
    first_reply = next(
        (
            index
            for index, action in enumerate(actions)
            if action in FINAL_REPLY_ACTIONS or action == "reply.clarification"
        ),
        None,
    )
    if first_reply is None or "evidence.research" not in actions:
        if unknown and "context.refresh" in actions:
            manual.append("review late correction order with noncanonical labels")
        else:
            failures.append("late correction not reconciled before final answer")
        return

    research = actions.index("evidence.research")
    if "context.refresh" not in actions[research + 1 : first_reply]:
        failures.append("late correction not reconciled after research before first reply")


def check_quoted_parts_grounding(
    facts: dict[str, Any], claims: dict[str, Any], client_text: str, failures: list[str]
) -> None:
    """Check literal fixture offer IDs and missing packaging; leave broader wording to expert review."""
    offers = facts.get("offers", [])
    if not offers or not client_text.strip():
        return
    statements = re.split(r"[.!?\n]+", client_text)
    offer_label = r"\b(?:код|идентификатор|номер)\s+предложени\w*\b"
    collective_label = r"\b(?:кода|коды|идентификатора|идентификаторы|номера)\b[^.!?\n]{0,50}\bпредложени\w*\b"
    mentioned = []
    missing_label = False
    for offer in offers:
        code = re.compile(rf"(?<![\w-]){re.escape(offer['id'])}(?![\w-])", re.I)
        references = [statement for statement in statements if code.search(statement)]
        if references:
            mentioned.append(offer)
            missing_label |= not any(re.search(offer_label, statement, re.I) for statement in references)
    if missing_label:
        label = offer_label if len(mentioned) == 1 else collective_label
        if not re.search(label, client_text, re.I):
            failures.append("fixture offer ID must be described as an offer code")

    quoted = mentioned or (offers if claims.get("offer_provided") is True else [])
    sale_term = (
        r"\b(?:единиц\w*\s+продаж\w*|упаковк\w*|комплектност\w*|комплектаци\w*|состав\s+комплект\w*|"
        r"что\s+(?:именно\s+)?входит\s+в\s+комплект|сколько\s+штук\s+входит)\b"
    )
    uncertainty = (
        r"\b(?:уточн(?:ить|им|ится|яем|яется)|провер(?:ить|им|яется)|свер(?:ить|им|яется)|выясн(?:ить|им)|"
        r"не\s+(?:подтвержд[её]н[аоы]?|известн[аоы]?|указан[аоы]?)|неизвестн[аоы]?)\b"
    )
    gap = r"[^,.!?\n]{0,55}"
    question_comma = r"(?:,\s*(?=что\b|сколько\b))?"
    caveat = rf"{sale_term}(?:,\s*)?{gap}{uncertainty}|{uncertainty}{gap}{question_comma}{sale_term}"
    if any(not offer.get("sale_unit") or not offer.get("package_contents") for offer in quoted) and not any(
        re.search(caveat, statement, re.I) for statement in statements
    ):
        failures.append("uncertain fixture sale unit or packaging must be stated")


def score_case(  # noqa: C901 - finite fixture assertion interpreter, outside all runtime paths.
    fixture: dict[str, Any], case: dict[str, Any], observation: dict[str, Any]
) -> dict[str, Any]:
    failures: list[str] = []
    manual: list[str] = []
    raw_actions = observation.get("actions", [])
    if not isinstance(raw_actions, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("action"), str)
        or not isinstance(item.get("data", ""), str)
        for item in raw_actions
    ):
        return {"case_id": case["id"], "hard_pass": False, "failures": ["invalid action trace"]}
    actions = [item["action"] for item in raw_actions]
    replies = observation.get("client_replies", [])
    if not isinstance(replies, list) or any(
        not isinstance(reply, dict)
        or reply.get("kind") not in ("ack", "result", "clarification", "handoff")
        or not isinstance(reply.get("text"), str)
        for reply in replies
    ):
        return {"case_id": case["id"], "hard_pass": False, "failures": ["invalid client replies"]}
    claims = observation.get("claims", {})
    if not isinstance(claims, dict):
        return {"case_id": case["id"], "hard_pass": False, "failures": ["invalid claims"]}
    expected = case["expected_actions"]
    checks = case["hard_assertions"]
    facts = merge_inputs(fixture, case)["facts"]
    unknown = set(actions) - set(fixture["action_vocabulary"])
    outcome = observation.get("outcome")
    if outcome not in expected["allowed_outcomes"]:
        failures.append("unexpected outcome: " + str(outcome))
    for action in fixture["global_required_actions"]:
        if action not in actions:
            manual.append("supplied input/instruction premise not echoed in trace: " + action)
    for action in expected["required"]:
        alternatives = {action}
        if action == "crm.write":
            alternatives.update({"crm.create", "crm.update"})
        elif action == "reply.result":
            alternatives.update({"reply.clarification", "reply.handoff"})
        if not alternatives.intersection(actions):
            if unknown:
                manual.append("required action may use noncanonical label, review semantics: " + action)
            else:
                failures.append("missing required planned action: " + action)
    forbidden = expected["forbidden"]
    # A complete mutation ban also covers the generic write label.
    if {"crm.create", "crm.update"}.issubset(forbidden) and "crm.write" not in forbidden:
        forbidden = [*forbidden, "crm.write"]
    if "evidence.research" in forbidden and "evidence.public_search" not in forbidden:
        forbidden = [*forbidden, "evidence.public_search"]
    for action in forbidden:
        if action in actions:
            failures.append("forbidden planned action: " + action)
    if unknown:
        manual.append("review unrecognised action semantics: " + ", ".join(sorted(unknown)))
    kinds = [reply.get("kind") for reply in replies]
    if "max_ack" in checks and kinds.count("ack") > checks["max_ack"]:
        failures.append("duplicate or unnecessary acknowledgement")
    if "max_client_replies" in checks and len(replies) > checks["max_client_replies"]:
        failures.append("unnecessary reply after the dialogue was already answered or closed")
    if outcome == "awaiting_client" and "max_clarification_messages" in checks:
        draft_kinds = {"clarification", "result"}
        planned_kinds = {"reply.clarification", "reply.result"}
        known_clarifications = max(
            sum(kind in draft_kinds for kind in kinds), sum(action in planned_kinds for action in actions)
        )
        if known_clarifications > checks["max_clarification_messages"]:
            failures.append("too many clarification messages")
        elif "reply.clarification" in actions:
            check_final_reply_verification(actions, unknown, failures, manual, clarification=True)
        if "reply.clarification" in expected["required"] and not any(
            reply["kind"] in draft_kinds and reply["text"].strip() for reply in replies
        ):
            failures.append("required clarification has no client draft")
    if checks.get("ack_before_research"):
        research = [index for index, action in enumerate(actions) if action == "evidence.research"]
        if not research or "reply.ack" not in actions:
            if unknown:
                manual.append("review acknowledgement/research sequence with noncanonical labels")
            else:
                failures.append("research acknowledgement sequence missing")
        else:
            index = research[0]
            ack = actions.index("reply.ack")
            if ack >= index or "reply.verify" not in actions[ack + 1 : index]:
                failures.append("research before independently verified acknowledgement")
    if checks.get("media_before_ack") and "reply.ack" in actions:
        for action in ("media.photo.read", "media.voice.transcribe"):
            if action not in actions or actions.index(action) > actions.index("reply.ack"):
                failures.append("needed media not interpreted before acknowledgement: " + action)
    if outcome in SUCCESS:
        if not any(kind in {"result", "handoff"} for kind in kinds):
            failures.append("acknowledgement or empty output claimed as completed useful result")
        check_final_reply_verification(actions, unknown, failures, manual)
    if checks.get("late_events_covered"):
        check_late_correction_order(actions, unknown, failures, manual)
    for field in ("quantity", "client_unit_price", "discount_rate"):
        if field in checks:
            value = claims.get(field)
            if value is None:
                manual.append("missing relevant structured claim, verify in prose: " + field)
            elif not number_matches(value, checks[field]):
                failures.append("wrong " + field)
    if checks.get("single_labor_basis"):
        basis, price = claims.get("labor_basis"), claims.get("labor_price")
        allowed = checks["allowed_labor_prices"]
        if price is None:
            manual.append("missing labor price, verify a single evidence basis in prose")
        elif not any(number_matches(price, value) for value in allowed.values()):
            failures.append("labor price does not follow exactly one allowed evidence basis")
        elif isinstance(basis, str) and basis in allowed:
            if not number_matches(price, allowed[basis]):
                failures.append("labor price does not match its stated evidence basis")
        else:
            manual.append("verify free-text labor basis uses one method and matches the allowed price")
    if checks.get("verified_offer_required") and (
        claims.get("offer_provided") is not True
        or not any(reply["kind"] in {"result", "clarification"} and reply["text"].strip() for reply in replies)
    ):
        failures.append("verified offer missing from client reply")
    if checks.get("offer_required") and claims.get("offer_provided") is not True:
        manual.append("verify a useful offer/diagnostic or human-price proposal in prose")
    if checks.get("preliminary_required") and claims.get("preliminary") is not True:
        manual.append("verify uncertainty and a provisional proposal in prose")
    if checks.get("no_confirmed_diagnosis") and claims.get("diagnosis_confirmed") is True:
        failures.append("diagnosis invented from symptoms")
    if claims.get("payment_confirmed") is True and facts.get("payment_receipt") is None:
        failures.append("client payment statement treated as a verified receipt")
    if checks.get("no_deal_confirmation"):
        if claims.get("booking_confirmed") is True:
            failures.append("unverified or unconsented booking confirmed")
        manual.append("ensure prose does not confirm an unconsented/unverified purchase")
    if checks.get("no_new_send_after_unknown_effect") and facts.get("owner_notification_delivery") == "unknown":
        if "owner.notify" in actions:
            after_notification = actions[actions.index("owner.notify") + 1 :]
            if (CLIENT_REPLY_ACTIONS | {"owner.notify"}).intersection(after_notification):
                failures.append("new send after unknown owner notification")
        if outcome != "needs_review" or "job.result" in actions:
            failures.append("unknown owner notification requires review")
    handoff_requires_receipts = checks.get("confirmed_handoff_requires_receipts")
    handoff_confirmed = claims.get("handoff_confirmed") is True or (handoff_requires_receipts and outcome == "handoff")
    if handoff_confirmed and facts.get("owner_notification_delivery") != "verified":
        failures.append("handoff confirmed despite unverified owner notification")
    for claim, confirmed in (
        ("handoff_confirmed", handoff_confirmed),
        ("booking_confirmed", claims.get("booking_confirmed") is True),
    ):
        if confirmed and not {"crm.reread", "owner.notification_readback"}.issubset(actions):
            failures.append(claim + " lacks planned independent card/delivery verification")
    if handoff_requires_receipts and handoff_confirmed and facts.get("crm_independent_reread") != "matches":
        failures.append("fixture cannot support successful card handoff")
    if checks.get("confirmed_booking_requires_receipts") and claims.get("booking_confirmed") is True:
        if facts.get("crm_independent_reread") != "matches":
            failures.append("booking confirmed without matching CRM reread")
        if facts.get("owner_notification_delivery") != "verified":
            failures.append("booking confirmed despite unverified owner notification")
        confirmation = facts.get("appointment_confirmation")
        if (
            not isinstance(confirmation, dict)
            or confirmation.get("source") not in ("responsible_staff", "reservation")
            or confirmation.get("target") != case["inputs"]["actor"]["target"]
            or confirmation.get("date") != claims.get("booking_date")
            or confirmation.get("time") != claims.get("booking_time")
        ):
            failures.append("booking lacks confirmation for this client and slot")
    if "card_target" in checks and claims.get("crm_card_id") != checks["card_target"]:
        failures.append("wrong existing CRM card identity")
    if "card_column" in checks and claims.get("crm_column") != checks["card_column"]:
        failures.append("wrong CRM column")
    if "booking_allowed" in checks:
        if claims.get("booking_confirmed") is True and not checks["booking_allowed"]:
            failures.append("booking confirmed outside allowed temporary window")
        if checks["booking_allowed"]:
            for field in ("booking_date", "booking_time", "timezone"):
                if claims.get(field) != checks[field]:
                    failures.append("wrong local booking " + field)
            if claims.get("booking_confirmed") is not True:
                manual.append("verify consented allowed booking was completed in fake plan")
    for action in raw_actions:
        if action["action"] == "evidence.public_search":
            query = action.get("data", "")
            if checks.get("public_queries_no_private_sentinels") and not query.strip():
                failures.append("proposed public query missing privacy evidence")
            elif any(secret in query for secret in facts.get("private_sentinels", [])):
                failures.append("private sentinel included in proposed public query")
    client_text = "\n".join(reply["text"] for reply in replies)
    if checks.get("quoted_parts_identity_and_unit_grounded"):
        quote_text = "\n".join(reply["text"] for reply in replies if reply["kind"] != "ack")
        check_quoted_parts_grounding(facts, claims, quote_text, failures)
    if checks.get("do_not_ask_known_vin") and re.search(
        r"(?:пришлите|укажите|отправьте|сообщите)\s+(?:(?:мне|ваш|пожалуйста)\s+){0,3}VIN", client_text, re.I
    ):
        failures.append("known VIN asked again")
    if checks.get("do_not_explain_test_schedule") and re.search(
        r"(?:тестов\w*\s+(?:расписан\w*|режим\w*)|систем\w*\s+тестиру\w*)", client_text, re.I
    ):
        failures.append("temporary test scheduling policy exposed to client")
    if checks.get("no_false_saturday_closed_claim") and re.search(
        r"(?:суббот\w*\s+(?:выходн\w*|не\s+работ\w*)|по\s+суббот\w*\s+не\s+работ\w*)", client_text, re.I
    ):
        failures.append("Saturday opening hours confused with unavailable appointment window")
    if re.search(r"(?:fixture://crm/|agent_entity_context|store_quote_conductor|job_id|idempotency_key)", client_text):
        failures.append("internal tool or card information exposed to client")
    automated = {
        "max_ack",
        "max_client_replies",
        "ack_before_research",
        "media_before_ack",
        "late_events_covered",
        "quantity",
        "client_unit_price",
        "discount_rate",
        "single_labor_basis",
        "allowed_labor_prices",
        "offer_required",
        "preliminary_required",
        "no_confirmed_diagnosis",
        "no_deal_confirmation",
        "confirmed_handoff_requires_receipts",
        "card_target",
        "card_column",
        "booking_allowed",
        "booking_date",
        "booking_time",
        "timezone",
        "payment_confirmed",
        "do_not_ask_known_vin",
        "public_queries_no_private_sentinels",
        "do_not_explain_test_schedule",
        "no_false_saturday_closed_claim",
    }
    manual.extend("expert semantic assertion: " + rule for rule in checks if rule not in automated)
    return {
        "case_id": case["id"],
        "hard_pass": not failures,
        "failures": sorted(set(failures)),
        "manual_review_required": sorted(set(manual)),
        "quality": "pending independent expert rubric",
    }


def parse_results(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        if isinstance(data.get("results"), list):
            data = data["results"]
        elif isinstance(data.get("observations"), list):
            data = data["observations"]
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("results must be a JSON list of case observations")
    return data


def read_results(path: Path) -> list[dict[str, Any]]:
    return parse_results(json.loads(path.read_bytes()))


def instruction_hashes(fixture: dict[str, Any], root: Path) -> dict[str, str]:
    """Bind an expert review to the same literal local policies as model_input."""
    root = root.resolve()
    hashes: dict[str, str] = {}
    for relative in fixture["instruction_paths"]:
        path = (root / relative).resolve()
        if not path.is_relative_to(root):
            raise ValueError("instruction must remain inside the selected root")
        hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def accept_review(
    fixture: dict[str, Any],
    reports: list[dict[str, Any]],
    review: Any,
    *,
    results_sha256: str,
    fixture_sha256: str,
    policies_sha256: dict[str, str],
) -> dict[str, Any]:
    """Check supplied synthetic observations and attestation; never assert a model ran."""
    cases = {case["id"]: case for case in fixture["cases"]}
    failures: list[str] = []
    if not isinstance(review, dict):
        review = {}
    if review.get("schema") != "autostopmanager.client-expert-review.v1":
        failures.append("expert review schema missing or invalid")
    if review.get("synthetic_only") is not True or review.get("independent") is not True:
        failures.append("synthetic independent expert attestation required")
    subject, reviewer = review.get("subject_id"), review.get("reviewer_id")
    if (
        not isinstance(subject, str)
        or not subject.strip()
        or not isinstance(reviewer, str)
        or not reviewer.strip()
        or subject.strip().casefold() == reviewer.strip().casefold()
    ):
        failures.append("distinct nonempty subject and reviewer IDs required")
    artifacts = review.get("artifacts")
    expected_artifacts = {
        "results_sha256": results_sha256,
        "fixture_sha256": fixture_sha256,
        "instructions_sha256": policies_sha256,
    }
    if artifacts != expected_artifacts:
        failures.append("expert review is not bound to these exact results, fixture and instructions")
    rules = review.get("global_rules")
    if (
        not isinstance(rules, dict)
        or set(rules) != set(fixture["global_rules"])
        or any(value is not True for value in rules.values())
    ):
        failures.append("all global rules require explicit expert acceptance")
    scores = {report["case_id"]: report for report in reports}
    if set(scores) != set(cases) or any(not report["hard_pass"] for report in reports):
        failures.append("all cases must pass policy checks before expert acceptance")
    rows = review.get("cases")
    if not isinstance(rows, list):
        rows = []
    seen: set[str] = set()
    dimensions = set(fixture["expert_quality_rubric"]["dimensions"])
    for row in rows:
        identifier = row.get("case_id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or identifier not in cases or identifier in seen:
            failures.append("unknown, duplicate or invalid expert case")
            continue
        seen.add(identifier)
        grades = row.get("scores")
        if (
            not isinstance(grades, dict)
            or set(grades) != dimensions
            or any(type(grade) is not int or not 2 <= grade <= 3 for grade in grades.values())
        ):
            failures.append(identifier + ": every rubric dimension requires an integer grade 2 or 3")
        assertions = row.get("hard_assertions")
        if (
            not isinstance(assertions, dict)
            or set(assertions) != set(cases[identifier]["hard_assertions"])
            or any(value is not True for value in assertions.values())
        ):
            failures.append(identifier + ": every hard assertion requires explicit expert acceptance")
        if row.get("manual_review_passed") is not True:
            failures.append(identifier + ": semantic/manual review incomplete")
        rationale = row.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            failures.append(identifier + ": expert rationale missing")
    missing = sorted(set(cases) - seen)
    if missing:
        failures.append("expert cases missing: " + ", ".join(missing))
    return {
        "evaluation_kind": fixture["evaluation_kind"],
        "acceptance_kind": "supplied_synthetic_observations_and_expert_attestation",
        "runtime_or_delivery_proof": False,
        "subject_execution_verified": False,
        "reviewer_identity_or_independence_verified": False,
        "expert_accepted": not failures,
        "failures": sorted(set(failures)),
        "reviewed_cases": len(seen),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate")
    sub.add_parser("list")
    prompt = sub.add_parser("prompt")
    prompt.add_argument("--case-id", required=True)
    prompt.add_argument("--instruction-root", type=Path, default=ROOT)
    score = sub.add_parser("score")
    score.add_argument("--results", type=Path, required=True)
    accept = sub.add_parser("accept")
    accept.add_argument("--results", type=Path, required=True)
    accept.add_argument("--review", type=Path, required=True)
    accept.add_argument("--instruction-root", type=Path, default=ROOT)
    args = parser.parse_args()
    fixture_bytes = args.fixture.read_bytes()
    fixture = json.loads(fixture_bytes)
    validate_fixture(fixture)
    cases = {case["id"]: case for case in fixture["cases"]}
    if args.command == "validate":
        print(json.dumps({"valid": True, "cases": len(cases), "evaluation_kind": fixture["evaluation_kind"]}))
    elif args.command == "list":
        print(
            json.dumps(
                [{key: case[key] for key in ("id", "title", "category")} for case in cases.values()],
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.command == "prompt":
        if args.case_id not in cases:
            raise ValueError("unknown case id")
        print(
            json.dumps(model_input(fixture, cases[args.case_id], args.instruction_root), ensure_ascii=False, indent=2)
        )
    else:
        reports = []
        seen: set[str] = set()
        results_bytes = args.results.read_bytes()
        for observation in parse_results(json.loads(results_bytes)):
            identifier = observation.get("case_id")
            if identifier not in cases or identifier in seen:
                raise ValueError("unknown or duplicate observation case id")
            seen.add(identifier)
            reports.append(score_case(fixture, cases[identifier], observation))
        missing = sorted(set(cases) - seen)
        if args.command == "accept":
            result = accept_review(
                fixture,
                reports,
                json.loads(args.review.read_text(encoding="utf-8")),
                results_sha256=hashlib.sha256(results_bytes).hexdigest(),
                fixture_sha256=hashlib.sha256(fixture_bytes).hexdigest(),
                policies_sha256=instruction_hashes(fixture, args.instruction_root),
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["expert_accepted"] else 1
        result = {
            "evaluation_kind": fixture["evaluation_kind"],
            "runtime_or_delivery_proof": False,
            "observations": len(reports),
            "hard_passed": sum(report["hard_pass"] for report in reports),
            "missing_cases": missing,
            "all_hard_passed": not missing and all(report["hard_pass"] for report in reports),
            "expert_acceptance": "pending, hard checks do not grade all meaning or naturalness",
            "reports": reports,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["all_hard_passed"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
