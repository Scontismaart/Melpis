"""Resolve references for retrieval only. History is never evidence for a claim."""
import re

from src.core.ai_reliability.hybrid_retrieval import extract_explicit_codes


_FOLLOWUP = re.compile(
    r"(?:(?:e|and|et|und|y) )?(?:quanto (?:costa|dura)(?: invece)?|il prezzo|"
    r"how much(?: is (?:it|that)| does it cost)?|how long does it (?:take|last)|"
    r"what(?:'s| is) the price|combien (?:ça coûte|de temps)|wie viel kostet das|"
    r"cu[aá]nto (?:cuesta|dura))", re.I,
)


def retrieval_question(text: str, history: list[tuple[str, str]]) -> str:
    """Only carry an unambiguous identifier shared by both sides of the last turn."""
    if not history or not _FOLLOWUP.fullmatch(text.strip(" \n\t¿?!.,")):
        return text
    incoming, outgoing = history[-1]
    codes = extract_explicit_codes(incoming or "")
    if len(codes) != 1 or not outgoing:
        return text
    code = codes[0]
    if [c.casefold() for c in extract_explicit_codes(outgoing)] != [code.casefold()]:
        return text
    return f"{text} {code}"


def response_language(question: str, history=()) -> str:
    from src.core.ai_reliability.runtime import _detect_language
    # Short continuations containing no language signal inherit the customer's language.
    if history and re.fullmatch(r"[\s\d.,?!:+-]+", question):
        question = history[-1][0] or question
    return _detect_language(question)


def obvious_language_mismatch(text: str, expected: str) -> bool:
    """Conservative IT/EN audit flag. Never infer language from a single product name."""
    markers = {
        "en": r"\b(?:the|is|are|our|we|you|your|for|an|to|from|with|on|at|it|has|minutes|hours)\b",
        "it": r"\b(?:il|lo|la|le|gli|per|di|da|alle|dalle|è|sono|siamo|una|minuti|ore|costa|dura)\b",
    }
    if expected not in markers:
        return False
    other = "en" if expected == "it" else "it"
    words = text.casefold()
    return (len(set(re.findall(markers[other], words))) >= 3
            and not re.search(markers[expected], words))
