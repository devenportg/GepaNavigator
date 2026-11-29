import unicodedata
from datetime import date, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from . import mailer, rules
from .models import AuditLog, CareTask, Notification, Patient, PlanItem


def audit(
    db: Session, actor: str, action: str, entity: str, entity_id: int | None,
    details: str = "", *, org: str | None = None,
):
    db.add(AuditLog(actor=actor, action=action, entity=entity, entity_id=entity_id,
                    details=details, org=org))


def add_plan(db: Session, patient: Patient, specs: list[rules.PlanSpec]):
    for s in specs:
        db.add(PlanItem(patient_id=patient.id, kind=s.kind, title=s.title, due_date=s.due_date,
                        window_days=s.window_days, rule_ref=s.rule_ref, status="PLANNED"))


def normalize_name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def find_duplicate_patient(db: Session, *, full_name: str, birth_date: date,
                           oms: str | None = None) -> Patient | None:
    """Resolve registry duplicates by insurance policy, then normalized name + DOB."""
    if oms:
        patient = db.query(Patient).filter(Patient.oms == "".join(oms.split())).first()
        if patient:
            return patient
    normalized = normalize_name(full_name)
    candidates = db.query(Patient).filter(Patient.birth_date == birth_date).all()
    return next((p for p in candidates if normalize_name(p.full_name) == normalized), None)


def sync_svr_plan(db: Session, patient: Patient, therapy_end: date):
    """Keep one active SVR12/SVR24 item for the current therapy end date.

    Repeated submissions of the same therapy are idempotent. If an active course
    is corrected, its outstanding control dates are updated rather than duplicated.
    Completed historical controls are retained.
    """
    for spec in rules.plan_after_therapy_end(therapy_end):
        items = (db.query(PlanItem).filter(PlanItem.patient_id == patient.id,
                                           PlanItem.kind == spec.kind)
                 .order_by(PlanItem.id).all())
        exact_done = next((i for i in items if i.due_date == spec.due_date and i.status == "DONE"), None)
        active = [i for i in items if i.status in ("PLANNED", "OVERDUE")]
        if exact_done:
            for item in active:
                item.status = "CANCELLED"
            continue

        target = next((i for i in active if i.due_date == spec.due_date), None)
        target = target or (active[0] if active else None)
        if target:
            target.title = spec.title
            target.due_date = spec.due_date
            target.window_days = spec.window_days
            target.rule_ref = spec.rule_ref
            target.status = "PLANNED"
            target.completed_at = None
            target.result = None
        else:
            db.add(PlanItem(patient_id=patient.id, kind=spec.kind, title=spec.title,
                            due_date=spec.due_date, window_days=spec.window_days,
                            rule_ref=spec.rule_ref, status="PLANNED"))
        for item in active:
            if item is not target:
                item.status = "CANCELLED"


def cancel_pending_svr_plan(db: Session, patient: Patient):
    for item in db.query(PlanItem).filter(
        PlanItem.patient_id == patient.id,
        PlanItem.kind.in_(("SVR12", "SVR24")),
        PlanItem.status.in_(("PLANNED", "OVERDUE")),
    ).all():
        item.status = "CANCELLED"


def refresh_overdue(
    db: Session, today: date | None = None, org: str | None = None, doctor_id: int | None = None
) -> int:
    today = today or date.today()
    changed = 0
    query = db.query(PlanItem).filter(PlanItem.status == "PLANNED")
    if org is not None or doctor_id is not None:
        query = query.join(Patient)
    if org is not None:
        query = query.filter(Patient.org == org)
    if doctor_id is not None:
        query = query.filter(or_(Patient.doctor_id == doctor_id, Patient.doctor_id.is_(None)))
    for item in query.all():
        new = rules.effective_status(item.status, item.due_date, item.window_days, today)
        if new != item.status:
            item.status = new
            changed += 1
    if changed:
        db.commit()
    return changed


def patient_dict(db: Session, p: Patient, today: date | None = None) -> dict:
    today = today or date.today()
    items = db.query(PlanItem).filter(PlanItem.patient_id == p.id).order_by(PlanItem.due_date, PlanItem.id).all()
    item_dicts = [{
        "id": i.id, "kind": i.kind, "title": i.title, "due_date": i.due_date,
        "window_days": i.window_days, "status": rules.effective_status(i.status, i.due_date, i.window_days, today),
        "rule_ref": i.rule_ref, "completed_at": i.completed_at, "result": i.result,
    } for i in items]
    # For identical due dates, keep completed items at the top of the group so
    # marking an event does not make it jump below still-open events.
    status_order = {"DONE": 0, "PLANNED": 1, "OVERDUE": 2, "CANCELLED": 3}
    item_dicts.sort(key=lambda item: (
        item["due_date"], status_order.get(item["status"], 4), item["id"]
    ))
    upcoming = [i for i in item_dicts if i["status"] in ("PLANNED", "OVERDUE")]
    return {
        "id": p.id, "full_name": p.full_name, "birth_date": p.birth_date, "sex": p.sex,
        "oms": p.oms, "phone": p.phone, "email": p.email,
        "consent_notifications": p.consent_notifications,
        "diagnosis_code": p.diagnosis_code, "nosology": p.nosology, "fibrosis_stage": p.fibrosis_stage,
        "cirrhosis": p.cirrhosis, "genotype": p.genotype, "viral_load": p.viral_load,
        "status": p.status, "enrollment_trigger": p.enrollment_trigger, "enrolled_at": p.enrolled_at,
        "therapy_regimen": p.therapy_regimen, "therapy_start": p.therapy_start, "therapy_end": p.therapy_end,
        "svr12_achieved": p.svr12_achieved, "discharge_reason": p.discharge_reason,
        "doctor_id": p.doctor_id, "org": p.org,
        "zone": rules.patient_zone(item_dicts, today) if p.status not in ("DISCHARGED", "DECEASED") else "green",
        "next_due": min((i["due_date"] for i in upcoming), default=None),
        "overdue_count": sum(1 for i in item_dicts if i["status"] == "OVERDUE"),
        "plan": item_dicts,
    }


def _deliver(notification: Notification, patient: Patient) -> bool:
    """Try one SMTP delivery; leave transient failures queued for a later retry."""
    if not patient.email or not patient.consent_notifications:
        return False
    if not mailer.is_configured():
        notification.delivery_error = mailer.configuration_error()
        return False
    sent, error = mailer.send_email(
        patient.email, "ГепаНавигатор: напоминание", notification.text
    )
    if sent:
        notification.status = "SENT"
        notification.delivery_error = None
        return True
    notification.status = "QUEUED"
    notification.delivery_error = error or "Не удалось отправить письмо"
    return False


def notify(db: Session, patient: Patient, kind: str, text: str, when: date | None = None) -> Notification:
    """Record a notice and send it by SMTP when consent and configuration allow."""
    if not patient.consent_notifications:
        status = "SKIPPED_NO_CONSENT"
    elif not patient.email:
        status = "SKIPPED_NO_EMAIL"
    else:
        status = "QUEUED"
    scheduled_for = when or date.today()
    notification = Notification(
        patient_id=patient.id, channel="email", kind=kind, text=text,
        status=status, scheduled_for=scheduled_for,
    )
    if status == "QUEUED" and scheduled_for <= date.today():
        _deliver(notification, patient)
    db.add(notification)
    return notification


def deliver_queued_notifications(
    db: Session, org: str | None = None, today: date | None = None
) -> int:
    """Send due queued e-mail notices and retry transient failures."""
    if not mailer.is_configured():
        return 0
    today = today or date.today()
    query = db.query(Notification).filter(
        Notification.status == "QUEUED", Notification.scheduled_for <= today
    )
    if org:
        query = query.join(Patient).filter(Patient.org == org)
    sent_count = 0
    for notification in query.order_by(Notification.id).all():
        patient = db.get(Patient, notification.patient_id)
        if not patient or not patient.consent_notifications:
            notification.status = "CANCELLED_NO_CONSENT"
            continue
        if not patient.email:
            notification.status = "SKIPPED_NO_EMAIL"
            notification.delivery_error = "Адрес e-mail не указан"
            continue
        sent_count += int(_deliver(notification, patient))
    db.commit()
    return sent_count


def escalate_red_zone(db: Session, today: date | None = None, org: str | None = None) -> int:
    """Эскалация: просрочка -> задача обзвона (высокий приоритет при >30 дней)."""
    today = today or date.today()
    refresh_overdue(db, today, org=org)
    created = 0
    red_patients = []
    query = db.query(Patient).filter(Patient.status.in_(["ACTIVE", "ON_THERAPY", "POST_THERAPY"]))
    if org:
        query = query.filter(Patient.org == org)
    for p in query.all():
        d = patient_dict(db, p, today)
        if d["zone"] in ("red", "purple") and d["overdue_count"] > 0:
            red_patients.append((p, d))
    for p, d in red_patients:
        exists = db.query(CareTask).filter(CareTask.patient_id == p.id, CareTask.status == "OPEN").first()
        if exists:
            continue
        overdue_items = [i for i in d["plan"] if i["status"] == "OVERDUE"]
        worst_item = min(overdue_items, key=lambda i: i["due_date"])
        worst = worst_item["due_date"]
        overdue_days = (today - (worst + timedelta(days=worst_item["window_days"]))).days
        db.add(CareTask(
            patient_id=p.id, kind="ESCALATION" if overdue_days > 30 else "CALL",
            title=f"Обзвон: просрочено событий — {d['overdue_count']} (с {worst.isoformat()})",
            priority="high" if overdue_days > 30 else "normal",
            due_date=today + timedelta(days=1),
        ))
        created += 1
    if created:
        db.commit()
    return created


def generate_reminders(db: Session, today: date | None = None, org: str | None = None) -> int:
    """Напоминания за 7/1 день до визита, за 10 дней до анализов, УВО-12 (блок 5)."""
    today = today or date.today()
    created = 0
    query = db.query(PlanItem).filter(PlanItem.status.in_(["PLANNED", "OVERDUE"]))
    if org:
        query = query.join(Patient).filter(Patient.org == org)
    items = query.all()
    for item in items:
        days_before = (item.due_date - today).days
        kind = rules.reminder_kind_for(item.kind, days_before)
        if not kind:
            continue
        patient = db.get(Patient, item.patient_id)
        if not patient or patient.status in ("DISCHARGED", "DECEASED"):
            continue
        dup = db.query(Notification).filter(
            Notification.patient_id == patient.id, Notification.kind == kind,
            Notification.scheduled_for == today).first()
        if dup:
            if patient.consent_notifications and dup.status in (
                "SKIPPED_NO_CONSENT", "CANCELLED_NO_CONSENT", "SKIPPED_NO_EMAIL"
            ):
                if patient.email:
                    dup.status = "QUEUED"
                    dup.channel = "email"
                    dup.delivery_error = None
                    created += 1
                else:
                    dup.status = "SKIPPED_NO_EMAIL"
                    dup.delivery_error = "Адрес e-mail не указан"
            continue
        notify(db, patient, kind,
               f"Напоминание ГепаНавигатора: {item.title} — запланировано на {item.due_date.isoformat()}. "
               f"Не забудьте, пожалуйста. Для переноса позвоните в поликлинику.", today)
        created += 1
    if created:
        db.commit()
    return created
