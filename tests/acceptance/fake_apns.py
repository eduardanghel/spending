"""An in-memory stand-in for ApnsClient: records sends and answers per token."""

from dataclasses import dataclass, field
from datetime import datetime

from notify.apns import ApnsResult
from notify.domain.apns import Push, outcome


@dataclass
class Sent:
    token: str
    environment: str
    push: Push


@dataclass
class FakeApnsClient:
    """`answers` maps a token to its result; any other token gets `default`, a 200 unless set."""

    answers: dict[str, ApnsResult] = field(default_factory=dict)
    default: tuple[int, str] = (200, "")
    sent: list[Sent] = field(default_factory=list)

    def answer(self, token: str, status: int, reason: str = "") -> None:
        self.answers[token] = ApnsResult(status, reason, outcome(status, reason))

    def check(self, now: datetime) -> None:
        pass

    def send(self, token: str, environment: str, push: Push, now: datetime) -> ApnsResult:
        self.sent.append(Sent(token, environment, push))
        status, reason = self.default
        return self.answers.get(token, ApnsResult(status, reason, outcome(status, reason)))
