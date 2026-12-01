"""The APNs fake lives in the acceptance package so the staging image ships it."""

from tests.acceptance.fake_apns import FakeApnsClient, Sent

__all__ = ["FakeApnsClient", "Sent"]
