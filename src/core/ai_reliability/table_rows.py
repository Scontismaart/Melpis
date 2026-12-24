"""Parse a tariff only when headers identify an unambiguous EUR amount."""
from dataclasses import dataclass
import re


_FIELDS = {
    "code": {"code", "codice", "código", "codigo", "sku", "artikelnummer"},
    "name": {"service", "servizio", "servicio", "leistung", "prestation", "item",
             "description", "descrizione", "bezeichnung", "name", "nome", "prodotto"},
    "price": {"prezzo", "price", "prix", "tariffa", "tarif", "preis", "precio", "tarifa"},
    "unit": {"unit", "unità", "unita", "unité", "einheit", "unidad", "currency", "valuta"},
}


def cells(line):
    return [s.strip() for s in line.strip().removeprefix("|").removesuffix("|").split("|")]


@dataclass(frozen=True)
class Columns:
    names: tuple[str, ...]
    eur: bool

    @classmethod
    def parse(cls, values):
        names = []
        eur = False
        for val in values:
            key = re.sub(r"\s*(?:\((?:eur|€)\)|eur|€)$", "", val.casefold()).strip()
            field = next((name for name, labels in _FIELDS.items() if key in labels), "")
            names.append(field)
            if field == "price":
                eur = key != val.casefold()
        if "price" in names and ("code" in names or "name" in names):
            return cls(tuple(names), eur)
        return None

    def tariff(self, row):
        if len(row) < len(self.names) or any(self.names.count(k) != 1 for k in ("name","price")):
            return None
        if self.names.count("unit") > 1 or self.names.count("code") > 1:
            return None
        extra = [c for c in row[len(self.names):] if c]
        if any(re.search(r"(?:€|\$|£|\b(?:EUR|USD|CHF|GBP|CAD)\b)", cell, re.I) for cell in extra):
            return None
        mapping = dict(zip(self.names, row[:len(self.names)], strict=True))
        code = mapping.get("code", "")
        name = mapping["name"]
        if not name or ("code" in mapping and not code):
            return None
        value = re.fullmatch(r"(?:(EUR|€)\s*)?(\d+(?:[.,]\d{1,2})?)(?:\s*(EUR|€))?",
                             mapping["price"], re.I)
        if not value:
            return None
        unit = mapping.get("unit", "").upper()
        if unit in {"USD","CHF","GBP","CAD","$","£"}:
            return None
        if not (self.eur or value[1] or value[3] or unit in {"EUR","€"}):
            return None
        qualifiers = tuple(
            [val for key,val in zip(self.names,row[:len(self.names)],strict=True)
             if val and (not key or (key == "unit" and unit not in {"EUR","€"}))]
            + extra
        )
        return (" | ".join(x for x in (code,name) if x), value[2].replace(",","."), qualifiers)
