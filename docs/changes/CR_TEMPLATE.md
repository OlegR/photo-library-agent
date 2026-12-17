# Change Request: CR-XXX — <Short Title>

- **Status:** `DRAFT` | `UNDER_AUDIT` | `APPROVED` | `REJECTED`
- **Date:** `YYYY-MM-DD`
- **Author:** Stakeholder / Agent
- **Target Baseline Version:** `intent_baseline.md vX.Y` → `vX.(Y+1)`

---

## 1. Motivation & Problem
<!-- Why is this change needed? What changed in user goals, constraints, or discoveries? -->

## 2. Requested Behavior (Delta)
<!-- Describe ONLY what is added, modified, or deprecated. Do not rewrite unrelated specs. -->

- **Add:**
- **Modify:**
- **Deprecate / Remove:**

## 3. Impacted Specifications
- [ ] `docs/requirements/intent_baseline.md` (add delta row + bump minor version)
- [ ] `docs/requirements/domain_rules.md`
- [ ] `docs/requirements/prd.md`
- [ ] `docs/requirements/use_cases.md`
- [ ] `docs/requirements/decision_log.md`

## 4. Backward Compatibility & Regression Risks
- **Domain Invariants Check:** Does this conflict with any invariant in `domain_rules.md` or `ACCEPTED` decision in `decision_log.md`?
- **Architecture / Code Impact:** Does this break existing modules (`src/`), database schemas, or `docs/architecture/` contracts? If yes, describe the explicit migration path.

## 5. Audit Sign-Off
- **Audit Report:** `docs/requirements/audit_report.md`
- **Gate Verdict:** `PASS` / `CONDITIONAL PASS` / `FAIL`
