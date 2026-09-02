"""
BIFROST Fact Extractor — regex-based atomic fact extraction for SPOC store.
Extracts coverage limits, monetary amounts, certifications, requirements,
dates, and percentages from document text.
"""
import re


MONEY_RE = re.compile(
    r'\$[\d,]+(?:\.\d{1,2})?(?:\s*(?:million|billion|M|B|K))?', re.I)
PERCENT_RE = re.compile(r'\d+(?:\.\d+)?\s*%')
DATE_RE = re.compile(
    r'\b(?:January|February|March|April|May|June|July|August|September|'
    r'October|November|December)\s+\d{1,2},?\s+\d{4}\b'
    r'|\b\d{1,2}/\d{1,2}/\d{4}\b', re.I)
LIMIT_RE = re.compile(
    r'(?:coverage|limit|cap|maximum|minimum|deductible|retention)'
    r'\s*(?:of|:)?\s*\$[\d,]+(?:\.\d{1,2})?(?:\s*(?:million|M))?', re.I)
REQUIRE_RE = re.compile(
    r'(?:must|shall|required?|will)\s+'
    r'(?:provide|have|maintain|submit|include|demonstrate)\s+'
    r'([^.]{10,80})', re.I)
CERT_RE = re.compile(
    r'\b(?:ISO\s*\d+|SOC\s*[12]|HIPAA|PCI(?:-DSS)?|FedRAMP|CMMC|NIST)\b', re.I)


def extract_facts(text: str, source: str, project: str = "default") -> list[dict]:
    """Extract atomic facts from document text. Returns list of SPOC dicts."""
    facts = []
    lines = text.split('\n')

    for i, line in enumerate(lines):
        ctx_ref = f"{source}:L{i+1}"
        stripped = line.strip()
        if len(stripped) < 10:
            continue

        # P1 — Coverage limits (highest priority)
        for m in LIMIT_RE.finditer(stripped):
            facts.append({
                "subject": project,
                "predicate": "coverage_limit",
                "object": m.group(0).strip(),
                "context": ctx_ref,
                "priority": 1,
            })

        # P1 — Monetary amounts
        for m in MONEY_RE.finditer(stripped):
            surrounding = stripped[max(0, m.start()-30):m.end()+30]
            facts.append({
                "subject": source,
                "predicate": "amount",
                "object": m.group(0),
                "context": surrounding[:80],
                "priority": 1,
            })

        # P1 — Certifications
        for m in CERT_RE.finditer(stripped):
            facts.append({
                "subject": project,
                "predicate": "certification",
                "object": m.group(0),
                "context": stripped[:80],
                "priority": 1,
            })

        # P2 — Requirements
        for m in REQUIRE_RE.finditer(stripped):
            facts.append({
                "subject": project,
                "predicate": "requires",
                "object": m.group(1).strip(),
                "context": ctx_ref,
                "priority": 2,
            })

        # P2 — Dates
        for m in DATE_RE.finditer(stripped):
            facts.append({
                "subject": source,
                "predicate": "date",
                "object": m.group(0),
                "context": stripped[:80],
                "priority": 2,
            })

        # P2 — Percentages
        for m in PERCENT_RE.finditer(stripped):
            surrounding = stripped[max(0, m.start()-30):m.end()+30]
            facts.append({
                "subject": source,
                "predicate": "percentage",
                "object": m.group(0),
                "context": surrounding[:80],
                "priority": 2,
            })

    return facts
