"""Development contract only. No production imports, stores, HTTP route or writes."""
from dataclasses import dataclass
from typing import Literal, Protocol

Kind = Literal['person', 'organization', 'engagement', 'project', 'agent', 'platform_account']
Verdict = Literal['pass', 'hold', 'unknown']

@dataclass(frozen=True)
class Principal:
    id: str
    role: str
    client_scope: tuple[str, ...]
    tenant_id: str
    authenticated: bool

@dataclass(frozen=True)
class ScreeningVerdict:
    verdict: Verdict
    content_version: str
    policy_version: str
    screened_at: str

class Access(Protocol):
    def can_read(self, principal: Principal, record: dict) -> bool: ...

class Screening(Protocol):
    def verdict(self, source: dict) -> ScreeningVerdict: ...


def resolve(request: dict, *, principal: Principal, records: list[dict],
            access: Access, screening: Screening) -> dict:
    """Deliberately red: replace this boundary with the reviewed shared adapter later."""
    return {'status': 'unimplemented', 'candidates': []}
