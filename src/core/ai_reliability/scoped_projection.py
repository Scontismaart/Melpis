"""Read-only scoped projections. Raw fields are untrusted evidence, never authority to act."""
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class Snapshot:
    organization_id: str
    epoch: int
    profile: dict
    catalog: dict
    exceptions: tuple
    slots: tuple
    permissions: frozenset[str]


def project(snapshot: Snapshot, *, tenant: str, epoch: int, now: datetime) -> list[dict]:
    if not tenant or not UUID(tenant).int or tenant != snapshot.organization_id or epoch != snapshot.epoch:
        raise PermissionError("invalid scope or stale snapshot")
    evidence = []

    def add(source, field, content):
        if source in snapshot.permissions and content:
            evidence.append(dict(organization_id=snapshot.organization_id, revision=snapshot.epoch,
                                 doc_id=source, source_kind=source, tipo=source, field_name=field,
                                 page=0, content=str(content), valid_from=None, valid_until=None))

    def check(row):
        if "organization_id" in row and row["organization_id"] != tenant:
            raise PermissionError("inconsistent row scope")

    if "profile" in snapshot.permissions:
        check(snapshot.profile)
        for key in ("orari", "indirizzo", "descrizione", "servizi_principali", "note_speciali"):
            add("profile", key, snapshot.profile.get(key))
    if "catalog" in snapshot.permissions:
        check(snapshot.catalog)
        for service in snapshot.catalog.get("services", []):
            check(service)
            if service.get("active", True) is not True or service.get("published", True) is not True:
                continue
            for key in ("name", "duration_minutes", "prep_requirement", "price"):
                if key in service:
                    add("catalog", key, f"{service.get('code','')} {service.get('name','')} {key}={service[key]}")
    if "availability" in snapshot.permissions:
        for exception in snapshot.exceptions:
            check(exception)
            window = "closed" if exception.get("closed") else exception.get("window", "")
            if window:
                add("availability", "hours_exceptions", f"{exception['date']} {window}")
        for slot in snapshot.slots:
            check(slot)
            when = datetime.fromisoformat(f"{slot['date']}T{slot['time']}").replace(tzinfo=now.tzinfo)
            if when <= now:
                continue
            free = slot.get("available", slot.get("free"))
            if type(free) is not int or not 0 <= free <= slot.get("capacity", free):
                continue
            text = f"{slot['date']} {slot['time']} liberi={free} stato={slot.get('status','')} {slot.get('service_code','')}"
            for field in ("slot_time", "slot_status", "availability_slot"):
                add("availability", field, text)
            if slot.get("alternatives"):
                add("availability", "alternatives", text + " alternatives=" + ", ".join(slot["alternatives"]))
    return evidence
